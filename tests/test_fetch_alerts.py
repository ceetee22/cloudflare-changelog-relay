"""Local tests for the relay scripts.

Run from the repo root:  python3 -m unittest discover -s tests -v

No real network: urllib.request.urlopen is replaced by a fake that serves
canned fxtwitter / changelog responses and records webhook POSTs. Any other
URL raises, so a test can never reach a live API or the real webhook.

Policies under test:
- changelog (relay.py): transient fetch errors only warn until the source has
  been failing continuously for 60 minutes, then the job fails.
- X (x_relay.py): every failure is a ::warning:: and main() returns 0; items
  that were not delivered stay out of the seen files and retry next run.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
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
HOUR = 60 * MIN
FX_PREFIX = "https://api.fxtwitter.com/2/profile/"
ID_TO_HANDLE = {user_id: handle for handle, user_id in x_relay.USER_IDS.items()}
X_WARNING = "::warning::X relay (not failing the job): "

FEED_XML = b"""<?xml version="1.0"?>
<rss><channel>
<item><guid>https://example.invalid/new</guid><link>https://example.invalid/new</link>
<title>New item</title><pubDate>Sun, 29 Nov 2026 00:00:00 GMT</pubDate><description>hi</description></item>
<item><guid>https://example.invalid/old</guid><link>https://example.invalid/old</link>
<title>Old item</title><pubDate>Sat, 28 Nov 2026 00:00:00 GMT</pubDate><description>hi</description></item>
</channel></rss>
"""
FEED_OLD_ONLY = FEED_XML.split(b"<item>")[0] + b"<item>" + FEED_XML.split(b"<item>")[2]


def tweet(account: str, item_id: str, minutes_ago: float, **extra) -> dict:
    """A fxtwitter timeline item posted `minutes_ago` before T0 (pass created_timestamp=None for unknown)."""
    item = {
        "id": item_id,
        "author": {"screen_name": account},
        "text": f"post {item_id}",
        "created_timestamp": int(T0 - minutes_ago * MIN),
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
        # /media fallback per account; an account missing here behaves exactly like its self.x entry.
        self.x_media: dict[str, object] = {}
        self.feed: object = FEED_XML
        self.webhook_status = 200
        self.webhook_error: BaseException | None = None
        self.posts: list[dict] = []
        self.fetches: list[str] = []
        self.fetch_urls: list[str] = []

    def urlopen(self, req, timeout=None):
        url = req.full_url
        if url == FAKE_WEBHOOK:
            assert req.get_header("Authorization") == "Bearer " + FAKE_SECRET
            if self.webhook_error is not None:
                raise self.webhook_error
            self.posts.append(json.loads(req.data.decode("utf-8")))
            if self.webhook_status >= 400:
                raise urllib.error.HTTPError(url, self.webhook_status, "err", {}, io.BytesIO(b""))
            return FakeResponse(b"ok", self.webhook_status)
        if url == relay.FEED_URL:
            self.fetches.append("changelog")
            return self._serve(url, self.feed, lambda b: b)
        if url.startswith(FX_PREFIX):
            # Primary: id:<numeric id>/statuses?count=20&with_replies=1 (or <handle>/statuses?count=20)
            # Fallback: id:<numeric id>/media (or <handle>/media)
            segment, _, rest = url[len(FX_PREFIX):].partition("/")
            account = ID_TO_HANDLE[segment[3:]] if segment.startswith("id:") else segment
            self.fetch_urls.append(url)
            encode = lambda items: json.dumps({"code": 200, "results": items}).encode()  # noqa: E731
            if rest == "media":
                self.fetches.append(f"{account}:media")
                return self._serve(url, self.x_media.get(account, self.x[account]), encode)
            if not rest.startswith("statuses?"):
                raise AssertionError(f"unexpected fxtwitter path in test: {url}")
            self.fetches.append(account)
            return self._serve(url, self.x[account], encode)
        raise AssertionError(f"unexpected network call in test: {url}")

    @staticmethod
    def _serve(url, behaviour, encode):
        if isinstance(behaviour, BaseException):
            raise behaviour
        if isinstance(behaviour, int):
            body = b'{"code":404,"message":"User not found"}'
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
        self.sleeps: list[float] = []
        self.env ={"WEBHOOK_URL": FAKE_WEBHOOK, "CF_WEBHOOK_SECRET": FAKE_SECRET, "TEST_X": "", "TEST_MODE": ""}
        # Existing seen state: every account has seen ids "2" and "1"; the changelog has seen "old".
        for account in x_relay.ACCOUNTS:
            self.write(x_relay.seen_path(account), "2\n1\n")
            self.net.x[account] = [tweet(account, "2", 20), tweet(account, "1", 40)]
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

    def seen_files(self) -> dict[str, str]:
        return {a: self.read(x_relay.seen_path(a)) for a in x_relay.ACCOUNTS}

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
            stack.enter_context(mock.patch("time.sleep", self.sleeps.append))
            stack.enter_context(mock.patch.object(fetch_alerts, "now", lambda: self.clock))
            stack.enter_context(mock.patch.object(x_relay, "now", lambda: self.clock))
            stack.enter_context(mock.patch.object(sys, "argv", [module.__name__]))
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(out))
            try:
                code = module.main()
            except SystemExit as exc:
                code = exc.code
        logs = out.getvalue()
        self.assertNotIn(FAKE_SECRET, logs, "secret leaked into logs")
        for line in logs.splitlines():
            if line.startswith("::warning::"):
                self.assertNotIn(FAKE_WEBHOOK, line, "webhook URL leaked into a warning")
        if os.path.exists(fetch_alerts.STATE_PATH):
            self.assertNotIn(FAKE_SECRET, self.read(fetch_alerts.STATE_PATH), "secret leaked into state")
        return code, logs


class XFetchUrlTests(RelayTestCase):
    def test_a_id_based_with_replies_url_is_used(self):
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertEqual(self.net.fetches, list(x_relay.ACCOUNTS))
        expected_ids = {"cloudflare": "32499999", "poteto": "2832427459", "mattyp": "1518984544421965824"}
        for account, url in zip(x_relay.ACCOUNTS, self.net.fetch_urls):
            with self.subTest(account=account):
                parsed = urllib.parse.urlsplit(url)
                self.assertEqual(parsed.netloc, "api.fxtwitter.com")
                self.assertEqual(parsed.path, f"/2/profile/id:{expected_ids[account]}/statuses")
                self.assertEqual(urllib.parse.parse_qs(parsed.query).get("with_replies"), ["1"])

    def test_a_handle_without_id_falls_back_to_handle_url(self):
        self.assertEqual(
            x_relay.timeline_url("someoneelse"),
            "https://api.fxtwitter.com/2/profile/someoneelse/statuses?count=20",
        )
        with mock.patch.dict(x_relay.USER_IDS, {}, clear=True):
            self.run_main(x_relay)
        self.assertEqual(self.net.fetch_urls[0], FX_PREFIX + "cloudflare/statuses?count=20")


class XMediaFallbackTests(RelayTestCase):
    """fxtwitter's full timeline 500s upstream (FxEmbed #2850); /media is the fallback source."""

    MEDIA_ONLY = "relaying media posts only"

    def test_primary_ok_never_fetches_media(self):
        self.net.x_media = {a: AssertionError("media must not be fetched") for a in x_relay.ACCOUNTS}
        self.net.x["poteto"] = []  # an empty results list from the primary is still a success
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertEqual(self.net.fetches, list(x_relay.ACCOUNTS))
        self.assertFalse(any("/media" in url for url in self.net.fetch_urls))
        self.assertNotIn("::warning::", logs)
        self.assertEqual(self.sleeps, [])

    def test_primary_500_falls_back_to_media_and_relays(self):
        self.net.x["cloudflare"] = 500
        self.net.x_media["cloudflare"] = [
            tweet("cloudflare", "60", 5),  # original with media: relayed
            tweet("cloudflare", "61", 6, replying_to={"screen_name": "someone"}),  # reply with media: dropped
            tweet("cloudflare", "62", 50 * 60),  # older than 48h: skipped
            tweet("cloudflare", "2", 20),  # already seen
        ]
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertEqual([p["id"] for p in self.net.posts], ["60"])
        self.assertEqual(self.read("seen-x-cloudflare.txt"), "2\n1\n60\n")
        self.assertEqual(self.net.fetches.count("cloudflare"), 2)
        self.assertEqual(self.net.fetches.count("cloudflare:media"), 1)
        media_url = self.net.fetch_urls[self.net.fetches.index("cloudflare:media")]
        self.assertEqual(media_url, FX_PREFIX + "id:32499999/media")
        warnings = [line for line in logs.splitlines() if line.startswith("::warning::")]
        self.assertEqual(len(warnings), 1, logs)
        self.assertIn("@cloudflare: fxtwitter full timeline is down", warnings[0])
        self.assertIn(self.MEDIA_ONLY, warnings[0])
        self.assertNotIn("http", warnings[0])
        self.assertNotIn(X_WARNING, logs)  # a successful fallback is not an account error
        # Other accounts used their primary timeline as usual.
        self.assertNotIn("poteto:media", self.net.fetches)
        self.assertEqual(self.sleeps, [x_relay.FETCH_BACKOFF_SECONDS])

    def test_network_error_falls_back_to_media(self):
        self.net.x["mattyp"] = urllib.error.URLError("connection reset")
        self.net.x_media["mattyp"] = [tweet("mattyp", "70", 3)]
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertEqual([p["id"] for p in self.net.posts], ["70"])
        self.assertIn("@mattyp: fxtwitter full timeline is down", logs)

    def test_primary_200_without_results_list_falls_back(self):
        real_urlopen = self.net.urlopen

        def no_results(req, timeout=None):
            if req.full_url == x_relay.timeline_url("poteto"):
                self.net.fetches.append("poteto")
                return FakeResponse(b'{"code":200}')
            return real_urlopen(req, timeout)

        self.net.urlopen = no_results
        self.net.x_media["poteto"] = [tweet("poteto", "80", 3)]
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertEqual([p["id"] for p in self.net.posts], ["80"])
        self.assertIn(self.MEDIA_ONLY, logs)

    def test_media_only_first_run_still_seeds(self):
        os.remove(x_relay.seen_path("poteto"))
        self.net.x["poteto"] = 500
        self.net.x_media["poteto"] = [tweet("poteto", "90", 1), tweet("poteto", "91", 2)]
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertEqual(self.net.posts, [])
        self.assertIn("@poteto: first run, seeded 2 items", logs)
        self.assertEqual(self.read("seen-x-poteto.txt"), "90\n91\n")

    def test_both_fail_warns_returns_0_and_marks_nothing(self):
        before = self.seen_files()
        self.net.x["cloudflare"] = 500
        self.net.x_media["cloudflare"] = 503
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertIn(f"{X_WARNING}@cloudflare: transient fetch failure: fxtwitter HTTP 500", logs)
        self.assertIn("HTTP 503 for @cloudflare media", logs)
        self.assertNotIn(self.MEDIA_ONLY, logs)
        self.assertEqual(self.seen_files(), before)
        self.assertEqual(self.net.posts, [])
        self.assertEqual(self.net.fetches.count("cloudflare"), 2)
        self.assertEqual(self.net.fetches.count("cloudflare:media"), 2)
        self.assertEqual(self.sleeps, [x_relay.FETCH_BACKOFF_SECONDS] * 2)

    def test_all_accounts_failing_stays_within_time_budget(self):
        for account in x_relay.ACCOUNTS:
            self.net.x[account] = 500
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertEqual(len(self.net.fetch_urls), len(x_relay.ACCOUNTS) * 2 * x_relay.FETCH_ATTEMPTS)
        self.assertLessEqual(sum(self.sleeps), 15)
        self.assertEqual(self.seen_files(), {a: "2\n1\n" for a in x_relay.ACCOUNTS})


