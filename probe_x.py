#!/usr/bin/env python3
"""Probe fxtwitter timeline variants from a GitHub runner (debug-x workflow). Always exits 0."""
import json
import time
import urllib.error
import urllib.request

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
BASE = "https://api.fxtwitter.com/2/profile/"
URLS = [
    BASE + "id:32499999/statuses?count=20&with_replies=1",
    BASE + "id:32499999/statuses?with_replies=1",
    BASE + "id:32499999/statuses",
    BASE + "id:32499999/media",
    BASE + "id:12/statuses?with_replies=1",
    BASE + "id:2832427459/statuses?count=20&with_replies=1",
    BASE + "id:32499999",
    "https://api.fxtwitter.com/2/status/20",
]
for ua in (UA, "cloudflare-changelog-relay/1.0"):
    for url in URLS:
        req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read().decode("utf-8", "replace")
                code = r.status
        except urllib.error.HTTPError as e:
            code = e.code
            body = e.read().decode("utf-8", "replace")
        except Exception as e:
            code, body = "ERR", str(e)
        n = ""
        try:
            n = len(json.loads(body).get("results", []))
        except Exception:
            pass
        print(f"{code} results={n} ua={ua[:12]!r} {url[len(BASE):] if url.startswith(BASE) else url}")
        time.sleep(1)
