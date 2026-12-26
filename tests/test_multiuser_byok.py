import os
import secrets
import sys
import unittest
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ai_cache
import app_fastapi
import crypto_vault
import sarvam_service
from auth import hash_password, verify_password
from diff_utils import compute_line_diff
from pg_store import DuplicateEmailError
from recall_store import ConflictError, NotFoundError, StoreError


class InMemoryMultiUserStore:
    def __init__(self) -> None:
        self.users: Dict[str, Dict[str, Any]] = {}
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.api_keys: Dict[str, Tuple[bytes, bytes, str]] = {}
        self.tokens: Dict[str, Dict[str, Any]] = {}
        self.chapters: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.notes: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.proposals: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.quizzes: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.pomodoro_settings: Dict[str, Dict[str, Any]] = {}
        self.pomodoro_sessions: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.idempotency: Dict[Tuple[str, str, str], Tuple[int, Any]] = {}

    def close(self) -> None:
        pass

    def ping(self) -> bool:
        return True

    def create_user(self, email: str, password: str, display_name: str = "") -> Dict[str, Any]:
        norm = email.strip().lower()
        if any(u["email"] == norm for u in self.users.values()):
            raise DuplicateEmailError("An account with this email already exists.")
        uid = f"usr_{uuid.uuid4().hex[:8]}"
        user = {
            "id": uid,
            "email": norm,
            "displayName": display_name or norm.split("@")[0],
            "password_hash": hash_password(password),
        }
        self.users[uid] = user
        return {"id": uid, "email": norm, "displayName": user["displayName"]}

    def authenticate_user(self, email: str, password: str) -> Optional[Dict[str, Any]]:
        norm = email.strip().lower()
        for u in self.users.values():
            if u["email"] == norm and verify_password(password, u["password_hash"]):
                return {"id": u["id"], "email": u["email"], "displayName": u["displayName"]}
        return None

    def get_user_by_id(self, user_id: str) -> Optional[Dict[str, Any]]:
        u = self.users.get(user_id)
        return {"id": u["id"], "email": u["email"], "displayName": u["displayName"]} if u else None

    def delete_user_account(self, user_id: str) -> None:
        self.users.pop(user_id, None)
        self.api_keys.pop(user_id, None)
        self.sessions = {k: v for k, v in self.sessions.items() if v["user_id"] != user_id}
        self.tokens = {k: v for k, v in self.tokens.items() if v["user_id"] != user_id}
        self.chapters = {k: v for k, v in self.chapters.items() if k[0] != user_id}
        self.notes = {k: v for k, v in self.notes.items() if k[0] != user_id}
        self.proposals = {k: v for k, v in self.proposals.items() if k[0] != user_id}

    def create_session(self, user_id: str) -> Tuple[str, str, str]:
        tok = secrets.token_urlsafe(24)
        csrf = secrets.token_hex(16)
        u = self.users[user_id]
        self.sessions[tok] = {"user_id": user_id, "email": u["email"], "displayName": u["displayName"], "csrf_token": csrf}
        return tok, csrf, ""

    def get_session(self, raw_token: str) -> Optional[Dict[str, Any]]:
        return self.sessions.get(raw_token)

    def delete_session(self, raw_token: str) -> None:
        self.sessions.pop(raw_token, None)

    def save_user_api_key(self, user_id: str, api_key: str) -> Dict[str, Any]:
        ct, nonce, last4 = crypto_vault.encrypt_secret(api_key, user_id)
        self.api_keys[user_id] = (ct, nonce, last4)
        return {"configured": True, "key_last4": last4, "masked": crypto_vault.mask_last4(last4)}

    def get_user_api_key_meta(self, user_id: str) -> Dict[str, Any]:
        rec = self.api_keys.get(user_id)
        if not rec:
            return {"configured": False, "key_last4": "", "masked": ""}
        return {"configured": True, "key_last4": rec[2], "masked": crypto_vault.mask_last4(rec[2])}

    def get_decrypted_user_api_key(self, user_id: str) -> Optional[str]:
        rec = self.api_keys.get(user_id)
        if not rec:
            return None
        return crypto_vault.decrypt_secret(rec[0], rec[1], user_id)

    def delete_user_api_key(self, user_id: str) -> None:
        self.api_keys.pop(user_id, None)

    def create_api_token(self, user_id: str, label: str = "MCP Token") -> Dict[str, Any]:
        raw = f"rcl_{secrets.token_urlsafe(18)}"
        tid = f"tok_{uuid.uuid4().hex[:8]}"
        self.tokens[raw] = {"id": tid, "user_id": user_id, "label": label, "last4": raw[-4:], "revoked": False}
        return {"id": tid, "label": label, "token": raw, "masked": crypto_vault.mask_last4(raw[-4:])}

    def list_api_tokens(self, user_id: str) -> List[Dict[str, Any]]:
        return [
            {"id": v["id"], "label": v["label"], "masked": crypto_vault.mask_last4(v["last4"])}
            for v in self.tokens.values()
            if v["user_id"] == user_id and not v["revoked"]
        ]

    def revoke_api_token(self, user_id: str, token_id: str) -> None:
        for v in self.tokens.values():
            if v["user_id"] == user_id and v["id"] == token_id:
                v["revoked"] = True

    def resolve_api_token(self, raw_token: str) -> Optional[Dict[str, Any]]:
        rec = self.tokens.get(raw_token)
        if not rec or rec["revoked"]:
            return None
        u = self.users.get(rec["user_id"])
        if not u:
            return None
        return {"user_id": u["id"], "email": u["email"], "displayName": u["displayName"]}

    def get_book(self, user_id: str) -> Dict[str, Any]:
        chs = [v for (u, _), v in self.chapters.items() if u == user_id]
        sections = [{"id": "general", "title": "General", "chapters": chs}] if chs else []
        return {
            "sections": sections,
            "proposals": [v for (u, _), v in self.proposals.items() if u == user_id],
            "notes": [v for (u, _), v in self.notes.items() if u == user_id],
            "quizzes": [v for (u, _), v in self.quizzes.items() if u == user_id],
            "pomodoro": {"settings": self.pomodoro_settings.get(user_id, {}), "sessions": []},
        }

    def create_chapter(self, user_id: str, title: str, content: str, **kwargs: Any) -> Dict[str, Any]:
        cid = f"ch_{uuid.uuid4().hex[:8]}"
        ch = {"id": cid, "sectionId": "general", "sectionTitle": "General", "title": title, "content": content, "base_sha256": "sha1"}
        self.chapters[(user_id, cid)] = ch
        return ch

    def read_chapter(self, user_id: str, chapter_id: str) -> Dict[str, Any]:
        ch = self.chapters.get((user_id, chapter_id))
        if not ch:
            raise NotFoundError("Chapter not found.")
        return ch

    def update_chapter(self, user_id: str, chapter_id: str, **kwargs: Any) -> Dict[str, Any]:
        ch = self.read_chapter(user_id, chapter_id)
        if kwargs.get("title") is not None:
            ch["title"] = kwargs["title"]
        if kwargs.get("content") is not None:
            ch["content"] = kwargs["content"]
        return ch

    def delete_chapter(self, user_id: str, chapter_id: str) -> None:
        if (user_id, chapter_id) not in self.chapters:
            raise NotFoundError("Chapter not found.")
        del self.chapters[(user_id, chapter_id)]

    def set_chapter_language(self, user_id: str, chapter_id: str, label: str) -> None:
        if (user_id, chapter_id) in self.chapters:
            self.chapters[(user_id, chapter_id)]["detectedLanguage"] = label

    def add_note(self, user_id: str, text: str, **kwargs: Any) -> Dict[str, Any]:
        nid = f"note_{uuid.uuid4().hex[:8]}"
        note = {"id": nid, "text": text, "tag": kwargs.get("tag", "Note"), "chapterId": kwargs.get("chapter_id", ""), "chapterTitle": kwargs.get("chapter_title", "General"), "pinned": False}
        self.notes[(user_id, nid)] = note
        return note

    def list_notes(self, user_id: str) -> List[Dict[str, Any]]:
        return [v for (u, _), v in self.notes.items() if u == user_id]

    def search_all(self, user_id: str, query: str, limit: int = 6) -> Dict[str, Any]:
        q = query.lower()
        return {
            "engine": "memory",
            "chapters": [v for (u, _), v in self.chapters.items() if u == user_id and (q in v["title"].lower() or q in v["content"].lower())],
            "notes": [v for (u, _), v in self.notes.items() if u == user_id and q in v["text"].lower()],
            "quizzes": [],
            "proposals": [],
        }

    def get_idempotency(self, user_id: str, endpoint: str, key: str) -> Optional[Dict[str, Any]]:
        hit = self.idempotency.get((user_id, endpoint, key))
        return {"status": hit[0], "payload": hit[1]} if hit else None

    def save_idempotency(self, user_id: str, endpoint: str, key: str, status: int, payload: Any) -> None:
        self.idempotency[(user_id, endpoint, key)] = (status, payload)

    def export_user_data(self, user_id: str) -> Dict[str, Any]:
        return {"user": self.get_user_by_id(user_id), "chapters": [v for (u, _), v in self.chapters.items() if u == user_id], "notes": self.list_notes(user_id)}


