"""Line 包：装上一条外来的 Line，放进每次项目 Run 的现场（ADR-0030）。"""

import json
import os
import shutil
import sys
from pathlib import Path

from kernel import projects, supervisor, workflow_host
from tests.linux_pretend import pretend_linux
from tests.test_kernel_skeleton import REPO
from tests.test_parallel import impl_writes
from tests.test_projects import Case as ProjectCase

# 认 Line 的 SIA：把真的种子编排方案包一层，带回 line；{extra} 里再加别的。
AWARE = """
import contextlib, io, json, os, runpy, sys
given = json.load(sys.stdin)
line = given.pop("line", None)
for h in given["history"]:
    h.pop("station", None)
out = io.StringIO()
sys.stdin = io.StringIO(json.dumps(given))
with contextlib.redirect_stdout(out):
    try:
        runpy.run_module("sia.real_orchestrate", run_name="__main__")
    except SystemExit:
        pass
step = json.loads(out.getvalue().strip().splitlines()[-1])
if line:
    step["line"] = line["name"]
    if "next" in step:
        step["next"]["station"] = {station!r}
        step["next"]["prompt"] += " 工具：" + ",".join(sorted(os.listdir(line["dir"])))
print(json.dumps(step, ensure_ascii=False))
"""


class Case(ProjectCase):
    def package(self, files=None, name="pages") -> Path:
        src = self.home.path / "package"
        shutil.rmtree(src, ignore_errors=True)
        for rel, text in {"definition.json": json.dumps({"name": name}), **(files or {})}.items():
            f = src / "line" / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
        return src

    def install(self, src):
        return self.home.sia("line", "install", str(src))

    def config(self, **extra):
        f = self.home.kernel / "config.json"
        f.write_text(json.dumps({**json.loads(f.read_text()), **extra}, ensure_ascii=False))


class Installing(Case):
    def test_install_again_and_back(self):
        self.home.setup({}, parallel=1)
        r = self.install(self.package({"tools/a.sh": "1"}))
        self.assertIn("Line pages 第 1 份", r.stdout, r.stderr)
        self.assertIn("没有重装", self.install(self.package({"tools/a.sh": "1"})).stdout)
        tool = self.package({"tools/a.sh": "1"}) / "line/tools/a.sh"
        os.chmod(tool, 0o755)
        self.assertIn("第 2 份", self.install(tool.parents[2]).stdout, "能不能执行也算内容")
        self.assertIn("第 3 份", self.install(self.package({"tools/a.sh": "2"})).stdout)
        self.assertIn("pages：第 3 份", self.home.sia("line", "list").stdout)
        self.assertIn("回到第 2 份", self.home.sia("line", "back", "pages").stdout)
        self.assertIn("第 3 份", self.install(self.package({"tools/a.sh": "2"})).stdout, "退回过的再装，用原来那一份")
        for n in (2, 1):
            self.assertIn(f"回到第 {n} 份", self.home.sia("line", "back", "pages").stdout)
        self.assertEqual(self.home.sia("line", "back", "pages").returncode, 2)
        self.assertEqual(self.home.sia("line", "back", "../pages").returncode, 2)
        files = projects.line_files(supervisor.Kernel(self.home.path), "pages", 2)
        self.assertTrue(os.access(files / "tools/a.sh", os.X_OK))

    def test_what_is_refused_leaves_nothing(self):
        self.home.setup({}, parallel=1)
        linked = self.package()
        (linked / "line" / "x").symlink_to("/etc/passwd")
        self.assert_refused(linked)
        self.assert_refused(self.package({"big": "x" * (5 * 1024 * 1024)}))
        for name in ("Pages", "../x", "", "a" * 41, 3, None):
            self.assert_refused(self.package(name=name))
        self.assert_refused(self.package({"definition.json": "[]"}))
        self.assert_refused(self.home.path / "nothing")
        whole = self.package()
        (whole / "line").rename(whole / "real")
        (whole / "line").symlink_to(whole / "real")
        self.assert_refused(whole)

    def assert_refused(self, src):
        r = self.install(src)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("没有装", r.stdout)
        root = self.home.kernel / "lines"
        self.assertEqual([x.name for x in root.glob("*")] if root.exists() else [], [x for x in (".lock",) if root.exists()])


