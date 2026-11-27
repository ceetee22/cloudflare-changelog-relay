#!/usr/bin/env python3
"""Probe free X timeline sources from this machine (used to test GitHub-hosted runners)."""

from __future__ import annotations

import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser

ACCOUNTS = ("cloudflare", "poteto", "mattyp")
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
TIMEOUT = 25


def fetch(url: str) -> tuple[int, str, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return int(resp.status), resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:
            body = b""
        return int(exc.code), exc.headers.get("Content-Type", "") if exc.headers else "", body
    except Exception as exc:
        return 0, "", str(exc).encode("utf-8", "replace")


def days_ago(created: str | None) -> str:
    if not created:
        return "?"
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            dt = datetime.strptime(created, fmt)
            break
        except ValueError:
            dt = None
    if dt is None:
        return created
    age = datetime.now(timezone.utc) - dt.astimezone(timezone.utc)
    return f"{age.days}d {int(age.seconds/3600)}h ago ({created})"


def classify_fx(item: dict, handle: str) -> str:
    author = ((item.get("author") or {}).get("screen_name") or "").lstrip("@")
    if author.lower() != handle.lower() or item.get("reposted_by"):
        return "repost"
    if item.get("replying_to"):
        return "reply"
    if item.get("quote"):
        return "quote"
    return "original"


def parse_fxtwitter(handle: str, body: bytes) -> dict:
    data = json.loads(body.decode("utf-8", "replace"))
    results = data.get("results") or []
    kinds: dict[str, int] = {}
    items = []
    for item in results:
        kind = classify_fx(item, handle)
        kinds[kind] = kinds.get(kind, 0) + 1
        items.append(
            {
                "kind": kind,
                "id": item.get("id"),
                "author": ((item.get("author") or {}).get("screen_name")),
                "created_at": item.get("created_at"),
                "age": days_ago(item.get("created_at")),
                "text": (item.get("text") or "").replace("\n", " ")[:90],
            }
        )
    recent = [it for it in items if it["created_at"] and "d " in it["age"] and int(it["age"].split("d")[0]) <= 7]
    return {
        "code": data.get("code"),
        "count": len(results),
        "kinds": kinds,
        "in_last_7_days": len(recent),
        "newest": items[0] if items else None,
        "oldest": items[-1] if items else None,
        "originals_or_quotes": [it for it in items if it["kind"] in ("original", "quote")][:5],
        "items_preview": items[:8],
    }


def classify_syn(tweet: dict, handle: str) -> str:
    author = ((tweet.get("user") or {}).get("screen_name") or "").lstrip("@")
    if tweet.get("retweeted_status") or author.lower() != handle.lower():
        return "repost"
    if tweet.get("in_reply_to_status_id_str") or tweet.get("in_reply_to_screen_name"):
        return "reply"
    if tweet.get("is_quote_status") or tweet.get("quoted_status_id_str") or tweet.get("quoted_status"):
        return "quote"
    return "original"


def parse_syndication(handle: str, body: bytes) -> dict:
    text = body.decode("utf-8", "replace")
    match = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', text)
    if not match:
        return {"error": "no __NEXT_DATA__", "count": 0}
    data = json.loads(match.group(1))
    entries = (
        data.get("props", {})
        .get("pageProps", {})
        .get("timeline", {})
        .get("entries")
        or []
    )
    kinds: dict[str, int] = {}
    items = []
    for entry in entries:
        tweet = (entry.get("content") or {}).get("tweet") or {}
        created = tweet.get("created_at")
        kind = classify_syn(tweet, handle)
        kinds[kind] = kinds.get(kind, 0) + 1
        items.append(
            {
                "kind": kind,
                "id": tweet.get("id_str") or tweet.get("id"),
                "author": ((tweet.get("user") or {}).get("screen_name")),
                "created_at": created,
                "age": days_ago(created),
                "text": (tweet.get("full_text") or tweet.get("text") or "").replace("\n", " ")[:90],
            }
        )
    recent = []
    for it in items:
        age = it["age"]
        if age.endswith(")") and "d " in age:
            try:
                if int(age.split("d")[0]) <= 7:
                    recent.append(it)
            except ValueError:
                pass
    return {
        "count": len(items),
        "kinds": kinds,
        "in_last_7_days": len(recent),
        "newest": items[0] if items else None,
        "oldest": items[-1] if items else None,
        "originals_or_quotes": [it for it in items if it["kind"] in ("original", "quote")][:5],
        "items_preview": items[:8],
    }


def main() -> int:
    report: dict = {"accounts": {}}
    for handle in ACCOUNTS:
        account: dict = {}
        url = f"https://api.fxtwitter.com/2/profile/{handle}/statuses?count=20"
        code, ctype, body = fetch(url)
        entry: dict = {"http": code, "content_type": ctype, "bytes": len(body), "url": url}
        if code == 200 and body:
            try:
                entry["parsed"] = parse_fxtwitter(handle, body)
            except Exception as exc:
                entry["parse_error"] = repr(exc)
                entry["head"] = body[:200].decode("utf-8", "replace")
        else:
            entry["head"] = body[:200].decode("utf-8", "replace")
        account["fxtwitter"] = entry

        url = f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{handle}"
        code, ctype, body = fetch(url)
        entry = {"http": code, "content_type": ctype, "bytes": len(body), "url": url}
        if code == 200 and body:
            try:
                entry["parsed"] = parse_syndication(handle, body)
            except Exception as exc:
                entry["parse_error"] = repr(exc)
        else:
            entry["head"] = body[:200].decode("utf-8", "replace")
        account["syndication"] = entry

        url = f"https://cdn.syndication.twimg.com/timeline/profile?screen_name={handle}&lang=en"
        code, ctype, body = fetch(url)
        account["cdn_timeline"] = {
            "http": code,
            "content_type": ctype,
            "bytes": len(body),
            "url": url,
            "head": body[:120].decode("utf-8", "replace"),
        }
        report["accounts"][handle] = account

    json.dump(report, sys.stdout, indent=2, ensure_ascii=False)
    print()
    # Human summary last, easy to grep in Actions logs
    print("======= SUMMARY =======")
    for handle, account in report["accounts"].items():
        print(f"\n@{handle}")
        for name, entry in account.items():
            parsed = entry.get("parsed") or {}
            print(
                f"  {name}: http={entry.get('http')} bytes={entry.get('bytes')} "
                f"count={parsed.get('count')} kinds={parsed.get('kinds')} "
                f"last7d={parsed.get('in_last_7_days')} err={entry.get('parse_error') or entry.get('head','')[:60]!r}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
