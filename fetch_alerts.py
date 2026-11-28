"""Decide whether a failed upstream fetch should fail the job.

A brief upstream miss (HTTP 404/429/5xx, timeouts, network errors) only logs a
warning. The job fails once the same source has been failing continuously for
ALERT_AFTER_SECONDS, measured from the first failed run of the current streak.
A successful fetch clears the streak. State lives in STATE_PATH, which the
workflow carries between runs with actions/cache.
"""

from __future__ import annotations

import json
import os
import sys
import time

STATE_PATH = "fetch-state.json"
ALERT_AFTER_SECONDS = 60 * 60


class TransientFetchError(RuntimeError):
    """An upstream fetch failed in a way that is expected to clear up on its own."""


def is_transient_status(code: int) -> bool:
    return code in (404, 408, 425, 429) or 500 <= code < 600


def now() -> float:
    return time.time()


def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def load_state(path: str = STATE_PATH) -> dict:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            state = json.load(fh)
    except (OSError, ValueError) as exc:
        print(f"::warning::Ignoring unreadable {path}: {exc}", file=sys.stderr)
        return {}
    return state if isinstance(state, dict) else {}


def save_state(state: dict, path: str = STATE_PATH) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
        fh.write("\n")


def record_success(state: dict, source: str) -> None:
    previous = state.pop(source, None)
    if previous:
        print(f"{source}: recovered after {previous.get('failures', '?')} failed run(s)")


def record_failure(state: dict, source: str, exc: Exception) -> bool:
    """Record a transient failure. Return True if the job should fail."""
    current = now()
    entry = state.get(source)
    if not isinstance(entry, dict) or not isinstance(entry.get("first_failed_at"), (int, float)):
        entry = {"first_failed_at": current, "failures": 0}
    entry["failures"] = int(entry.get("failures") or 0) + 1
    entry["last_failed_at"] = current
    state[source] = entry

    minutes = int((current - entry["first_failed_at"]) // 60)
    since = iso(entry["first_failed_at"])
    if current - entry["first_failed_at"] >= ALERT_AFTER_SECONDS:
        print(
            f"{source}: failing continuously for {minutes} min "
            f"({entry['failures']} runs since {since}): {exc}",
            file=sys.stderr,
        )
        return True
    print(
        f"::warning::{source}: transient fetch failure, not failing the job "
        f"({entry['failures']} run(s) in a row, {minutes} min since {since}): {exc}",
        file=sys.stderr,
    )
    return False