class XTimelineParsingTests(RelayTestCase):
    def test_b_with_replies_timeline_posts_only_own_originals_and_quotes(self):
        self.net.x["cloudflare"] = [
            tweet("someone", "20", 1),  # another author's original (conversation context)
            tweet("someone", "19", 2, replying_to={"screen_name": "cloudflare"}),  # another author's reply
            tweet("cloudflare", "18", 3, replying_to={"screen_name": "someone"}),  # reply
            tweet("cloudflare", "17", 4, replying_to={"screen_name": "cloudflare"}),  # self-reply
            tweet("someone", "16", 5, reposted_by={"screen_name": "cloudflare"}),  # repost of another author
            tweet("cloudflare", "15", 6, reposted_by={"screen_name": "cloudflare"}),  # repost of own post
            tweet("cloudflare", "14", 7, quote={"id": "99", "author": {"screen_name": "someone"}}),  # quote
            tweet("cloudflare", "13", 8),  # original
            tweet("cloudflare", "2", 20),
            tweet("cloudflare", "1", 40),
        ]
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertNotIn("::warning::", logs)
        self.assertEqual([p["id"] for p in self.net.posts], ["13", "14"])  # oldest first
        self.assertTrue(all(p["account"] == "cloudflare" and p["source"] == "x" for p in self.net.posts))
        self.assertEqual(self.read("seen-x-cloudflare.txt"), "2\n1\n13\n14\n")
        # Running again posts nothing new.
        self.run_main(x_relay)
        self.assertEqual(len(self.net.posts), 2)

    def test_c_recency_guard_skips_posts_older_than_48h(self):
        old_created_at = time.strftime("%a %b %d %H:%M:%S +0000 %Y", time.gmtime(T0 - 50 * HOUR))
        self.net.x["cloudflare"] = [
            tweet("cloudflare", "30", 47 * 60),  # 47h old: posted
            tweet("cloudflare", "31", 49 * 60),  # 49h old: skipped
            tweet("cloudflare", "32", 0, created_timestamp=None, created_at=old_created_at),  # 50h via created_at
            tweet("cloudflare", "33", 0, created_timestamp=None, created_at=""),  # unknown age: kept
            tweet("cloudflare", "2", 20),
        ]
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertEqual([p["id"] for p in self.net.posts], ["30", "33"])
        self.assertIn("@cloudflare: skipping 2 unseen post(s) older than 48h", logs)
        self.assertEqual(self.read("seen-x-cloudflare.txt"), "2\n1\n30\n33\n")

    def test_c_recency_guard_does_not_apply_to_test_x(self):
        self.net.x["poteto"] = [tweet("poteto", "40", 10 * 24 * 60), tweet("poteto", "2", 20 * 24 * 60)]
        code, logs = self.run_main(x_relay, {"TEST_X": "@poteto"})
        self.assertEqual(code, 0, logs)
        self.assertEqual(self.net.fetches, ["poteto"])
        self.assertEqual([p["id"] for p in self.net.posts], ["40"])

    def test_d_max_five_per_run_oldest_first(self):
        self.net.x["mattyp"] = [tweet("mattyp", str(100 + i), 60 - i) for i in range(7)] + [tweet("mattyp", "2", 90)]
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertEqual([p["id"] for p in self.net.posts], ["100", "101", "102", "103", "104"])
        self.assertIn("capping at 5 posts; 2 will wait for the next run", logs)
        self.clock += 15 * MIN
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertEqual([p["id"] for p in self.net.posts[5:]], ["105", "106"])

    def test_d_first_run_only_seeds(self):
        os.remove(x_relay.seen_path("poteto"))
        self.net.x["poteto"] = [
            tweet("poteto", "50", 1),
            tweet("someone", "51", 2),
            tweet("poteto", "52", 3, replying_to={"screen_name": "someone"}),
        ]
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertEqual(self.net.posts, [])
        self.assertIn("@poteto: first run, seeded 3 items", logs)
        self.assertEqual(self.read("seen-x-poteto.txt"), "50\n51\n52\n")


