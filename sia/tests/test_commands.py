"""SIA 自己的命令的入口（sia/commands.py）的检查。

像内核那样运行入口：一个独立的 Python 进程，从标准输入读 JSON，看标准输出和退出码。
内核替换版本之前会在沙箱里运行这里的检查，所以入口坏了的候选版本换不上。
"""

import json
import subprocess
import sys
import unittest
from pathlib import Path

TOP = Path(__file__).resolve().parent.parent.parent

VERSIONS = [{"version": 1, "installed_at": "2026-01-01T00:00:00+08:00", "summary": "种子版本",
             "cost_usd": "0", "current": True}]


def run_entry(*argv):
    message = {"protocol": 1, "argv": list(argv), "data": {"versions": VERSIONS}}
    return subprocess.run([sys.executable, "-I", "-c",
                           "import runpy, sys; sys.path.insert(0, sys.argv[1]); "
                           "runpy.run_module('sia.commands', run_name='__main__')", str(TOP)],
                          input=json.dumps(message, ensure_ascii=False), capture_output=True,
                          text=True, timeout=60)


class Entry(unittest.TestCase):
    def test_unknown_command_is_explained_plainly_and_exits_nonzero(self):
        r = run_entry("不存在的命令", "参数")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("没有“不存在的命令”这个命令", r.stdout)
        self.assertIn("sia --help", r.stdout)
        self.assertEqual(r.stderr, "")

    def test_every_registered_command_runs_and_exits_cleanly(self):
        from sia import commands
        for name in commands.COMMANDS:
            with self.subTest(command=name):
                r = run_entry(name)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(r.stderr, "")


if __name__ == "__main__":
    unittest.main()
