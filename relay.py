#!/usr/bin/env python3
"""Fetch the Cloudflare developer changelog RSS feed and POST only new items."""

from __future__ import annotations

import html as html_lib
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

import fetch_alerts
from fetch_alerts import TransientFetchError

FEED_URL = "https://developers.cloudflare.com/changelog/rss/index.xml"
SEEN_PATH = "seen.txt"
USER_AGENT = (
    "cloudflare-changelog-relay/1.0 "
    "(+https://github.com/ceetee22/cloudflare-changelog-relay)"
)
MAX_POSTS = 5
SUMMARY_LEN = 500


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def text(self) -> str:
        return re.sub(r"\s+", " ", "".join(self.parts)).strip()


def html_to_text(raw: str) -> str:
    if not raw:
        return ""
    unescaped = html_lib.unescape(raw)
    parser = TextExtractor()
    try:
        parser.feed(unescaped)
        parser.close()
        text = parser.text()
    except Exception:
        text = re.sub(r"<[^>]+>", " ", unescaped)
        text = re.sub(r"\s+", " ", text).strip()
    return text[:SUMMARY_LEN]


def fetch_feed() -> list[dict]:
    req = urllib.request.Request(
        FEED_URL,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/xml, text/xml, */*",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read()
    except urllib.error.HTTPError as exc:
        if fetch_alerts.is_transient_status(exc.code):
            raise TransientFetchError(f"changelog feed HTTP {exc.code}") from exc
        raise
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        raise TransientFetchError(f"changelog feed network error: {exc}") from exc
    root = ET.fromstring(data)
    items: list[dict] = []
    for node in root.findall("./channel/item"):
        guid = (node.findtext("guid") or node.findtext("link") or "").strip()
        link = (node.findtext("link") or guid).strip()
        title = (node.findtext("title") or "").strip()
        published = (node.findtext("pubDate") or "").strip()
        summary = html_to_text(node.findtext("description") or "")
        if not guid:
            continue
        items.append(
            {
                "source": "cloudflare-changelog",
                "title": title,
                "link": link,
                "published": published,
                "summary": summary,
                "_id": guid,
            }
        )
    return items


def load_seen() -> set[str] | None:
    if not os.path.exists(SEEN_PATH):
        return None
    with open(SEEN_PATH, encoding="utf-8") as fh:
        return {line.strip() for line in fh if line.strip()}


def save_seen(ids: list[str]) -> None:
    # Keep insertion order, drop duplicates.
    unique: list[str] = []
    seen: set[str] = set()
    for item_id in ids:
        if item_id in seen:
            continue
        seen.add(item_id)
        unique.append(item_id)
    with open(SEEN_PATH, "w", encoding="utf-8") as fh:
        for item_id in unique:
            fh.write(item_id + "\n")


def post_item(item: dict, webhook_url: str, secret: str) -> int:
    body = {key: item[key] for key in ("source", "title", "link", "published", "summary")}
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=data,
        method="POST",
        headers={
            "Authorization": "Bearer " + secret,
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        try:
            exc.read()
        except Exception:
            pass
        return int(exc.code)


def env_or_exit(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        print(f"Missing required environment variable: {name}", file=sys.stderr)
        sys.exit(1)
    return value


def main() -> int:
    test_mode = os.environ.get("TEST_MODE", "").lower() == "true" or "--test" in sys.argv
    webhook_url = env_or_exit("WEBHOOK_URL")
    secret = env_or_exit("CF_WEBHOOK_SECRET")

    state = fetch_alerts.load_state()
    try:
        items = fetch_feed()
    except TransientFetchError as exc:
        failed = fetch_alerts.record_failure(state, "changelog", exc)
        fetch_alerts.save_state(state)
        return 1 if failed else 0
    fetch_alerts.record_success(state, "changelog")
    fetch_alerts.save_state(state)
    if not items:
        print("Feed contained no items", file=sys.stderr)
        return 1
    print(f"Fetched {len(items)} changelog items")

    seen = load_seen()
    if seen is None and not test_mode:
        save_seen([item["_id"] for item in items])
        print(f"First run: seeded {len(items)} items in {SEEN_PATH} without posting")
        return 0

    if seen is None:
        seen = set()

    if test_mode:
        newest = items[0]
        print(f"TEST: posting newest item: {newest['title']}")
        status = post_item(newest, webhook_url, secret)
        print(f"POST status={status} id={newest['_id']}")
        if not (200 <= status < 300):
            print(f"Webhook POST failed with status {status}", file=sys.stderr)
            return 1
        # Keep the file complete so the next scheduled run does not flood.
        ordered = [newest["_id"]] + [item["_id"] for item in items if item["_id"] != newest["_id"]]
        for item_id in seen:
            if item_id not in ordered:
                ordered.append(item_id)
        save_seen(ordered)
        return 0

    # Feed is newest-first; post oldest new items first, capped at MAX_POSTS.
    new_items = [item for item in items if item["_id"] not in seen]
    new_items.reverse()
    if not new_items:
        print("No new items")
        return 0

    to_post = new_items[:MAX_POSTS]
    leftover = len(new_items) - len(to_post)
    if leftover:
        print(f"Capping at {MAX_POSTS} posts; {leftover} will wait for the next run")

    existing_order: list[str] = []
    if os.path.exists(SEEN_PATH):
        with open(SEEN_PATH, encoding="utf-8") as fh:
            existing_order = [line.strip() for line in fh if line.strip()]

    failed = False
    newly_seen: list[str] = []
    for item in to_post:
        status = post_item(item, webhook_url, secret)
        print(f"POST status={status} title={item['title']!r} id={item['_id']}")
        if 200 <= status < 300:
            newly_seen.append(item["_id"])
        else:
            print(f"Webhook POST failed with status {status}", file=sys.stderr)
            failed = True
            break

    if newly_seen:
        save_seen(existing_order + newly_seen)

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
