"""测试帮手：假 ssh 在本机直接跑那头的命令，假 bwrap 什么都不隔离（ADR-0030 第 5 节）。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

FAKE_BWRAP = """#!{python} -I
import os, sys
argv = sys.argv[1:]
os.chdir(argv[argv.index("--chdir") + 1])
rest = argv[argv.index("--") + 1:]
os.execvp(rest[0], rest)
"""

# 旁边的 mode 文件写着这次怎么表现；没有就照常。
FAKE_SSH = """#!{python} -I
import os, subprocess, sys, threading, time
here = os.path.dirname(os.path.abspath(__file__))
with open(here + "/ssh-argv", "w") as f:
    f.write("\\0".join(sys.argv[1:-1]) + "\\0\\0" + "\\0".join(sorted(os.environ)))
mode = open(here + "/mode").read() if os.path.exists(here + "/mode") else ""
if mode.startswith("say "):
    sys.stderr.write(mode[4:])
    sys.exit(255)
if mode.startswith("print "):
    sys.stdout.write(mode[6:])
    sys.stdout.flush()
    sys.exit(0)
os.environ["PATH"] = here + "/bin:/usr/bin:/bin"
if mode == "cut":
    p = subprocess.Popen(["sh", "-c", sys.argv[-1]], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                         start_new_session=True)  # 那头不在这头的进程组里
    def copy():
        while data := os.read(0, 65536):
            p.stdin.write(data)
            p.stdin.flush()
    threading.Thread(target=copy, daemon=True).start()
    while not os.path.exists(here + "/cut-now"):
        time.sleep(0.05)
    p.stdin.close()
    sys.exit(255)
os.execvp("sh", ["sh", "-c", sys.argv[-1]])
"""


class Remote:
    """假的另一台机器。"""

    def __init__(self, case: unittest.TestCase) -> None:
        import shutil
        self.dir = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-remote-")))
        case.addCleanup(shutil.rmtree, self.dir, True)
        self.root = self.dir / "far" / "root"
        self.root.mkdir(parents=True)
        self.root.chmod(0o700)
        self.ssh, self.bwrap = self.dir / "ssh", self.dir / "bwrap"
        (self.dir / "bin").mkdir()
        (self.dir / "bin" / "python3").symlink_to(os.path.realpath(sys.executable))
        for f, text in ((self.ssh, FAKE_SSH), (self.bwrap, FAKE_BWRAP)):
            f.write_text(text.replace("{python}", os.path.realpath(sys.executable)))
            f.chmod(0o755)

    def mode(self, text: str) -> None:
        (self.dir / "mode").write_text(text)

    def config(self, command, **extra) -> dict:
        return {"host": "faraway", "root": str(self.root), "command": list(command), "minutes": 1, "tree_mb": 5,
                "disk_mb": 50, **extra}

    def patch(self, entry: Path) -> None:
        """让 pretend_linux 那样的入口脚本（还没导入 cli 的）用这台假机器。"""
        text = entry.read_text()
        entry.write_text(text.replace("from kernel import cli", (
            f"launcher.SSH = {str(self.ssh)!r}\nfrom kernel import candidate_checks\n"
            f"candidate_checks.REQUEST_EXTRA['bwrap'] = {str(self.bwrap)!r}\nfrom kernel import cli")))

    def leftovers(self) -> list[str]:
        return [x.name for x in self.root.glob("rc-*")]
