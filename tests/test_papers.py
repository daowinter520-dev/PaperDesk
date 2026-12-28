"""论文产线的文件、网络协议、交审和批次续做；不调用真实智能体。"""

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.request import Request

from kernel import paper_cli, paper_sources, papers

PDF = b"%PDF-1.4\nfixture"
FEED = b'''<feed xmlns="http://www.w3.org/2005/Atom"><entry>
<id>http://arxiv.org/abs/2401.12345v2</id><title>A Test Paper</title>
<published>2024-01-01T00:00:00Z</published><summary>Abstract</summary>
<author><name>Alice</name></author></entry></feed>'''


class PaperCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.vault = self.root / "vault"
        papers.write_json(self.home / "kernel" / "config.json", {"paper": {"vault": str(self.vault)}})

    def artifact(self, mode="read"):
        ws = self.root / "work"
        (ws / "impl").mkdir(parents=True)
        (ws / "source").mkdir()
        paper = {"id": "doi:10.1/test", "slug": "abc", "title": "Test Paper", "sha256": "sha",
                 "mode": mode, "vault": str(self.vault), "batch": "b-20261214-120000000000"}
        a = {"workspace": str(ws), "paper": paper, "history": []}
        papers.write_text(ws / "impl" / "note.md", "# 论文\n\n结果为 42。（第 1 页）\n")
        papers.write_json(ws / "source" / "pages.json", ["The result is 42.", "Limitations apply."])
        papers.write_text(ws / "source" / "fulltext.md", "## Page 1\nThe result is 42.")
        papers.write_json(ws / "impl" / "evidence.json", [{"claim": "结果为42", "page": 1, "quote": "The result is 42."}])
        return a


class Sources(PaperCase):
    def test_zotero_key_is_not_forwarded_to_file_storage(self):
        request = Request("https://api.zotero.org/users/1/items/ABC/file",
                          headers={"Zotero-API-Key": "test-key"})
        redirected = paper_sources.PublicFileRedirect().redirect_request(
            request, None, 302, "Found", {}, "https://storage.example/paper.pdf")
        self.assertFalse(any(key.lower() == "zotero-api-key" for key in redirected.headers))

    def test_bad_search_response_has_actionable_error(self):
        with self.assertRaisesRegex(ValueError, "Atom XML"):
            paper_sources.parse_feed(b"bad response")

    def test_arxiv_versions_and_doi(self):
        for value in ("2401.12345v2", "https://arxiv.org/abs/2401.12345v2", "https://arxiv.org/pdf/2401.12345v2.pdf"):
            self.assertEqual(paper_sources.arxiv_id(value), ("2401.12345", "v2"))
        self.assertEqual(paper_sources.arxiv_id("hep-th/9901001v3"), ("hep-th/9901001", "v3"))
        self.assertEqual(paper_sources.doi_id("https://doi.org/10.123/ABC"), "10.123/abc")

    def test_feed_and_actual_local_download(self):
        paper = paper_sources.parse_feed(FEED)[0]
        self.assertEqual((paper["authors"], paper["version"]), (["Alice"], "v2"))
        pdf = self.root / "input.pdf"
        pdf.write_bytes(PDF)
        paper = paper_sources.resolve(str(pdf), self.root / "download")
        self.assertEqual(Path(paper["pdf"]).read_bytes(), PDF)
        self.assertTrue(paper["id"].startswith("pdf:"))

    def test_html_is_not_counted_as_fulltext(self):
        with patch.object(paper_sources, "fetch", return_value=(b"<html>Abstract</html>", "text/html", "https://test/paper")):
            with self.assertRaisesRegex(ValueError, "PDF"):
                paper_sources.resolve("https://test/paper", self.root / "download")

    def test_publisher_pdf_metadata_and_relative_link(self):
        html = b'<meta name="citation_title" content="Real title"><meta name="citation_doi" content="10.1/abc"><meta name="citation_pdf_url" content="/full.pdf">'
        with patch.object(paper_sources, "fetch", side_effect=[(html, "text/html", "https://test/article"), (PDF, "application/pdf", "https://test/full.pdf")]) as fetch:
            paper = paper_sources.resolve("https://test/article", self.root / "download")
        self.assertEqual(paper["title"], "Real title")
        self.assertEqual(fetch.call_args.args[0], "https://test/full.pdf")


