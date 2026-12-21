"""内核在基线和审查副本里跑 git 时，HOME 既不是那份副本，也不是真的主目录（工作项 #597）。

macOS 的 /usr/bin/git 是 Xcode 的转发程序，缓存写不进系统临时目录时会写到 $HOME/Library/Caches。
这里用一个一定会往 $HOME 写文件的假 git 外壳代替它，不靠这台机器上恰好会不会发生。
"""

import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from kernel import projects, workflow_host
from tests.test_review_copy_ignored import _files

SHELL = """#!/bin/sh
echo "${HOME-（没有）}" >> "%(log)s"
mkdir -p "$HOME/Library/Caches" 2>/dev/null && echo cache > "$HOME/Library/Caches/xcodebuild" 2>/dev/null
exec /usr/bin/git "$@"
"""


class GitHome(unittest.TestCase):
    def build(self, kind: str) -> tuple[Path, list[str], Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "bin").mkdir()
        log = root / "homes"
        (root / "bin" / "git").write_text(SHELL % {"log": log})
        (root / "bin" / "git").chmod(0o755)
        ws = root / "ws"
        (ws / "review").mkdir(parents=True)
        (ws / "impl").mkdir()
        (ws / "impl" / "a.py").write_text("x = 1\n")
        k = types.SimpleNamespace(kernel_dir=root / "kernel")
        a = {"id": "a-0001", "workspace": str(ws), "item": {"number": 1}, "kind": kind}
        with mock.patch.dict(workflow_host._GIT_ENV, PATH=f"{root / 'bin'}:/usr/bin:/bin"):
            workflow_host.ensure_workspace(k, a)
            copy = workflow_host.build_review_copy(k, a)
        return root, log.read_text().splitlines(), copy

    def test_nothing_git_writes_to_its_home_gets_into_the_copies(self):
        for kind in ("sia", projects.KIND):
            with self.subTest(kind):
                root, homes, copy = self.build(kind)
                self.assertEqual(_files(copy), {"a.py"})
                self.assertFalse((root / "ws" / "impl" / "Library").exists())
                self.assertFalse((copy / "Library").exists())
                self.assertTrue(homes)

    def test_every_call_gets_a_home_that_is_neither_the_copy_nor_the_real_one(self):
        real = os.path.realpath(os.path.expanduser("~"))
        for kind in ("sia", projects.KIND):
            with self.subTest(kind):
                root, homes, _ = self.build(kind)
                for home in homes:
                    self.assertTrue(os.path.isabs(home), home)  # 没给 HOME，外壳会自己去找真的主目录
                    self.assertNotIn(os.path.realpath(root), os.path.realpath(home))
                    self.assertNotEqual(os.path.realpath(home), real)


if __name__ == "__main__":
    unittest.main()
