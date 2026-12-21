"""远程检查那头的执行程序（kernel/candidate_checks.py 的 EXECUTOR_SOURCE），用假 bwrap 在本机跑。"""

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

from kernel import candidate_checks

FAKE_BWRAP = """#!%s
import os, sys
argv = sys.argv[1:]
os.chdir(argv[argv.index("--chdir") + 1])
rest = argv[argv.index("--") + 1:]
os.execvp(rest[0], rest)
""" % sys.executable


def make_tar(members):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, kind, data, mode in members:
            info = tarfile.TarInfo(name)
            info.mode = mode
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                tf.addfile(info)
            elif kind == "link":
                info.type = tarfile.SYMTYPE
                info.linkname = data
                tf.addfile(info)
            else:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def reg(name, data=b"x", mode=0o644):
    return (name, "reg", data, mode)


class ExecutorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "root"
        self.root.mkdir(mode=0o700)
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        self.bwrap = self.tmp / "bwrap"
        self.bwrap.write_text(FAKE_BWRAP)
        self.bwrap.chmod(0o755)

    def request(self, tar, command, **extra):
        req = {"command": command, "root": str(self.root), "read": [], "size": len(tar), "minutes": 1,
            "tree_mb": 5, "disk_mb": 50, "bwrap": str(self.bwrap)}
        req.update(extra)
        return req

    def start(self, req, tar):
        p = subprocess.Popen([sys.executable, "-I", "-c", candidate_checks.EXECUTOR_SOURCE], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(p.kill)
        p.stdin.write(json.dumps(req).encode() + b"\n" + tar)
        p.stdin.flush()
        return p

    def collect(self, p):
        out = p.stdout.read()
        p.wait(timeout=20)
        return json.loads(out.decode())

    def run_it(self, members, command, **extra):
        tar = make_tar(members)
        p = self.start(self.request(tar, command, **extra), tar)
        res = self.collect(p)
        p.stdin.close()
        return res

    def assert_clean(self):
        self.assertEqual([n for n in os.listdir(self.root) if n.startswith("rc-")], [])


class RunOutcomes(ExecutorCase):
    def test_pass(self):
        res = self.run_it([reg("a.txt", b"hi")], ["sh", "-c", "cat a.txt\necho done"])
        self.assertEqual((res["outcome"], res["code"]), ("exit", 0))
        self.assertIn("hidone", res["head"].replace("\n", ""))
        self.assert_clean()

    def test_fail_exit_code(self):
        res = self.run_it([reg("a.txt")], ["sh", "-c", "exit 3"])
        self.assertEqual((res["outcome"], res["code"]), ("exit", 3))
        self.assert_clean()

    def test_time_limit(self):
        res = self.run_it([reg("a.txt")], ["sleep", "30"], minutes=0.03)
        self.assertEqual(res["outcome"], "timeout")
        self.assert_clean()

    def test_log_head_and_tail_are_cut(self):
        script = "head -c 100000 /dev/zero | tr '\\0' a\nprintf END"
        res = self.run_it([reg("a.txt")], ["sh", "-c", script])
        self.assertEqual(len(res["head"]), 16 * 1024)
        self.assertEqual(len(res["tail"]), 48 * 1024)
        self.assertEqual(res["cut"], 100003 - 64 * 1024)
        self.assertTrue(res["tail"].endswith("END"))

    def test_disk_over_limit(self):
        script = "head -c 3000000 /dev/zero > big\nsleep 30"
        res = self.run_it([reg("a.txt")], ["sh", "-c", script], disk_mb=1)
        self.assertEqual(res["outcome"], "disk")
        self.assert_clean()

    def test_not_enough_free_space(self):
        res = self.run_it([reg("a.txt")], ["true"], disk_mb=10 ** 9)
        self.assertEqual(res["outcome"], "env")

    def test_no_bwrap(self):
        res = self.run_it([reg("a.txt")], ["true"], bwrap=str(self.tmp / "missing"))
        self.assertEqual(res["outcome"], "env")
        self.assertIn("bwrap", res["reason"])

    def test_old_rc_dirs_are_removed_and_lock_is_held(self):
        old = self.root / "rc-old"
        (old / "sub").mkdir(parents=True)
        (old / "sub").chmod(0o555)
        tar1 = make_tar([reg("a.txt")])
        first = self.start(self.request(tar1, ["sleep", "30"]), tar1)
        for _ in range(100):
            time.sleep(0.1)
            if not old.exists() and any(n.startswith("rc-") for n in os.listdir(self.root)):
                break
        self.assertFalse(old.exists())
        tar = make_tar([reg("a.txt")])
        second = self.start(self.request(tar, ["true"]), tar)
        self.assertEqual(self.collect(second)["outcome"], "env")
        first.stdin.close()
        self.collect(first)


class KillPaths(ExecutorCase):
    def sleeper(self, **extra):
        tar = make_tar([reg("a.txt")])
        script = "echo $$ > pid\nsleep 60"
        return self.start(self.request(tar, ["sh", "-c", script], **extra), tar)

    def wait_pid(self):
        for _ in range(100):
            time.sleep(0.1)
            for rc in self.root.glob("rc-*"):
                if (rc / "pid").exists() and (rc / "pid").read_text().strip():
                    return int((rc / "pid").read_text())
        self.fail("command did not start")

    def alive(self, pid):
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    def test_stdin_closed_kills_everything_within_5_seconds(self):
        p = self.sleeper()
        pid = self.wait_pid()
        started = time.time()
        p.stdin.close()
        res = self.collect(p)
        self.assertEqual(res["outcome"], "lost")
        self.assertLess(time.time() - started, 5)
        self.assertFalse(self.alive(pid))
        self.assert_clean()

    def test_missing_heartbeat_kills_everything(self):
        p = self.sleeper(beat_seconds=1)
        pid = self.wait_pid()
        res = self.collect(p)
        self.assertEqual(res["outcome"], "lost")
        self.assertFalse(self.alive(pid))
        self.assert_clean()

    def test_heartbeat_keeps_it_alive(self):
        tar = make_tar([reg("a.txt")])
        p = self.start(self.request(tar, ["sh", "-c", "sleep 2"], beat_seconds=1.5), tar)
        for _ in range(5):
            time.sleep(0.5)
            p.stdin.write(b"x")
            p.stdin.flush()
        self.assertEqual(self.collect(p)["outcome"], "exit")
        p.stdin.close()


class RootChecks(ExecutorCase):
    def test_root_is_a_link(self):
        link = self.tmp / "link"
        link.symlink_to(self.root)
        res = self.run_it([reg("a.txt")], ["true"], root=str(link))
        self.assertEqual(res["outcome"], "env")

    def test_root_permissions_not_700(self):
        self.root.chmod(0o755)
        res = self.run_it([reg("a.txt")], ["true"])
        self.assertEqual(res["outcome"], "env")
        self.assertIn("700", res["reason"])


class TarChecks(ExecutorCase):
    def refused(self, members):
        res = self.run_it(members, ["true"])
        self.assertEqual(res["outcome"], "refused", res)
        self.assert_clean()
        return res

    def test_parent_dir_path(self):
        self.refused([reg("../evil.txt")])
        self.assertFalse((self.root / "evil.txt").exists())

    def test_inner_parent_dir_path(self):
        self.refused([reg("a/../../evil.txt")])

    def test_absolute_path(self):
        target = self.outside / "abs.txt"
        self.refused([reg(str(target))])
        self.assertFalse(target.exists())

    def test_tree_too_large(self):
        res = self.run_it([reg("a.bin", b"x" * 2 * 1048576)], ["true"], tree_mb=1)
        self.assertEqual(res["outcome"], "refused")

    def test_fifo_refused(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            info = tarfile.TarInfo("fifo")
            info.type = tarfile.FIFOTYPE
            tf.addfile(info)
        tar = buf.getvalue()
        p = self.start(self.request(tar, ["true"]), tar)
        self.assertEqual(self.collect(p)["outcome"], "refused")

    def test_link_then_same_name_file_does_not_write_outside(self):
        victim = self.outside / "victim.txt"
        victim.write_text("keep")
        self.refused([("a", "link", str(victim), 0o777), reg("a", b"pwned")])
        self.assertEqual(victim.read_text(), "keep")

    def test_dot_slash_link_then_file_through_it(self):
        self.refused([("./b", "link", str(self.outside), 0o777), reg("b/outside.txt", b"pwned")])
        self.assertEqual(os.listdir(self.outside), [])

    def test_duplicate_members_refused(self):
        self.refused([reg("a.txt", b"1"), reg("./a.txt", b"2")])

    def test_link_inside_tree_is_fine(self):
        res = self.run_it([reg("a.txt", b"hi"), ("l", "link", "a.txt", 0o777)], ["cat", "l"])
        self.assertEqual((res["outcome"], res["code"], res["head"]), ("exit", 0, "hi"))


class Cleanup(ExecutorCase):
    def test_read_only_dir_in_tar_is_still_removed(self):
        members = [("d", "dir", None, 0o555), ("d/f.txt", "reg", b"x", 0o644)]
        res = self.run_it(members, ["true"])
        self.assertEqual(res["outcome"], "exit")
        self.assertEqual(res["leftover"], [])
        self.assert_clean()

    def test_command_removing_write_permission_is_still_cleaned(self):
        script = "mkdir -p x/y\necho 1 > x/y/f\nchmod 555 x/y x"
        res = self.run_it([reg("a.txt")], ["sh", "-c", script])
        self.assertEqual(res["leftover"], [])
        self.assert_clean()


class BwrapArgs(unittest.TestCase):
    def test_pure_and_confined(self):
        args = candidate_checks.bwrap_args("/usr/bin/bwrap", "/r/rc-1", ["/opt/x"], ["python3", "bin/test"])
        for flag in ("--unshare-all", "--die-with-parent", "--new-session"):
            self.assertIn(flag, args)
        self.assertEqual(args[-3:], ["--", "python3", "bin/test"])
        binds = [args[i + 1] for i, a in enumerate(args) if a == "--bind"]
        self.assertEqual(binds, ["/r/rc-1"])
        self.assertIn("/opt/x", args)
        setenv = [args[i + 1] for i, a in enumerate(args) if a == "--setenv"]
        self.assertEqual(setenv, ["PATH", "HOME", "TMPDIR", "LANG"])


if __name__ == "__main__":
    unittest.main()
