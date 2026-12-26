import json
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ai_cache
import mcp_server
import sarvam_extensions as ext
import sarvam_service as svc
import server


class TestTokenFactoryAndPrism(unittest.TestCase):
    def test_resolve_chat_model_blocks_non_chat_models(self):
        self.assertEqual(svc.resolve_chat_model("gemma4"), "gemma4")
        self.assertEqual(svc.resolve_chat_model("sarvam-prism"), svc.MODEL_NAME)
        self.assertEqual(svc.resolve_chat_model("embeddinggemma-2"), svc.MODEL_NAME)
        self.assertEqual(svc.resolve_chat_model("bad model name!"), svc.MODEL_NAME)

    def test_chat_routes_v2_models_to_completions_v2(self):
        captured = {}

        class FakeChat:
            def completions(self, **kwargs):
                captured["method"] = "v1"
                captured["kwargs"] = kwargs
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="v1 reply"), finish_reason="stop")])

            def completions_v2(self, **kwargs):
                captured["method"] = "v2"
                captured["kwargs"] = kwargs
                return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="v2 reply"), finish_reason="stop")])

        fake_client = SimpleNamespace(chat=FakeChat())
        with patch.object(svc, "_make_client", return_value=fake_client):
            self.assertEqual(svc._chat("sys", "hi", model="sarvam-105b"), "v1 reply")
            self.assertEqual(captured["method"], "v1")
            self.assertEqual(svc._chat("sys", "hi", model="gemma4"), "v2 reply")
            self.assertEqual(captured["method"], "v2")
            self.assertEqual(captured["kwargs"]["model"], "gemma4")

    def test_list_token_factory_models_discovers_live(self):
        fake_client = SimpleNamespace(
            chat_completion=SimpleNamespace(
                list_models_v2=lambda: SimpleNamespace(
                    data=[SimpleNamespace(id="sarvam-105b"), SimpleNamespace(id="gemma4"), SimpleNamespace(id="sarvam-prism"), SimpleNamespace(id="new-open-model")]
                )
            )
        )
        with patch.object(svc, "_make_client", return_value=fake_client), patch.object(ai_cache, "get_json", return_value=None), patch.object(ai_cache, "set_json"):
            res = svc.list_token_factory_models(refresh=True)
        self.assertEqual(res["source"], "live")
        self.assertTrue(res["prism_available"])
        ids = [m["id"] for m in res["models"]]
        self.assertIn("new-open-model", ids)
        self.assertNotIn("sarvam-prism", ids)

    def test_prism_classify_triage_and_review_pr(self):
        def fake_decisions(**kwargs):
            qs = kwargs["questions"]
            if "tag" in qs:
                return SimpleNamespace(
                    model="sarvam-prism",
                    answers={
                        "tag": SimpleNamespace(model_dump=lambda: {"choice": "Mistake", "confidence": 0.82, "probabilities": {"Note": 0.1, "Goal": 0.05, "Mistake": 0.85}}),
                        "needs_review": SimpleNamespace(model_dump=lambda: {"noul": 0.77}),
                    },
                )
            if "difficulty" in qs:
                return SimpleNamespace(
                    model="sarvam-prism",
                    answers={
                        "difficulty": SimpleNamespace(model_dump=lambda: {"score": 2.6, "confidence": 0.71}),
                        "study_mode": SimpleNamespace(model_dump=lambda: {"choice": "worked-examples", "confidence": 0.68, "probabilities": {"worked-examples": 0.7}}),
                        "needs_prerequisites": SimpleNamespace(model_dump=lambda: {"noul": 0.61}),
                    },
                )
            return SimpleNamespace(
                model="sarvam-prism",
                answers={
                    "risk": SimpleNamespace(model_dump=lambda: {"score": 1.1}),
                    "scope": SimpleNamespace(model_dump=lambda: {"choice": "enhancement", "confidence": 0.88}),
                    "safe_to_merge": SimpleNamespace(model_dump=lambda: {"noul": 0.91}),
                },
            )

        fake_client = SimpleNamespace(decisions=SimpleNamespace(create=fake_decisions))
        with patch.object(ext, "_make_client", return_value=fake_client):
            note_res = ext.prism_classify_note("I forgot base_sha256 check.")
            self.assertEqual(note_res["tag"], "Mistake")
            self.assertAlmostEqual(note_res["needs_review_prob"], 0.77)

            triage_res = ext.prism_triage_chapter("Graphs", "Run Dijkstra with a min-heap.")
            self.assertEqual(triage_res["difficulty_label"], "Advanced")
            self.assertEqual(triage_res["study_mode"], "worked-examples")

            pr_res = ext.prism_review_proposal("Add example", "Clarifies heap", [{"type": "add", "right": "Example line"}])
            self.assertEqual(pr_res["risk_label"], "Low")
            self.assertEqual(pr_res["scope"], "enhancement")
            self.assertAlmostEqual(pr_res["safe_to_merge_prob"], 0.91)


