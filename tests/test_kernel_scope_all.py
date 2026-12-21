"""`kernel_line.scope: all`（ADR-0023“全范围”）：Kernel Line 可以改、并且自己换上几乎任何 Kernel 文件，
走的就是放开档那条路（把关方 → 冻结 → 批准 → 防砖化和现有检查 → 换上）。只有“回得去的那条路”留给决定方。

前半不用起实例；后半是一次性主目录上的整条演练。一条命令重跑：python3 -m unittest tests.test_kernel_scope_all -v
"""

from __future__ import annotations

import unittest

from kernel import kernel_flow, kernel_line, kernel_summary
from tests.test_kernel_flow import Case as FlowCase
from tests.test_kernel_line_open import Real
from tests.test_parallel import REPO

HOST = "kernel/workflow_host.py"
# #597 那样的改动：workflow_host 里运行 git 的环境多钉一项
OLD_ENV = '_GIT_ENV = {"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8",'
NEW_ENV = '_GIT_ENV = {"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8", "GIT_TERMINAL_PROMPT": "0",'
HOST_TEXT = (REPO / HOST).read_text(encoding="utf-8")
assert HOST_TEXT.count(OLD_ENV) == 1
EDITED = HOST_TEXT.replace(OLD_ENV, NEW_ENV)
OLD_TEST = "tests/test_review_copy_ignored.py"
WAY_BACK = ("guard/logic.py", "guard/__main__.py", "kernel/kernels.py", "kernel/roundtrip_check.py", "kernel/limits.py",
            "kernel/claude_login.py", "kernel/login_check.py", "bin/sia")


def appended(rel: str, extra: str = "\n# 多一行说明\n") -> dict:
    return {rel: (REPO / rel).read_text(encoding="utf-8") + extra}


class GateWithScopeAll(Real):
    def gate(self, files: dict, **mode) -> str:
        cand = self.candidate()
        for rel, text in files.items():
            if text is None:
                (cand / rel).unlink()
            else:
                (cand / rel).parent.mkdir(parents=True, exist_ok=True)
                (cand / rel).write_text(text, encoding="utf-8")
        return "\n".join(kernel_line.gate(self.base, cand, **mode))

    def test_gate_and_credentials_class_files_and_existing_tests_pass_only_with_scope_all(self):
        for rel in (HOST, "kernel/kernel_line.py", "kernel/kernel_flow.py", "kernel/supervisor.py", "kernel/publish.py",
                    "kernel/github_channel.py", "kernel/own_commands.py", OLD_TEST, "kernel/fake_agent.py"):
            with self.subTest(rel):
                self.assertEqual(self.gate(appended(rel), scope_all=True), "")
                self.assertNotEqual(self.gate(appended(rel)), "")

    def test_new_kernel_files_and_removed_tests_are_allowed(self):
        self.assertEqual(self.gate({"kernel/new_part.py": "X = 1\n", OLD_TEST: None}, scope_all=True), "")

    def test_the_way_back_stays_with_the_decision_role_and_the_refusal_says_why_in_plain_words(self):
        for rel in WAY_BACK:
            with self.subTest(rel):
                why = self.gate(appended(rel), scope_all=True)
                self.assertIn("回得去", why)
                self.assertIn("决定方", why)
                self.assertNotIn("之外的会话", why)
        self.assertIn("回得去", self.gate({"guard/new.py": "X = 1\n"}, scope_all=True))
        self.assertIn("回得去", self.gate({"kernel/kernels.py": None}, scope_all=True))

    def test_what_else_still_refuses(self):
        self.assertIn("SIA 可改部分", self.gate({"sia/extra.py": "X = 1\n", **appended(HOST)}, scope_all=True))
        self.assertIn("看不见", self.gate(appended(HOST, "\n# 藏‮东西\n"), scope_all=True))
        big = "".join(f"\n\ndef added_{i}():\n    return {i}\n" for i in range(600))
        self.assertIn("拆", self.gate(appended(HOST, big), scope_all=True))

    def test_the_classes_a_candidate_touches_are_computed_from_the_two_trees(self):
        cand = self.candidate()
        for rel in (HOST, "kernel/publish.py", OLD_TEST, "kernel/query.py"):
            with open(cand / rel, "a", encoding="utf-8") as f:
                f.write("\n# 动一下\n")
        rules = kernel_line.load_rules(self.base)
        self.assertEqual(kernel_line.beyond_open(self.base, cand, rules),
                         [("kernel/publish.py", "credentials"), (HOST, "gate"), (OLD_TEST, "tests")])

    def test_the_summary_flags_the_classes_and_the_changed_tests_before_the_diff(self):
        cand = self.candidate()
        (cand / HOST).write_text(EDITED, encoding="utf-8")
        (cand / OLD_TEST).unlink()
        text = kernel_summary.write(self.base, cand, run="a-0001", evidence={"gate": True, "guard": True}, scope_all=True)
        self.assertIn("# 全范围 · 关口、现有的测试", text)
        self.assertIn(f"`{HOST}`（关口）", text)
        self.assertIn("**动了现有的测试**", text)
        self.assertIn(f"删掉了 `{OLD_TEST}`", text)
        self.assertIn("_GIT_ENV", text.split("改了的定义")[1].split("\n")[0])
        self.assertLess(text.index("# 全范围"), text.index("完整的差异"))
        plain = kernel_summary.write(self.base, cand, run="a-0001", evidence={"gate": True, "guard": True})
        self.assertNotIn("# 全范围", plain)


