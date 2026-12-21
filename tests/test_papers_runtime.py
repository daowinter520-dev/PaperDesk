"""在 SIA 支持的平台用真正沙箱、PDF 解析器和假智能体走完论文任务。"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


def text_pdf(extra=b'') -> bytes:
    stream = b"BT /F1 12 Tf 72 720 Td (The result is 42.) Tj ET\n" + extra
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
               b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream"]
    data, offsets = b"%PDF-1.4\n", [0]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += str(i).encode() + b" 0 obj\n" + obj + b"\nendobj\n"
    start = len(data)
    data += b"xref\n0 6\n0000000000 65535 f \n"
    data += b"".join(f"{pos:010d} 00000 n \n".encode() for pos in offsets[1:])
    return data + f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode()


@unittest.skipUnless(sys.platform in ("darwin", "linux"), "SIA 智能体沙箱只支持 macOS/Linux")
class PaperRuntime(unittest.TestCase):
    def setUp(self):
        if not shutil.which("pdftotext"):
            self.skipTest("需要安装 Poppler pdftotext")
        sandbox = "/usr/bin/bwrap" if sys.platform == "linux" else "/usr/bin/sandbox-exec"
        if not os.path.isfile(sandbox):
            self.skipTest("需要 SIA 的系统沙箱")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(os.path.realpath(self.temp.name))
        self.home = self.root / "home"
        self.vault = self.root / "vault"
        self.pdf = self.root / "input.pdf"
        self.pdf.write_bytes(text_pdf())
        self.config = {"limits": {"per_attempt_usd": 5, "per_attempt_minutes": 5},
                       "paper": {"vault": str(self.vault)},
                       "agent": {"adapter": "fake", "behaviors": {
                           "implementer": {"write_files": {
                               "note.md": "# Test Paper\n\n结果是 42（第1页）。",
                               "evidence.json": json.dumps([{"claim": "结果是42", "page": 1,
                                                              "quote": "The result is 42."}])},
                               "result": {"handoff": "review"}},
                           "reviewer": {"result": {"verdict": "pass", "report": "核对原文一致"}}}}}
        self.write_config()

    def write_config(self):
        target = self.home / "kernel" / "config.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.config), encoding="utf-8")

    def cli(self, *args):
        cmd = [sys.executable, str(Path(__file__).resolve().parents[1] / "bin" / "sia"),
               "--home", str(self.home), "paper", *args]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=90)

    def test_pdf_to_reviewed_note_then_duplicate_and_question(self):
        result = self.cli("read", str(self.pdf))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(list((self.vault / "papers").glob("*.md"))), 1)
        self.assertFalse((self.home / "kernel" / "versions" / "current").exists())
        result = self.cli("read", str(self.pdf))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("duplicate", result.stdout)
        catalog = json.loads((self.home / "kernel" / "papers" / "catalog.json").read_text())
        name = next(iter(catalog))
        evidence = [{"claim": "结果是42", "page": 1, "quote": "The result is 42.", "paper": name}]
        self.config["agent"]["behaviors"]["implementer"]["write_files"]["evidence.json"] = json.dumps(evidence)
        self.write_config()
        result = self.cli("ask", "结果是多少？")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(any(p.stem.startswith("b-") is False for p in (self.vault / "topics").glob("*.md")))

    @unittest.skipUnless(shutil.which('pdftoppm'), 'requires Poppler')
    def test_only_cropped_figures_survive_review(self):
        self.pdf.write_bytes(text_pdf(b'100 540 320 98 re S\n'
                                      b'BT /F1 12 Tf 100 520 Td (Figure 1: Test diagram.) Tj ET\n'
                                      b'BT /F1 12 Tf 100 480 Td (Unrelated paragraph.) Tj ET'))
        files = self.config['agent']['behaviors']['implementer']['write_files']
        files['note.md'] += '\n\n![架构](figure:1:1)\n\n![未知](figure:1:9)\n'
        self.write_config()
        result = self.cli('read', str(self.pdf))
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        note = next((self.vault/'papers').glob('*.md')).read_text()
        self.assertIn('[本地 PDF](../originals/', note)
        self.assertIn('未知（原文第 1 页）', note)
        self.assertNotIn('figure:',note)
        self.assertEqual(note.count('!['),1)
        image, = (self.vault/'assets').rglob('*.png')
        self.assertIn(image.name,note)
        data = image.read_bytes()
        self.assertLess(int.from_bytes(data[20:24],'big'),400)
        self.assertGreater(int.from_bytes(data[16:20],'big'),940)

    def test_failed_review_never_publishes(self):
        self.config["agent"]["behaviors"]["reviewer"]["result"] = {"verdict": "fail", "report": "结论缺证据"}
        self.write_config()
        result = self.cli("read", str(self.pdf))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(list((self.vault / "papers").glob("*.md")), [])

    def test_time_limit_can_resume_the_same_paper_attempt(self):
        self.config["limits"]["per_attempt_minutes"] = 0.00000001
        self.write_config()
        result = self.cli("read", str(self.pdf))
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        path = next((self.home / "kernel" / "papers" / "batches").glob("*.json"))
        batch = json.loads(path.read_text())
        attempt = batch["items"][0]["attempt"]
        self.config["limits"]["per_attempt_minutes"] = 5
        self.write_config()
        result = self.cli("resume", batch["id"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        batch = json.loads(path.read_text())
        self.assertEqual(batch["items"][0]["attempt"], attempt)
        self.assertEqual(batch["items"][0]["status"], "published")

    def test_interrupted_agent_continues_same_session(self):
        self.config["limits"]["per_attempt_minutes"] = 0.05
        self.config["agent"]["behaviors"]["implementer"]["sleep"] = 8
        self.config["agent"]["behaviors"]["implementer"]["result"] = {}
        self.write_config()
        result = self.cli("read", str(self.pdf))
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        path = next((self.home / "kernel" / "papers" / "batches").glob("*.json"))
        batch = json.loads(path.read_text())
        attempt = batch["items"][0]["attempt"]
        state_file = self.home / "kernel" / "state" / "attempts" / (attempt + ".json")
        before = json.loads(state_file.read_text())
        self.assertTrue(before["calls"][0]["session"])
        self.config["limits"]["per_attempt_minutes"] = 5
        self.config["agent"]["behaviors"]["implementer"]["sleep"] = 0
        self.config["agent"]["behaviors"]["implementer"]["result"] = {"handoff": "review"}
        self.write_config()
        result = self.cli("resume", batch["id"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        after = json.loads(state_file.read_text())
        self.assertEqual(after["calls"][0]["session"], after["calls"][1]["session"])

    def test_saved_handoff_goes_to_review_without_another_reading_call(self):
        self.config["limits"]["per_attempt_minutes"] = 0.05
        self.config["agent"]["behaviors"]["implementer"]["sleep"] = 8
        self.write_config()
        result = self.cli("read", str(self.pdf))
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        path = next((self.home / "kernel" / "papers" / "batches").glob("*.json"))
        batch = json.loads(path.read_text())
        self.config["limits"]["per_attempt_minutes"] = 5
        self.config["agent"]["behaviors"]["implementer"]["sleep"] = 0
        self.write_config()
        result = self.cli("resume", batch["id"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        attempt = batch["items"][0]["attempt"]
        state = json.loads((self.home / "kernel" / "state" / "attempts" / (attempt + ".json")).read_text())
        self.assertEqual([c["role"] for c in state["calls"]], ["implementer", "reviewer"])

    def test_saved_review_verdict_publishes_without_another_model_call(self):
        self.config["limits"]["per_attempt_minutes"] = 0.05
        self.config["agent"]["behaviors"]["reviewer"]["sleep"] = 8
        self.write_config()
        result = self.cli("read", str(self.pdf))
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        path = next((self.home / "kernel" / "papers" / "batches").glob("*.json"))
        batch = json.loads(path.read_text())
        self.config["limits"]["per_attempt_minutes"] = 5
        self.config["agent"]["behaviors"]["reviewer"]["sleep"] = 0
        self.write_config()
        result = self.cli("resume", batch["id"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        attempt = batch["items"][0]["attempt"]
        state = json.loads((self.home / "kernel" / "state" / "attempts" / (attempt + ".json")).read_text())
        self.assertEqual([c["role"] for c in state["calls"]], ["implementer", "reviewer"])


if __name__ == "__main__":
    unittest.main()
