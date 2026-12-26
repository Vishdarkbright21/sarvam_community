import base64
from io import BytesIO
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

from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import mcp_server
import recall_store as store
from diff_utils import compute_line_diff
from document_ai_service import split_markdown_into_chapters
from pdf_service import extract_chapters_from_pdf
import sarvam_service
from sarvam_service import QuizPayload, chunk_text, extract_json_object, translate_chapter, truncate_for_tts
from server import run_server

DIRECT_OPENER = build_opener(ProxyHandler({}))


def _make_sample_pdf() -> bytes:
    buf = BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(72, 760, "Chapter 1: Active Recall")
    pdf.drawString(72, 735, "Pulling facts from memory strengthens retention.")
    pdf.showPage()
    pdf.drawString(72, 760, "Chapter 2: Spaced Repetition")
    pdf.drawString(72, 735, "Reviewing right before forgetting flattens decay.")
    pdf.showPage()
    pdf.save()
    return buf.getvalue()


def _patch_store_dir(tmp: Path):
    return patch.multiple(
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
    )


class TestDiffUtils(unittest.TestCase):
    def test_identical_text_has_no_changes(self):
        diff = compute_line_diff("a\nb", "a\nb")
        self.assertFalse(diff["has_changes"])
        self.assertEqual(diff["additions"], 0)
        self.assertEqual(diff["deletions"], 0)

    def test_replace_counts_additions_and_deletions(self):
        diff = compute_line_diff("line1\nold\nline3", "line1\nnew\nextra\nline3")
        self.assertTrue(diff["has_changes"])
        self.assertEqual(diff["deletions"], 1)
        self.assertEqual(diff["additions"], 2)


class TestPdfService(unittest.TestCase):
    def test_splits_chapters_by_heading(self):
        chapters = extract_chapters_from_pdf(_make_sample_pdf(), filename="study.pdf")
        self.assertEqual(len(chapters), 2)
        self.assertIn("Active Recall", chapters[0].title)
        self.assertEqual(chapters[0].source_pages, "p. 1")

    def test_rejects_empty_and_invalid_pdf(self):
        with self.assertRaises(ValueError):
            extract_chapters_from_pdf(b"")
        with self.assertRaises(ValueError):
            extract_chapters_from_pdf(b"not a real pdf")


class TestSarvamParsing(unittest.TestCase):
    def test_extract_json_handles_fences_and_prose(self):
        parsed = extract_json_object('Here:\n```json\n{"title": "T", "questions": []}\n```')
        self.assertEqual(parsed["title"], "T")

    def test_quiz_payload_validates_four_options(self):
        payload = QuizPayload.model_validate({
            "title": "Quiz",
            "questions": [{"question": "Why test?", "options": ["Recall", "B", "C", "D"], "answer_index": 0, "explanation": "Works."}],
        })
        self.assertEqual(payload.questions[0].answer_index, 0)
        with self.assertRaises(Exception):
            QuizPayload.model_validate({
                "title": "Bad",
                "questions": [{"question": "Bad?", "options": ["Only one"], "answer_index": 0, "explanation": "No."}],
            })

    def test_truncate_for_tts_cleans_markdown(self):
        result = truncate_for_tts("## Heading\n" + ("Recall helps students. " * 40), limit=180)
        self.assertLessEqual(len(result), 180)
        self.assertNotIn("#", result)

    def test_chunk_text_splits_long_content(self):
        long_doc = "\n\n".join(f"Paragraph {i}: Active recall strengthens memory retention." for i in range(25))
        chunks = chunk_text(long_doc, limit=220, strip_markdown=False)
        self.assertGreater(len(chunks), 3)
        self.assertTrue(all(len(c) <= 220 for c in chunks))

    def test_translate_unescapes_html_entities_and_rejects_same_language(self):
        fake_client = MagicMock()
        fake_client.text.translate.return_value = SimpleNamespace(
            translated_text="6. CDN Security &amp; Challenges",
            source_language_code="en-IN",
        )
        with (
            patch.object(sarvam_service, "_make_client", return_value=fake_client),
            patch.object(sarvam_service.ai_cache, "get_json", return_value=None),
            patch.object(sarvam_service.ai_cache, "set_json"),
        ):
            res = translate_chapter(
                "CDN",
                "6. CDN Security & Challenges",
                target_language="hi-IN",
                source_language="en-IN",
            )
        self.assertEqual(res["proposed_content"], "6. CDN Security & Challenges")

        with (
            patch.object(sarvam_service.ai_cache, "get_json", return_value=None),
            self.assertRaises(ValueError),
        ):
            translate_chapter(
                "CDN",
                "6. CDN Security & Challenges",
                target_language="en-IN",
                source_language="en-IN",
            )


