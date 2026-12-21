"""批准之后“现有的检查跑候选”这一步，在它自己的环境里（一次性主目录、没有登录、从零写的环境变量）跑得了什么。

a-0353（2026-12-11）：第一个走到这一步、跑全量检查的候选被拒了，59 项没过——没有一项是候选的错：
51 项要“正在跑的 Kernel 是一个 git 仓库”，检查用的那份拷贝不是；8 项要真实主目录里的登录。旧 Kernel 在那里也过不了。

一条命令重跑：python3 -m unittest tests.test_kernel_checks_env -v
"""

from __future__ import annotations

import subprocess
import unittest

from kernel import kernel_flow
from tests.test_kernel_flow import GIT, Case, make_repo
from tests.test_parallel import REPO

PROBE = "tests/test_env_probe.py"
PROBE_TEXT = '''import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class Probe(unittest.TestCase):
    def test_the_kernel_under_test_is_a_git_repository(self):
        r = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_needs_the_real_home(self):
        self.assertTrue((Path.home() / ".sia-probe-real-home").exists())

    def test_what_the_candidate_can_break(self):
        from kernel import query
        self.assertTrue(callable(query.versions))
'''


def row(i: str, status: str) -> dict:
    return {"id": i, "status": status}


class OnlyWhatTheCandidateBroke(unittest.TestCase):
    def test_a_failure_the_old_kernel_also_has_here_is_set_aside_and_named(self):
        old = [row("a", "ok"), row("b", "fail"), row("c", "error"), row("d", "skip")]
        new = [row("a", "ok"), row("b", "fail"), row("c", "fail"), row("d", "skip")]
        self.assertEqual(kernel_flow._broken_by_candidate(old, new), ([], ["b", "c"]))

    def test_a_failure_only_the_candidate_has_counts(self):
        old = [row("a", "ok"), row("b", "fail")]
        new = [row("a", "fail"), row("b", "fail")]
        self.assertEqual(kernel_flow._broken_by_candidate(old, new), (["a"], ["b"]))

    def test_without_a_baseline_every_failure_counts(self):
        self.assertEqual(kernel_flow._broken_by_candidate(None, [row("a", "fail")]), (["a"], []))


class InTheCheckEnvironment(Case):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        (cls.repo / PROBE).write_text(PROBE_TEXT, encoding="utf-8")
        subprocess.run([*GIT, "-C", str(cls.repo), "add", "-A"], check=True)
        subprocess.run([*GIT, "-C", str(cls.repo), "commit", "-q", "-m", "probe"], check=True)
        subprocess.run([*GIT, "-C", str(cls.repo), "tag", "-f", "k1"], check=True, capture_output=True)

    def approve(self) -> dict:
        self.serve()
        fp = self.run_()["kernel_line"]["fingerprint"]
        self.assertEqual(self.home.sia("approve-kernel", "a-0001", fp[:12]).returncode, 0)
        self.serve()
        return self.run_()

    def test_what_cannot_run_there_is_set_aside_and_said_and_the_candidate_is_installed(self):
        query = (REPO / "kernel" / "query.py").read_text() + "\n# 多一行说明\n"
        self.start({"kernel/query.py": query}, line={"suite_names": ["tests.test_env_probe"]})
        a = self.approve()
        self.assertEqual(a["status"], "succeeded", a["reason"])
        e, = self.home.events("kernel_checks_not_runnable_here")
        self.assertEqual(e["tests"], ["tests.test_env_probe.Probe.test_needs_the_real_home"])   # git 那一项跑得了
        self.assertIn("1 项", a["reason"])
        self.assertIn("旧 Kernel 也过不了", a["reason"])

    def test_what_the_candidate_breaks_is_still_refused(self):
        query = (REPO / "kernel" / "query.py").read_text() + "\n\nversions = None\n"
        self.start({"kernel/query.py": query}, line={"suite_names": ["tests.test_env_probe"]})
        a = self.approve()
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertIn("test_what_the_candidate_can_break", a["reason"])
        self.assertNotIn("test_needs_the_real_home", a["reason"].split("没有算")[0])


if __name__ == "__main__":
    unittest.main()
