"""“走过去再走回来”的检查（ADR-0023 第 6 条；kernel/roundtrip_check.py）。假智能体、假 GitHub，不花钱。

一条命令重跑：python3 -m unittest tests.test_roundtrip_check -v
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from kernel import roundtrip_check

REPO = Path(__file__).resolve().parent.parent

# 一份“状态写法不一样”的新 Kernel：自己读写都正常，但它存的尝试状态外面多包了一层，旧 Kernel 读不懂。
# 做法是包住真的 Kernel：进来先拆包，出去再包上。不依赖 Kernel 内部怎么写，只依赖状态文件放在哪。
WRAPPER = '''#!/usr/bin/env python3
import json, pathlib, subprocess, sys
home = pathlib.Path(sys.argv[sys.argv.index("--home") + 1])
attempts = home / "kernel" / "state" / "attempts"
for f in attempts.glob("*.json"):
    data = json.loads(f.read_text())
    if "v2" in data:
        f.write_text(json.dumps(data["v2"]))
code = subprocess.run([sys.executable, {real!r}, *sys.argv[1:]]).returncode
for f in attempts.glob("*.json"):
    f.write_text(json.dumps({{"v2": json.loads(f.read_text())}}))
sys.exit(code)
'''


class RoundTrip(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-rt-")))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_a_kernel_round_trips_with_itself_from_the_command_line(self):
        r = subprocess.run([sys.executable, "-m", "kernel.roundtrip_check", "--old", str(REPO), "--new", str(REPO)],
                           capture_output=True, text=True, cwd=REPO, timeout=900)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("通过", r.stdout)

    def test_a_new_kernel_whose_state_the_old_one_cannot_read_is_caught_on_the_way_back(self):
        new = self.tmp / "new"
        (new / "bin").mkdir(parents=True)
        (new / "bin" / "sia").write_text(WRAPPER.format(real=str(REPO / "bin" / "sia")))
        problems = roundtrip_check.check(REPO, new)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("第 3 步", problems[0])
        self.assertIn("回到旧 Kernel", problems[0])

    def test_a_different_state_format_is_reported(self):
        new = self.tmp / "new"
        shutil.copytree(REPO / "kernel", new / "kernel", ignore=shutil.ignore_patterns("__pycache__", "vendor"))
        shutil.copytree(REPO / "bin", new / "bin")
        f = new / "kernel" / "kernels.py"
        text = f.read_text()
        self.assertIn("\nSTATE_FORMAT = 1\n", text)
        f.write_text(text.replace("\nSTATE_FORMAT = 1\n", "\nSTATE_FORMAT = 2\n"))
        (new / "bin" / "sia").write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(7)\n")
        problems = roundtrip_check.check(REPO, new)
        self.assertIn("状态格式不同", problems[0])
        self.assertIn("第 2 步", problems[1])

    def test_something_that_is_not_a_kernel_is_refused(self):
        self.assertIn("不像一份 Kernel", roundtrip_check.check(REPO, self.tmp)[0])


if __name__ == "__main__":
    unittest.main()