class Running(Case):
    def setUp(self):
        super().setUp()
        pretend_linux(self)

    def sia_code(self, station="draw") -> Path:
        code = self.home.path / "code" / "sia"
        shutil.copytree(REPO / "sia", code, ignore=shutil.ignore_patterns("__pycache__"))
        (code / "orchestrate.py").rename(code / "real_orchestrate.py")
        (code / "orchestrate.py").write_text(AWARE.replace("{station!r}", repr(station)))
        return code

    def go(self, implementer=None, code=None, line="pages", check="sh ../line/tools/check.sh"):
        self.home.setup({1: implementer or impl_writes({"app.txt": "hi\n"})}, parallel=1, code_dir=code)
        self.install(self.package({"tools/check.sh": "test -f app.txt"}))
        self.seed({"README.md": "前台\n"})
        self.register(check=check)
        self.config(**({"line": line} if line else {}))
        self.file_for()
        r = self.home.sia("serve", "--until-idle", timeout=300)
        self.assertNotIn("Traceback", r.stdout + r.stderr)

    def test_the_line_is_in_place_and_the_check_may_use_it(self):
        self.go(code=self.sia_code())
        (a,) = self.home.attempts()
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertEqual(a["line"], {"name": "pages", "number": 1})
        self.assertTrue((Path(a["workspace"]) / "line" / "definition.json").is_file())
        calls = self.home.events("call_started")
        self.assertTrue(calls and all(e["station"] == "draw" for e in calls))
        self.assertTrue(all("definition.json,tools" in c["prompt"] for c in self.home.calls()), "实例看到的目录")
        self.assertTrue(all(h["station"] == "draw" for h in a["history"] if "role" in h and "kernel" not in h))
        self.assertEqual(self.home.events("project_started")[0]["line"], a["line"])

    def test_a_sia_that_does_not_know_lines_fails_the_run(self):
        self.go()
        (a,) = self.home.attempts()
        self.assertEqual(a["status"], "failed")
        self.assertIn("没有带回它", a["reason"])
        self.assertEqual(a["calls"], [])

    def test_handed_back_work_still_has_it(self):
        wrong = {**impl_writes({"other.txt": "x\n"}), "when_prompt": {"内核说明：检查没过": {"turns": [
            {"write_files": {"app.txt": "x\n"}, "commit": "补上", "result": {"handoff": "review"}},
            {"result": {"done": "做完了"}}]}}}
        self.go(wrong, code=self.sia_code())
        (a,) = self.home.attempts()
        self.assertEqual((a["status"], a["merge_rounds"]), ("succeeded", 1), a["reason"])
        self.assertTrue((Path(a["workspace"]) / "line" / "tools" / "check.sh").is_file())

    def test_an_odd_station_is_dropped(self):
        self.go(code=self.sia_code(station="../X"))
        (a,) = self.home.attempts()
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertFalse(any("station" in e for e in self.home.events("call_started")))

    def test_a_new_package_does_not_change_a_run_already_under_way(self):
        package = self.home.path / "package"
        self.go({"run": [[sys.executable, "-c", "pass"]], **impl_writes({"app.txt": "hi\n"})}, code=self.sia_code())
        (a,) = self.home.attempts()
        k = supervisor.Kernel(self.home.path)
        (package / "line" / "tools" / "new.sh").write_text("x")
        self.assertIn("第 2 份", self.install(package).stdout)
        ws = self.home.path / "again"
        ws.mkdir()
        projects.put_line(k, a, ws)
        self.assertEqual(sorted(x.name for x in (ws / "line" / "tools").iterdir()), ["check.sh"])

    def test_written_but_not_installed_is_not_dispatched(self):
        for line, said in (("other", "还没装"), ("../x", "要写一条 Line 的名字")):
            with self.subTest(line):
                self.setUp()
                self.go(line=line)
                self.assertEqual(self.home.attempts(), [])
                self.assertIn(said, self.home.sia("status").stdout)

    def test_without_a_line_nothing_changes(self):
        self.go(line=None, check="test -f app.txt")
        (a,) = self.home.attempts()
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertNotIn("line", a)
        self.assertFalse((Path(a["workspace"]) / "line").exists())
        self.assertNotIn("line", workflow_host.orchestrator_input(a))
        self.assertFalse(any("station" in e or "line" in e for e in self.home.events()
                             if e["event"] != "line_installed"))
        out = workflow_host.sanitize_next(a, {"role": "implementer", "prompt": "x", "station": "draw"})
        self.assertEqual(sorted(out), ["prompt", "role", "step"])

    def test_sia_itself_does_not_use_it(self):
        self.home.setup({1: impl_writes({"sia/x.py": "X = 1\n"})}, parallel=1)
        self.install(self.package())
        self.config(line="pages")
        self.home.file_and_approve(title="SIA 自己的一项", body="验收条件：有 sia/x.py。")
        r = self.home.sia("serve", "--until-idle", timeout=300)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertEqual(self.home.store().current(), 2, self.home.attempts()[0]["reason"])
        self.assertNotIn("line", self.home.attempts()[0])


if __name__ == "__main__":
    import unittest
    unittest.main()