class EvidenceAndWorkflow(PaperCase):
    def test_math_is_normalized_for_obsidian_before_review(self):
        a = self.artifact()
        root = Path(a["workspace"]) / "impl"
        papers.write_text(root / "note.md", r"公式 \(x\)；\[y=1\]；代码 `\(literal\)`")
        a["history"] = [{"role": "implementer", "ok": True, "result": {"handoff": "review"}}]
        self.assertIn("kernel", papers.next_step(None, a))
        self.assertEqual((root / "note.md").read_text(encoding="utf-8"), r"公式 $x$；$$y=1$$；代码 `\(literal\)`")
    def test_interrupted_first_call_resumes_existing_session(self):
        a = self.artifact()
        a["calls"] = [{"role": "implementer", "step": "paper-read", "outcome": "quota",
                       "session": "saved-session", "state_dir": "/saved-state"}]
        nxt = papers.next_step(None, a)["next"]
        self.assertEqual(nxt["_resume"], {"session": "saved-session", "state_dir": "/saved-state"})
        self.assertEqual(nxt["step"], "paper-read")

    def test_valid_evidence_and_wrong_page_or_quote(self):
        a = self.artifact()
        root = Path(a["workspace"]) / "impl"
        self.assertEqual(papers.validate_artifact(a, root), "")
        for page, quote in ((2, "The result is 42."), (0, "42"), (1, "invented"), (1, " ")):
            papers.write_json(root / "evidence.json", [{"claim": "test", "page": page, "quote": quote}])
            self.assertTrue(papers.validate_artifact(a, root))

    def test_missing_image_is_rejected(self):
        a = self.artifact()
        root = Path(a["workspace"]) / "impl"
        papers.write_text(root / "note.md", "![figure](assets/missing.png)")
        self.assertIn("图片", papers.validate_artifact(a, root))

    def test_read_handoff_review_repair_and_pass(self):
        a = self.artifact()
        first = papers.next_step(None, a)
        self.assertEqual(first["next"]["role"], "implementer")
        a["history"].append({"role": "implementer", "ok": True, "result": {"handoff": "review"}})
        self.assertEqual(papers.next_step(None, a)["kernel"]["op"], "review_copy")
        a["history"].append({"kernel": "review_copy", "ok": True})
        self.assertEqual(papers.next_step(None, a)["next"]["role"], "reviewer")
        a["history"].append({"role": "reviewer", "ok": True, "result": {"verdict": "fail", "report": "数字缺少条件"}})
        repair = papers.next_step(None, a)["next"]
        self.assertTrue(repair["continue"])
        self.assertIn("数字缺少条件", repair["prompt"])
        a["history"].append({"role": "reviewer", "ok": True, "result": {"verdict": "pass"}})
        self.assertTrue(papers.next_step(None, a)["done"]["ok"])

    def test_invalid_evidence_is_returned_before_review(self):
        a = self.artifact()
        papers.write_json(Path(a["workspace"]) / "impl" / "evidence.json", [])
        a["history"] = [{"role": "implementer", "ok": True, "result": {"handoff": "review"}}]
        self.assertEqual(papers.next_step(None, a)["next"]["step"], "paper-evidence-fix")

    def test_pdf_title_is_corrected_from_reading_result(self):
        a = self.artifact()
        a["paper"].update(title="filename", title_source="filename")
        a["history"] = [{"role": "implementer", "ok": True,
                         "result": {"handoff": "review", "metadata": {"title": "Official Title", "authors": ["Alice"]}}}]
        self.assertIn("kernel", papers.next_step(None, a))
        self.assertEqual(a["paper"]["title"], "Official Title")
        self.assertEqual(a["paper"]["authors"], ["Alice"])

    def test_review_returns_are_bounded(self):
        a = self.artifact()
        a["history"] = [{"role": "reviewer", "ok": True, "result": {"verdict": "fail"}}] * 3
        self.assertFalse(papers.next_step(None, a)["done"]["ok"])

    def test_ask_evidence_only_uses_selected_papers(self):
        a = self.artifact("ask")
        root = Path(a["workspace"])
        a["paper"]["sources"] = [{"slug": "abc"}]
        papers.write_json(root / "source" / "abc" / "pages.json", ["The result is 42."])
        for name, valid in (("abc", True), ("other", False)):
            papers.write_json(root / "impl" / "evidence.json", [{"claim": "test", "page": 1,
                                                                  "quote": "The result is 42.", "paper": name}])
            self.assertEqual(not papers.validate_artifact(a, root / "impl"), valid)