class XFailureTests(RelayTestCase):
    """(e) No X failure fails the job; nothing undelivered is marked seen."""

    def assert_warned_and_unchanged(self, code, logs, account, kind, before):
        self.assertEqual(code, 0, logs)
        self.assertIn(f"{X_WARNING}@{account}: {kind}", logs)
        self.assertEqual(self.seen_files(), before)

    def test_e_transient_fetch_failures_warn_and_return_0(self):
        cases = [
            404,
            429,
            500,
            503,
            522,
            TimeoutError("timed out"),
            urllib.error.URLError(socket.timeout("timed out")),
            ConnectionResetError("reset"),
        ]
        before = self.seen_files()
        for behaviour in cases:
            with self.subTest(behaviour=behaviour):
                self.net.fetches.clear()
                self.net.x["poteto"] = behaviour
                code, logs = self.run_main(x_relay)
                self.assert_warned_and_unchanged(code, logs, "poteto", "transient fetch failure", before)
                self.assertEqual(self.net.fetches.count("poteto"), 2)  # 2 attempts on the timeline
                self.assertEqual(self.net.fetches.count("poteto:media"), 2)  # then 2 on the media fallback
                self.assertEqual(self.net.fetches.count("mattyp"), 1)  # other accounts still run
                self.assertNotIn("relaying media posts only", logs)
        self.assertEqual(self.net.posts, [])

    def test_e_non_transient_http_error_warns_without_retry(self):
        before = self.seen_files()
        self.net.x["cloudflare"] = 403
        code, logs = self.run_main(x_relay)
        self.assert_warned_and_unchanged(code, logs, "cloudflare", "error: fxtwitter HTTP 403", before)
        self.assertEqual(self.net.fetches.count("cloudflare"), 1)
        self.assertEqual(self.net.fetches.count("cloudflare:media"), 1)

    def test_e_failing_for_hours_never_fails_and_uses_no_alert_state(self):
        self.net.x["mattyp"] = 404
        for minute in range(0, 181, 15):
            self.clock = T0 + minute * MIN
            code, logs = self.run_main(x_relay)
            self.assertEqual(code, 0, f"minute {minute}: {logs}")
            self.assertIn(f"{X_WARNING}@mattyp: transient fetch failure", logs)
            self.assertNotIn("failing continuously", logs)
        self.assertFalse(os.path.exists(fetch_alerts.STATE_PATH))

    def test_e_old_x_alert_state_is_ignored_and_left_alone(self):
        old = {"x:poteto": {"first_failed_at": T0 - 75 * MIN, "failures": 5, "last_failed_at": T0 - 15 * MIN}}
        fetch_alerts.save_state(old)
        self.net.x["poteto"] = 404
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertEqual(self.state(), old)

    def test_e_webhook_http_failure_warns_and_leaves_item_unseen(self):
        before = self.seen_files()
        self.net.x["cloudflare"] = [tweet("cloudflare", "3", 10), tweet("cloudflare", "2", 20)]
        self.net.webhook_status = 500
        code, logs = self.run_main(x_relay)
        self.assert_warned_and_unchanged(code, logs, "cloudflare", "error: Webhook POST failed with status 500", before)
        # Next run retries the same item.
        self.net.webhook_status = 200
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertEqual([p["id"] for p in self.net.posts], ["3", "3"])
        self.assertEqual(self.read("seen-x-cloudflare.txt"), "2\n1\n3\n")

    def test_e_webhook_network_error_warns_without_leaking_url(self):
        before = self.seen_files()
        self.net.x["cloudflare"] = [tweet("cloudflare", "3", 10), tweet("cloudflare", "2", 20)]
        self.net.webhook_error = urllib.error.URLError(f"connection refused by {FAKE_WEBHOOK}")
        code, logs = self.run_main(x_relay)
        self.assert_warned_and_unchanged(code, logs, "cloudflare", "error:", before)
        self.assertEqual(self.net.posts, [])

    def test_e_partial_delivery_marks_only_delivered_items(self):
        self.net.x["cloudflare"] = [tweet("cloudflare", "4", 5), tweet("cloudflare", "3", 10)]
        real_urlopen = self.net.urlopen

        def fail_second_post(req, timeout=None):
            if req.full_url == FAKE_WEBHOOK and self.net.posts:
                raise urllib.error.URLError("connection reset")
            return real_urlopen(req, timeout)

        self.net.urlopen = fail_second_post
        code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        self.assertIn(f"{X_WARNING}@cloudflare: error:", logs)
        self.assertEqual([p["id"] for p in self.net.posts], ["3"])
        self.assertEqual(self.read("seen-x-cloudflare.txt"), "2\n1\n3\n")

    def test_e_unexpected_exception_in_account_warns_and_continues(self):
        before = self.seen_files()
        with mock.patch.object(x_relay, "is_original_or_quote", side_effect=KeyError("boom")):
            code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0, logs)
        for account in x_relay.ACCOUNTS:
            self.assertIn(f"{X_WARNING}@{account}: error: 'boom'", logs)
        self.assertEqual(self.seen_files(), before)

    def test_e_unexpected_exception_outside_accounts_warns(self):
        with mock.patch.object(x_relay, "run", side_effect=ValueError(f"bad {FAKE_WEBHOOK}")):
            code, logs = self.run_main(x_relay)
        self.assertEqual(code, 0)
        self.assertIn(f"{X_WARNING}unexpected error: ValueError", logs)

    def test_e_missing_env_warns_and_returns_0(self):
        for missing in ("WEBHOOK_URL", "CF_WEBHOOK_SECRET"):
            with self.subTest(missing=missing):
                code, logs = self.run_main(x_relay, {missing: None})
                self.assertEqual(code, 0)
                self.assertIn(f"{X_WARNING}Missing required environment variable: {missing}", logs)
        self.assertEqual(self.net.fetches, [])

    def test_e_unknown_test_x_account_warns_and_returns_0(self):
        code, logs = self.run_main(x_relay, {"TEST_X": "nobody"})
        self.assertEqual(code, 0)
        self.assertIn(f"{X_WARNING}Unknown TEST_X account: nobody", logs)
        self.assertEqual(self.net.fetches, [])

    def test_warning_escapes_newlines(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            x_relay.warn("line one\nline two 100% see https://example.invalid/x")
        self.assertEqual(out.getvalue(), "::warning::line one%0Aline two 100%25 see <url>\n")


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
        self.net.feed = 503
        code, logs = self.run_main(relay)
        self.assertEqual(code, 0)
        self.assertIn("Ignoring unreadable", logs)
        self.assertEqual(self.state()["changelog"]["failures"], 1)


class WorkflowTests(unittest.TestCase):
    """Light text checks on relay.yml: X never fails the job, the changelog still can.

    Assertions use assertTrue with a fixed message so a failure never echoes workflow text (env values).
    """

    def setUp(self) -> None:
        with open(os.path.join(REPO, ".github", "workflows", "relay.yml"), encoding="utf-8") as fh:
            self.text = fh.read()

    def step(self, name: str) -> str:
        """Lines of one step, from its `- name:` up to the next step, comment, or blank line."""
        lines = self.text.splitlines()
        start = next(i for i, line in enumerate(lines) if line.strip() == f"- name: {name}")
        body = [lines[start]]
        for line in lines[start + 1:]:
            stripped = line.strip()
            if not stripped or stripped.startswith("- name:") or stripped.startswith("#"):
                break
            body.append(line)
        return "\n".join(body)

    def check(self, condition: bool, message: str) -> None:
        self.longMessage = False
        self.assertTrue(condition, message)

    def test_x_step_continues_on_error(self):
        self.check("continue-on-error: true" in self.step("Run X relay"), "X step lacks continue-on-error: true")
        self.check("continue-on-error" not in self.step("Run changelog relay"), "changelog step must not continue on error")

    def test_final_step_fails_only_on_changelog(self):
        final = self.step("Fail the job if the changelog step failed")
        self.check('if [ "$changelog" != "success" ]; then\n            exit 1' in final, "changelog failure must exit 1")
        self.check('"$xrelay" != "success" ]; then\n            exit 1' not in final, "xrelay outcome must not exit 1")
        self.check("::warning::X relay step outcome was $xrelay" in final, "missing xrelay warning")
        self.check('echo "changelog=$changelog xrelay=$xrelay"' in final, "missing outcome echo")


if __name__ == "__main__":
    unittest.main()