class TestCryptoVault(unittest.TestCase):
    def test_encrypt_decrypt_aad_isolation_and_mask(self):
        master = secrets.token_hex(32)
        with patch.dict(os.environ, {"RECALL_MASTER_KEY": master}):
            ct, nonce, last4 = crypto_vault.encrypt_secret("sk_test_secret_1234F87P", "usr_alice")
            self.assertNotIn(b"secret", ct)
            self.assertEqual(last4, "F87P")
            self.assertEqual(crypto_vault.mask_last4(last4), "••••F87P")
            self.assertEqual(crypto_vault.decrypt_secret(ct, nonce, "usr_alice"), "sk_test_secret_1234F87P")
            with self.assertRaises(InvalidTag):
                crypto_vault.decrypt_secret(ct, nonce, "usr_bob")

    def test_missing_master_key_raises(self):
        with patch.dict(os.environ, {"RECALL_MASTER_KEY": ""}, clear=False), patch.object(crypto_vault, "load_env"):
            with self.assertRaises(crypto_vault.VaultConfigError):
                crypto_vault.encrypt_secret("sk_test_12345678", "usr_a")


class TestSarvamByokContext(unittest.TestCase):
    def test_strict_context_blocks_env_fallback_and_global_cache(self):
        with patch.dict(os.environ, {"SARVAM_API_KEY": "sk_server_env_should_not_be_used"}):
            with sarvam_service.use_api_key(None, strict=True):
                with self.assertRaises(sarvam_service.MissingApiKeyError):
                    sarvam_service._make_client()

            with patch.object(sarvam_service, "SarvamAI") as mock_cls:
                with sarvam_service.use_api_key("sk_user_alice_key", strict=True):
                    sarvam_service._make_client()
                mock_cls.assert_called_once_with(api_subscription_key="sk_user_alice_key")

        with ai_cache.disable_global_cache():
            self.assertIsNone(ai_cache.get_json("any_key"))
            ai_cache.set_json("any_key", "ep", "m", {"ok": True})