class TestDictateVoiceTutorAndStudio(unittest.TestCase):
    def test_extract_chapter_vocabulary(self):
        md = "Use `base_sha256` and HTTP 429 retry with DijkstraQueue and API keys plus snake_case_var."
        vocab = ext.extract_chapter_vocabulary(md)
        self.assertIn("base_sha256", vocab)
        self.assertIn("DijkstraQueue", vocab)
        self.assertIn("HTTP", vocab)
        self.assertIn("snake_case_var", vocab)

    def test_dictate_study_note_passes_vocab_and_returns_corrections(self):
        captured = {}

        def fake_transcribe(**kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                model="dictate-v1-test",
                transcript="um base sha 256 prevents wait no conflicts",
                text="base_sha256 prevents conflicts.",
                language_code="en-IN",
                corrections=[SimpleNamespace(heard="base sha 256", wrote="base_sha256", source="vocabulary")],
            )

        fake_client = SimpleNamespace(dictate=SimpleNamespace(transcribe=fake_transcribe))
        with patch.object(ext, "_make_client", return_value=fake_client), patch.object(ai_cache, "get_json", return_value=None), patch.object(ai_cache, "set_json"):
            res = ext.dictate_study_note(
                b"fakewav",
                filename="note.wav",
                language="en-IN",
                chapter_content="Check `base_sha256` before merge.",
                chapter_title="PR Safety",
            )
        self.assertEqual(res["text"], "base_sha256 prevents conflicts.")
        self.assertEqual(res["corrections"][0]["wrote"], "base_sha256")
        self.assertTrue(any(v["word"] == "base_sha256" for v in captured["vocabulary"]))

    def test_voice_tutor_turn_bounds_history_and_synthesizes(self):
        fake_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=lambda **kwargs: SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="Great question! What triggers a conflict?"))]
                )
            )
        )
        long_history = [{"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}"} for i in range(16)]
        with patch.object(ext, "_make_client", return_value=fake_client), patch.object(
            ext, "synthesize_speech", return_value={"audio_base64": "QUJD", "mime_type": "audio/wav", "speaker": "ritu_hi_edtech", "pace": 1.0}
        ):
            res = ext.voice_tutor_turn(
                chapter_title="Concurrency",
                chapter_content="SHA checks stop stale writes.",
                user_text="How do conflicts happen?",
                history=long_history,
                language="en-IN",
                synthesize=True,
            )
        self.assertEqual(res["audio_base64"], "QUJD")
        self.assertEqual(len(res["history"]), ext.MAX_HISTORY_TURNS)
        self.assertEqual(res["history"][-1]["role"], "assistant")

    def test_studio_validation_and_mcp_registration(self):
        with self.assertRaises(ValueError):
            ext.create_pronunciation_dict("en-IN", {})
        tool_names = {t["name"] for t in mcp_server.TOOLS}
        for expected in (
            "sarvam_list_models",
            "sarvam_prism_triage",
            "sarvam_prism_classify_note",
            "sarvam_dictate_note",
            "sarvam_voice_tutor_turn",
            "sarvam_studio_list_pronunciations",
        ):
            self.assertIn(expected, tool_names)
        self.assertNotIn("sarvam_studio_list_voices", tool_names)
        self.assertEqual(len(mcp_server.TOOLS), 29)


class TestExtensionHttpEndpoints(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = server.run_server("127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _req(self, path, method="GET", payload=None):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method)
        try:
            with opener.open(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8")
            return err.code, json.loads(raw) if raw else {}

    def test_health_reports_12_products_and_29_mcp_tools(self):
        status, body = self._req("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["products"]), 12)
        self.assertEqual(body["mcp_tools"], 29)
        self.assertTrue(len(body["token_factory_models"]) >= 5)

    def test_validation_guards_on_new_endpoints(self):
        for path, payload in (
            ("/api/ai/prism/classify-note", {"text": ""}),
            ("/api/ai/prism/triage-chapter", {"content": ""}),
            ("/api/ai/prism/review-pr", {}),
            ("/api/ai/voice-tutor", {"content": ""}),
            ("/api/ai/dictate", {"data_base64": ""}),
            ("/api/ai/studio/pronunciations", {"language_code": "en-IN", "pronunciations": {}}),
        ):
            status, _ = self._req(path, method="POST", payload=payload)
            self.assertEqual(status, 400, f"Expected 400 for {path}")


if __name__ == "__main__":
    unittest.main()