class Reader(PaperCase):
    def test_canonical_sources_and_stamp(self):
        from kernel import paper_reading as reader
        p = {}
        reader.identify_stamp(p,'Some reference: arXiv:1234.45678v1\n')
        self.assertFalse(reader.links(p))
        reader.identify_stamp(p,' arXiv:2005.11401v4 [cs.CL] 12 Apr 2021\n')
        self.assertEqual(reader.links(p)['PDF 全文'],'https://arxiv.org/pdf/2005.11401v4')
        self.assertEqual(reader.links({'doi':'10.1111/ABC'})['DOI'],'https://doi.org/10.1111/abc')
        self.assertFalse(reader.links({'url':'https://host/file.pdf?token=secret','pdf_url':'file:///local'}))
        bar=reader.source_bar('# Test\n\n正文', reader.links(p))
        self.assertEqual(bar,reader.source_bar(bar, reader.links(p)))

    def test_reject_page_renders_and_tampered_images(self):
        from kernel import paper_reading as reader
        import hashlib
        a = self.artifact()
        root = Path(a['workspace'])/'impl'
        name='assets/fig2-p4-123456abcdef.png'
        papers.write_text(root/name,'fixture')
        a['figure_hashes']={name:hashlib.sha256(b'fixture').hexdigest()}
        for text in ['![整页](assets/page.png)','![[page.png]]','<img src="file.png">','![外链](https://foo/img.png)']:
            self.assertTrue(reader.check_images(a,root,text))
        text='![图 2]('+name+')'
        self.assertFalse(reader.check_images(a,root,text))
        papers.write_text(root/name,'changed')
        self.assertTrue(reader.check_images(a,root,text))


class Publication(PaperCase):
    def reading_project(self):
        project = self.root / '论文阅读'
        (project / 'articles').mkdir(parents=True)
        (project / 'reports').mkdir()
        papers.write_json(self.home / 'kernel' / 'config.json', {
            'paper': {'vault': str(self.vault), 'reading_project': str(project)}
        })
        return project

    def test_paper_is_mirrored_to_reading_project_with_source_link_and_crop(self):
        project = self.reading_project()
        a = self.artifact()
        a['paper'].update(doi='10.1234/test', figure_policy='crop')
        root = Path(a['workspace']) / 'impl'
        name = 'assets/fig1-p1-123456abcdef.png'
        image = b'cropped-original'
        papers.write_text(root / 'note.md', '# 论文\n\n![原图](assets/fig1-p1-123456abcdef.png)\n')
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(image)
        import hashlib
        a['figure_hashes'] = {name: hashlib.sha256(image).hexdigest()}

        papers.publish(self.home, a)

        articles = list((project / 'articles').glob('*/01-Test Paper.md'))
        self.assertEqual(len(articles), 1)
        mirrored = articles[0]
        text = mirrored.read_text(encoding='utf-8')
        self.assertIn('https://doi.org/10.1234/test', text)
        self.assertIn('](assets/01/fig1-p1-123456abcdef.png)', text)
        self.assertEqual((mirrored.parent / 'assets' / '01' / 'fig1-p1-123456abcdef.png').read_bytes(), image)
        self.assertEqual(a['project_note'], mirrored.relative_to(project).as_posix())

    def test_reading_project_avoids_used_daily_indices(self):
        project = self.reading_project()
        day = project / 'articles' / datetime.now().astimezone().strftime('%Y-%m-%d')
        day.mkdir()
        papers.write_text(day / '01-Existing.md', '# existing\n')
        a = self.artifact()
        a['paper']['project_index'] = 1
        note = '# 论文\n'

        first = papers._publish_project_copy(self.home, a, note, Path(a['workspace']) / 'impl', 'abc')
        a['paper'].update(slug='def', project_index=1)
        second = papers._publish_project_copy(self.home, a, note, Path(a['workspace']) / 'impl', 'def')

        self.assertTrue(first.endswith('/02-Test Paper.md'))
        self.assertTrue(second.endswith('/03-Test Paper.md'))

    def test_notes_assets_catalog_and_index_can_be_used_from_vault(self):
        a = self.artifact()
        root = Path(a["workspace"]) / "impl"
        papers.write_text(root / "note.md", "# 论文\n\n![原图](assets/figure.svg)\n")
        papers.write_text(root / "assets" / "figure.svg", '<svg xmlns="http://www.w3.org/2000/svg"/>')
        papers.publish(self.home, a)
        note = self.vault / a["paper_published"]
        self.assertIn("../assets/abc/figure.svg", note.read_text(encoding="utf-8"))
        self.assertTrue((self.vault / "assets" / "abc" / "figure.svg").is_file())
        self.assertEqual(papers.catalog(self.home)["abc"]["note"], "papers/abc.md")
        batch = {"id": a["paper"]["batch"], "title": "Test", "items": [{"paper": a["paper"], "status": "published", "note": "papers/abc.md"}]}
        papers.update_index(self.home, batch)
        self.assertIn("papers/abc.md", (self.vault / "index.md").read_text(encoding="utf-8"))
        self.assertIn(batch["id"], (self.vault / "index.md").read_text(encoding="utf-8"))
        self.assertIsNotNone(papers.duplicate(self.home, a["paper"]))
        note.unlink()
        self.assertIsNone(papers.duplicate(self.home, a["paper"]))

    def test_new_version_keeps_old_note(self):
        a = self.artifact()
        a["paper"].update(id="arxiv:2401.12345", version="v1")
        papers.publish(self.home, a)
        changed = {**a["paper"], "version": "v2", "sha256": "different"}
        self.assertIsNone(papers.duplicate(self.home, changed))
        self.assertTrue((self.vault / "papers" / "abc.md").is_file())

    def test_question_reads_published_notes_and_original_pages(self):
        a = self.artifact()
        papers.write_text(Path(a["workspace"]) / "impl" / "assets" / "figure.svg", "<svg/>")
        papers.publish(self.home, a)
        selected = papers.select_notes(self.home, "result 42", 8)
        ws = self.root / "question"
        task = {"workspace": str(ws), "paper": {"mode": "ask", "sources": selected, "vault": str(self.vault)}}
        papers.prepare(None, task)
        self.assertTrue((ws / "source" / "abc" / "note.md").is_file())
        self.assertEqual(papers.read_json(ws / "source" / "abc" / "pages.json")[0], "The result is 42.")
        self.assertTrue((ws / "source" / "assets" / "abc" / "figure.svg").is_file())