class TestFastApiMultiUserIsolation(unittest.TestCase):
    def setUp(self) -> None:
        self.master_key = secrets.token_hex(32)
        self.env_patch = patch.dict(os.environ, {"RECALL_MASTER_KEY": self.master_key, "RECALL_COOKIE_SECURE": "0"})
        self.env_patch.start()
        self.store = InMemoryMultiUserStore()
        self.app = app_fastapi.create_app(store=self.store)

    def tearDown(self) -> None:
        self.env_patch.stop()

    def _signup(self, client: TestClient, email: str, password: str = "StrongPass!123") -> Dict[str, Any]:
        r = client.post("/api/auth/signup", json={"email": email, "password": password})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def test_full_isolation_csrf_byok_tokens_and_delete(self):
        anon = TestClient(self.app)
        h = anon.get("/api/health").json()
        self.assertTrue(h["auth_required"])
        self.assertTrue(h["multi_user"])
        self.assertFalse(h["authenticated"])
        self.assertEqual(anon.get("/api/book").status_code, 401)

        alice = TestClient(self.app)
        bob = TestClient(self.app)
        a_data = self._signup(alice, "alice@example.com")
        b_data = self._signup(bob, "bob@example.com")
        self.assertEqual(bob.post("/api/auth/signup", json={"email": "alice@example.com", "password": "Password!123"}).status_code, 409)

        a_hdr = {"X-CSRF-Token": a_data["csrf_token"]}
        b_hdr = {"X-CSRF-Token": b_data["csrf_token"]}

        # Missing CSRF rejected on mutating cookie call
        self.assertEqual(alice.post("/api/notes", json={"text": "blocked"}).status_code, 403)

        # Alice creates a chapter + note with idempotency key
        ch = alice.post(
            "/api/chapters",
            json={"title": "Alice Secret", "content": "Quantum keys only for Alice."},
            headers={**a_hdr, "Idempotency-Key": "same-key-1"},
        )
        self.assertEqual(ch.status_code, 201)
        ch_id = ch.json()["id"]
        note = alice.post("/api/notes", json={"text": "Alice private note"}, headers=a_hdr).json()

        # Bob creates chapter with the SAME idempotency key -> does NOT collide with Alice
        bob_ch = bob.post(
            "/api/chapters",
            json={"title": "Bob Public", "content": "Bob study notes."},
            headers={**b_hdr, "Idempotency-Key": "same-key-1"},
        )
        self.assertEqual(bob_ch.status_code, 201)
        self.assertNotEqual(bob_ch.json()["id"], ch_id)

        # Bob cannot read, edit, delete, or search Alice's data
        self.assertEqual(bob.get(f"/api/chapters/read?id={ch_id}").status_code, 404)
        self.assertEqual(bob.post("/api/chapters/update", json={"id": ch_id, "title": "Hacked"}, headers=b_hdr).status_code, 404)
        self.assertEqual(bob.post("/api/chapters/delete", json={"id": ch_id}, headers=b_hdr).status_code, 404)
        self.assertEqual(bob.get("/api/search?q=Quantum").json()["chapters"], [])
        self.assertEqual(len(alice.get("/api/search?q=Quantum").json()["chapters"]), 1)
        self.assertEqual(bob.get("/api/notes").json()["notes"], [])
        self.assertEqual(alice.get("/api/notes").json()["notes"][0]["id"], note["id"])

        # BYOK: Alice saves her own key (never exposed plaintext); Bob still has missing_api_key
        saved_meta = alice.post("/api/settings/api-key", json={"api_key": "sk_alice_private_KEY1"}, headers=a_hdr).json()
        self.assertTrue(saved_meta["configured"])
        self.assertEqual(saved_meta["masked"], "••••KEY1")
        self.assertNotIn("sk_alice_private_KEY1", str(alice.get("/api/settings/api-key").json()))
        self.assertNotIn("sk_alice_private_KEY1", str(alice.get("/api/auth/me").json()))
        self.assertNotIn("sk_alice_private_KEY1", str(alice.get("/api/account/export").json()))

        bob_ai = bob.post("/api/ai/identify", json={"text": "hello world"}, headers=b_hdr)
        self.assertEqual(bob_ai.status_code, 400)
        self.assertEqual(bob_ai.json().get("code"), "missing_api_key")

        # Alice AI call uses Alice's decrypted key exclusively
        with patch.object(app_fastapi, "identify_text_language") as mock_id:
            def check_key(txt):
                self.assertEqual(sarvam_service._BYOK_API_KEY.get(), "sk_alice_private_KEY1")
                self.assertTrue(sarvam_service._BYOK_STRICT.get())
                return {"language_label": "English", "language_code": "en-IN"}
            mock_id.side_effect = check_key
            res = alice.post("/api/ai/identify", json={"text": "hello world"}, headers=a_hdr)
            self.assertEqual(res.status_code, 200)

        # Voice tutor accepts user_text and dictate accepts X-Preset header
        with patch.object(app_fastapi, "voice_tutor_turn") as mock_vt:
            mock_vt.return_value = {"reply": "Hi", "history": []}
            vr = alice.post("/api/ai/voice-tutor", json={"chapter_id": ch_id, "user_text": "Explain keys", "synthesize": False}, headers=a_hdr)
            self.assertEqual(vr.status_code, 200)
            self.assertEqual(mock_vt.call_args.args[2], "Explain keys")

        with patch.object(app_fastapi, "dictate_study_note") as mock_dict:
            mock_dict.return_value = {"text": "Clean note", "corrections": []}
            dr = alice.post(
                "/api/ai/dictate",
                content=b"fakewebm",
                headers={**a_hdr, "Content-Type": "audio/webm", "X-Preset": "light", "X-Language": "hi-IN"},
            )
            self.assertEqual(dr.status_code, 200)
            self.assertEqual(mock_dict.call_args.kwargs["style_preset"], "light")

        # Per-user API token works without CSRF and powers isolated remote MCP
        tok = alice.post("/api/settings/tokens", json={"label": "Cursor"}, headers=a_hdr).json()
        bearer = TestClient(self.app)
        auth_h = {"Authorization": f"Bearer {tok['token']}"}
        self.assertEqual(bearer.get("/api/book", headers=auth_h).status_code, 200)

        mcp_tools = bearer.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=auth_h)
        self.assertEqual(mcp_tools.status_code, 200)
        self.assertEqual(len(mcp_tools.json()["result"]["tools"]), 16)

        mcp_alice_list = bearer.post("/api/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_chapter", "arguments": {"chapter_id": ch_id}}}, headers=auth_h)
        self.assertFalse(mcp_alice_list.json()["result"]["isError"])

        mcp_cross = bearer.post("/api/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "read_chapter", "arguments": {"chapter_id": bob_ch.json()["id"]}}}, headers=auth_h)
        self.assertTrue(mcp_cross.json()["result"]["isError"])

        alice.post("/api/settings/tokens/revoke", json={"id": tok["id"]}, headers=a_hdr)
        self.assertEqual(bearer.get("/api/book", headers=auth_h).status_code, 401)
        self.assertEqual(bearer.post("/api/mcp", json={"jsonrpc": "2.0", "id": 4, "method": "tools/list"}, headers=auth_h).status_code, 401)

        # Logout revokes session; deleting Alice leaves Bob intact
        alice.post("/api/auth/logout", headers=a_hdr)
        self.assertEqual(alice.get("/api/book").status_code, 401)

        a_relogin = alice.post("/api/auth/login", json={"email": "alice@example.com", "password": "StrongPass!123"}).json()
        alice.delete("/api/account", headers={"X-CSRF-Token": a_relogin["csrf_token"]})
        self.assertEqual(bob.get("/api/book").status_code, 200)
        self.assertEqual(bob.get("/api/book").json()["sections"][0]["chapters"][0]["title"], "Bob Public")


if __name__ == "__main__":
    unittest.main()