class TestRecallStoreAndMcp(unittest.TestCase):
    def test_starts_empty_and_supports_pr_merge_and_revert(self):
        with tempfile.TemporaryDirectory() as tmpdir, _patch_store_dir(Path(tmpdir)):
            store.ensure_layout()
            self.assertEqual(store.list_chapters(), [])
            self.assertEqual(store.load_notes(), [])

            pr_new = store.propose_new_section("Systems", "Scaling 101", "## Start\nVertical scaling.")
            self.assertEqual(store.list_chapters(), [])
            merged_new = store.merge_proposal(pr_new["id"])
            cid = merged_new["chapterId"]
            self.assertEqual(len(store.list_chapters()), 1)

            ch = store.read_chapter(cid)
            pr_edit = store.propose_replace_snippet(
                cid, "Vertical scaling.", "Horizontal scaling.", "Swap scaling", base_sha256=ch["base_sha256"]
            )
            with self.assertRaises(store.ConflictError):
                store.propose_append_section(cid, "Extra", "Stale", base_sha256="deadbeef")

            store.merge_proposal(pr_edit["id"])
            self.assertIn("Horizontal scaling.", store.read_chapter(cid)["content"])

            store.revert_proposal(pr_edit["id"])
            self.assertIn("Vertical scaling.", store.read_chapter(cid)["content"])
            self.assertFalse((store.BACKUPS_DIR / f"{pr_edit['id']}.md").exists())

            pr_edit2 = store.propose_replace_snippet(cid, "Vertical scaling.", "Auto scaling.", "Second edit")
            store.merge_proposal(pr_edit2["id"])
            self.assertTrue((store.BACKUPS_DIR / f"{pr_edit2['id']}.md").exists())
            store.delete_chapter(cid)
            self.assertFalse((store.BACKUPS_DIR / f"{pr_edit2['id']}.md").exists())

            note = store.add_note("Review scaling", tag="Goal", chapter_id="x", chapter_title="Scaling 101", pinned=True)
            self.assertIn("Review scaling", store.NOTES_MD.read_text(encoding="utf-8"))
            store.toggle_note_pin(note["id"])
            store.log_pomodoro_session("Scaling 101", minutes=25, chapter_id="x")
            self.assertIn("Scaling 101", store.POMODORO_MD.read_text(encoding="utf-8"))

    def test_split_markdown_into_chapters(self):
        md = "# Intro\nHello\n\n## Scaling\nHorizontal scaling.\n\n## Caching\nRedis."
        chapters = split_markdown_into_chapters(md, filename="guide.pdf")
        self.assertEqual(len(chapters), 3)
        self.assertEqual(chapters[0]["title"], "Intro")
        self.assertEqual(chapters[1]["title"], "Scaling")

    def test_mcp_protocol_and_proposal_only_writes(self):
        with tempfile.TemporaryDirectory() as tmpdir, _patch_store_dir(Path(tmpdir)):
            init = mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
            self.assertEqual(init["result"]["serverInfo"]["name"], "recall")

            tools = mcp_server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            self.assertEqual(len(tools["result"]["tools"]), 29)

            env_refusal = mcp_server.handle_message({
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": "sarvam_code_review", "arguments": {"files": [".env"]}},
            })
            self.assertTrue(env_refusal["result"]["isError"])
            self.assertIn(".env", env_refusal["result"]["content"][0]["text"])

            call = mcp_server.handle_message({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "propose_new_chapter",
                    "arguments": {"title": "MCP Notes", "content": "## Hello\nFrom MCP.", "section_id": "mcp-test"},
                },
            })
            self.assertFalse(call["result"]["isError"])
            self.assertEqual(store.list_chapters(), [])
            self.assertEqual(len(store.list_proposals(status="pending")), 1)

            resources = mcp_server.handle_message({"jsonrpc": "2.0", "id": 4, "method": "resources/list"})
            self.assertTrue(any(r["uri"] == "quizzes://all" for r in resources["result"]["resources"]))

            prompts = mcp_server.handle_message({"jsonrpc": "2.0", "id": 5, "method": "prompts/list"})
            self.assertEqual(len(prompts["result"]["prompts"]), 3)


class TestHttpServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.patcher = _patch_store_dir(Path(cls.tmpdir.name))
        cls.patcher.start()
        cls.httpd = run_server("127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.patcher.stop()
        cls.tmpdir.cleanup()

    def _url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def test_health_book_and_secret_safety(self):
        with DIRECT_OPENER.open(self._url("/api/health")) as resp:
            raw = resp.read().decode("utf-8")
            data = json.loads(raw)
        self.assertTrue(data["ok"])
        self.assertEqual(data["model"], "sarvam-105b")
        self.assertEqual(data["mcp_tools"], 29)
        self.assertEqual(len(data["products"]), 12)
        self.assertGreaterEqual(len(data["voices"]), 10)
        self.assertEqual(len(data["translate_styles"]), 3)
        self.assertNotIn("sk_", raw)

        with DIRECT_OPENER.open(self._url("/api/book")) as resp:
            book = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(book["sections"], [])

    def test_pdf_parse_raw_and_base64_and_validation(self):
        pdf_bytes = _make_sample_pdf()
        req = Request(
            self._url("/api/pdf/parse"),
            data=pdf_bytes,
            headers={"Content-Type": "application/pdf", "X-Filename": "sample.pdf", "X-Persist": "0"},
            method="POST",
        )
        with DIRECT_OPENER.open(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(data["chapter_count"], 2)

        payload = json.dumps({
            "filename": "sample.pdf",
            "mode": "review",
            "data_base64": base64.b64encode(pdf_bytes).decode("ascii"),
        }).encode("utf-8")
        req2 = Request(self._url("/api/pdf/parse"), data=payload, headers={"Content-Type": "application/json"}, method="POST")
        with DIRECT_OPENER.open(req2) as resp2:
            data2 = json.loads(resp2.read().decode("utf-8"))
        self.assertEqual(data2["proposal_count"], 2)

        for path, body in [
            ("/api/ai/quiz", {"title": "E", "content": ""}),
            ("/api/ai/translate", {"title": "E", "content": ""}),
            ("/api/ai/identify", {"text": ""}),
            ("/api/ai/transliterate", {"text": ""}),
            ("/api/ai/stt", {"data_base64": ""}),
            ("/api/ai/grade-recall", {"title": "E", "content": "x", "answer": ""}),
            ("/api/ai/doc-ai/parse", {"data_base64": ""}),
        ]:
            bad = Request(self._url(path), data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
            with self.assertRaises(HTTPError) as ctx:
                DIRECT_OPENER.open(bad)
            self.assertEqual(ctx.exception.code, 400)

        chunks_req = Request(
            self._url("/api/ai/tts-chunks"),
            data=json.dumps({"text": "Sentence one. Sentence two."}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with DIRECT_OPENER.open(chunks_req) as cresp:
            cdata = json.loads(cresp.read().decode("utf-8"))
        self.assertEqual(cdata["count"], 1)

        with DIRECT_OPENER.open(self._url("/api/reviews/")) as rresp:
            rdata = json.loads(rresp.read().decode("utf-8"))
        self.assertIn("proposals", rdata)

        with self.assertRaises(HTTPError) as ctx2:
            DIRECT_OPENER.open(self._url("/../.env"))
        self.assertEqual(ctx2.exception.code, 404)


if __name__ == "__main__":
    unittest.main()
