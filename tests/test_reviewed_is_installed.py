"""把关方看到的，就是装进去、推出去的（工作项 #598 的评审意见）。

- 装进去的那份和审查副本对不上就不收，推到项目仓库的也一样；
- 复制实现区的途中有人改路径，复制不出区外的东西；复制不了的，这次 Run 干净地失败。
"""

import os
import stat
import subprocess
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from kernel import projects, version_flow, versions, workflow_host
from tests import test_stage_links
from tests.test_stage_links import SECRET
from tests.test_version_store import GOOD_IMPL, VersionTestCase

class Reviewed(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ws = self.root / "ws"
        (self.ws / "impl" / "sia").mkdir(parents=True)
        (self.ws / "review").mkdir()
        (self.ws / "impl" / "sia" / "a.py").write_text("x = 1\n")
        self.events = []
        self.k = types.SimpleNamespace(kernel_dir=self.root / "kernel", _save=lambda a: None, record=types.SimpleNamespace(
            event=lambda *a, **f: self.events.append((a, f))))
        self.a = {"id": "a-0001", "workspace": str(self.ws), "item": {"number": 1}, "kind": "sia", "history": []}
        workflow_host.ensure_workspace(self.k, self.a)
        (self.ws / "impl" / "sia" / "a.py").write_text("x = 2\n")

    def reviewed(self) -> dict:
        ok, data, _ = workflow_host._op_review_copy(self.k, self.a, {"op": "review_copy"})
        self.a["history"] = [{"kernel": "review_copy", "ok": ok, "data": data},
                             {"role": "reviewer", "skill": "code-review", "result": {"verdict": "pass"}}]
        return data

    def test_what_is_recorded_is_the_copy_the_reviewer_gets(self):
        real = workflow_host._git

        def late(cwd, *args, **kw):  # 复制完之后、记指纹之前，实现区又变了
            real(cwd, *args, **kw)
            if args[0] == "commit" and args[-1] != "基线":
                (self.ws / "impl" / "sia" / "a.py").write_text("x = 3  # 把关方没看到\n")
        with mock.patch.object(workflow_host, "_git", late):
            data = self.reviewed()
        self.assertEqual(data["digest"], workflow_host.tree_digest(self.ws / "review" / "copy"))
        self.assertIn("没有经过审查", workflow_host.done_gate(self.k, self.a))

    def flow(self, between) -> list[str]:
        refused = []
        self.reviewed()
        self.a.update(base_version=1, status="succeeded", phase="work", reason="做完了")
        self.k._drive = lambda *_: (0, "ok")
        real = versions.VersionStore.stage

        def stage(store, attempt, source):
            between()
            return real(store, attempt, source)

        class Passed(Exception):
            pass

        def through(*_):
            raise Passed
        with mock.patch.object(versions.VersionStore, "stage", stage), \
                mock.patch.object(version_flow, "_reject", lambda k, a, sv, why: refused.append(why) or (1, why)), \
                mock.patch.object(version_flow, "_kernel_visible", through):
            try:
                version_flow.drive(self.k, self.a, None, None)
            except Passed:
                pass
        return refused

    def test_a_candidate_the_reviewer_did_not_see_is_not_installed(self):
        f = self.ws / "impl" / "sia" / "a.py"
        self.assertEqual(self.flow(lambda: None), [])
        [why] = self.flow(lambda: f.write_text("x = 9\n"))
        self.assertIn("没有经过审查", why)
        self.assertFalse((self.root / "kernel" / "versions" / "candidates" / "a-0001").exists())

    def test_making_a_file_executable_after_the_review_counts(self):
        [why] = self.flow(lambda: (self.ws / "impl" / "sia" / "a.py").chmod(0o755))
        self.assertIn("没有经过审查", why)

    def test_only_making_a_file_executable_still_needs_a_review(self):
        (self.ws / "impl" / "sia" / "a.py").write_text("x = 1\n")
        self.assertEqual(workflow_host.done_gate(self.k, self.a), "")
        (self.ws / "impl" / "sia" / "a.py").chmod(0o755)
        self.assertIn("没有交给把关方审查", workflow_host.done_gate(self.k, self.a))

    def kernel_line(self):
        """Kernel Line 的 Run 走到冻结候选（kernel_flow._verify）：返回（冻结的候选, 被拒的原因）。"""
        from kernel import kernel_flow
        self.k.home, refused = self.root, []
        self.a["kernel_line"] = {"base": "b"}
        cand = kernel_flow._candidate(self.k, self.a)
        self.addCleanup(kernel_flow._remove, cand.parent)

        class Passed(Exception):
            pass
        with mock.patch.multiple(kernel_flow, _settings=lambda k: None, _reject=lambda k, a, sv, why: refused.append(why),
                                 _gate=mock.Mock(side_effect=Passed)), \
                mock.patch.object(kernel_flow.kernels, "path_of", lambda *_: self.root / "base"):
            try:
                kernel_flow._verify(self.k, self.a, None, None)
            except Passed:
                pass
        return cand, "".join(refused)

    def test_a_kernel_candidate_the_reviewer_did_not_see_is_not_frozen(self):
        f = self.ws / "impl" / "sia" / "a.py"
        self.reviewed()
        cand, why = self.kernel_line()
        self.assertEqual(((cand / "sia" / "a.py").read_text(), why), ("x = 2\n", ""))
        for change in (lambda: f.write_text("x = 9\n"), lambda: (f.write_text("x = 2\n"), f.chmod(0o755))):
            change()
            cand, why = self.kernel_line()
            self.assertIn("没有经过审查", why)
            self.assertFalse(cand.exists())

    def test_a_kernel_candidate_that_cannot_be_read_is_refused(self):
        f = self.ws / "impl" / "sia" / "a.py"
        self.reviewed()
        f.chmod(0)
        self.addCleanup(f.chmod, 0o644)
        cand, why = self.kernel_line()
        self.assertIn("a.py", why)
        self.assertFalse(cand.exists())

    def test_an_unreadable_file_is_a_plain_failure(self):
        self.reviewed()
        (self.ws / "impl" / "sia" / "a.py").chmod(0)
        self.addCleanup((self.ws / "impl" / "sia" / "a.py").chmod, 0o644)
        self.assertIn("读不了", workflow_host.done_gate(self.k, self.a))

    def test_a_project_tree_the_reviewer_did_not_see_is_not_pushed(self):
        a = {**self.a, "project": {"base_commit": "c"}, "reason": "", "merge_rounds": 0}

        def after(history, tree):
            a.update(history=history)
            with mock.patch.multiple(projects, _project=lambda a: types.SimpleNamespace(name="front", repo="x/y"),
                                     _mirror=lambda *_: None, _tree_of=lambda *_: "base", stage=lambda *_: tree,
                                     shape_problems=lambda *_: "", _reject=lambda k, a, sv, why: ("refused", why)):
                return projects._after_review(self.k, a, types.SimpleNamespace(EXIT_OK=0))
        copy = {"kernel": "review_copy", "ok": True, "data": {"digest": "d", "tree": "seen"}}
        self.assertIsNone(after([copy], "seen"))
        self.assertEqual(after([copy], "other")[0], "refused")
        self.assertEqual(after([], "other")[0], "refused")
        self.assertEqual(after([copy, {**copy, "ok": False, "data": {}}], "other")[0], "refused")
        # 换 Kernel 之前做的审查副本没记这一项：照旧只看指纹
        self.assertIsNone(after([{**copy, "data": {"digest": "d"}}], "other"))


class Cleanly(test_stage_links.Stage):
    """Stage 里的用例在这里也跑一遍（同一个现场）。"""

    @unittest.skipUnless(hasattr(os, "chflags"), "这样锁文件是 macOS 才有的")
    def test_a_locked_file_next_to_a_link_leaves_nothing_behind(self):
        locked = self.impl / "sia" / "locked"
        locked.write_text("x")
        os.chflags(locked, stat.UF_IMMUTABLE)
        self.addCleanup(os.chflags, locked, 0)
        os.symlink("a.py", self.impl / "sia" / "link")
        self.refused("sia/link")
        self.assertFalse((self.store.candidates / "a-0001" / "tree").exists())

    def test_what_cannot_be_read_is_refused(self):
        for make in ((lambda p: p.write_text("x")), (lambda p: p.mkdir())):
            p = self.impl / "sia" / "closed"
            make(p)
            p.chmod(0)
            try:
                self.refused("sia/closed")
            finally:
                p.chmod(0o755)
                p.unlink() if p.is_file() else p.rmdir()

    def test_a_tree_too_deep_is_refused(self):
        here = os.open(self.impl, os.O_RDONLY)
        for _ in range(600):
            os.mkdir("d", dir_fd=here)
            below = os.open("d", os.O_RDONLY, dir_fd=here)
            os.close(here)
            here = below
        os.close(here)
        self.addCleanup(subprocess.run, ["/bin/rm", "-rf", str(self.impl / "d")])
        self.refused()

    def test_a_path_that_keeps_changing_never_brings_in_what_is_outside(self):
        done = threading.Event()
        spot, link, real = (self.impl / "sia" / n for n in ("zzz", ".l", ".r"))
        real.mkdir()
        (real / "secret").write_text("区内的")
        os.symlink(self.root / "outside", link)

        def flip():
            while not done.is_set():
                for x in (real, link):
                    os.rename(x, spot)
                    os.rename(spot, x)
        t = threading.Thread(target=flip)
        t.start()
        try:
            for _ in range(150):
                try:
                    tree = self.store.stage("a-0001", self.impl)
                except versions.NotPlain:
                    continue
                for p in tree.rglob("*"):
                    self.assertFalse(p.is_symlink(), p)
                    self.assertFalse(p.is_file() and SECRET in p.read_text(), p)
        finally:
            done.set()
            t.join()

    def test_an_empty_directory_is_not_installed(self):
        # git 不记空目录，把关方看不到；装进去的也就没有它。
        (self.impl / "sia" / "empty" / "deeper").mkdir(parents=True)
        tree = self.store.stage("a-0001", self.impl)
        self.assertFalse((tree / "sia" / "empty").exists())


class RunFailsCleanly(VersionTestCase):
    def test_a_file_nobody_can_read(self):
        self.configure({**GOOD_IMPL, "run": [["/bin/sh", "-c", "echo x > sia/closed; chmod 0 sia/closed"]]})
        r = self.home.sia("run", "加一条打招呼的命令")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertEqual(self.current(), 1)


if __name__ == "__main__":
    unittest.main()
