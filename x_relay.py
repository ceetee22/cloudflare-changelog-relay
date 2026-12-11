#!/usr/bin/env python3
"""Relay new original X posts from selected accounts to a webhook.

X problems (fetch errors, webhook errors, unexpected exceptions, missing env)
are reported as GitHub ::warning:: annotations and never fail the job; items
that were not delivered stay out of the seen files so they retry next run.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import fetch_alerts
from fetch_alerts import TransientFetchError

ACCOUNTS = ("cloudflare", "poteto", "mattyp")
# FxEmbed's handle-based timeline (/2/profile/<handle>/statuses) is broken
# upstream (FxEmbed issue #2850) and handle lookups 404, so timelines are read
# by numeric user id. Handles without an id fall back to the old handle URL.
USER_IDS = {
    "cloudflare": "32499999",
    "poteto": "2832427459",
    "mattyp": "1518984544421965824",
}
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
MAX_POSTS = 5
# The with_replies timeline is broader than the old one, so never relay a post
# older than this, even if it is not in the seen file yet.
MAX_AGE_SECONDS = 48 * 60 * 60
TIMEOUT = 30
# Per fxtwitter URL: few, short retries and a shorter timeout, so a run where
# every source fails stays around a minute for all accounts.
FETCH_ATTEMPTS = 2
FETCH_BACKOFF_SECONDS = 2
FETCH_TIMEOUT = 10


def now() -> float:
    return time.time()


def seen_path(account: str) -> str:
    return f"seen-x-{account}.txt"


def warn(message: str) -> None:
    """Print a GitHub ::warning:: annotation with URLs removed and newlines escaped."""
    message = re.sub(r"https?://\S+", "<url>", str(message))
    message = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::warning::{message}", flush=True)


def profile_base(handle: str) -> str:
    user_id = USER_IDS.get(handle.lower())
    segment = f"id:{user_id}" if user_id else urllib.parse.quote(handle)
    return f"https://api.fxtwitter.com/2/profile/{segment}"


def timeline_url(handle: str) -> str:
    if USER_IDS.get(handle.lower()):
        return profile_base(handle) + "/statuses?count=20&with_replies=1"
    return profile_base(handle) + "/statuses?count=20"


def media_url(handle: str) -> str:
    return profile_base(handle) + "/media"


def timeline_sources(handle: str) -> list[tuple[str, str]]:
    """Ordered (label, url) fallback chain. The full timeline is preferred; FxEmbed's UserTweets
    timeline often 500s upstream (issue #2850) while the media timeline keeps working."""
    return [("timeline", timeline_url(handle)), ("media", media_url(handle))]


def fetch_results(url: str, handle: str, label: str) -> list[dict]:
    """GET one fxtwitter URL with FETCH_ATTEMPTS tries; return its results list or raise."""
    last_error: Exception | None = None
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        where = f"@{handle} {label} (attempt {attempt}/{FETCH_ATTEMPTS})"
        if attempt > 1:
            print(f"@{handle}: fxtwitter {label} retrying in {FETCH_BACKOFF_SECONDS}s", file=sys.stderr)
            time.sleep(FETCH_BACKOFF_SECONDS)
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
                body = resp.read()
                status = int(resp.status)
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", "replace")[:200]
            except Exception:
                err_body = ""
            transient = fetch_alerts.is_transient_status(exc.code)
            last_error = (TransientFetchError if transient else RuntimeError)(
                f"fxtwitter HTTP {exc.code} for {where}: {err_body}"
            )
            if not transient:
                raise last_error from exc
            continue
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
            last_error = TransientFetchError(f"fxtwitter network error for {where}: {exc}")
            continue
        if status != 200:
            transient = fetch_alerts.is_transient_status(status)
            last_error = (TransientFetchError if transient else RuntimeError)(f"fxtwitter HTTP {status} for {where}")
            if not transient:
                raise last_error
            continue
        try:
            data = json.loads(body.decode("utf-8"))
        except ValueError as exc:
            raise TransientFetchError(f"fxtwitter returned invalid JSON for {where}") from exc
        code = data.get("code") if isinstance(data, dict) else None
        if code not in (None, 200):
            transient = isinstance(code, int) and fetch_alerts.is_transient_status(code)
            raise (TransientFetchError if transient else RuntimeError)(f"fxtwitter code={code} for {where}")
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            raise TransientFetchError(f"fxtwitter returned no results list for {where}")
        return results
    raise last_error or TransientFetchError(f"fxtwitter failed for @{handle} {label}")


def fetch_timeline(handle: str) -> list[dict]:
    """Return items from the first source in timeline_sources() that answers 200 with a results list
    (an empty list counts). If every source fails, raise: transient if any source failed transiently."""
    errors: list[Exception] = []
    for label, url in timeline_sources(handle):
        try:
            results = fetch_results(url, handle, label)
        except Exception as exc:
            errors.append(exc)
            print(f"@{handle}: fxtwitter {label} failed: {exc}", file=sys.stderr)
            continue
        if errors:
            warn(
                f"X relay: @{handle}: fxtwitter full timeline is down ({errors[0]}); relaying media posts only. "
                "Non-media posts stay unseen and are picked up when the full timeline recovers (48h limit)."
            )
        return results
    transient = any(isinstance(exc, TransientFetchError) for exc in errors)
    raise (TransientFetchError if transient else RuntimeError)("; ".join(str(exc) for exc in errors))


def is_original_or_quote(item: dict, handle: str) -> bool:
    """Keep original posts and quote posts. Drop replies (including self-replies), plain reposts,
    and other people's posts (the with_replies timeline includes conversation context)."""
    author = ((item.get("author") or {}).get("screen_name") or "").lstrip("@")
    if author.lower() != handle.lower():
        return False
    if item.get("reposted_by"):
        return False
    if item.get("replying_to"):
        return False
    return True


def item_timestamp(item: dict) -> float | None:
    """Unix time of a post from created_timestamp, else parsed created_at; None if unknown."""
    ts = item.get("created_timestamp")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool):
        return float(ts)
    created = item.get("created_at") or ""
    for fmt in ("%a %b %d %H:%M:%S %z %Y", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            parsed = datetime.strptime(created, fmt)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def created_sort_key(item: dict) -> tuple:
    ts = item_timestamp(item)
    if ts is not None:
        return (0, ts)
    return (1, item.get("created_at") or "")


def is_recent(item: dict, current: float) -> bool:
    """False only for posts known to be older than MAX_AGE_SECONDS; unknown age is kept."""
    ts = item_timestamp(item)
    return ts is None or current - ts <= MAX_AGE_SECONDS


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


def process_account(account: str, webhook_url: str, secret: str, test_account: str) -> None:
    items = fetch_timeline(account)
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

    unseen = [item for item in keep if str(item.get("id")) not in seen]
    current = now()
    new_items = [item for item in unseen if is_recent(item, current)]
    stale = len(unseen) - len(new_items)
    if stale:
        print(f"@{account}: skipping {stale} unseen post(s) older than {MAX_AGE_SECONDS // 3600}h")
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
    try:
        for item in to_post:
            payload = to_payload(item, account)
            status = post_item(payload, webhook_url, secret)
            print(f"POST status={status} account={account} id={payload['id']} text={payload['text'][:80]!r}")
            if 200 <= status < 300:
                newly_seen.append(payload["id"])
            else:
                failed = status
                break
    finally:
        # Record what was delivered even if a later POST raised; the rest stay unseen and retry next run.
        if newly_seen:
            append_seen(path, existing, newly_seen)
    if failed is not None:
        raise RuntimeError(f"Webhook POST failed with status {failed} for @{account}")


def run() -> list[str]:
    """Relay every account. Return per-account error messages (empty on success)."""
    missing = [name for name in ("WEBHOOK_URL", "CF_WEBHOOK_SECRET") if not os.environ.get(name)]
    if missing:
        return [f"Missing required environment variable: {name}" for name in missing]
    webhook_url = os.environ["WEBHOOK_URL"]
    secret = os.environ["CF_WEBHOOK_SECRET"]
    test_account = (os.environ.get("TEST_X") or "").strip().lstrip("@").lower()
    if test_account and test_account not in ACCOUNTS:
        return [f"Unknown TEST_X account: {test_account}"]

    targets = (test_account,) if test_account else ACCOUNTS
    errors: list[str] = []
    for account in targets:
        try:
            process_account(account, webhook_url, secret, test_account)
        except Exception as exc:
            kind = "transient fetch failure" if isinstance(exc, TransientFetchError) else "error"
            message = str(exc).replace(webhook_url, "<webhook>").replace(secret, "<secret>")
            errors.append(f"@{account}: {kind}: {message}")
    return errors


def main() -> int:
    """Run the X relay. Problems become ::warning:: annotations; the X step never fails the job."""
    try:
        errors = run()
    except Exception as exc:
        errors = [f"unexpected error: {type(exc).__name__}"]
    for error in errors:
        warn(f"X relay (not failing the job): {error}")
    if errors:
        print(f"X relay finished with {len(errors)} warning(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