class Settings(unittest.TestCase):
    def test_scope_is_open_unless_the_config_says_all(self):
        self.assertEqual(kernel_flow.settings({"kernel_line": {"enabled": True}})[0].scope, "open")
        self.assertEqual(kernel_flow.settings({"kernel_line": {"enabled": True, "scope": "all"}})[0].scope, "all")
        st, why = kernel_flow.settings({"kernel_line": {"enabled": True, "scope": "everything"}})
        self.assertFalse(st.enabled)
        self.assertIn("scope", why)


# ====================================================================== 整条演练

class Case(FlowCase):
    def begin(self, files: dict | None = None, **line) -> int:
        return self.start(files or {HOST: EDITED}, line={"scope": "all", **line})

    def approve_and_finish(self) -> dict:
        self.serve()
        a = self.run_()
        self.assertEqual((a["status"], a["phase"]), ("waiting", "kernel_waiting"), a["reason"])
        fp = a["kernel_line"]["fingerprint"]
        self.assertEqual(self.home.sia("approve-kernel", "a-0001", fp[:12], "读完了").returncode, 0)
        self.home.sia("resume", "1", timeout=800)
        return self.run_()


class InstalledByItself(Case):
    def test_scope_open_is_the_default_and_refuses_as_before(self):
        self.start({HOST: EDITED})
        self.serve()
        self.assertEqual(self.run_()["status"], "failed")

    def test_a_gate_class_change_is_approved_installed_and_the_new_kernel_serves(self):
        self.begin()
        self.serve()
        text = self.home.sia("kernel-pending").stdout
        self.assertIn("# 全范围 · 关口", text)
        self.assertEqual(self.home.events("kernel_checks_started"), [])        # 批准之前候选的代码一行没跑
        self.assertEqual(self.current(), self.base)
        a = self.approve_and_finish()
        self.assertEqual((a["status"], a["phase"]), ("succeeded", "done"), a["reason"])
        now = self.current()
        self.assertNotEqual(now, self.base)
        self.assertIn("GIT_TERMINAL_PROMPT", (self.home.kernel / "kernels" / now / HOST).read_text())
        e, = self.home.events("kernel_all_scope_installed")
        self.assertEqual((e["classes"], e["files"], e["kernel"]), (["gate"], [HOST], now))
        self.assertEqual([c["role"] for c in a["calls"] if c["role"] == "core-review"], [])   # 没有另外的复审
        # 新 Kernel 接着干活
        r = self.home.sia("serve", "--until-idle", timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stdout + r.stderr)

    def test_a_changed_existing_test_goes_through_and_is_flagged(self):
        self.begin(appended(OLD_TEST, "\n# 改了一下现有的测试\n"))
        self.serve()
        self.assertIn("**动了现有的测试**", self.home.sia("kernel-pending").stdout)
        a = self.approve_and_finish()
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertEqual(self.home.events("kernel_all_scope_installed")[0]["classes"], ["tests"])


class StillSafe(Case):
    def test_a_candidate_that_breaks_startup_is_caught_before_it_is_switched_in(self):
        self.begin({HOST: EDITED + "\n\nraise RuntimeError('一导入就坏')\n"})
        a = self.approve_and_finish()
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertEqual(self.current(), self.base)
        self.assertEqual(self.home.events("kernel_all_scope_installed"), [])
        r = self.home.sia("serve", "--until-idle", timeout=300)                # 旧 Kernel 照常
        self.assertNotIn("Traceback", r.stdout + r.stderr)

    def test_a_guard_change_is_refused_with_the_new_wording(self):
        self.begin(appended("guard/logic.py"))
        self.serve()
        a = self.run_()
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertIn("回得去", a["reason"])
        self.assertNotIn("之外的会话", a["reason"])
        self.assertEqual(self.waiting(), [])


if __name__ == "__main__":
    unittest.main()
