from contextlib import contextmanager
import base64
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ai_cache
import document_ai_service
import recall_store as store
import sarvam_service
import search_index
from auth import AuthManager, hash_password, is_loopback_host, verify_password
from pdf_service import extract_chapters_from_pdf
from server import run_server

DIRECT_OPENER = build_opener(ProxyHandler({}))


@contextmanager
def _patch_dirs(tmp: Path):
    with patch.multiple(
        store,
        ROOT_DIR=tmp,
        CHAPTERS_DIR=tmp / "chapters",
        REVIEWS_DIR=tmp / "reviews",
        PROPOSALS_DIR=tmp / "reviews" / "proposals",
        BACKUPS_DIR=tmp / "reviews" / "backups",
        SECTIONS_JSON=tmp / "reviews" / "sections.json",
        NOTES_DIR=tmp / "notes",
        NOTES_JSON=tmp / "notes" / "notes.json",
        NOTES_MD=tmp / "notes" / "NOTES_LOG.md",
        POMODORO_JSON=tmp / "notes" / "pomodoro.json",
        POMODORO_MD=tmp / "notes" / "POMODORO_LOG.md",
        QUIZZES_DIR=tmp / "quizzes",
        QUIZZES_JSON=tmp / "quizzes" / "quizzes.json",
    ):
        try:
            yield
        finally:
            search_index.close_connection()


def _cleanup_conns():
    ai_cache.close_connection()
    search_index.close_connection()


@contextmanager
def _patch_cache_dir(tmp: Path):
    with patch.multiple(
        ai_cache,
        CACHE_DIR=tmp / "cache",
        CACHE_DB=tmp / "cache" / "ai_cache.db",
        TTS_CACHE_DIR=tmp / "cache" / "tts",
    ):
        try:
            yield
        finally:
            ai_cache.close_connection()


