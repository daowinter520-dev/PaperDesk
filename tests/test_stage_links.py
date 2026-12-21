"""SIA 的候选里不许有符号链接、管道之类（工作项 #598）：把关方看到的是一条链接，装进去的却会是它指向的内容。

装进版本的树和审查副本逐项一样；有链接的，这次 Run 没做成，说明是哪几条。交审前的检查也不跟着链接走。
"""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from kernel import candidate_checks, versions
from tests.test_review_copy_ignored import _tree
from tests.test_version_store import GOOD_IMPL, REVIEWER, VersionTestCase

SECRET = "别人的内容-598"


class Stage(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.impl = self.root / "impl"
        (self.impl / "sia").mkdir(parents=True)
        (self.impl / "sia" / "a.py").write_text("x = 1\n")
        (self.root / "outside").mkdir()
        (self.root / "outside" / "secret").write_text(SECRET)
        self.store = versions.VersionStore(self.root / "kernel")

    def refused(self, *names: str) -> None:
        with self.assertRaises(versions.NotPlain) as e:
            self.store.stage("a-0001", self.impl)
        for name in names:
            self.assertIn(name, str(e.exception))
        self.assertFalse((self.store.candidates / "a-0001" / "tree").exists())
        for p in self.store.dir.rglob("*"):
            self.assertFalse(p.is_file() and SECRET in p.read_text(), p)

    def test_links_are_refused_wherever_they_point(self):
        outside = self.root / "outside"
        for what, target in (("区外文件", outside / "secret"), ("区外目录", outside), ("悬空", "nowhere"),
                             ("区内相对", "a.py"), ("往上出去", "../../outside/secret"), ("自己", "link"),
                             ("系统文件", "/etc/hosts")):
            with self.subTest(what):
                link = self.impl / "sia" / "link"
                os.symlink(target, link)
                self.refused("sia/link")
                link.unlink()

    def test_a_link_in_place_of_a_directory_or_of_the_whole_area(self):
        os.symlink(self.root / "outside", self.impl / "docs")
        self.refused("docs")
        (self.impl / "docs").unlink()
        self.impl.rename(self.root / "elsewhere")
        os.symlink(self.root / "elsewhere", self.impl)
        self.refused()

    def test_pipes_are_refused_without_being_read(self):
        os.mkfifo(self.impl / "sia" / "pipe")
        self.refused("sia/pipe")

    def test_what_never_enters_a_version_does_not_matter(self):
        (self.impl / ".sia").mkdir()
        os.symlink("/etc/hosts", self.impl / ".sia" / "notes")
        os.symlink("/etc/hosts", self.impl / "sia" / "x.pyc")
        tree = self.store.stage("a-0001", self.impl)
        self.assertEqual([str(p.relative_to(tree)) for p in sorted(tree.rglob("*"))], ["sia", "sia/a.py"])

    def test_the_text_of_the_refusal_is_one_plain_line(self):
        os.symlink("a.py", self.impl / "sia" / "x\n伪造的一行")
        with self.assertRaises(versions.NotPlain) as e:
            self.store.stage("a-0001", self.impl)
        self.assertNotIn("\n", str(e.exception))

    def test_an_earlier_candidate_is_not_kept_in_its_place(self):
        tree = self.store.stage("a-0001", self.impl)
        os.symlink("a.py", self.impl / "sia" / "link")
        self.refused("sia/link")
        self.assertFalse(tree.exists())

    def test_the_candidate_is_the_review_copy_entry_for_entry(self):
        import types
        from kernel import workflow_host
        ws = self.root / "ws"
        (ws / "review").mkdir(parents=True)
        self.impl.rename(ws / "impl")
        impl = ws / "impl"
        k = types.SimpleNamespace(kernel_dir=self.root / "kernel")
        a = {"id": "a-0001", "workspace": str(ws), "item": {"number": 1}, "kind": "sia"}
        workflow_host.ensure_workspace(k, a)
        (impl / "sia" / "b.sh").write_bytes(b"#!/bin/sh\r\n")
        (impl / "sia" / "b.sh").chmod(0o755)
        (impl / ".gitignore").write_text("*.log\n")
        (impl / "x.log").write_text("x")
        copy = workflow_host.build_review_copy(k, a)
        staged = self.store.stage("a-0001", impl)
        git = ["git", "-C", str(staged)]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "-c", "core.autocrlf=false", "add", "-A", "-f"], check=True)
        sha = subprocess.run([*git, "write-tree"], check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(_tree(staged / ".git", sha), _tree(copy / ".git", "HEAD"))
        self.assertEqual(len(_tree(staged / ".git", sha)), 4)


class Run(VersionTestCase):
    def test_a_run_that_hands_in_a_link_fails_and_says_so(self):
        outside = self.home.path / "outside.txt"
        outside.write_text(SECRET)
        self.configure({**GOOD_IMPL, "run": [["/bin/ln", "-s", str(outside), "sia/link.txt"]]})
        r = self.home.sia("run", "加一条打招呼的命令")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertIn("sia/link.txt", r.stdout)
        self.assertIn("符号链接", r.stdout)
        self.assertEqual(self.current(), 1)
        self.assertIn("candidate_rejected", [e["event"] for e in self.home.events()])
        self.assertFalse((self.home.path / "kernel" / "versions" / "candidates" / "a-0001").exists())

    def test_the_checks_before_review_do_not_follow_links_either(self):
        # 交审前的检查在实现区的一份副本上跑，副本是内核（不在沙箱里）拷的：跟着链接走，就把区外的文件递进了沙箱。
        ws = self.home.path / "work" / "a-0001"
        impl = ws / "impl"
        impl.mkdir(parents=True)
        outside = self.home.path / "outside"
        outside.mkdir()
        os.symlink(outside, impl / "docs")
        a = {"id": "a-0001", "workspace": str(ws), "item": None}
        kind, why = candidate_checks.run(None, a, impl, 60, lambda: 60.0, where="precheck")
        self.assertEqual(kind, "finished")
        self.assertIn("docs", why)
        self.assertEqual(list(outside.iterdir()), [], "内核的只读文件不能经链接写到区外")
        self.assertFalse((ws.parent / "a-0001-precheck" / "impl").exists())


if __name__ == "__main__":
    unittest.main()
