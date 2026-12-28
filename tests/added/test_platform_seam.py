import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kernel import launcher, survivors
from kernel.limits import ConfigError

CODE = (
    "import ctypes\n"
    "def boom(*a, **k):\n"
    "    raise OSError('no libSystem')\n"
    "ctypes.CDLL = boom\n"
    "import kernel.cli\n"
    "print('imported')\n"
)


class DarwinIsUnchanged(unittest.TestCase):
    def test_argv_is_the_old_spelling_for_every_program_and_role(self):
        tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        for program in ("claude-code", "codex"):
            for role in launcher.ROLES:
                login = tmp / "login"
                inst = launcher.Instance(role, tmp / "a", tmp / "s", program, login, keychain=False)
                argv = ["echo", "hi"]
                with mock.patch.object(launcher, "SYSTEM", "darwin"):
                    got = launcher.sandboxed_argv(inst, argv)
                want = ["/usr/bin/sandbox-exec", "-p", launcher.build_profile(inst, ()), "echo", "hi"]
                self.assertEqual(got, want, (program, role))


class OtherSystems(unittest.TestCase):
    def test_an_unknown_system_is_refused_and_nothing_is_started(self):
        tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        inst = launcher.Instance("implementer", tmp / "a", tmp / "s", keychain=False)
        with mock.patch.object(launcher, "SYSTEM", "freebsd"), mock.patch.object(subprocess, "Popen") as popen:
            with self.assertRaises(ConfigError) as ctx:
                launcher.sandboxed_argv(inst, ["echo"])
            self.assertIn("freebsd", str(ctx.exception))
            with self.assertRaises(ConfigError):
                survivors.clear(tmp)
            with self.assertRaises(ConfigError):
                survivors.find(tmp)
            popen.assert_not_called()


class ImportNeedsNoSystemLibrary(unittest.TestCase):
    def test_cli_imports_when_loading_libsystem_fails(self):
        root = Path(launcher.__file__).resolve().parent.parent
        done = subprocess.run([sys.executable, "-c", CODE], cwd=str(root), capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("imported", done.stdout)


if __name__ == "__main__":
    unittest.main()