class TestAuthAndDeployment(unittest.TestCase):
    def tearDown(self):
        _cleanup_conns()

    def test_scrypt_password_hash_and_verify(self):
        encoded = hash_password("s3cr3t-pass")
        self.assertTrue(encoded.startswith("scrypt$"))
        self.assertTrue(verify_password("s3cr3t-pass", encoded))
        self.assertFalse(verify_password("wrong-pass", encoded))
        self.assertFalse(verify_password("s3cr3t-pass", "bad-format"))

    def test_non_loopback_host_requires_auth(self):
        self.assertTrue(is_loopback_host("127.0.0.1"))
        self.assertTrue(is_loopback_host("localhost"))
        self.assertTrue(is_loopback_host("::1"))
        self.assertFalse(is_loopback_host("0.0.0.0"))
        mgr = AuthManager(env={"RECALL_AUTH_USER": "admin"})
        with self.assertRaises(RuntimeError):
            mgr.validate_bind_host("0.0.0.0")
        mgr_allow = AuthManager(env={"RECALL_ALLOW_UNAUTHENTICATED": "1"})
        mgr_allow.validate_bind_host("0.0.0.0")

    def test_auth_login_csrf_bearer_logout_and_rate_limit(self):
        pw_hash = hash_password("correct-horse")
        auth = AuthManager(env={
            "RECALL_AUTH_USER": "vishwa",
            "RECALL_PASSWORD_HASH": pw_hash,
            "RECALL_API_TOKEN": "tok-123",
            "RECALL_SESSION_SECRET": "test-secret-key",
        })
        with tempfile.TemporaryDirectory() as tmpdir, _patch_dirs(Path(tmpdir)), _patch_cache_dir(Path(tmpdir)):
            httpd = run_server("127.0.0.1", 0, auth=auth)
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"

                with DIRECT_OPENER.open(f"{base}/api/health") as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                    self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")
                    self.assertIn("script-src 'self'", resp.headers.get("Content-Security-Policy", ""))
                self.assertTrue(health["auth_required"])
                self.assertFalse(health["authenticated"])
                self.assertNotIn("chapter_count", health)

                with self.assertRaises(HTTPError) as ctx:
                    DIRECT_OPENER.open(f"{base}/api/book")
                self.assertEqual(ctx.exception.code, 401)

                bearer_req = Request(f"{base}/api/book", headers={"Authorization": "Bearer tok-123"})
                with DIRECT_OPENER.open(bearer_req) as resp:
                    self.assertEqual(resp.status, 200)

                bad_origin = Request(f"{base}/api/book", headers={"Authorization": "Bearer tok-123", "Origin": "https://evil.example"})
                with self.assertRaises(HTTPError) as ctx:
                    DIRECT_OPENER.open(bad_origin)
                self.assertEqual(ctx.exception.code, 403)

                login_req = Request(
                    f"{base}/api/auth/login",
                    data=json.dumps({"username": "vishwa", "password": "correct-horse"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with DIRECT_OPENER.open(login_req) as resp:
                    set_cookie = resp.headers.get("Set-Cookie", "")
                    self.assertIn("HttpOnly", set_cookie)
                    self.assertIn("SameSite=Lax", set_cookie)
                    cookie_pair = set_cookie.split(";", 1)[0]
                    login_data = json.loads(resp.read().decode("utf-8"))
                csrf = login_data["csrf_token"]

                no_csrf = Request(
                    f"{base}/api/notes",
                    data=json.dumps({"text": "Blocked"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Cookie": cookie_pair},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    DIRECT_OPENER.open(no_csrf)
                self.assertEqual(ctx.exception.code, 403)

                with_csrf = Request(
                    f"{base}/api/notes",
                    data=json.dumps({"text": "Allowed"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Cookie": cookie_pair, "X-CSRF-Token": csrf},
                    method="POST",
                )
                with DIRECT_OPENER.open(with_csrf) as resp:
                    self.assertEqual(resp.status, 201)

                logout_req = Request(
                    f"{base}/api/auth/logout",
                    data=b"{}",
                    headers={"Content-Type": "application/json", "Cookie": cookie_pair},
                    method="POST",
                )
                with DIRECT_OPENER.open(logout_req) as resp:
                    self.assertEqual(resp.status, 200)

                after_logout = Request(f"{base}/api/book", headers={"Cookie": cookie_pair})
                with self.assertRaises(HTTPError) as ctx:
                    DIRECT_OPENER.open(after_logout)
                self.assertEqual(ctx.exception.code, 401)

                for _ in range(5):
                    bad = Request(
                        f"{base}/api/auth/login",
                        data=json.dumps({"username": "vishwa", "password": "wrong"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(HTTPError) as ctx:
                        DIRECT_OPENER.open(bad)
                    self.assertEqual(ctx.exception.code, 401)
                sixth = Request(
                    f"{base}/api/auth/login",
                    data=json.dumps({"username": "vishwa", "password": "wrong"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    DIRECT_OPENER.open(sixth)
                self.assertEqual(ctx.exception.code, 429)
            finally:
                httpd.shutdown()
                httpd.server_close()
                _cleanup_conns()

    def test_upload_magic_bytes_and_doc_ai_https_guard(self):
        with self.assertRaises(ValueError):
            extract_chapters_from_pdf(b"<html>not a pdf</html>")
        with self.assertRaises(RuntimeError):
            document_ai_service._download_bounded("http://insecure.example/out.zip", {})
        with tempfile.TemporaryDirectory() as tmpdir, _patch_cache_dir(Path(tmpdir)):
            with self.assertRaises(ValueError):
                document_ai_service.parse_pdf_with_doc_ai(b"not-a-pdf")


class TestAiCacheAndIdempotency(unittest.TestCase):
    def tearDown(self):
        _cleanup_conns()

    def test_tts_and_explain_cache_hit_miss_and_invalidation(self):
        with tempfile.TemporaryDirectory() as tmpdir, _patch_cache_dir(Path(tmpdir)):
            try:
                fake_client = MagicMock()
                fake_client.text_to_speech.convert.return_value = SimpleNamespace(
                    audios=[base64.b64encode(b"RIFFWAVE").decode("ascii")]
                )
                fake_client.chat.completions.return_value = SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="Explained!"), finish_reason="stop")]
                )
                with patch.object(sarvam_service, "_make_client", return_value=fake_client):
                    r1 = sarvam_service.synthesize_speech("Hello world", language="en-IN", speaker="aparna_en_edtech", pace=1.0)
                    r2 = sarvam_service.synthesize_speech("Hello world", language="en-IN", speaker="aparna_en_edtech", pace=1.0)
                    self.assertFalse(r1["cached"])
                    self.assertTrue(r2["cached"])
                    self.assertEqual(r1["audio_base64"], r2["audio_base64"])
                    self.assertEqual(fake_client.text_to_speech.convert.call_count, 1)

                    r3 = sarvam_service.synthesize_speech("Hello world", language="en-IN", speaker="aparna_en_edtech", pace=1.0, force_refresh=True)
                    self.assertFalse(r3["cached"])
                    self.assertEqual(fake_client.text_to_speech.convert.call_count, 2)

                    e1 = sarvam_service.explain_chapter("Ch 1", "Content v1", language="en-IN")
                    e2 = sarvam_service.explain_chapter("Ch 1", "Content v1", language="en-IN")
                    e3 = sarvam_service.explain_chapter("Ch 1", "Content v2", language="en-IN")
                    self.assertFalse(e1["cached"])
                    self.assertTrue(e2["cached"])
                    self.assertFalse(e3["cached"])
                    self.assertEqual(fake_client.chat.completions.call_count, 2)

                    st = ai_cache.stats()
                    self.assertEqual(st["entries"], 3)
                    self.assertGreaterEqual(st["totalHits"], 2)
                    cleared = ai_cache.clear_all()
                    self.assertEqual(cleared["cleared"], 3)
                    self.assertEqual(ai_cache.stats()["entries"], 0)
            finally:
                ai_cache.close_connection()

    def test_lru_eviction_caps_size(self):
        with tempfile.TemporaryDirectory() as tmpdir, _patch_cache_dir(Path(tmpdir)):
            try:
                ai_cache.set_json("k1", "explain", "m", {"text": "a" * 200}, max_bytes=350)
                ai_cache.set_json("k2", "explain", "m", {"text": "b" * 200}, max_bytes=350)
                self.assertIsNone(ai_cache.get_json("k1"))
                self.assertIsNotNone(ai_cache.get_json("k2"))
            finally:
                ai_cache.close_connection()

    def test_http_idempotency_and_chapter_conflict(self):
        with tempfile.TemporaryDirectory() as tmpdir, _patch_dirs(Path(tmpdir)), _patch_cache_dir(Path(tmpdir)):
            httpd = run_server("127.0.0.1", 0, auth=AuthManager(env={}))
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                req1 = Request(
                    f"{base}/api/notes",
                    data=json.dumps({"text": "Idempotent note", "tag": "Goal"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Idempotency-Key": "note-key-1"},
                    method="POST",
                )
                with DIRECT_OPENER.open(req1) as r1:
                    n1 = json.loads(r1.read().decode("utf-8"))
                req2 = Request(
                    f"{base}/api/notes",
                    data=json.dumps({"text": "Idempotent note", "tag": "Goal"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "Idempotency-Key": "note-key-1"},
                    method="POST",
                )
                with DIRECT_OPENER.open(req2) as r2:
                    n2 = json.loads(r2.read().decode("utf-8"))
                    self.assertEqual(r2.headers.get("X-Idempotency-Replay"), "1")
                self.assertEqual(n1["id"], n2["id"])
                self.assertEqual(len(store.load_notes()), 1)

                ch = store.create_chapter("Sync Ch", "Original body")
                stale = Request(
                    f"{base}/api/chapters/update",
                    data=json.dumps({"id": ch["id"], "content": "New", "base_sha256": "deadbeef"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    DIRECT_OPENER.open(stale)
                self.assertEqual(ctx.exception.code, 409)
            finally:
                httpd.shutdown()
                httpd.server_close()
                _cleanup_conns()


class TestFullTextSearch(unittest.TestCase):
    def tearDown(self):
        _cleanup_conns()

    def test_fts5_ranking_unicode_quizzes_proposals_and_updates(self):
        self.assertTrue(search_index.FTS5_AVAILABLE)
        with tempfile.TemporaryDirectory() as tmpdir, _patch_dirs(Path(tmpdir)):
            store.ensure_layout()
            ch1 = store.create_chapter("General Overview", "Consistent hashing distributes load evenly across nodes.")
            ch2 = store.create_chapter("Consistent Hashing", "Brief note about rings.")
            store.add_note("Practice consistent hashing examples", tag="Goal", chapter_id=ch2["id"], chapter_title=ch2["title"])
            store.save_quiz(
                "Systems Check",
                [{"question": "What does quorum mean?", "options": ["Majority", "B", "C", "D"], "answer_index": 0, "explanation": "Prevents split brain."}],
                chapter_id=ch1["id"],
            )
            store.propose_chapter_edit(ch1["id"], "Updated", "Add virtual nodes", "Explains virtual nodes well")
            store.create_chapter("Hindi Recall", "सक्रिय स्मरण से याददाश्त मजबूत होती है।")

            res = store.search_recall("consistent hashing")
            self.assertEqual(res["engine"], "fts5")
            self.assertEqual(res["chapters"][0]["id"], ch2["id"])
            self.assertEqual(len(res["notes"]), 1)
            self.assertTrue(res["chapters"][0]["highlights"] or res["notes"][0]["highlights"])

            q_res = store.search_recall("quorum split")
            self.assertEqual(len(q_res["quizzes"]), 1)

            pr_res = store.search_recall("virtual nodes")
            self.assertEqual(len(pr_res["proposals"]), 1)

            hi_res = store.search_recall("स्मरण")
            self.assertEqual(len(hi_res["chapters"]), 1)

            fallback_res = store.search_recall("consistent", use_fts=False)
            self.assertEqual(fallback_res["engine"], "token")
            self.assertGreaterEqual(len(fallback_res["chapters"]), 2)

            store.delete_chapter(ch2["id"])
            after_del = store.search_recall("Brief note about rings")
            self.assertEqual(after_del["chapters"], [])


class TestEfficiencyAndPersistence(unittest.TestCase):
    def tearDown(self):
        _cleanup_conns()

    def test_revoked_session_persists_across_auth_manager_restart(self):
        with tempfile.TemporaryDirectory() as tmpdir, _patch_cache_dir(Path(tmpdir)):
            env = {
                "RECALL_AUTH_USER": "admin",
                "RECALL_PASSWORD_HASH": hash_password("pw"),
                "RECALL_SESSION_SECRET": "shared-secret",
            }
            mgr1 = AuthManager(env=env)
            tok, _ = mgr1.create_session("admin")
            self.assertIsNotNone(mgr1.verify_session(tok))
            mgr1.revoke_session(tok)
            mgr2 = AuthManager(env=env)
            self.assertIsNone(mgr2.verify_session(tok))
            ai_cache.close_connection()

    def test_sarvam_client_reused_until_key_changes(self):
        with patch.object(sarvam_service, "_CACHED_CLIENT", None), patch.object(sarvam_service, "_CACHED_KEY", ""):
            with patch.object(sarvam_service, "SarvamAI", side_effect=lambda api_subscription_key: object()) as ctor:
                with patch.object(sarvam_service, "get_api_key", return_value="key-1"):
                    c1 = sarvam_service._make_client()
                    c2 = sarvam_service._make_client()
                with patch.object(sarvam_service, "get_api_key", return_value="key-2"):
                    c3 = sarvam_service._make_client()
                self.assertIs(c1, c2)
                self.assertIsNot(c1, c3)
                self.assertEqual(ctor.call_count, 2)

    def test_book_snapshot_loads_proposals_once(self):
        with tempfile.TemporaryDirectory() as tmpdir, _patch_dirs(Path(tmpdir)):
            store.ensure_layout()
            ch = store.create_chapter("One", "Body")
            store.propose_chapter_edit(ch["id"], "Body 2", "Edit", "Why")
            with patch.object(store, "_load_all_proposals_unlocked", wraps=store._load_all_proposals_unlocked) as spy:
                snap = store.get_book_snapshot()
                self.assertEqual(len(snap["proposals"]), 1)
                self.assertEqual(spy.call_count, 1)

    def test_static_etag_returns_304(self):
        with tempfile.TemporaryDirectory() as tmpdir, _patch_dirs(Path(tmpdir)), _patch_cache_dir(Path(tmpdir)):
            httpd = run_server("127.0.0.1", 0, auth=AuthManager(env={}))
            port = httpd.server_address[1]
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{port}/markdown.js"
                with DIRECT_OPENER.open(url) as resp:
                    etag = resp.headers.get("ETag")
                    self.assertTrue(etag)
                req = Request(url, headers={"If-None-Match": etag})
                with self.assertRaises(HTTPError) as ctx:
                    DIRECT_OPENER.open(req)
                self.assertEqual(ctx.exception.code, 304)
            finally:
                httpd.shutdown()
                httpd.server_close()
                _cleanup_conns()


if __name__ == "__main__":
    unittest.main()