class BatchAndCLI(PaperCase):
    def test_run_batch_reports_progress_events(self):
        pdf = self.root / 'progress.pdf'
        pdf.write_bytes(PDF)
        batch = papers.new_batch(self.home, 'read', 'Progress', [{'input': str(pdf)}])
        events = []

        code, _ = papers.run_batch(self.home, batch, download_only=True, progress=events.append)

        self.assertEqual(code, 0)
        stages = [event['stage'] for event in events]
        self.assertEqual(stages[0], 'batch_started')
        self.assertIn('source_fetch', stages)
        self.assertIn('source_ready', stages)
        self.assertEqual(stages[-1], 'batch_finished')

    def test_download_failure_does_not_lose_other_papers_and_resume(self):
        good, missing = self.root / "good.pdf", self.root / "later.pdf"
        good.write_bytes(PDF)
        batch = papers.new_batch(self.home, "read", "Test", [{"input": str(missing)}, {"input": str(good)}])
        code, text = papers.run_batch(self.home, batch, download_only=True)
        self.assertEqual(code, 1)
        self.assertEqual(batch["items"][1]["status"], "downloaded")
        missing.write_bytes(PDF + b"other")
        code, text = papers.run_batch(self.home, batch, download_only=True, resume=True)
        self.assertEqual(code, 0)
        self.assertTrue(all(i["status"] == "downloaded" for i in batch["items"]))
        saved = papers.read_json(papers.batch_file(self.home, batch["id"]))
        self.assertTrue(Path(saved["items"][0]["paper"]["pdf"]).is_file())

    def test_duplicate_reuses_previous_note(self):
        a = self.artifact()
        papers.publish(self.home, a)
        paper = dict(a["paper"])
        pdf = self.root / "saved.pdf"
        pdf.write_bytes(PDF)
        paper["pdf"] = str(pdf)
        batch = papers.new_batch(self.home, "read", "Test", [{"input": str(pdf), "paper": paper}])
        code, _ = papers.run_batch(self.home, batch, download_only=True)
        self.assertEqual(code, 0)
        self.assertEqual(batch["items"][0]["status"], "duplicate")
        self.assertEqual(batch["items"][0]["note"], "papers/abc.md")

    def test_real_cli_subprocess_collects_pdf_and_reports_status(self):
        pdf = self.root / "input.pdf"
        pdf.write_bytes(PDF)
        command = [sys.executable, "-X", "utf8", str(Path(__file__).resolve().parents[1] / "bin" / "sia"), "--home", str(self.home), "paper"]
        done = subprocess.run([*command, "read", str(pdf), "--download-only"], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("downloaded", done.stdout)
        status = subprocess.run([*command, "status"], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("input", status.stdout)

    def test_init_preserves_existing_kernel_configuration(self):
        path = self.home / "kernel" / "config.json"
        papers.write_json(path, {"limits": {"per_attempt_usd": 5}})
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(paper_cli.main(["--home", str(self.home), "paper", "init", "--vault", str(self.vault)]), 0)
        self.assertEqual(papers.read_json(path)["limits"], {"per_attempt_usd": 5})

    def test_empty_zotero_collection_requires_configuration(self):
        args = paper_cli.parser().parse_args(["--home", str(self.home), "paper", "read", "--collection", "test"])
        with self.assertRaisesRegex(ValueError, "Zotero"):
            paper_cli.execute(args)

    def test_batch_name_cannot_escape_store(self):
        with self.assertRaises(ValueError):
            papers.batch_file(self.home, "../other")


class ZoteroProtocol(PaperCase):
    def setUp(self):
        super().setUp()
        self.requests = []
        self.items = {}
        self.uploaded = b""
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, value, status=200):
                data = value if isinstance(value, bytes) else json.dumps(value).encode()
                self.send_response(status)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                outer.requests.append(("GET", self.path))
                path = self.path.split("?")[0]
                if path.endswith("/collections"):
                    self.respond([{"key": "COLL", "data": {"name": "Test"}}])
                elif path.endswith("/items/top"):
                    self.respond([])
                elif path.endswith("/items/PARENT"):
                    self.respond({"key": "PARENT", "version": 1, "data": {"collections": ["COLL"]}})
                elif path.endswith("/children"):
                    self.respond([])
                else:
                    self.respond({}, 404)

            def do_POST(self):
                data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.requests.append(("POST", self.path))
                if self.path.endswith("/items"):
                    item = json.loads(data)[0]
                    key = "ATTACH" if item["itemType"] == "attachment" else "PARENT"
                    outer.items[key] = item
                    self.respond({"successful": {"0": {"key": key}}, "failed": {}})
                elif self.path.endswith("/file"):
                    if data.startswith(b"upload="):
                        self.respond(b"", 204)
                    else:
                        self.respond({"url": outer.base + "/storage", "prefix": "PREFIX", "suffix": "SUFFIX",
                                      "contentType": "multipart/form-data; boundary=test", "uploadKey": "UPLOAD"})
                elif self.path == "/storage":
                    outer.uploaded = data
                    self.respond(b"", 201)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.client = paper_sources.Zotero({"user_id": "123", "base_url": self.base})

    def test_full_pdf_upload_is_authorized_uploaded_and_registered(self):
        pdf = self.root / "paper.pdf"
        pdf.write_bytes(PDF)
        paper = {"title": "Test", "authors": ["Alice"], "pdf": str(pdf)}
        checkpoints = []
        key = self.client.ingest(paper, "Test", lambda: checkpoints.append(dict(paper)))
        self.assertEqual(key, "PARENT")
        self.assertEqual(self.uploaded, b"PREFIX" + PDF + b"SUFFIX")
        self.assertEqual(paper["zotero_attachment"], "ATTACH")
        self.assertEqual(len(checkpoints), 2)
        self.assertEqual(sum(path.endswith("/file") for method, path in self.requests if method == "POST"), 2)
        self.assertEqual(self.items["PARENT"]["collections"], ["COLL"])

    def test_upload_failure_remembers_created_items_for_retry(self):
        pdf = self.root / "paper.pdf"
        pdf.write_bytes(PDF)
        paper = {"title": "Test", "pdf": str(pdf)}
        real = paper_sources.fetch

        def fail_storage(url, *args, **kwargs):
            if url.endswith("/storage"):
                raise OSError("storage unavailable")
            return real(url, *args, **kwargs)

        with patch.object(paper_sources, "fetch", side_effect=fail_storage):
            with self.assertRaises(OSError):
                self.client.ingest(paper, "Test", lambda: None)
        self.assertEqual(paper["zotero_attachment"], "ATTACH")
        self.client.ingest(paper, "Test", lambda: None)
        self.assertEqual(sum(path.endswith("/items") for method, path in self.requests if method == "POST"), 2)


if __name__ == "__main__":
    unittest.main()
