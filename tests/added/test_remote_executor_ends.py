"""远程检查的执行程序：不管怎么结束都有一行 JSON；收 tar 的时候也看心跳；沙箱程序不许乱指（#662）。"""

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from kernel import candidate_checks

FAKE_BWRAP = f"""#!{sys.executable}
import os, sys
argv = sys.argv[1:]
os.chdir(argv[argv.index("--chdir") + 1])
rest = argv[argv.index("--") + 1:]
os.execvp(rest[0], rest)
"""


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "root"
        self.root.mkdir(mode=0o700)
        self.bwrap = self.tmp / "bwrap"
        self.bwrap.write_text(FAKE_BWRAP)
        self.bwrap.chmod(0o755)
        self.tar = b"\0" * 1024  # 空的 tar

    def start(self, first: bytes | dict):
        p = subprocess.Popen([sys.executable, "-I", "-c", candidate_checks.EXECUTOR_SOURCE], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(p.communicate)
        self.addCleanup(p.kill)
        p.stdin.write(first if isinstance(first, bytes) else json.dumps(first).encode() + b"\n")
        p.stdin.flush()
        return p

    def req(self, **extra):
        return {"command": ["sleep", "30"], "root": str(self.root), "read": [], "size": len(self.tar), "minutes": 1,
                "tree_mb": 5, "disk_mb": 50, "bwrap": str(self.bwrap), **extra}

    def ended(self, p, outcome: str, within: float = 8):
        began = time.monotonic()
        out = p.stdout.read()
        p.wait(timeout=10)
        self.assertLess(time.monotonic() - began, within)
        (line,) = out.decode().splitlines()
        res = json.loads(line)
        self.assertEqual(res["outcome"], outcome, res)
        self.assertEqual([x for x in os.listdir(self.root) if x.startswith("rc-")], [])
        return res

    def running(self, p):
        p.stdin.write(self.tar)
        p.stdin.flush()
        for _ in range(100):
            time.sleep(0.05)
            if any(x.startswith("rc-") for x in os.listdir(self.root)):
                return time.sleep(0.5)
        self.fail("没有跑起来")


class Ends(Case):
    def test_bad_request_lines(self):
        for first in (b"not json\n", b"{}\n", b"[]\n", b"7\n", b"x" * 1_100_000):
            p = self.start(first)
            self.ended(p, "env")

    def test_the_lock_is_a_link(self):
        (self.root / ".lock").symlink_to(self.tmp / "elsewhere")
        p = self.start(self.req())
        p.stdin.write(self.tar)
        p.stdin.flush()
        self.ended(p, "env")
        self.assertFalse((self.tmp / "elsewhere").exists())

    def test_signals(self):
        for sig in (signal.SIGTERM, signal.SIGHUP):
            p = self.start(self.req())
            self.running(p)
            p.send_signal(sig)
            self.assertIn("signal", self.ended(p, "lost")["reason"])

    def test_silence_or_the_end_while_the_tree_is_coming(self):
        p = self.start(self.req(beat_seconds=1, size=5000))
        p.stdin.write(b"abc")
        p.stdin.flush()
        self.ended(p, "lost")
        p = self.start(self.req(size=5000))
        p.stdin.close()
        self.ended(p, "lost")
        p.stdin = None

    def test_it_waits_for_the_lock_but_not_for_ever(self):
        first = self.start(self.req(command=["sleep", "2"]))
        self.running(first)
        second = self.start(self.req(command=["true"], lock_seconds=20))
        second.stdin.write(self.tar)
        second.stdin.flush()
        third = self.start(self.req(lock_seconds=0.3))
        third.stdin.write(self.tar)
        third.stdin.flush()
        self.assertIn("locked", json.loads(third.stdout.read())["reason"])
        self.ended(first, "exit")
        self.assertEqual(self.ended(second, "exit")["code"], 0)

    def test_the_sandbox_program_cannot_be_just_anything(self):
        shutil.copy(self.bwrap, self.tmp / "sh")
        for path in ("/bin/sh", str(self.tmp / "sh"), "bwrap", "./bwrap", str(self.tmp / "no" / "bwrap")):
            self.assertIn("bwrap", self.ended(self.start(self.req(bwrap=path)), "env")["reason"])

    def test_a_sandbox_that_cannot_start_is_not_a_failed_check(self):
        self.bwrap.write_text("#!/bin/sh\necho bwrap: No permissions >&2\nexit 1\n")
        p = self.start(self.req())
        p.stdin.write(self.tar)
        p.stdin.flush()
        self.assertIn("No permissions", self.ended(p, "env")["reason"])


class Binds(unittest.TestCase):
    def test_only_part_of_etc(self):
        args = candidate_checks.bwrap_args("/usr/bin/bwrap", "/r/rc-1", [], ["true"])
        self.assertNotIn("/etc", args)
        self.assertIn("/etc/passwd", args)
        self.assertIn("--cap-drop", args)


if __name__ == "__main__":
    unittest.main()
