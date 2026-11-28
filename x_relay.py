#!/usr/bin/env python3
"""Relay new original X posts from selected accounts to a webhook."""

from __future__ import annotations

import http.client
import json
import os
import sys
import urllib.error
import urllib.request
import time
from datetime import datetime

import fetch_alerts
from fetch_alerts import TransientFetchError

ACCOUNTS = ("cloudflare", "poteto", "mattyp")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
MAX_POSTS = 5
TIMEOUT = 30


def seen_path(account: str) -> str:
    return f"seen-x-{account}.txt"


def env_or_exit(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        print(f"Missing required environment variable: {name}", file=sys.stderr)
        sys.exit(1)
    return value


def fetch_timeline(handle: str) -> list[dict]:
    url = f"https://api.fxtwitter.com/2/profile/{handle}/statuses?count=20"
    last_error: Exception | None = None
    for attempt in range(1, 5):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                body = resp.read()
                status = int(resp.status)
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", "replace")[:200]
            except Exception:
                err_body = ""
            transient = fetch_alerts.is_transient_status(exc.code)
            last_error = (TransientFetchError if transient else RuntimeError)(
                f"fxtwitter HTTP {exc.code} for @{handle} (attempt {attempt}/4): {err_body}"
            )
            if not transient or attempt == 4:
                raise last_error from exc
            wait = 3 * attempt
            print(f"@{handle}: fxtwitter HTTP {exc.code}, retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)
            continue
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            last_error = TransientFetchError(f"fxtwitter network error for @{handle} (attempt {attempt}/4): {exc}")
            if attempt == 4:
                raise last_error from exc
            wait = 3 * attempt
            print(f"@{handle}: fxtwitter network error, retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)
            continue
        if status != 200:
            last_error = (TransientFetchError if fetch_alerts.is_transient_status(status) else RuntimeError)(
                f"fxtwitter HTTP {status} for @{handle}"
            )
            if attempt == 4:
                raise last_error
            time.sleep(3 * attempt)
            continue
        data = json.loads(body.decode("utf-8"))
        if data.get("code") not in (None, 200):
            code = data.get("code")
            transient = isinstance(code, int) and fetch_alerts.is_transient_status(code)
            raise (TransientFetchError if transient else RuntimeError)(f"fxtwitter code={data.get('code')} for @{handle}")
        results = data.get("results") or []
        if not isinstance(results, list):
            raise RuntimeError(f"fxtwitter returned no results list for @{handle}")
        return results
    raise last_error or RuntimeError(f"fxtwitter failed for @{handle}")


def is_original_or_quote(item: dict, handle: str) -> bool:
    """Keep original posts and quote posts. Drop replies (including self-replies) and plain reposts."""
    author = ((item.get("author") or {}).get("screen_name") or "").lstrip("@")
    if author.lower() != handle.lower():
        return False
    if item.get("reposted_by"):
        return False
    if item.get("replying_to"):
        return False
    return True


def created_sort_key(item: dict) -> tuple:
    ts = item.get("created_timestamp")
    if isinstance(ts, (int, float)):
        return (0, float(ts))
    created = item.get("created_at") or ""
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return (0, datetime.strptime(created, fmt).timestamp())
        except ValueError:
            continue
    return (1, created)


def to_payload(item: dict, account: str) -> dict:
    item_id = str(item.get("id") or "")
    author = ((item.get("author") or {}).get("screen_name") or account).lstrip("@")
    url = item.get("url") or f"https://x.com/{author}/status/{item_id}"
    return {
        "source": "x",
        "account": account,
        "id": item_id,
        "url": url,
        "text": item.get("text") or "",
        "created_at": item.get("created_at") or "",
    }


def load_seen(path: str) -> set[str] | None:
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return {line.strip() for line in fh if line.strip()}


def save_seen(path: str, ids: list[str]) -> None:
    unique: list[str] = []
    seen: set[str] = set()
    for item_id in ids:
        if not item_id or item_id in seen:
            continue
        seen.add(item_id)
        unique.append(item_id)
    with open(path, "w", encoding="utf-8") as fh:
        for item_id in unique:
            fh.write(item_id + "\n")


def append_seen(path: str, existing_order: list[str], new_ids: list[str]) -> None:
    save_seen(path, existing_order + new_ids)


def read_order(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [line.strip() for line in fh if line.strip()]


def post_item(payload: dict, webhook_url: str, secret: str) -> int:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=data,
        method="POST",
        headers={
            "Authorization": "Bearer " + secret,
            "Content-Type": "application/json",
            "User-Agent": "cloudflare-changelog-relay/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            resp.read()
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        try:
            exc.read()
        except Exception:
            pass
        return int(exc.code)


def process_account(
    account: str,
    webhook_url: str,
    secret: str,
    test_account: str,
    state: dict,
) -> None:
    items = fetch_timeline(account)
    fetch_alerts.record_success(state, f"x:{account}")
    print(f"@{account}: fetched {len(items)} timeline items")
    ids = [str(item.get("id") or "") for item in items if item.get("id")]
    path = seen_path(account)
    seen = load_seen(path)

    if seen is None and test_account != account:
        save_seen(path, ids)
        print(f"@{account}: first run, seeded {len(ids)} items in {path} without posting")
        return

    if seen is None:
        seen = set()

    keep = [item for item in items if item.get("id") and is_original_or_quote(item, account)]
    if test_account == account:
        if not keep:
            raise RuntimeError(f"TEST_X=@{account}: no original or quote posts in the current timeline")
        newest = max(keep, key=created_sort_key)
        payload = to_payload(newest, account)
        print(f"TEST_X: posting newest original @{account} id={payload['id']} text={payload['text'][:80]!r}")
        status = post_item(payload, webhook_url, secret)
        print(f"POST status={status} account={account} id={payload['id']}")
        if not (200 <= status < 300):
            raise RuntimeError(f"Webhook POST failed with status {status} for @{account}")
        existing = read_order(path)
        append_seen(path, existing, [payload["id"]] + ids)
        return

    new_items = [item for item in keep if str(item.get("id")) not in seen]
    new_items.sort(key=created_sort_key)
    if not new_items:
        print(f"@{account}: no new original posts")
        return

    to_post = new_items[:MAX_POSTS]
    leftover = len(new_items) - len(to_post)
    if leftover:
        print(f"@{account}: capping at {MAX_POSTS} posts; {leftover} will wait for the next run")

    existing = read_order(path)
    newly_seen: list[str] = []
    failed = None
    for item in to_post:
        payload = to_payload(item, account)
        status = post_item(payload, webhook_url, secret)
        print(f"POST status={status} account={account} id={payload['id']} text={payload['text'][:80]!r}")
        if 200 <= status < 300:
            newly_seen.append(payload["id"])
        else:
            failed = status
            break
    if newly_seen:
        append_seen(path, existing, newly_seen)
    if failed is not None:
        raise RuntimeError(f"Webhook POST failed with status {failed} for @{account}")


def main() -> int:
    webhook_url = env_or_exit("WEBHOOK_URL")
    secret = env_or_exit("CF_WEBHOOK_SECRET")
    test_account = (os.environ.get("TEST_X") or "").strip().lstrip("@").lower()
    if test_account and test_account not in ACCOUNTS:
        print(f"Unknown TEST_X account: {test_account}", file=sys.stderr)
        return 1

    targets = (test_account,) if test_account else ACCOUNTS
    errors: list[str] = []
    state = fetch_alerts.load_state()
    for account in targets:
        try:
            process_account(account, webhook_url, secret, test_account, state)
        except TransientFetchError as exc:
            if fetch_alerts.record_failure(state, f"x:{account}", exc):
                print(f"@{account}: ERROR {exc}", file=sys.stderr)
                errors.append(f"{account}: {exc}")
        except Exception as exc:
            print(f"@{account}: ERROR {exc}", file=sys.stderr)
            errors.append(f"{account}: {exc}")
    fetch_alerts.save_state(state)

    if errors:
        print("X relay finished with errors: " + "; ".join(errors), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
