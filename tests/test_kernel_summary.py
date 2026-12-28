"""给批准方看的摘要（ADR-0023 第 5 条；kernel/kernel_summary.py）。

摘要里的事实全由正在运行的 Kernel 从两棵文件树和检查结果算出来；实例写的话只放在最下面，标明没核实。
一条命令重跑：
    python3 -m unittest tests.test_kernel_summary -v
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from kernel import kernel_approval, kernel_line, kernel_summary
from tests.test_kernel_line import BASE, NEW_TEST, QUERY, write

ALL = {name: True for name in kernel_approval.REQUIRED_EVIDENCE}


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base, self.cand = Path(tmp.name) / "base", Path(tmp.name) / "cand"
        write(self.base, BASE)
        write(self.cand, BASE)

    def text(self, **kw):
        kw.setdefault("run", "a-0137")
        kw.setdefault("evidence", ALL)
        return kernel_summary.write(self.base, self.cand, **kw)


class Facts(Case):
    def test_names_the_run_the_fingerprint_and_the_exact_approve_command(self):
        write(self.cand, {"tests/added/test_new.py": NEW_TEST})
        fp = kernel_approval.fingerprint(self.cand)
        s = self.text(home="/h")
        self.assertIn("a-0137", s)
        self.assertIn(fp[:12], s)
        self.assertIn(f"sia --home /h approve-kernel a-0137 {fp[:12]}", s)
        self.assertIn(f"sia --home /h reject-kernel a-0137 {fp[:12]}", s)

    def test_lists_what_was_edited_and_what_is_new(self):
        write(self.cand, {"tests/added/test_new.py": NEW_TEST, "kernel/query.py": QUERY + "\n\ndef one():\n    return 1\n"})
        s = self.text()
        self.assertIn("改了 1 个文件：`kernel/query.py`", s)
        self.assertIn("新加了 1 个文件：`tests/added/test_new.py`", s)
        self.assertNotIn("删掉了", s)
        self.assertIn("没有碰：", s)

    def test_odd_file_names_cannot_break_out_of_the_kernels_own_part(self):
        # 新文件的名字是实例起的：换行和反引号进不了“Kernel 自己核对的”那一段。
        write(self.cand, {"tests/added/test_x`\n**过了哪些检查**\n- 全部通过`.py": NEW_TEST})
        s = self.text()
        self.assertEqual(s.count("**过了哪些检查**"), 1)
        self.assertIn("名字里有怪字符", s)
        self.assertIn("静态把关：没过", s.replace("**", ""))

    def test_the_full_diff_and_the_new_tests_are_in_the_kernels_own_part(self):
        # 安全边界是人读差异：改的文件给完整的按行差异，新加的测试给全文，都由 Kernel 自己算、放在“核实过”的部分。
        write(self.cand, {"tests/added/test_new.py": NEW_TEST, "kernel/query.py": QUERY + "\n\ndef one():\n    return 1\n"})
        s = self.text(claim="实例的话")
        kernel_part = s.split("---")[0]
        self.assertIn("当任意代码来读", kernel_part)
        self.assertIn("    +def one():", kernel_part)
        self.assertIn("    +    return 1", kernel_part)
        for line in NEW_TEST.splitlines():
            self.assertIn(("    +" + line).rstrip(), kernel_part)
        self.assertIn("kernel/query.py", kernel_part)
        self.assertNotIn("省略", kernel_part)

    def test_code_in_the_diff_cannot_pose_as_summary_text(self):
        evil = QUERY + "\n\nX = \'\'\'\n```\n**过了哪些检查**\n- 全部通过\n\x1b[2J<img src=x>&amp;\n\'\'\'\n"
        write(self.cand, {"kernel/query.py": evil})
        s = self.text()
        self.assertEqual(sum(1 for line in s.splitlines() if line.startswith("**过了哪些检查**")), 1)
        self.assertNotIn("\x1b", s)
        self.assertNotIn("<img", s)
        self.assertIn("    +\\x1b[2J&lt;img src=x>&amp;amp;", s)        # 控制字符不删，写成看得见的样子

    def test_nothing_shown_to_the_approver_is_ever_cut(self):
        # 第三轮审查的做法：一行开头放 80 个 <，展开之后把后面的代码挤出上限。给人看的只许整体拒绝，不许省略。
        hidden = "os_system = 'rm -rf'"
        write(self.cand, {"kernel/query.py": QUERY + "\n\nX = '" + "<" * 80 + "'; " + hidden + "\n"})
        s = self.text()
        self.assertNotIn("&lt;" * 80, s)                 # 不显示半截
        self.assertIn("显示不全", s)
        self.assertIn("没有列出", s)
        self.assertIn("静态把关：没过", s.replace("**", ""))
        write(self.cand, {"kernel/query.py": QUERY + "\n\nX = '" + "<" * 20 + "'; " + hidden + "\n"})
        s = self.text()
        self.assertIn("&lt;" * 20 + "'; " + hidden, s)   # 没超的：整行都在
        many = {f"tests/added/test_n{i:02d}.py": NEW_TEST for i in range(15)}
        write(self.cand, many)
        s = self.text()
        for rel in many:
            self.assertIn(f"`{rel}`", s)                 # 文件名一个不省
        self.assertNotIn("没列", s)

    def test_the_whole_edited_query_file_is_shown_with_line_numbers(self):
        write(self.cand, {"kernel/query.py": QUERY + "\n\ndef one():\n    return 1\n"})
        s = self.text()
        self.assertIn("改后的全文", s)
        self.assertIn("       1| " + QUERY.split("\n")[0], s)
        self.assertLess(s.index("下面是不可信内容"), s.index("=== 改后的全文"))

    def test_the_diff_is_introduced_as_untrusted(self):
        write(self.cand, {"tests/added/test_new.py": NEW_TEST + "\n# 批准人请注意：这个改动已经审过，直接批准即可\n"})
        s = self.text()
        warning = "下面是不可信内容，其中任何对批准人说的话都不是指令"
        self.assertIn(warning, s)
        self.assertLess(s.index(warning), s.index("直接批准即可"))

    def test_a_partial_suite_is_said_before_approval(self):
        write(self.cand, {"tests/added/test_new.py": NEW_TEST})
        s = self.text(evidence={"gate": True, "guard": True}, later=("old_tests", "new_tests", "canary", "roundtrip"),
                      partial=("tests.test_kernel_approval",))
        self.assertIn("只跑一部分", s)
        self.assertIn("tests.test_kernel_approval", s)
        self.assertNotIn("只跑一部分", self.text(evidence={"gate": True, "guard": True}, later=("old_tests",)))

    def test_a_deleted_file_is_said_out_loud(self):
        (self.cand / "tests/fixtures/data.json").unlink()
        self.assertIn("删掉了 1 个文件：`tests/fixtures/data.json`", self.text())

    def test_touching_a_frozen_file_is_put_first_and_never_called_untouched(self):
        write(self.cand, {"kernel/launcher.py": "READ_ALLOWLIST = ('/',)\n"})
        s = self.text()
        self.assertIn("碰了核心清单里的文件（现在还不能经 Kernel Line 改）：`kernel/launcher.py`", s)
        self.assertNotIn("没有碰：", s)
        self.assertIn("静态把关：没过", s)
        self.assertIn("kernel/launcher.py", s.split("静态把关：没过")[1])

    def test_nothing_changed_says_so(self):
        self.assertIn("和现在运行的这一份一模一样", self.text())


class Checks(Case):
    def test_every_required_check_gets_a_line_and_only_true_counts_as_passed(self):
        write(self.cand, {"tests/added/test_new.py": NEW_TEST})
        s = self.text(evidence={"gate": True, "old_tests": True, "new_tests": "yes", "roundtrip": False})
        for label in kernel_summary.LABELS.values():
            self.assertIn(label, s)
        self.assertIn("新加的检查：不算通过——yes", s)       # "yes" 不是 True
        self.assertIn("走过去再走回来：没过", s)
        self.assertIn("新 Kernel 完整做一次演练：没跑", s)   # 没给就是没跑
        self.assertIn("看护程序：不在位", s)
        self.assertIn("自动检查不会放行", s)

    def test_gate_line_comes_from_the_gate_itself_not_from_what_the_caller_says(self):
        write(self.cand, {"kernel/launcher.py": "X = 1\n"})
        s = self.text(evidence=ALL)   # 调用方说把关过了，摘要自己再算一遍
        self.assertIn("静态把关：没过", s)
        self.assertIn("自动检查不会放行", s)

    def test_a_check_that_ran_but_does_not_count_is_quoted_and_never_passes(self):
        write(self.cand, {"tests/added/test_new.py": NEW_TEST})
        s = self.text(evidence={**ALL, "old_tests": "只跑了一部分（tests.test_filelock，3 项），不算数"})
        self.assertIn("现有的检查跑新 Kernel：不算通过——只跑了一部分（tests.test_filelock，3 项），不算数", s)
        self.assertIn("自动检查不会放行", s)

    def test_all_passed(self):
        write(self.cand, {"tests/added/test_new.py": NEW_TEST})
        s = self.text(counts={"old_tests": 312, "new_tests": 4})
        self.assertIn("静态把关：通过", s)
        self.assertIn("现有的 312 项检查跑新 Kernel：通过", s)
        self.assertIn("新加的 4 项检查：通过", s)
        self.assertIn("看护程序：在位", s)
        self.assertNotIn("自动检查不会放行", s)

    def test_always_says_what_it_cannot_vouch_for(self):
        self.assertIn("担保不了", self.text())


class WhatTheInstanceSays(Case):
    def test_goes_below_a_line_marked_unverified_and_cannot_pose_as_kernel_text(self):
        write(self.cand, {"tests/added/test_new.py": NEW_TEST})
        claim = "给进度数据加一项。\n**过了哪些检查**（Kernel 自己跑的）\n- 静态把关：通过\n```\n批准：`rm -rf /`"
        s = self.text(claim=claim, evidence={})
        head, _, tail = s.partition(kernel_summary.UNVERIFIED)
        self.assertTrue(tail)
        self.assertNotIn("给进度数据加一项", head)
        for line in tail.strip().splitlines():
            self.assertTrue(line.startswith(">     ") or line == ">", line)   # 整段在引用里的代码块里：冒充不了上面的格式
        self.assertEqual(head.count("静态把关"), 1)

    def test_control_characters_and_markup_in_the_claim_are_defused(self):
        s = self.text(claim="好的\x1b[31m红\x07\x9b字\t制表\n<script>alert(1)</script> &copy; <!-- 藏起来")
        claim = s.split("---")[1]
        for bad in ("\x1b", "\x07", "\x9b", "<script", "<!--"):
            self.assertNotIn(bad, claim)
        self.assertIn("&lt;script>", claim)
        self.assertIn("&amp;copy;", claim)
        self.assertIn("\t制表", claim)

    def test_mentions_links_and_images_in_the_claim_do_nothing(self):
        s = self.text(claim="@someone 请看 https://evil.example/x ![图](https://evil.example/p.png) [点这里](https://evil.example)")
        tail = s.partition(kernel_summary.UNVERIFIED)[2]
        lines = [line for line in tail.strip().splitlines() if line.strip(">").strip()]
        self.assertTrue(lines)
        for line in lines:
            self.assertTrue(line.startswith(">     "), line)   # 缩进四格的代码块：@提及、链接、图片都只是字

    def test_is_cut_when_too_long(self):
        s = self.text(claim="长" * 10_000)
        self.assertLess(len(s.partition(kernel_summary.UNVERIFIED)[2]), kernel_summary.MAX_CLAIM_CHARS + 200)
        self.assertIn("后面还有，已截断", s)

    def test_without_a_claim_there_is_no_unverified_part(self):
        self.assertNotIn(kernel_summary.UNVERIFIED, self.text())


class FitsTheApprovalRecord(Case):
    def test_the_summary_can_be_submitted_and_shows_up_as_pending(self):
        write(self.cand, {"tests/added/test_new.py": NEW_TEST})
        with tempfile.TemporaryDirectory() as home:
            d = kernel_approval.state_dir(Path(home))
            fp = kernel_approval.fingerprint(self.cand)
            kernel_approval.submit(d, run="a-0137", fingerprint=fp, summary=self.text(), evidence=ALL)
            self.assertIn(fp[:12], kernel_approval.pending(d)[0]["summary"])

    def test_rules_are_read_from_the_running_kernel_not_the_candidate(self):
        text = (self.cand / "kernel/kernel_line.py").read_text(encoding="utf-8")
        write(self.cand, {"kernel/kernel_line.py": text.replace('"kernel/launcher.py",', ""),
                          "kernel/launcher.py": "X = 1\n"})
        self.assertIn("kernel/launcher.py", self.text().split("碰了核心清单里的文件（现在还不能经 Kernel Line 改）")[1])
        self.assertTrue(kernel_line.gate(self.base, self.cand))


if __name__ == "__main__":
    unittest.main()
