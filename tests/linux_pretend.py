"""测试帮手：在不是 Linux 的机器上（和外层沙箱里），让 `sia` 当自己在 Linux 上跑（ADR-0030）。

假 bwrap 只认得 kernel/launcher.py 用的那些参数，遇到别的就失败，然后直接运行后面的命令：它什么都不隔离。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import test_kernel_skeleton, test_orchestration, test_parallel
from tests.test_kernel_skeleton import REPO

FAKE_BWRAP = """#!{python} -I
import os, sys
TAKES = {{"--ro-bind": 2, "--bind": 2, "--symlink": 2, "--proc": 1, "--dev": 1, "--tmpfs": 1, "--chdir": 1,
         "--cap-drop": 1, "--unshare-all": 0, "--die-with-parent": 0, "--new-session": 0}}
argv, where = sys.argv[1:], None
while argv[0] != "--":
    n = TAKES[argv[0]]
    if argv[0] in ("--ro-bind", "--bind"):
        assert os.path.exists(argv[1]), argv[1]
    if argv[0] == "--chdir":
        where = argv[1]
    del argv[:n + 1]
os.chdir(where)
os.execvp(argv[1], argv[1:])
"""

# 和 bin/sia 一样，只是先把系统当成 Linux、bwrap 换成假的。
ENTRY = """
import sys
from pathlib import Path
sys.path.insert(0, {repo!r})
from kernel import launcher, survivors
launcher.SYSTEM, launcher.BWRAP, survivors.PROC = "linux", {bwrap!r}, Path({proc!r})
from kernel import cli
sys.exit(cli.main(sys.argv[1:]))
"""


def pretend_linux(case: unittest.TestCase) -> Path:
    """这个测试里运行的 sia 都当自己在 Linux 上。返回放假东西的目录。"""
    tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-linux-")))
    bwrap, entry, proc = tmp / "bwrap", tmp / "entry.py", tmp / "proc"
    bwrap.write_text(FAKE_BWRAP.format(python=os.path.realpath(sys.executable)))
    bwrap.chmod(0o755)
    (proc / "self" / "ns").mkdir(parents=True)
    (proc / "self" / "ns" / "pid").symlink_to("pid:[1]")
    entry.write_text(ENTRY.format(repo=str(REPO), bwrap=str(bwrap), proc=str(proc)))
    for module in (test_kernel_skeleton, test_orchestration, test_parallel):
        patch = mock.patch.object(module, "SIA", [sys.executable, str(entry)])
        patch.start()
        case.addCleanup(patch.stop)
    return tmp
