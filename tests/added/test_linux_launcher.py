"""Linux 的沙箱参数，和"系统当成 Linux、bwrap 换成假的"走完的一次 Run（ADR-0030）。
隔不隔得住由 test_linux_isolation.py 用真的 bwrap 查。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kernel import launcher
from kernel.limits import ConfigError
from tests.linux_pretend import pretend_linux
from tests.test_version_store import GOOD_IMPL, VersionTestCase

class Linux(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        for d in ("a/impl", "a/review", "s"):
            (self.tmp / d).mkdir(parents=True)
        for name, value in (("SYSTEM", "linux"), ("BWRAP", "/bin/sh")):
            p = mock.patch.object(launcher, name, value)
            p.start()
            self.addCleanup(p.stop)

    def inst(self, role="implementer", **kw):
        return launcher.Instance(role, self.tmp / "a", self.tmp / "s", keychain=False, **kw)

    def binds(self, argv):
        """[(只读还是可写, 外面的路径)]，按先后。"""
        out, i = [], 1
        while argv[i] != "--":
            if argv[i] in ("--ro-bind", "--bind"):
                self.assertEqual(argv[i + 1], argv[i + 2], "路径里外一样")
                out.append((argv[i], argv[i + 1]))
                i += 2
            i += 1
        return out


class Arguments(Linux):
    def test_nothing_is_shared_and_the_command_comes_last(self):
        argv = launcher.sandboxed_argv(self.inst(), ["echo", "--bind", "/", "/"])
        own = argv[:argv.index("--")]
        for flag in ("--unshare-all", "--die-with-parent", "--new-session"):
            self.assertIn(flag, own)
        self.assertEqual(own[own.index("--cap-drop") + 1], "ALL")
        self.assertEqual(own[own.index("--tmpfs") + 1], "/tmp")
        self.assertEqual(argv[argv.index("--") + 1:], ["echo", "--bind", "/", "/"])
        self.assertFalse([x for x in own if x.startswith("--share")])

    def test_only_the_own_zone_and_state_are_writable_and_come_after_the_read_only_site(self):
        for role, zone in (("implementer", "a/impl"), ("reviewer", "a/review"), (launcher.TRIAGE, "a/review"),
                           (launcher.KEEPER, "a/review"), (launcher.ORCHESTRATOR, None)):
            binds = self.binds(launcher.sandboxed_argv(self.inst(role), ["true"]))
            site = binds.index(("--ro-bind", str(self.tmp / "a")))
            writable = [p for kind, p in binds if kind == "--bind"]
            self.assertEqual(writable, [str(self.tmp / "s")] + ([str(self.tmp / zone)] if zone else []), role)
            self.assertTrue(all(i > site for i, (kind, _) in enumerate(binds) if kind == "--bind"), role)

    def test_no_home_no_kernel_store_no_runtime_directories(self):
        binds = [p for _, p in self.binds(launcher.sandboxed_argv(self.inst(), ["true"]))]
        for p in binds:
            self.assertNotIn(p, ("/", "/etc", "/home", "/Users", str(launcher.HOME), str(launcher.KERNEL_CODE_DIR)))
            self.assertFalse(p.startswith(("/run", "/var/run", "/proc", "/sys")), p)
            self.assertNotIn("docker", p)
        self.assertNotIn(str(launcher.HOME / ".ssh"), binds)

    def test_overlapping_the_kernel_store_is_refused_like_on_macos(self):
        with self.assertRaises(ValueError):
            launcher.sandboxed_argv(self.inst(), ["true"], (self.tmp / "a" / "kernel",))

    def test_a_linked_zone_is_refused(self):
        (self.tmp / "a" / "impl").rmdir()
        (self.tmp / "a" / "impl").symlink_to("/")
        with self.assertRaises(ValueError):
            launcher.sandboxed_argv(self.inst(), ["true"])

    def test_without_bwrap_nothing_runs(self):
        with mock.patch.object(launcher, "BWRAP", "/nonexistent/bwrap"), self.assertRaises(ConfigError) as ctx:
            launcher.sandboxed_argv(self.inst(), ["true"])
        self.assertIn("bubblewrap", str(ctx.exception))

    def test_a_python_under_the_users_home_itself_is_refused(self):
        with mock.patch.object(sys, "prefix", str(launcher.HOME)), self.assertRaises(ConfigError):
            launcher.sandboxed_argv(self.inst(), ["true"])

    def test_the_environment_has_no_proxy_no_login_no_homebrew(self):
        (self.tmp / "node" / "bin").mkdir(parents=True)
        env = launcher.build_env(self.inst(read=(self.tmp / "node",)))
        self.assertFalse([k for k in env if "PROXY" in k.upper() or k.startswith(("GH_", "CLAUDE"))])
        self.assertNotIn("homebrew", env["PATH"])
        self.assertEqual(env["PATH"].split(":")[:2], [str(self.tmp / "s" / "bin"), str(self.tmp / "node" / "bin")])


class ExtraReads(Linux):
    def refused(self, *paths):
        for p in paths:
            with self.subTest(p), self.assertRaises(ConfigError):
                launcher.checked_read([p], self.tmp / "home")

    def test_what_is_listed_is_read_only(self):
        tools = self.tmp / "tools"
        tools.mkdir()
        (read,) = launcher.checked_read([str(tools)], self.tmp / "home")
        self.assertIn(("--ro-bind", str(tools)),
                      self.binds(launcher.sandboxed_argv(self.inst(read=(read,)), ["true"])))

    def test_homes_and_runtime_directories_cannot_be_listed(self):
        (self.tmp / "home" / "kernel").mkdir(parents=True)
        (self.tmp / "link").symlink_to(self.tmp / "a")
        (self.tmp / "sock").symlink_to("/var/run")
        self.refused("/", "/etc", "/proc", "/dev", str(launcher.HOME), str(launcher.HOME.parent), str(self.tmp),
                     str(self.tmp / "home"), str(self.tmp / "home" / "kernel"), str(self.tmp / "link"),
                     str(self.tmp / "sock" / "docker.sock"), "/var/run/docker.sock", "/run", "tools",
                     f"{self.tmp}/a/../a", f"{self.tmp}/missing", f"{self.tmp}/a/", str(launcher.HOME / ".ssh"))
        for bad in ("x", [1], {}, [""]):
            with self.assertRaises(ConfigError):
                launcher.checked_read(bad, self.tmp / "home")

    def test_nothing_listed_is_nothing(self):
        self.assertEqual(launcher.checked_read(None, self.tmp), ())


class AWholeRun(VersionTestCase):
    def setUp(self):
        super().setUp()
        self.fakes = pretend_linux(self)

    def test_a_fake_run_is_reviewed_and_switched_in(self):
        self.configure(GOOD_IMPL)
        r = self.home.sia("run", "加一条打招呼的命令", timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.current(), 2)

    def test_real_programs_and_bad_reads_are_refused_before_anything_starts(self):
        for extra, said in (({"agent": {"adapter": "claude-code"}}, "Claude Code"),
                            ({"agent": {"adapter": "codex"}}, "Codex"), ({"sandbox_read": ["/"]}, "sandbox_read")):
            self.home.write_config(**extra)
            r = self.home.sia("run", "x")
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn(said, r.stdout)
            self.assertNotIn("Traceback", r.stderr)

    def test_no_bwrap_no_run(self):
        (self.fakes / "bwrap").unlink()
        self.configure(GOOD_IMPL)
        r = self.home.sia("run", "x")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("bubblewrap", r.stdout)


if __name__ == "__main__":
    unittest.main()
