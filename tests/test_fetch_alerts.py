"""Local tests for the transient-fetch alert policy.

Run from the repo root:  python3 -m unittest discover -s tests -v

No real network: urllib.request.urlopen is replaced by a fake that serves
canned fxtwitter / changelog responses and records webhook POSTs. Any other
URL raises, so a test can never reach a live API or the real webhook.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import fetch_alerts  # noqa: E402
import relay  # noqa: E402
import x_relay  # noqa: E402

FAKE_WEBHOOK = "https://webhook.invalid/relay-test"
FAKE_SECRET = "fake-secret-for-tests-only"
T0 = 1_800_000_000.0  # fixed fake clock start
MIN = 60.0

FEED_XML = b"""<?xml version="1.0"?>
<rss><channel>
<item><guid>https://example.invalid/new</guid><link>https://example.invalid/new</link>
<title>New item</title><pubDate>Sun, 29 Nov 2026 00:00:00 GMT</pubDate><description>hi</description></item>
<item><guid>https://example.invalid/old</guid><link>https://example.invalid/old</link>
<title>Old item</title><pubDate>Sat, 28 Nov 2026 00:00:00 GMT</pubDate><description>hi</description></item>
</channel></rss>
"""
FEED_OLD_ONLY = FEED_XML.split(b"<item>")[0] + b"<item>" + FEED_XML.split(b"<item>")[2]


def tweet(account: str, item_id: str, ts: int, **extra) -> dict:
    item = {
        "id": item_id,
        "author": {"screen_name": account},
        "text": f"post {item_id}",
        "created_timestamp": ts,
        "created_at": "",
        "url": f"https://x.com/{account}/status/{item_id}",
    }
    item.update(extra)
    return item


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeNet:
    """Behaviour per source: a list of timeline items, an int HTTP code, or an exception."""

    def __init__(self) -> None:
        self.x: dict[str, object] = {}
        self.feed: object = FEED_XML
        self.webhook_status = 200
        self.posts: list[dict] = []
        self.fetches: list[str] = []

    def urlopen(self, req, timeout=None):
        url = req.full_url
        if url == FAKE_WEBHOOK:
            assert req.get_header("Authorization") == "Bearer " + FAKE_SECRET
            self.posts.append(json.loads(req.data.decode("utf-8")))
            if self.webhook_status >= 400:
                raise urllib.error.HTTPError(url, self.webhook_status, "err", {}, io.BytesIO(b""))
            return FakeResponse(b"ok", self.webhook_status)
        if url == relay.FEED_URL:
            self.fetches.append("changelog")
            return self._serve(url, self.feed, lambda b: b)
        prefix = "https://api.fxtwitter.com/2/profile/"
        if url.startswith(prefix):
            account = url[len(prefix):].split("/")[0]
            self.fetches.append(account)
            return self._serve(url, self.x[account], lambda items: json.dumps({"code": 200, "results": items}).encode())
        raise AssertionError(f"unexpected network call in test: {url}")

    @staticmethod
    def _serve(url, behaviour, encode):
        if isinstance(behaviour, BaseException):
            raise behaviour
        if isinstance(behaviour, int):
            body = b'{"code":404,"results":[],"cursor":{"top":null,"bottom":null}}'
            raise urllib.error.HTTPError(url, behaviour, "err", {}, io.BytesIO(body))
        return FakeResponse(encode(behaviour))


class RelayTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._old_cwd = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        os.chdir(self.tmp.name)
        self.addCleanup(self._cleanup)
        self.net = FakeNet()
        self.clock = T0
        self.env = {"WEBHOOK_URL": FAKE_WEBHOOK, "CF_WEBHOOK_SECRET": FAKE_SECRET, "TEST_X": "", "TEST_MODE": ""}
        # Existing seen state: every account has seen ids "1" and "2"; the changelog has seen "old".
        for account in x_relay.ACCOUNTS:
            self.write(x_relay.seen_path(account), "2\n1\n")
            self.net.x[account] = [tweet(account, "2", 200), tweet(account, "1", 100)]
        self.write(relay.SEEN_PATH, "https://example.invalid/old\n")
        self.net.feed = FEED_OLD_ONLY

    def _cleanup(self) -> None:
        os.chdir(self._old_cwd)
        self.tmp.cleanup()

    @staticmethod
    def write(path: str, text: str) -> None:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    @staticmethod
    def read(path: str) -> str:
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def state(self) -> dict:
        return fetch_alerts.load_state()

    def run_main(self, module, env_overrides=None) -> tuple[int, str]:
        env = dict(self.env, **(env_overrides or {}))
        env = {k: v for k, v in env.items() if v is not None}
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env, clear=False))
            for name in ("WEBHOOK_URL", "CF_WEBHOOK_SECRET"):
                if name not in env:
                    os.environ.pop(name, None)
            stack.enter_context(mock.patch("urllib.request.urlopen", self.net.urlopen))
            stack.enter_context(mock.patch("time.sleep", lambda s: None))
            stack.enter_context(mock.patch.object(fetch_alerts, "now", lambda: self.clock))
            stack.enter_context(mock.patch.object(sys, "argv", [module.__name__]))
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(out))
            try:
                code = module.main()
            except SystemExit as exc:
                code = exc.code
        logs = out.getvalue()
        self.assertNotIn(FAKE_SECRET, logs, "secret leaked into logs")
        if os.path.exists(fetch_alerts.STATE_PATH):
            self.assertNotIn(FAKE_SECRET, self.read(fetch_alerts.STATE_PATH), "secret leaked into state")
        return code, logs


class XRelayPolicyTests(RelayTestCase):
    def test_1_first_404_passes_with_warning_and_records_state(self):
        self.net.x["cloudflare"] = 404
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0)
        self.assertIn("::warning::x:cloudflare: transient fetch failure", logs)
        self.assertEqual(self.net.fetches.count("cloudflare"), 4)  # existing in-run retries still happen
        entry = self.state()["x:cloudflare"]
        self.assertEqual(entry["failures"], 1)
        self.assertEqual(entry["first_failed_at"], T0)
        self.assertNotIn("x:poteto", self.state())

    def test_1b_429_5xx_timeout_and_network_errors_are_transient(self):
        cases = [
            429,
            500,
            503,
            522,
            TimeoutError("timed out"),
            urllib.error.URLError(socket.timeout("timed out")),
            ConnectionResetError("reset"),
        ]
        for behaviour in cases:
            with self.subTest(behaviour=behaviour):
                os.path.exists(fetch_alerts.STATE_PATH) and os.remove(fetch_alerts.STATE_PATH)
                self.net.x["poteto"] = behaviour
                code, logs = self.run_main(x_relay)
                self.assertEqual(code, 0, logs)
                self.assertIn("::warning::x:poteto", logs)

    def test_2_continuous_failure_for_an_hour_fails(self):
        self.net.x["mattyp"] = 404
        # Scheduled runs every 15 minutes: 0, 15, 30, 45 pass with a warning.
        for minute in (0, 15, 30, 45):
            self.clock = T0 + minute * MIN
            code, logs = self.run_main(x_relay)
            self.assertEqual(code, 0, f"minute {minute}: {logs}")
        self.assertEqual(self.state()["x:mattyp"]["failures"], 4)
        # 60 minutes after the first failure the job fails.
        self.clock = T0 + 60 * MIN
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 1)
        self.assertIn("failing continuously for 60 min (5 runs", logs)
        self.assertIn("X relay finished with errors: mattyp", logs)

    def test_2b_seeded_state_older_than_an_hour_fails(self):
        fetch_alerts.save_state({"x:poteto": {"first_failed_at": T0 - 75 * MIN, "failures": 5, "last_failed_at": T0 - 15 * MIN}})
        self.net.x["poteto"] = 404
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 1)
        self.assertIn("failing continuously for 75 min", logs)

    def test_3_success_resets_and_later_isolated_404_passes(self):
        fetch_alerts.save_state({"x:cloudflare": {"first_failed_at": T0 - 59 * MIN, "failures": 4, "last_failed_at": T0 - 15 * MIN}})
        code, logs = self.run_main(x_relay)  # cloudflare fetch succeeds
        self.assertEqual(code, 0)
        self.assertIn("x:cloudflare: recovered after 4 failed run(s)", logs)
        self.assertNotIn("x:cloudflare", self.state())
        # Two hours later an isolated 404 is a fresh streak again.
        self.clock = T0 + 120 * MIN
        self.net.x["cloudflare"] = 404
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0)
        self.assertIn("::warning::x:cloudflare", logs)
        self.assertEqual(self.state()["x:cloudflare"], {"first_failed_at": self.clock, "failures": 1, "last_failed_at": self.clock})

    def test_3b_miss_success_miss_never_fails(self):
        for minute, behaviour in [(0, 404), (15, 404), (30, 404), (45, None), (60, 404), (75, 404), (90, 404)]:
            self.clock = T0 + minute * MIN
            self.net.x["poteto"] = 404 if behaviour else [tweet("poteto", "2", 200), tweet("poteto", "1", 100)]
            code, logs = self.run_main(x_relay)
            self.assertEqual(code, 0, f"minute {minute}: {logs}")

    def test_3c_sources_are_independent(self):
        # poteto failing for > 1h fails the job even though cloudflare is only briefly failing.
        fetch_alerts.save_state({"x:poteto": {"first_failed_at": T0 - 61 * MIN, "failures": 5}})
        self.net.x["poteto"] = 404
        self.net.x["cloudflare"] = 404
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 1)
        self.assertIn("X relay finished with errors: poteto", logs)
        self.assertNotIn("errors: cloudflare", logs)
        self.assertEqual(self.state()["x:cloudflare"]["failures"], 1)

    def test_4_missing_secret_fails_immediately(self):
        for missing in ("WEBHOOK_URL", "CF_WEBHOOK_SECRET"):
            with self.subTest(missing=missing):
                code, logs = self.run_main(x_relay, {missing: None})
                self.assertEqual(code, 1)
                self.assertIn(f"Missing required environment variable: {missing}", logs)
        self.assertEqual(self.net.fetches, [])

    def test_5_unexpected_exception_fails_immediately(self):
        with mock.patch.object(x_relay, "is_original_or_quote", side_effect=KeyError("boom")):
            code, logs = self.run_main(x_relay)
        self.assertEqual(code, 1)
        self.assertIn("@cloudflare: ERROR 'boom'", logs)

    def test_5b_non_transient_http_error_fails_immediately(self):
        self.net.x["cloudflare"] = 403
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 1)
        self.assertEqual(self.net.fetches.count("cloudflare"), 1)
        self.assertNotIn("x:cloudflare", self.state())

    def test_5c_webhook_post_failure_fails_immediately(self):
        self.net.x["cloudflare"] = [tweet("cloudflare", "3", 300), tweet("cloudflare", "2", 200)]
        self.net.webhook_status = 500
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 1)
        self.assertIn("Webhook POST failed with status 500 for @cloudflare", logs)
        self.assertEqual(self.read("seen-x-cloudflare.txt"), "2\n1\n")

    def test_6_seen_files_and_posting_unchanged(self):
        before = {a: self.read(x_relay.seen_path(a)) for a in x_relay.ACCOUNTS}
        # A failed fetch writes nothing to the seen file and posts nothing.
        self.net.x["cloudflare"] = 404
        self.run_main(x_relay)
        self.assertEqual({a: self.read(x_relay.seen_path(a)) for a in x_relay.ACCOUNTS}, before)
        self.assertEqual(self.net.posts, [])
        # A later success posts only the genuinely new original post (not seen, not reply, not repost).
        self.clock += 15 * MIN
        self.net.x["cloudflare"] = [
            tweet("cloudflare", "5", 500, replying_to="someone"),
            tweet("cloudflare", "4", 400, reposted_by={"screen_name": "cloudflare"}),
            tweet("cloudflare", "3", 300),
            tweet("cloudflare", "2", 200),
            tweet("cloudflare", "1", 100),
        ]
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertEqual([p["id"] for p in self.net.posts], ["3"])
        self.assertEqual(self.net.posts[0]["account"], "cloudflare")
        self.assertEqual(self.read("seen-x-cloudflare.txt"), "2\n1\n3\n")
        # Running again does not re-post.
        code, _ = self.run_main(x_relay)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.net.posts), 1)


class ChangelogPolicyTests(RelayTestCase):
    def test_changelog_transient_errors_warn_then_fail_after_an_hour(self):
        self.net.feed = 503
        before = self.read(relay.SEEN_PATH)
        for minute in (0, 15, 30, 45):
            self.clock = T0 + minute * MIN
            code, logs = self.run_main(relay)
            self.assertEqual(code, 0, logs)
            self.assertIn("::warning::changelog: transient fetch failure", logs)
        self.clock = T0 + 60 * MIN
        code, logs = self.run_main(relay)
        self.assertEqual(code, 1)
        self.assertIn("changelog: failing continuously for 60 min", logs)
        self.assertEqual(self.read(relay.SEEN_PATH), before)
        self.assertEqual(self.net.posts, [])

    def test_changelog_timeout_and_network_errors_are_transient(self):
        for behaviour in (404, 429, 502, TimeoutError("timed out"), urllib.error.URLError("name resolution failed")):
            with self.subTest(behaviour=behaviour):
                os.path.exists(fetch_alerts.STATE_PATH) and os.remove(fetch_alerts.STATE_PATH)
                self.net.feed = behaviour
                code, logs = self.run_main(relay)
                self.assertEqual(code, 0, logs)

    def test_changelog_success_resets_and_posts_only_new(self):
        fetch_alerts.save_state({"changelog": {"first_failed_at": T0 - 50 * MIN, "failures": 4}, "x:mattyp": {"first_failed_at": T0, "failures": 1}})
        self.net.feed = FEED_XML
        code, logs = self.run_main(relay)
        self.assertEqual(code, 0, logs)
        self.assertNotIn("changelog", self.state())
        self.assertIn("x:mattyp", self.state())  # other sources untouched
        self.assertEqual([p["link"] for p in self.net.posts], ["https://example.invalid/new"])
        self.assertEqual(self.read(relay.SEEN_PATH), "https://example.invalid/old\nhttps://example.invalid/new\n")

    def test_changelog_missing_secret_fails_immediately(self):
        code, logs = self.run_main(relay, {"CF_WEBHOOK_SECRET": None})
        self.assertEqual(code, 1)
        self.assertEqual(self.net.fetches, [])

    def test_changelog_non_transient_errors_fail_immediately(self):
        self.net.feed = 403
        with self.assertRaises(urllib.error.HTTPError):
            self.run_main(relay)
        self.net.feed = b"<rss><channel><item>"  # truncated / malformed feed is not a fetch error
        with self.assertRaises(Exception):
            self.run_main(relay)

    def test_changelog_webhook_failure_fails_immediately(self):
        self.net.feed = FEED_XML
        self.net.webhook_status = 502
        code, logs = self.run_main(relay)
        self.assertEqual(code, 1)
        self.assertEqual(self.read(relay.SEEN_PATH), "https://example.invalid/old\n")


class StateFileTests(RelayTestCase):
    def test_unreadable_state_is_treated_as_empty(self):
        self.write(fetch_alerts.STATE_PATH, "{not json")
        self.net.x["cloudflare"] = 404
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0)
        self.assertIn("Ignoring unreadable", logs)
        self.assertEqual(self.state()["x:cloudflare"]["failures"], 1)


if __name__ == "__main__":
    unittest.main()
