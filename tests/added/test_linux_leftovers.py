"""Linux 上：认出实例留下的进程、没有钥匙串、半路停下能续做（ADR-0030）。"""

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from kernel import launcher, supervisor, survivors
from tests.linux_pretend import pretend_linux
from tests.test_version_store import GOOD_IMPL, VersionTestCase


class FakeProc(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        self.site = self.tmp / "work" / "a b"
        self.proc = self.tmp / "proc"
        self.add("self", "pid:[1]", ["/"])
        for target, name, value in ((launcher, "SYSTEM", "linux"), (survivors, "PROC", self.proc),
                                    (survivors, "CLEAR_SECONDS", 0.2)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def add(self, pid, ns, mounts):
        d = self.proc / str(pid)
        (d / "ns").mkdir(parents=True)
        (d / "ns" / "pid").symlink_to(ns)
        (d / "mountinfo").write_text("".join(
            f"1 2 8:1 / {m} rw - ext4 /dev/x rw\n" for m in (str(x).replace(" ", "\\040") for x in mounts)))
        return d

    def test_only_the_processes_of_this_site_are_found(self):
        self.add(11, "pid:[2]", ["/usr", self.site])
        self.add(12, "pid:[2]", [self.site / "impl"])
        self.add(13, "pid:[3]", [self.site.with_name("a b2")])       # 别的现场，名字开头一样
        self.add(14, "pid:[1]", [self.site])                         # 和 Kernel 同一个进程空间：不在沙箱里
        self.add("sys", "pid:[9]", [self.site])                      # 不是进程
        self.assertEqual(sorted(survivors.find(self.site)), [11, 12])
        self.assertEqual(survivors.find(self.tmp / "work" / "other"), [])

    def test_what_cannot_be_read_is_not_taken_for_one(self):
        self.add(21, "pid:[2]", [self.site])
        (self.proc / "21" / "mountinfo").unlink()
        self.add(22, "pid:[2]", [self.site])
        (self.proc / "22" / "ns" / "pid").unlink()
        self.assertEqual(survivors.find(self.site), [])
        self.assertEqual(survivors.clear(self.site), (0, 0))

    def test_they_are_killed_and_what_stays_is_reported(self):
        self.add(31, "pid:[2]", [self.site])
        with mock.patch.object(os, "kill") as kill:
            killed, left = survivors.clear(self.site)  # 假的 /proc 里它永远在
        self.assertEqual((killed, left), (1, 1))
        self.assertIn(mock.call(31, 9), kill.mock_calls)

    def test_any_place_for_the_home_will_do(self):
        self.assertEqual(survivors.blind(Path("/srv/sia")), "")


class Keychain(VersionTestCase):
    def test_there_is_none_on_linux(self):
        k = supervisor.Kernel(self.home.path)
        with mock.patch.object(launcher, "SYSTEM", "linux"):
            self.assertFalse(k.keychain)
        with mock.patch.object(launcher, "SYSTEM", "darwin"):
            self.assertTrue(k.keychain)


class StoppedHalfway(VersionTestCase):
    def test_it_goes_on_where_it_stopped(self):
        pretend_linux(self)
        self.configure({**GOOD_IMPL, "sleep": 5})
        proc = self.home.sia_background("run", "加一条打招呼的命令")
        deadline = time.monotonic() + 60
        while not self.home.fake_calls() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(self.home.sia("stop").returncode, 0)
        out, err = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 3, out + err)
        self.configure(GOOD_IMPL)
        r = self.home.sia("resume", timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.current(), 2)


if __name__ == "__main__":
    unittest.main()
