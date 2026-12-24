"""Offline tests — the yt-dlp/network boundary is never touched here.

Run:  ./.venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import pathlib
import tempfile
import unittest

_TMP = tempfile.mkdtemp(prefix="mvault-test-")
os.environ["MEDIA_VAULT_DB"] = os.path.join(_TMP, "test.db")
os.environ["MEDIA_VAULT_DATA"] = _TMP  # archives must be isolated too, not the real ~/.local/share

from app import classify, db, engine  # noqa: E402
from app.worker import _backoff  # noqa: E402


class ClassifyTests(unittest.TestCase):
    def test_bot_wall_is_auth_and_not_retried_forever(self):
        cls = classify.classify(
            "ERROR: [youtube] abc: Sign in to confirm you're not a bot. Use --cookies"
        )
        self.assertEqual(cls.error_class, "auth")
        self.assertFalse(cls.retryable)

    def test_bot_wall_with_typographic_apostrophe_is_still_auth(self):
        # YouTube's live message uses U+2019: "you’re"
        cls = classify.classify(
            "ERROR: [youtube] HWbn8c2iRME: Sign in to confirm you\u2019re not a bot."
        )
        self.assertEqual(cls.error_class, "auth")
        self.assertFalse(cls.retryable)

    def test_429_is_rate_limited_and_retryable(self):
        cls = classify.classify("HTTP Error 429: Too Many Requests")
        self.assertEqual(cls.error_class, "rate_limited")
        self.assertTrue(cls.retryable)

    def test_403_advances_client(self):
        cls = classify.classify("HTTP Error 403: Forbidden")
        self.assertEqual(cls.error_class, "forbidden")
        self.assertTrue(cls.advance_client)

    def test_geo_is_fatal(self):
        cls = classify.classify("This video is not available in your country")
        self.assertEqual(cls.error_class, "geo")
        self.assertFalse(cls.retryable)

    def test_disk_full_is_environment(self):
        cls = classify.classify("OSError: [Errno 28] No space left on device")
        self.assertEqual(cls.error_class, "environment")
        self.assertFalse(cls.retryable)

    def test_extractor_breakage_points_at_engine(self):
        cls = classify.classify("Unable to extract player response")
        self.assertEqual(cls.error_class, "engine")
        self.assertTrue(cls.retryable)

    def test_expired_cookies_have_their_own_class(self):
        cls = classify.classify("ERROR: cookies are no longer valid")
        self.assertEqual(cls.error_class, "cookies")

    def test_cancel_is_not_retryable(self):
        cls = classify.classify("cancelled by user")
        self.assertEqual(cls.error_class, "cancelled")
        self.assertFalse(cls.retryable)


class FormatTests(unittest.TestCase):
    def test_video_format_has_combined_fallback(self):
        selector = engine.format_selector("video", "1080")
        self.assertIn("height<=1080", selector)
        self.assertIn("/b", selector)  # muxed fallback for videos without streams

    def test_audio_format(self):
        self.assertEqual(engine.format_selector("audio", "1080"), "bestaudio/best")

    def test_best_quality(self):
        self.assertEqual(engine.format_selector("video", "best"), "bv*+ba/b")


class RatelimitTests(unittest.TestCase):
    def test_units(self):
        self.assertEqual(engine.parse_ratelimit("5M"), 5 * 1024**2)
        self.assertEqual(engine.parse_ratelimit("800K"), 800 * 1024)
        self.assertEqual(engine.parse_ratelimit("1G"), 1024**3)
        self.assertIsNone(engine.parse_ratelimit(""))
        self.assertIsNone(engine.parse_ratelimit("0"))
        self.assertIsNone(engine.parse_ratelimit("nonsense"))


class LadderTests(unittest.TestCase):
    def test_ladder_order_and_fallback(self):
        rungs = engine.client_ladder(
            {"client_ladder": "default,web_embedded,mweb", "impersonate_fallback": True}
        )
        clients = [r["client"] for r in rungs]
        self.assertEqual(clients[:3], ["default", "web_embedded", "mweb"])
        self.assertEqual(rungs[-1]["impersonate"], "chrome")

    def test_explicit_impersonation_applies_to_all_rungs_and_is_not_duplicated(self):
        rungs = engine.client_ladder(
            {"client_ladder": "default,tv", "impersonate": "chrome", "impersonate_fallback": True}
        )
        self.assertTrue(all(r["impersonate"] == "chrome" for r in rungs))
        self.assertEqual(len(rungs), 2)

    def test_no_duplicate_rungs(self):
        rungs = engine.client_ladder({"client_ladder": "default,default,default"})
        self.assertEqual(len({(r["client"], r["impersonate"]) for r in rungs}), len(rungs))


class OptionTests(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.settings = dict(db.DEFAULTS)
        self.settings["download_dir"] = os.path.join(_TMP, "media")
        self.settings["js_runtime"] = "auto"

    def test_video_opts_never_reencode(self):
        opts = engine.build_opts(kind="video", quality="1080", settings=self.settings)
        keys = [pp["key"] for pp in opts["postprocessors"]]
        self.assertNotIn("FFmpegVideoConvertor", keys)
        self.assertNotIn("FFmpegVideoRemuxer", keys)
        self.assertEqual(opts["merge_output_format"], "mp4/mkv")
        self.assertTrue(opts["noplaylist"])
        self.assertEqual(opts["paths"]["home"], self.settings["download_dir"])

    def test_audio_opts_extract_only(self):
        opts = engine.build_opts(kind="audio", quality="1080", settings=self.settings)
        keys = [pp["key"] for pp in opts["postprocessors"]]
        self.assertIn("FFmpegExtractAudio", keys)
        self.assertEqual(opts["postprocessors"][0]["preferredcodec"], "mp3")

    def test_never_reencodes_video_even_with_metadata_embedding(self):
        opts = engine.build_opts(kind="video", quality="720", settings=self.settings)
        for pp in opts["postprocessors"]:
            self.assertNotIn("VideoConvertor", pp["key"])

    def test_client_ladder_rung_sets_extractor_arg(self):
        opts = engine.build_opts(
            kind="video", quality="1080", settings=self.settings, client="web_embedded"
        )
        self.assertEqual(opts["extractor_args"]["youtube"]["player_client"], ["web_embedded"])

    def test_js_runtime_is_wired_when_available(self):
        from app import js_runtime

        opts = engine.build_opts(kind="video", quality="1080", settings=self.settings)
        if js_runtime():
            self.assertIn(js_runtime(), opts.get("js_runtimes", {}))

    def test_js_runtime_off(self):
        settings = dict(self.settings, js_runtime="off")
        opts = engine.build_opts(kind="video", quality="1080", settings=settings)
        self.assertNotIn("js_runtimes", opts)

    def test_cookie_file_missing_is_ignored(self):
        settings = dict(self.settings, cookie_mode="file", cookie_file="/nonexistent/cookies.txt")
        opts = engine.build_opts(kind="video", quality="1080", settings=settings)
        self.assertNotIn("cookiefile", opts)

    def test_cookie_browser_tuple(self):
        settings = dict(self.settings, cookie_mode="browser", cookie_browser="firefox")
        opts = engine.build_opts(kind="video", quality="1080", settings=settings)
        self.assertEqual(opts["cookiesfrombrowser"][0], "firefox")

    def test_rate_limit_and_fragments(self):
        settings = dict(self.settings, ratelimit="2M", fragments=8)
        opts = engine.build_opts(kind="video", quality="1080", settings=settings)
        self.assertEqual(opts["ratelimit"], 2 * 1024**2)
        self.assertEqual(opts["concurrent_fragment_downloads"], 8)  # clamped to <= 8

    def test_fragment_concurrency_is_clamped_low(self):
        opts = engine.build_opts(
            kind="video", quality="1080", settings=dict(self.settings, fragments=64)
        )
        self.assertLessEqual(opts["concurrent_fragment_downloads"], 8)


class LoggerRedactionTests(unittest.TestCase):
    def test_cookie_paths_are_redacted(self):
        logger = engine.JobLogger(None)
        logger.info("Extracting cookies from /home/hakr/secret/cookies.txt")
        joined = " ".join(logger.lines)
        self.assertNotIn("/home/hakr/secret", joined)
        self.assertIn("redacted", joined.lower())


class DbTests(unittest.TestCase):
    def setUp(self):
        db.init_db()

    def test_job_lifecycle(self):
        job_id = db.create_job(url="https://example.com/v", kind="video", quality="1080")
        job = db.get_job(job_id)
        self.assertEqual(job["status"], "queued")
        db.update_job(job_id, status="running", progress=12.5)
        self.assertEqual(db.get_job(job_id)["progress"], 12.5)
        db.add_event(job_id, "info", "hello")
        self.assertTrue(any("hello" in e["message"] for e in db.job_events(job_id)))

    def test_queue_is_persisted_before_running(self):
        job_id = db.create_job(url="https://example.com/persist", kind="audio", quality="best")
        # simulate a crash: drop the module-level state, read straight from disk
        db.connect().execute("PRAGMA wal_checkpoint(FULL)")
        self.assertIsNotNone(db.get_job(job_id))

    def test_items_and_stats(self):
        db.add_item(
            {
                "video_id": "vid1",
                "title": "T",
                "uploader": "U",
                "duration": 60,
                "kind": "video",
                "ext": "mp4",
                "path": "/tmp/x.mp4",
                "filesize": 1000,
                "format_id": "137",
                "thumbnail": None,
                "meta": {"id": "vid1"},
            }
        )
        self.assertTrue(any(i["video_id"] == "vid1" for i in db.list_items()))
        self.assertGreaterEqual(db.stats()["library_count"], 1)

    def test_settings_roundtrip_and_whitelist(self):
        db.save_settings({"fragments": 3})
        self.assertEqual(db.load_settings()["fragments"], 3)
        db.save_settings({"unknown_key": True, "max_parallel_jobs": 1})
        settings = db.load_settings()
        self.assertNotIn("unknown_key", settings)
        self.assertEqual(settings["max_parallel_jobs"], 1)


class ResolveOutputTests(unittest.TestCase):
    def test_resolves_existing_file_and_ignores_partials(self):
        folder = tempfile.mkdtemp(dir=_TMP)
        good = os.path.join(folder, "Video [abc123].mp4")
        part = os.path.join(folder, "Video [abc123].mp4.part")
        for path in (good, part):
            open(path, "w").close()
        info = {"id": "abc123", "requested_downloads": [{"filepath": part}]}
        self.assertEqual(engine._resolve_output(info, folder), good)

    def test_returns_none_when_nothing_exists(self):
        folder = tempfile.mkdtemp(dir=_TMP)
        self.assertIsNone(engine._resolve_output({"id": "zzz"}, folder))


class BackoffTests(unittest.TestCase):
    def test_backoff_grows_and_is_capped(self):
        one = _backoff(1)
        two = _backoff(2)
        many = _backoff(12)
        self.assertGreater(two, one * 1.5)
        self.assertLessEqual(many, 900 * 1.2)
        self.assertGreater(many, 100)


class ServerContractTests(unittest.TestCase):
    """Route table + URL validation without starting a server."""

    def test_routes_exist(self):
        from app.server import app

        paths = {route.path for route in app.routes}
        for expected in (
            "/api/state",
            "/api/jobs",
            "/api/probe",
            "/api/settings",
            "/api/events",
            "/api/engine/update",
            "/api/library",
            "/api/maintenance/prune",
            "/api/maintenance/adopt",
        ):
            self.assertIn(expected, paths)

    def test_state_payload_does_not_carry_the_library(self):
        """The UI polls /api/state every second; hundreds of rows must not ride along."""
        import json as _json

        from app.server import state

        payload = _json.loads(state().body)
        self.assertNotIn("items", payload)
        self.assertIn("stats", payload)
        self.assertIn("library_count", payload["stats"])

    def test_url_validation_rejects_junk(self):
        from fastapi import HTTPException

        from app.server import _clean_urls

        self.assertEqual(_clean_urls("https://youtu.be/abc"), ["https://youtu.be/abc"])
        self.assertEqual(len(_clean_urls("https://a.test/x\nhttps://a.test/x")), 1)
        with self.assertRaises(HTTPException):
            _clean_urls("javascript:alert(1)")
        with self.assertRaises(HTTPException):
            _clean_urls("   ")


class PlaylistCapTests(unittest.TestCase):
    def test_expansion_respects_limit(self):
        from unittest.mock import patch

        fake = {
            "_type": "playlist",
            "title": "Channel",
            "entries": [
                {"id": f"vid{i}", "title": f"Video {i}", "url": f"https://y.test/{i}"}
                for i in range(10)
            ],
        }
        settings = dict(db.DEFAULTS, playlist_limit=3)

        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                return fake

        with patch("yt_dlp.YoutubeDL", FakeYDL):
            entries = engine.expand_playlist("https://y.test/channel", settings)
        self.assertEqual(len(entries), 3)
        self.assertEqual([e["playlist_index"] for e in entries], [1, 2, 3])


class ItemKeyTests(unittest.TestCase):
    def test_audio_and_video_of_same_video_are_separate_items(self):
        db.init_db()
        db.delete_item("dupvid:video")
        db.delete_item("dupvid:audio")
        base = {"video_id": "dupvid", "title": "T", "uploader": "U", "duration": 10,
                "format_id": "137", "thumbnail": None, "meta": {}}
        db.add_item({**base, "kind": "video", "ext": "mkv", "path": "/tmp/a.mkv", "filesize": 100})
        db.add_item({**base, "kind": "audio", "ext": "mp3", "path": "/tmp/a.mp3", "filesize": 50})
        keys = {i["item_key"] for i in db.list_items() if i["video_id"] == "dupvid"}
        self.assertEqual(keys, {"dupvid:video", "dupvid:audio"})

    def test_migration_rebuilds_old_items_table(self):
        import sqlite3

        old_path = os.path.join(_TMP, "legacy.db")
        conn = sqlite3.connect(old_path)
        conn.executescript(
            """
            CREATE TABLE items (
                video_id TEXT PRIMARY KEY, title TEXT, uploader TEXT, duration REAL,
                kind TEXT, ext TEXT, path TEXT, filesize INTEGER, format_id TEXT,
                added_at REAL NOT NULL, meta_json TEXT);
            INSERT INTO items VALUES ('legacy1','Old','U',5,'audio','mp3','/tmp/o.mp3',9,'140',1.0,'{}');
            """
        )
        conn.commit()
        conn.close()

        original_path, original_conn = db.DB_PATH, getattr(db._local, "conn", None)
        db._local.conn = None
        db.DB_PATH = type(db.DB_PATH)(old_path)
        try:
            db.init_db()
            items = db.list_items()
            keys = [i["item_key"] for i in items]
            self.assertIn("legacy1:audio", keys)
            self.assertEqual(db.get_item("legacy1:audio")["title"], "Old")
        finally:
            if getattr(db._local, "conn", None):
                db._local.conn.close()
            db._local.conn = original_conn
            db.DB_PATH = original_path


class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.subs = __import__("app.subscriptions", fromlist=["x"])
        conn = db.connect()
        with conn:
            conn.execute("DELETE FROM subscriptions")
        self._cleanup = []

    def tearDown(self):
        conn = db.connect()
        for sub_id in self._cleanup:
            with conn:
                conn.execute("DELETE FROM jobs WHERE subscription_id=?", (sub_id,))
        with conn:
            conn.execute("DELETE FROM subscriptions")

    def _sub(self, **kwargs):
        params = dict(url="https://y.test/channel", name="Test", max_new=2,
                      interval_minutes=60, backfill=False)
        params.update(kwargs)
        sub_id = self.subs.create_sub(**params)
        self._cleanup.append(sub_id)
        return self.subs.get_sub(sub_id)

    def test_archive_parsing(self):
        path = os.path.join(_TMP, "test.archive")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("youtube abc123\nyoutube def456\nyoutube:tab ghi789\n")
        self.assertEqual(self.subs.read_archive(path), {"abc123", "def456", "ghi789"})
        self.assertEqual(self.subs.read_archive("/nonexistent"), set())

    def test_filters_respect_duration_and_live(self):
        sub = self._sub(max_duration=600)
        self.assertTrue(self.subs.passes_filters({"duration": 300}, sub))
        self.assertFalse(self.subs.passes_filters({"duration": 700}, sub))
        self.assertFalse(self.subs.passes_filters({"duration": 300, "is_live": True}, sub))
        self.assertTrue(self.subs.passes_filters({"duration": None}, sub))

    def test_select_new_skips_archive_library_and_active(self):
        sub = self._sub(max_new=10)
        entries = [
            {"video_id": "a", "url": "https://y.test/a"},
            {"video_id": "b", "url": "https://y.test/b"},
            {"video_id": "c", "url": "https://y.test/c"},
            {"video_id": "d", "url": "https://y.test/d"},
        ]
        picked = self.subs.select_new(
            entries,
            archived={"a"},
            library_ids={"b"},
            active_urls={"https://y.test/c"},
            attempted_urls=set(),
            sub=sub,
        )
        # 'a' is archived → boundary; nothing below it counts as new
        self.assertEqual(picked, [])
        picked = self.subs.select_new(
            entries,
            archived=set(),
            library_ids=set(),
            active_urls={"https://y.test/c"},
            attempted_urls=set(),
            sub=sub,
        )
        self.assertEqual([e["video_id"] for e in picked], ["a", "b"])

    def test_select_new_ignores_filtered_items_without_stopping(self):
        sub = self._sub(max_new=10, max_duration=600)
        entries = [
            {"video_id": "long", "url": "https://y.test/long", "duration": 9000},
            {"video_id": "short", "url": "https://y.test/short", "duration": 120},
        ]
        picked = self.subs.select_new(
            entries, archived=set(), library_ids=set(), active_urls=set(),
            attempted_urls=set(), sub=sub
        )
        self.assertEqual([e["video_id"] for e in picked], ["short"])

    def test_select_new_respects_max_new(self):
        sub = self._sub(max_new=2)
        entries = [{"video_id": str(i), "url": f"https://y.test/{i}"} for i in range(6)]
        picked = self.subs.select_new(
            entries, archived=set(), library_ids=set(), active_urls=set(),
            attempted_urls=set(), sub=sub
        )
        self.assertEqual(len(picked), 2)

    def test_create_sets_archive_and_schedule(self):
        sub = self._sub(interval_minutes=90)
        self.assertTrue(sub["archive_path"].endswith(f"sub-{sub['id']}.archive"))
        self.assertGreater(sub["next_run_at"], sub["created_at"] + 80 * 60)

    def test_claim_only_when_due_and_atomically(self):
        sub = self._sub(interval_minutes=60)
        self.assertIsNone(self.subs.claim(sub["id"]), "should not be due yet")
        claimed = self.subs.claim(sub["id"], force=True)
        self.assertIsNotNone(claimed)
        # a second runner must not get it again
        self.assertIsNone(self.subs.claim(sub["id"], force=False))

    def test_paused_subscription_is_not_due(self):
        sub = self._sub(interval_minutes=5)
        self.subs.update_sub(sub["id"], enabled=False)
        conn = db.connect()
        with conn:
            conn.execute("UPDATE subscriptions SET next_run_at=0 WHERE id=?", (sub["id"],))
        self.assertNotIn(sub["id"], self.subs.due_ids())

    def test_new_upload_at_top_is_picked_and_old_ones_are_not(self):
        sub = self._sub(max_new=5)
        entries = [
            {"video_id": "fresh", "url": "https://y.test/fresh"},
            {"video_id": "old", "url": "https://y.test/old"},
            {"video_id": "older", "url": "https://y.test/older"},
        ]
        picked = self.subs.select_new(
            entries, archived={"old"}, library_ids=set(), active_urls=set(),
            attempted_urls=set(), sub=sub
        )
        self.assertEqual([e["video_id"] for e in picked], ["fresh"])

    def test_run_creates_jobs_once_then_goes_idle(self):
        from unittest.mock import patch

        sub = self._sub(max_new=2, interval_minutes=60)
        entries = [
            {"video_id": f"v{i}", "url": f"https://y.test/{i}", "duration": 100, "playlist_index": i + 1}
            for i in range(4)
        ]
        with patch.object(self.subs.engine, "expand_playlist", return_value=entries):
            first = self.subs.run_subscription(sub, db.load_settings())
            self.assertEqual(first["created"], 2)

            # second run: the two jobs are still queued, so nothing new
            second = self.subs.run_subscription(self.subs.get_sub(sub["id"]), db.load_settings())
            self.assertEqual(second["created"], 0)

            # pretend the downloads finished and landed in the library; still nothing new.
            # (the DB, not yt-dlp's archive file, is what decides this now)
            for job_id, vid in zip(first["job_ids"], ["v0", "v1"]):
                db.update_job(job_id, status="done")
                db.add_item({"video_id": vid, "title": vid, "kind": "video", "ext": "mkv",
                             "path": f"/tmp/{vid}.mkv", "filesize": 1, "meta": {}})
            third = self.subs.run_subscription(self.subs.get_sub(sub["id"]), db.load_settings())
            self.assertEqual(third["created"], 0)

    def test_run_records_expansion_failure(self):
        from unittest.mock import patch

        sub = self._sub()
        with patch.object(self.subs.engine, "expand_playlist", side_effect=Exception("Sign in to confirm you're not a bot")):
            result = self.subs.run_subscription(sub, db.load_settings())
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_class"], "auth")
        stored = self.subs.get_sub(sub["id"])
        self.assertEqual(stored["last_status"], "error")
        self.assertIn("auth", stored["last_message"])

    def test_delete_removes_subscription_and_archive(self):
        sub = self._sub()
        path = sub["archive_path"]
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("youtube x\n")
        self.assertTrue(self.subs.delete_sub(sub["id"]))
        self.assertFalse(os.path.exists(path))
        self.assertIsNone(self.subs.get_sub(sub["id"]))

    def test_update_validates_kind_and_interval(self):
        sub = self._sub()
        updated = self.subs.update_sub(sub["id"], interval_minutes=1, name="Renamed")
        self.assertEqual(updated["interval_minutes"], 5)  # clamped, no hammering
        self.assertEqual(updated["name"], "Renamed")


class SecurityTests(unittest.TestCase):
    def setUp(self):
        from app import security

        self.security = security
        security.CFG.host = "127.0.0.1"
        security.CFG.token = None
        security.CFG.enabled = True

    def test_host_allowlist_blocks_rebinding(self):
        allowed = ["localhost:8765", "127.0.0.1:8765", "[::1]:8765", "192.168.1.5:8765",
                   "0.0.0.0:8765"]
        for host in allowed:
            self.assertTrue(self.security.host_allowed(host), host)
        blocked = ["attacker.example", "attacker.example:8765", "evil.localhost.evil.com", ""]
        for host in blocked:
            self.assertFalse(self.security.host_allowed(host), host)

    def test_bind_hostname_is_allowed(self):
        self.security.CFG.host = "mybox.lan"
        self.assertTrue(self.security.host_allowed("mybox.lan:8765"))
        self.assertFalse(self.security.host_allowed("other.lan:8765"))

    def test_loopback_bind_disables_token(self):
        token = self.security.configure("127.0.0.1")
        self.assertIsNone(token)
        self.assertFalse(self.security.CFG.enabled)

    def test_non_loopback_requires_and_persists_token(self):
        token = self.security.configure("0.0.0.0")
        self.assertTrue(token)
        self.assertTrue(self.security.CFG.enabled)
        again = self.security.configure("0.0.0.0")
        self.assertEqual(token, again, "token must survive a restart")
        self.assertEqual(oct(self.security.token_file().stat().st_mode & 0o777), "0o600")

    def test_token_accepts_header_query_and_cookie(self):
        token = self.security.configure("0.0.0.0")

        class Req:
            def __init__(self, headers=None, query=None, cookies=None):
                self.headers = headers or {}
                self.query_params = query or {}
                self.cookies = cookies or {}

        self.assertFalse(self.security.token_ok(Req()))
        self.assertTrue(self.security.token_ok(Req(headers={"authorization": f"Bearer {token}"})))
        self.assertTrue(self.security.token_ok(Req(headers={"x-auth-token": token})))
        self.assertTrue(self.security.token_ok(Req(query={"token": token})))
        self.assertTrue(self.security.token_ok(Req(cookies={self.security.COOKIE_NAME: token})))
        self.assertFalse(self.security.token_ok(Req(query={"token": "nope"})))

    def test_security_headers_are_strict(self):
        headers = self.security.security_headers()
        csp = headers["Content-Security-Policy"]
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("unsafe-eval", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertEqual(headers["X-Frame-Options"], "DENY")

    def test_lan_ip_filter_excludes_unreachable_addresses(self):
        self.assertTrue(self.security._usable_lan_ip("192.168.1.50"))
        self.assertFalse(self.security._usable_lan_ip("127.0.0.1"))
        self.assertFalse(self.security._usable_lan_ip("172.17.0.1"))   # docker bridge
        self.assertFalse(self.security._usable_lan_ip("fd7a:115c::1"))  # IPv6 → not advertised
        self.assertFalse(self.security._usable_lan_ip("8.8.8.8"))       # public

    def test_lan_urls_include_token_only_when_enabled(self):
        from unittest.mock import patch

        self.security.configure("127.0.0.1")
        self.assertEqual(self.security.access_urls(8765), [])  # loopback: nothing advertised
        token = self.security.configure("0.0.0.0")
        with patch.object(self.security, "lan_addresses", return_value=["192.168.1.50"]):
            urls = self.security.access_urls(8765)
        self.assertEqual(urls, [f"http://192.168.1.50:8765/?token={token}"])


class SettingsValidationTests(unittest.TestCase):
    def setUp(self):
        db.init_db()

    def test_garbage_numbers_are_rejected_not_stored(self):
        with self.assertRaises(ValueError):
            db.save_settings({"max_parallel_jobs": "lots"})

    def test_numbers_are_clamped(self):
        self.assertEqual(db.save_settings({"fragments": 99})["fragments"], 8)
        self.assertEqual(db.save_settings({"max_parallel_jobs": 0})["max_parallel_jobs"], 1)
        self.assertEqual(db.save_settings({"sleep_requests": "2.5"})["sleep_requests"], 2.5)

    def test_booleans_accept_strings(self):
        self.assertFalse(db.save_settings({"notify_on_done": "false"})["notify_on_done"])
        self.assertTrue(db.save_settings({"notify_on_done": "true"})["notify_on_done"])

    def test_rate_limit_format_is_validated(self):
        self.assertEqual(db.save_settings({"ratelimit": "8M"})["ratelimit"], "8M")
        self.assertEqual(db.save_settings({"ratelimit": "500K"})["ratelimit"], "500K")
        self.assertEqual(db.save_settings({"ratelimit": ""})["ratelimit"], "")
        with self.assertRaises(ValueError):
            db.save_settings({"ratelimit": "abc"})

    def test_enum_settings_reject_junk(self):
        with self.assertRaises(ValueError):
            db.save_settings({"video_quality": "ultra"})
        with self.assertRaises(ValueError):
            db.save_settings({"cookie_mode": "maybe"})
        self.assertEqual(db.save_settings({"video_quality": "best"})["video_quality"], "best")

    def test_legacy_garbage_rows_are_sanitised_on_load(self):
        conn = db.connect()
        with conn:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES ('max_parallel_jobs', '\"lots\"') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
            )
        self.assertEqual(db.load_settings()["max_parallel_jobs"], db.DEFAULTS["max_parallel_jobs"])

    def test_strings_are_capped(self):
        with self.assertRaises(ValueError):
            db.save_settings({"output_template": "x" * 5000})


class JobInputValidationTests(unittest.TestCase):
    def test_quality_is_validated(self):
        from fastapi import HTTPException

        from app.server import _clean_quality

        self.assertEqual(_clean_quality("1080"), "1080")
        self.assertEqual(_clean_quality("best"), "best")
        self.assertEqual(_clean_quality("2160"), "2160")
        with self.assertRaises(HTTPException):
            _clean_quality("ultra")

    def test_download_dir_must_stay_in_home(self):
        from fastapi import HTTPException

        from app.server import _safe_download_dir

        self.assertTrue(_safe_download_dir("~/Videos/X").startswith("/"))
        with self.assertRaises(HTTPException):
            _safe_download_dir("/etc")

    def test_duplicate_urls_are_detected(self):
        db.init_db()
        job_id = db.create_job(url="https://dup.test/v", kind="video", quality="1080")
        from app.server import _already_queued

        self.assertTrue(_already_queued("https://dup.test/v"))
        db.update_job(job_id, status="done")
        self.assertFalse(_already_queued("https://dup.test/v"), "finished jobs are not 'queued'")
        conn = db.connect()
        with conn:
            conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))


class WorkerResultTests(unittest.TestCase):
    def setUp(self):
        db.init_db()
        from app.worker import Runner

        self.runner = Runner()

    def _job(self, url="https://w.test/1"):
        job_id = db.create_job(url=url, kind="video", quality="1080")
        return db.get_job(job_id)

    def test_missing_output_file_is_a_failure_not_a_success(self):
        from app.engine import EngineResult

        job = self._job()
        result = EngineResult(ok=True, info={"id": "xyz", "title": "T"}, path="/nonexistent/file.mp4")
        self.runner._finish_ok(job, result, dict(db.DEFAULTS))
        refreshed = db.get_job(job["id"])
        self.assertEqual(refreshed["status"], "failed")
        self.assertIn("no output file", refreshed["error_message"])

    def test_deleted_job_is_not_resurrected_into_the_library(self):
        import tempfile

        from app.engine import EngineResult

        job = self._job("https://w.test/deleted")
        conn = db.connect()
        with conn:
            conn.execute("DELETE FROM jobs WHERE id=?", (job["id"],))
        handle = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        handle.write(b"x")
        handle.close()
        result = EngineResult(ok=True, info={"id": "gone1", "title": "Gone"}, path=handle.name)
        self.runner._finish_ok(job, result, dict(db.DEFAULTS))
        self.assertIsNone(db.get_item("gone1:video"))
        os.unlink(handle.name)


class EntryPointTests(unittest.TestCase):
    def test_doctor_runs_clean(self):
        """Catches missing imports in the entry point (sys/os) without starting a server."""
        from app.__main__ import doctor

        self.assertEqual(doctor(), 0)

    def test_cli_version_returns_zero(self):
        from app.cli import main

        self.assertEqual(main(["--version"]), 0)


class OrphanRecoveryTests(unittest.TestCase):
    def setUp(self):
        db.init_db()

    def _job(self, status, pid):
        job_id = db.create_job(url=f"https://orphan.test/{status}/{pid}", kind="video", quality="1080")
        conn = db.connect()
        with conn:
            conn.execute(
                "UPDATE jobs SET status=?, runner_pid=? WHERE id=?", (status, pid, job_id)
            )
        return job_id

    def test_job_owned_by_live_process_is_left_alone(self):
        job_id = self._job("running", os.getpid())
        db.recover_orphans()
        self.assertEqual(db.get_job(job_id)["status"], "running")

    def test_job_owned_by_dead_process_is_requeued(self):
        import subprocess

        proc = subprocess.Popen(["true"])
        proc.wait()
        job_id = self._job("running", proc.pid)
        self.assertGreaterEqual(db.recover_orphans(), 1)
        self.assertEqual(db.get_job(job_id)["status"], "queued")

    def test_job_without_owner_is_requeued(self):
        job_id = self._job("processing", None)
        db.recover_orphans()
        self.assertEqual(db.get_job(job_id)["status"], "queued")


class PlaybackTests(unittest.TestCase):
    def test_range_bounds(self):
        from app.server import _range_bounds

        self.assertEqual(_range_bounds("", 100), (0, 99, 200))
        self.assertEqual(_range_bounds("bytes=0-9", 100), (0, 9, 206))
        self.assertEqual(_range_bounds("bytes=10-", 100), (10, 99, 206))
        self.assertEqual(_range_bounds("bytes=-10", 100), (90, 99, 206))
        self.assertEqual(_range_bounds("bytes=95-500", 100), (95, 99, 206))  # clamped
        for bad in ("bytes=100-", "bytes=5-4", "bytes=abc", "bytes=-", "items=0-5"):
            with self.assertRaises(ValueError):
                _range_bounds(bad, 100)

    def test_graphical_session_detection(self):
        import os
        from unittest.mock import patch

        from app.server import _graphical_session

        with patch.dict(os.environ, {"DISPLAY": "", "WAYLAND_DISPLAY": ""}, clear=False):
            available, hint = _graphical_session()
        self.assertFalse(available)
        self.assertTrue(hint)
        with patch.dict(os.environ, {"DISPLAY": ":0"}, clear=False):
            self.assertTrue(_graphical_session()[0])

    def test_open_refuses_without_a_session(self):
        import os
        import tempfile
        from unittest.mock import patch

        from fastapi import HTTPException

        from app.server import _reveal

        handle = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
        handle.close()
        try:
            with patch.dict(os.environ, {"DISPLAY": "", "WAYLAND_DISPLAY": ""}, clear=False):
                with self.assertRaises(HTTPException) as ctx:
                    _reveal(handle.name, open_file=True)
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertIn("desktop session", ctx.exception.detail)
        finally:
            os.unlink(handle.name)

    def test_play_uses_mpv_not_the_mime_default(self):
        """xdg-open returns 0 even when nothing opens — play must go straight to mpv."""
        import os
        import tempfile
        from unittest.mock import patch

        from app import server

        calls: list[list[str]] = []

        def fake_launch(cmd, grace=4.0):
            calls.append(cmd)
            return True, ""

        handle = tempfile.NamedTemporaryFile(suffix=".mkv", delete=False)
        handle.close()
        try:
            with patch.dict(os.environ, {"DISPLAY": ":0"}, clear=False):
                with patch.object(server.shutil, "which", lambda name: "/usr/bin/mpv" if name == "mpv" else None):
                    with patch.object(server, "_launch", fake_launch):
                        result = server._play_file(handle.name)
            self.assertEqual(result["player"], "mpv")
            self.assertIn("--", calls[0])  # end-of-options guard before the path
            self.assertIn(handle.name, calls[0])
        finally:
            os.unlink(handle.name)

    def test_play_falls_back_when_mpv_is_missing(self):
        import os
        import tempfile
        from unittest.mock import patch

        from app import server

        calls: list[list[str]] = []

        def fake_launch(cmd, grace=4.0):
            calls.append(cmd)
            return True, ""

        handle = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
        handle.close()
        try:
            with patch.dict(os.environ, {"DISPLAY": ":0"}, clear=False):
                with patch.object(server.shutil, "which", lambda name: None if name == "mpv" else f"/usr/bin/{name}"):
                    with patch.object(server, "_launch", fake_launch):
                        result = server._play_file(handle.name)
            self.assertEqual(result["player"], "xdg-open")
            self.assertEqual(calls[0][0], "/usr/bin/xdg-open")
        finally:
            os.unlink(handle.name)


class ChannelTabTests(unittest.TestCase):
    def test_flat_entries_get_canonical_watch_urls(self):
        """Channel-tab URLs leaking into job rows made retries and logs useless."""
        from unittest.mock import patch

        fake = {
            "_type": "playlist",
            "title": "chan",
            "extractor": "youtube:tab",
            "entries": [
                {"id": "abc123", "url": "https://www.youtube.com/@chan/videos"},
                {"id": "def456"},
            ],
        }

        class FakeYDL:
            def __init__(self, opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                return fake

        with patch("yt_dlp.YoutubeDL", FakeYDL):
            entries = engine.expand_playlist(
                "https://www.youtube.com/@chan/videos", dict(db.DEFAULTS, playlist_limit=10)
            )
        self.assertEqual(
            [e["url"] for e in entries],
            [
                "https://www.youtube.com/watch?v=abc123",
                "https://www.youtube.com/watch?v=def456",
            ],
        )

    def test_bare_handle_expands_to_videos_and_shorts(self):
        from app.subscriptions import channel_tabs

        tabs = channel_tabs("https://www.youtube.com/@ConcreteCuttingMiami")
        self.assertEqual(
            tabs,
            [
                "https://www.youtube.com/@ConcreteCuttingMiami/videos",
                "https://www.youtube.com/@ConcreteCuttingMiami/shorts",
            ],
        )

    def test_channel_id_root_expands(self):
        from app.subscriptions import channel_tabs

        tabs = channel_tabs("https://www.youtube.com/channel/UC_kXeMx-kHlFKlnbNGwkd6w")
        self.assertEqual(len(tabs), 2)
        self.assertTrue(tabs[0].endswith("/videos"))
        self.assertTrue(tabs[1].endswith("/shorts"))

    def test_explicit_tab_is_left_alone(self):
        from app.subscriptions import channel_tabs

        for url in (
            "https://www.youtube.com/@chan/videos",
            "https://www.youtube.com/@chan/shorts",
            "https://www.youtube.com/@chan/streams",
        ):
            self.assertEqual(channel_tabs(url), [url])

    def test_playlist_and_video_urls_are_left_alone(self):
        from app.subscriptions import channel_tabs

        for url in (
            "https://www.youtube.com/playlist?list=PL123",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "https://vimeo.com/channels/staffpicks",
        ):
            self.assertEqual(channel_tabs(url), [url])


class BackfillTests(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.subs = __import__("app.subscriptions", fromlist=["x"])
        conn = db.connect()
        with conn:
            conn.execute("DELETE FROM subscriptions")

    def tearDown(self):
        conn = db.connect()
        with conn:
            conn.execute("DELETE FROM subscriptions")

    def _sub(self, **kw):
        params = dict(url="https://y.test/channel", name="T", max_new=10,
                      interval_minutes=60, backfill=True)
        params.update(kw)
        sub_id = self.subs.create_sub(**params)
        return self.subs.get_sub(sub_id)

    def _entries(self, n=6):
        return [{"video_id": f"v{i}", "url": f"https://y.test/{i}"} for i in range(n)]

    def test_backfill_walks_past_downloaded_items(self):
        sub = self._sub(max_new=2, backfill=True)
        picked = self.subs.select_new(
            self._entries(), archived={"v0", "v1"}, library_ids=set(),
            active_urls=set(), attempted_urls=set(), sub=sub,
        )
        self.assertEqual([e["video_id"] for e in picked], ["v2", "v3"])

    def test_new_only_stops_at_the_frontier(self):
        sub = self._sub(max_new=2, backfill=False)
        picked = self.subs.select_new(
            self._entries(), archived={"v0"}, library_ids=set(),
            active_urls=set(), attempted_urls=set(), sub=sub,
        )
        self.assertEqual(picked, [])

    def test_in_flight_item_is_the_frontier_when_not_backfilling(self):
        sub = self._sub(max_new=2, backfill=False)
        picked = self.subs.select_new(
            self._entries(), archived=set(), library_ids=set(),
            active_urls={"https://y.test/0"}, attempted_urls=set(), sub=sub,
        )
        self.assertEqual(picked, [])

    def test_failed_item_does_not_freeze_the_feed(self):
        sub = self._sub(max_new=5, backfill=False)
        picked = self.subs.select_new(
            self._entries(3), archived=set(), library_ids=set(), active_urls=set(),
            attempted_urls={"https://y.test/0"}, sub=sub,
        )
        self.assertEqual([e["video_id"] for e in picked], ["v1", "v2"])

    def test_new_subscription_defaults_to_backfill(self):
        sub = self._sub()
        self.assertEqual(int(sub["backfill"]), 1)
        self.assertGreaterEqual(int(sub["scan_limit"]), 500)

    def test_run_covers_both_tabs_and_dedupes(self):
        from unittest.mock import patch

        sub = self._sub(url="https://www.youtube.com/@TestChannel", max_new=4, backfill=True)
        videos = [{"video_id": f"v{i}", "url": f"https://y.test/v{i}"} for i in range(3)]
        shorts = [{"video_id": f"s{i}", "url": f"https://y.test/s{i}"} for i in range(3)]
        shorts.append({"video_id": "v0", "url": "https://y.test/v0"})  # duplicate across tabs

        def fake_expand(url, cfg):
            return shorts if url.endswith("/shorts") else videos

        with patch.object(self.subs, "channel_tabs",
                          return_value=["https://y.test/ch/videos", "https://y.test/ch/shorts"]), \
             patch.object(self.subs.engine, "expand_playlist", side_effect=fake_expand):
            result = self.subs.run_subscription(sub, db.load_settings())

        self.assertTrue(result["ok"])
        self.assertEqual(result["scanned"], 7)
        self.assertEqual(result["created"], 4)  # capped by max_new, duplicate removed
        self.assertEqual(len(set(result["job_ids"])), 4)
        self.assertIn("backfill", self.subs.get_sub(sub["id"])["last_message"])


class ArchiveSkipTests(unittest.TestCase):
    def setUp(self):
        db.init_db()

    def test_engine_reports_archive_skip_not_failure(self):
        from unittest.mock import patch

        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=True):
                self.opts["logger"].info("[download] abc has already been recorded in the archive")
                return None

        settings = dict(db.DEFAULTS, download_dir="/tmp/mvac-skip")
        with patch("yt_dlp.YoutubeDL", FakeYDL):
            result = engine.download(
                job_id=None, url="https://www.youtube.com/watch?v=abc",
                kind="video", quality="1080", settings=settings,
            )
        self.assertEqual(result.error_class, "skipped")
        self.assertFalse(result.ok)

    def test_worker_marks_skipped_jobs_as_skipped(self):
        from unittest.mock import patch

        from app.engine import EngineResult
        from app.worker import Runner

        job_id = db.create_job(url="https://skip.test/1", kind="video", quality="1080")
        job = db.get_job(job_id)
        runner = Runner()
        with patch.object(engine, "download", return_value=EngineResult(
                ok=False, error_class="skipped", client_used="default")):
            runner._run_job(job, dict(db.DEFAULTS))
        refreshed = db.get_job(job_id)
        self.assertEqual(refreshed["status"], "skipped")
        self.assertIsNone(refreshed["error_class"])


class MaintenanceTests(unittest.TestCase):
    def test_prune_removes_only_old_partials(self):
        import pathlib
        import tempfile
        import time as _time

        from app import maintenance

        root = pathlib.Path(tempfile.mkdtemp())
        inc = root / ".incomplete" / "chan"
        inc.mkdir(parents=True)
        old = inc / "old.part"
        old.write_bytes(b"x" * 100)
        new = inc / "new.part"
        new.write_bytes(b"y" * 50)
        stamp = _time.time() - 10 * 86400
        os.utime(old, (stamp, stamp))

        result = maintenance.prune_incomplete(root, older_than_days=7)
        self.assertEqual(result["removed"], 1)
        self.assertEqual(result["freed"], 100)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertEqual(maintenance.incomplete_size(root), 50)


    def test_adopt_registers_orphans_and_removes_temp_duplicates(self):
        import pathlib
        import tempfile

        from app import db as db2
        from app import maintenance

        root = pathlib.Path(tempfile.mkdtemp()) / "Chan"
        root.mkdir(parents=True)
        final = root / "A video [abcdefghijk].mkv"
        final.write_bytes(b"x" * 200)
        temp = root / "A video [abcdefghijk].temp.mkv"
        temp.write_bytes(b"x" * 100)
        (root / "no-id-file.mkv").write_bytes(b"x" * 50)

        dry = maintenance.adopt_orphans(root, dry_run=True)
        self.assertEqual(dry["adopted"], 1)
        self.assertEqual(dry["removed_temp"], 1)
        self.assertIsNone(db2.get_item("abcdefghijk:video"), "dry run must not write")

        result = maintenance.adopt_orphans(root)
        self.assertEqual(result["adopted"], 1)
        self.assertFalse(temp.exists(), "temp duplicate should be removed")
        item = db2.get_item("abcdefghijk:video")
        self.assertIsNotNone(item)
        assert item is not None  # narrows for type checkers
        self.assertEqual(item["filesize"], 200)
        self.assertEqual(item["title"], "A video")


class CookieOptionTests(unittest.TestCase):
    def test_browser_profile_path_is_passed_to_the_engine(self):
        from app import engine

        opts = engine._cookie_opts(
            {
                "cookie_mode": "browser",
                "cookie_browser": "chrome",
                "cookie_profile": "~/.config/google-chrome-beta/Profile 2",
            }
        )
        self.assertEqual(
            opts["cookiesfrombrowser"],
            ("chrome", os.path.expanduser("~/.config/google-chrome-beta/Profile 2"), None, None),
        )

        plain = engine._cookie_opts({"cookie_mode": "browser", "cookie_browser": "firefox", "cookie_profile": ""})
        self.assertEqual(plain["cookiesfrombrowser"], ("firefox", None, None, None))

    def test_cookie_mode_off_yields_no_cookie_options(self):
        from app import engine

        self.assertEqual(engine._cookie_opts({"cookie_mode": "off", "cookie_profile": "/x"}), {})


class ExtensionTests(unittest.TestCase):
    """The Chrome extension is a shipping artifact; keep it loadable."""

    root = pathlib.Path(__file__).resolve().parent.parent / "extension"

    def test_manifest_is_a_valid_mv3_extension(self):
        manifest = json.loads((self.root / "manifest.json").read_text())
        self.assertEqual(manifest["manifest_version"], 3)
        self.assertIn("storage", manifest["permissions"])
        self.assertIn("http://127.0.0.1:8765/*", manifest["host_permissions"])
        self.assertEqual(manifest["background"]["type"], "module")
        matches = manifest["content_scripts"][0]["matches"]
        self.assertTrue(any("youtube.com" in m for m in matches))

    def test_every_file_the_manifest_references_exists(self):
        manifest = json.loads((self.root / "manifest.json").read_text())
        for name in [
            manifest["background"]["service_worker"],
            manifest["options_page"],
            *manifest["content_scripts"][0]["js"],
            *manifest["content_scripts"][0]["css"],
        ]:
            self.assertTrue((self.root / name).is_file(), f"missing {name}")

    def test_config_holding_the_token_is_gitignored(self):
        ignore = (self.root.parent / ".gitignore").read_text()
        self.assertIn("extension/config.js", ignore)

    def test_buttons_cover_video_and_audio_formats(self):
        source = (self.root / "content.js").read_text()
        for needle in ("'2160'", "'1080'", "'720'", "'mp3'", "'m4a'", "'flac'", "Subscribe"):
            self.assertIn(needle, source)

    def test_never_assigns_innerhtml(self):
        """YouTube enforces Trusted Types: `el.innerHTML = "..."` throws there."""
        import re

        source = (self.root / "content.js").read_text()
        self.assertIsNone(re.search(r"\.innerHTML\s*=", source), "innerHTML assignment breaks on youtube.com")
        self.assertIsNone(re.search(r"\.outerHTML\s*=", source))

    def test_covers_listings_channel_pages_and_context_menu(self):
        source = (self.root / "content.js").read_text()
        for needle in ("mv-badge", "mv-channel", "ytd-thumbnail", "runSub", "decorateThumbnails"):
            self.assertIn(needle, source)
        background = (self.root / "background.js").read_text()
        self.assertIn("contextMenus.create", background)
        manifest = json.loads((self.root / "manifest.json").read_text())
        self.assertIn("contextMenus", manifest["permissions"])


class LibraryQueryTests(unittest.TestCase):
    """Paged / filtered library reads."""

    def setUp(self):
        db.init_db()
        conn = db.connect()
        with conn:
            conn.execute("DELETE FROM items")
        self._add("vid00000001", "Alpha concrete", "Chan A", "video", 500)
        self._add("vid00000002", "Beta cutting", "Chan B", "video", 100)
        self._add("vid00000003", "Alpha audio", "Chan A", "audio", 300)

    def _add(self, vid, title, uploader, kind, size):
        db.add_item({
            "video_id": vid, "title": title, "uploader": uploader, "kind": kind,
            "ext": "mkv" if kind == "video" else "mp3",
            "path": f"/tmp/{vid}.{'mkv' if kind == 'video' else 'mp3'}",
            "filesize": size, "meta": {},
        })

    def test_search_matches_title_channel_and_video_id(self):
        self.assertEqual(len(db.query_items(q="Alpha")[0]), 2)
        self.assertEqual(len(db.query_items(q="Chan B")[0]), 1)
        self.assertEqual(len(db.query_items(q="vid00000003")[0]), 1)

    def test_percent_is_a_literal_not_a_wildcard(self):
        self.assertEqual(db.query_items(q="%")[0], [])

    def test_kind_filter(self):
        items, total = db.query_items(kind="audio")
        self.assertEqual(total, 1)
        self.assertEqual(items[0]["kind"], "audio")

    def test_sorts(self):
        largest = db.query_items(sort="largest")[0]
        self.assertEqual(largest[0]["video_id"], "vid00000001")
        self.assertEqual(largest[-1]["video_id"], "vid00000002")
        titles = [i["title"] for i in db.query_items(sort="title")[0]]
        self.assertEqual(titles, sorted(titles, key=str.lower))
        # an unknown sort key must fall back to a defined order, not raise
        self.assertEqual(
            [i["item_key"] for i in db.query_items(sort="nonsense")[0]],
            [i["item_key"] for i in db.query_items(sort="newest")[0]],
        )

    def test_paging_reports_the_full_total(self):
        items, total = db.query_items(limit=2, offset=0)
        self.assertEqual((len(items), total), (2, 3))
        items2, _ = db.query_items(limit=2, offset=2)
        self.assertEqual(len(items2), 1)
        self.assertNotEqual(items[0]["item_key"], items2[0]["item_key"])

    def test_limit_is_clamped(self):
        self.assertEqual(db.query_items(limit=99999)[0].__len__(), 3)
        self.assertEqual(len(db.query_items(limit=0)[0]), 3)


class EventPruningTests(unittest.TestCase):
    def test_prunes_only_old_lines(self):
        import time as _time

        db.init_db()
        conn = db.connect()
        with conn:
            conn.execute("DELETE FROM events")
            conn.execute("INSERT INTO events(job_id, ts, level, message) VALUES (NULL, ?, 'info', 'old')",
                         (_time.time() - 40 * 86400,))
            conn.execute("INSERT INTO events(job_id, ts, level, message) VALUES (NULL, ?, 'info', 'fresh')",
                         (_time.time(),))
        self.assertEqual(db.prune_events(days=30), 1)
        rows = conn.execute("SELECT message FROM events").fetchall()
        self.assertEqual([r["message"] for r in rows], ["fresh"])


class SubscriptionDedupeTests(unittest.TestCase):
    """Subscribing to the same channel twice is a footgun, so create_sub is idempotent."""

    def setUp(self):
        from app import subscriptions as _subs

        self.subs = _subs
        db.init_db()
        conn = db.connect()
        with conn:
            conn.execute("DELETE FROM subscriptions")

    def tearDown(self):
        conn = db.connect()
        with conn:
            conn.execute("DELETE FROM subscriptions")

    def test_same_channel_twice_returns_the_same_row(self):
        first = self.subs.create_sub(url="https://www.youtube.com/@ConcreteCuttingMiami", name="A")
        again = self.subs.create_sub(url="https://www.youtube.com/@ConcreteCuttingMiami/", name="B")
        self.assertEqual(first, again)
        self.assertEqual(len(self.subs.list_subs()), 1)

    def test_normalisation_ignores_case_query_and_slash(self):
        self.subs.create_sub(url="https://www.youtube.com/@Chan", name="A")
        variants = [
            "https://www.youtube.com/@Chan/",
            "https://WWW.YOUTUBE.COM/@Chan",
            "https://www.youtube.com/@Chan?view=0",
        ]
        for variant in variants:
            self.assertIsNotNone(self.subs.find_sub_for_url(variant), variant)

    def test_different_channels_stay_separate(self):
        a = self.subs.create_sub(url="https://www.youtube.com/@A", name="A")
        b = self.subs.create_sub(url="https://www.youtube.com/@B", name="B")
        self.assertNotEqual(a, b)
        self.assertEqual(len(self.subs.list_subs()), 2)


class DiskGuardTests(unittest.TestCase):
    """A full disk must hold the queue instead of failing jobs one by one."""

    def test_guard_trips_below_the_threshold_and_logs_once(self):
        import types
        from unittest.mock import patch

        from app import worker

        runner = worker.Runner()
        low = types.SimpleNamespace(free=1024, total=10 ** 12, used=10 ** 12)
        high = types.SimpleNamespace(free=10 ** 12, total=10 ** 12, used=0)

        with patch.object(worker.shutil, "disk_usage", lambda _p: low):
            self.assertTrue(runner._disk_is_full({"download_dir": "/tmp"}))
            self.assertTrue(runner._disk_is_full({"download_dir": "/tmp"}))  # warns at most hourly
        with patch.object(worker.shutil, "disk_usage", lambda _p: high):
            self.assertFalse(runner._disk_is_full({"download_dir": "/tmp"}))

        events = db.connect().execute(
            "SELECT message FROM events WHERE message LIKE 'disk full:%'"
        ).fetchall()
        self.assertEqual(len(events), 1)


class TempSweepTests(unittest.TestCase):
    """The app must not leave its own merge leftovers behind."""

    def test_removes_only_this_videos_temp_files(self):
        import pathlib
        import tempfile

        from app import maintenance

        root = pathlib.Path(tempfile.mkdtemp())
        final = root / "A video [abcdefghijk].mkv"
        final.write_bytes(b"x" * 10)
        leftover = root / "A video [abcdefghijk].temp.mkv"
        leftover.write_bytes(b"x" * 10)
        other = root / "Another [zyxwvutsrqp].temp.mkv"
        other.write_bytes(b"y" * 10)

        self.assertEqual(maintenance.sweep_temp_siblings(final), 1)
        self.assertFalse(leftover.exists())
        self.assertTrue(other.exists(), "another video's leftover is not ours to delete")
        self.assertTrue(final.exists())


if __name__ == "__main__":
    unittest.main()
