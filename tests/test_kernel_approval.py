"""Kernel Line 的批准：落在哪、谁能批、三档批准人（ADR-0023 第 5 条；kernel/kernel_approval.py）。

一条命令重跑：python3 -m unittest tests.test_kernel_approval -v
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from kernel import kernel_approval as ka

REPO = Path(__file__).resolve().parent.parent
ALL_PASSED = {name: True for name in ka.REQUIRED_EVIDENCE}


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-kappr-")))
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.dir = self.home / "kernel" / "state" / "kernel_line"
        self.tree = self.home / "tree"
        (self.tree / "kernel").mkdir(parents=True)
        (self.tree / "kernel" / "query.py").write_text("X = 1\n")
        self.fp = ka.fingerprint(self.tree)

    def submit(self, run="a-0007", evidence=None, fp=None) -> None:
        ka.submit(self.dir, run=run, fingerprint=fp or self.fp, summary="改了 kernel/query.py，现有检查一项没少。",
                  evidence=ALL_PASSED if evidence is None else evidence)

    def approvals(self) -> list[dict]:
        return [r for r in ka.records(self.dir) if r["kind"] == "verdict" and r["verdict"] == "approve"]


class Fingerprint(Case):
    def test_any_change_to_the_tree_changes_it(self):
        (self.tree / "kernel" / "query.py").write_text("X = 2\n")
        changed = ka.fingerprint(self.tree)
        self.assertNotEqual(changed, self.fp)
        (self.tree / "kernel" / "new.py").write_text("")
        self.assertNotEqual(ka.fingerprint(self.tree), changed)

    def test_where_a_link_points_and_an_empty_directory_are_part_of_it(self):
        os.symlink("query.py", self.tree / "kernel" / "alias.py")
        linked = ka.fingerprint(self.tree)
        self.assertNotEqual(linked, self.fp)
        os.unlink(self.tree / "kernel" / "alias.py")
        os.symlink("/etc/hosts", self.tree / "kernel" / "alias.py")       # 同一个名字，换了指向
        self.assertNotEqual(ka.fingerprint(self.tree), linked)
        os.unlink(self.tree / "kernel" / "alias.py")
        self.assertEqual(ka.fingerprint(self.tree), self.fp)
        (self.tree / "kernel" / "plugins").mkdir()                         # 空目录：一个文件都没多，树却不一样了
        self.assertNotEqual(ka.fingerprint(self.tree), self.fp)

    def test_noise_does_not(self):
        (self.tree / "kernel" / "__pycache__").mkdir()
        (self.tree / "kernel" / "__pycache__" / "q.pyc").write_bytes(b"\x00")
        self.assertEqual(ka.fingerprint(self.tree), self.fp)
        (self.tree / ka.KERNEL_META).write_text("{}")   # Kernel 存储贴的标签：存进去之后还能用同一个指纹核对
        self.assertEqual(ka.fingerprint(self.tree), self.fp)


class CoordinatorApproves(Case):
    def test_nothing_is_approved_until_someone_says_so(self):
        self.submit()
        d = ka.decide(self.dir, "a-0007", self.fp, "coordinator")
        self.assertEqual((d.approved, d.waiting), (False, True))
        self.assertEqual(self.approvals(), [])  # 问多少遍都不会自己长出批准
        ka.decide(self.dir, "a-0007", self.fp, "coordinator")
        self.assertEqual(self.approvals(), [])

    def test_explicit_approval_of_the_exact_fingerprint(self):
        self.submit()
        rec = ka.give_verdict(self.dir, run="a-0007", fingerprint=self.fp[:12], verdict="approve", note="看过了")
        self.assertEqual((rec["by"], rec["fingerprint"], rec["note"]), ("coordinator", self.fp, "看过了"))
        self.assertIn("kernel/query.py", rec["summary"])  # 留痕：看了什么摘要
        self.assertTrue(rec["time"] and rec["os_user"])
        d = ka.decide(self.dir, "a-0007", self.fp, "coordinator")
        self.assertEqual((d.approved, d.by, d.waiting), (True, "coordinator", False))

    def test_the_fingerprint_must_be_given_and_must_match(self):
        self.submit()
        for bad in ("", "abc", "0" * 12, self.fp[:11]):
            with self.subTest(bad=bad), self.assertRaises(ka.Refused):
                ka.give_verdict(self.dir, run="a-0007", fingerprint=bad, verdict="approve")
        with self.assertRaises(ka.Refused):
            ka.give_verdict(self.dir, run="a-0099", fingerprint=self.fp, verdict="approve")  # 没有这个等批准的
        self.assertEqual(self.approvals(), [])

    def test_approval_is_void_once_the_tree_changes(self):
        self.submit()
        ka.give_verdict(self.dir, run="a-0007", fingerprint=self.fp, verdict="approve")
        (self.tree / "kernel" / "query.py").write_text("X = 2\n")
        changed = ka.fingerprint(self.tree)
        d = ka.decide(self.dir, "a-0007", changed, "coordinator")
        self.assertEqual((d.approved, d.waiting), (False, True))
        self.assertIn("作废", d.note)
        self.submit(fp=changed)  # 重新交上来的是新的树：旧批准不带过来
        self.assertFalse(ka.decide(self.dir, "a-0007", changed, "coordinator").approved)

    def test_an_approval_for_one_run_does_not_cover_another(self):
        self.submit("a-0007")
        self.submit("a-0008")
        ka.give_verdict(self.dir, run="a-0007", fingerprint=self.fp, verdict="approve")
        self.assertFalse(ka.decide(self.dir, "a-0008", self.fp, "coordinator").approved)

    def test_rejection_is_final_for_that_tree(self):
        self.submit()
        ka.give_verdict(self.dir, run="a-0007", fingerprint=self.fp, verdict="reject", note="不需要")
        d = ka.decide(self.dir, "a-0007", self.fp, "checks", ALL_PASSED)
        self.assertEqual((d.approved, d.waiting), (False, False))
        self.assertIn("不需要", d.note)

    def test_an_approval_after_a_rejection_does_not_count(self):
        # 先到的否决说了算：同一棵树要再批，得是一棵新的树（新指纹）。
        self.submit()
        ka.give_verdict(self.dir, run="a-0007", fingerprint=self.fp, verdict="reject", note="不需要")
        with self.assertRaises(ka.Refused) as c:
            ka.give_verdict(self.dir, run="a-0007", fingerprint=self.fp, verdict="approve")
        self.assertIn("否决", str(c.exception))
        self.assertEqual(self.approvals(), [])
        # 就算记录里真被人塞进一条批准（绕过了命令），也不生效
        ka._append(self.dir, {"kind": "verdict", "run": "a-0007", "fingerprint": self.fp, "verdict": "approve",
                              "by": "coordinator", "note": ""})
        d = ka.decide(self.dir, "a-0007", self.fp, "coordinator")
        self.assertEqual((d.approved, d.waiting), (False, False))
        self.assertEqual(ka.verdict_for(self.dir, "a-0007", self.fp)["verdict"], "reject")

    def test_command_line(self):
        self.submit()
        run = lambda *a: subprocess.run([sys.executable, "-m", "kernel.kernel_approval", *a, "--home", str(self.home)],
                                        capture_output=True, text=True, cwd=REPO)
        r = run("pending")
        self.assertIn("a-0007", r.stdout)
        self.assertIn(self.fp[:12], r.stdout)
        r = run("approve", "a-0007", "0" * 12)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        r = run("approve", "a-0007", self.fp[:12], "--note", "可以")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(ka.decide(self.dir, "a-0007", self.fp, "coordinator").approved)


class ChecksTier(Case):
    def test_all_checks_passed_counts_as_approval_and_leaves_a_trace(self):
        self.submit()
        d = ka.decide(self.dir, "a-0007", self.fp, "checks", ALL_PASSED)
        self.assertEqual((d.approved, d.by), (True, "checks"))
        rec = self.approvals()[0]
        self.assertEqual((rec["by"], rec["fingerprint"], rec["evidence"]), ("checks", self.fp, ALL_PASSED))
        ka.decide(self.dir, "a-0007", self.fp, "checks", ALL_PASSED)
        self.assertEqual(len(self.approvals()), 1)  # 再问不重复记

    def test_any_missing_or_failed_check_falls_back_to_the_coordinator(self):
        for name in ka.REQUIRED_EVIDENCE:
            for evidence in ({**ALL_PASSED, name: False}, {k: v for k, v in ALL_PASSED.items() if k != name},
                             {**ALL_PASSED, name: "yes"}):
                with self.subTest(name=name, evidence=evidence):
                    d = ka.decide(self.dir, "a-0007", self.fp, "checks", evidence)
                    self.assertEqual((d.approved, d.waiting), (False, True))
                    self.assertIn(name, d.note)
                    self.assertIn("coordinator", d.note)
        self.assertEqual(self.approvals(), [])

    def test_the_gate_is_one_of_the_required_checks(self):
        # 白名单之外、FROZEN 里的改动过不了静态把关，所以永远不会被自动批准。
        for name in ("gate", "old_tests", "new_tests", "canary", "roundtrip", "guard"):
            self.assertIn(name, ka.REQUIRED_EVIDENCE)

    def test_the_coordinator_can_still_approve_what_checks_would_not(self):
        self.submit(evidence={**ALL_PASSED, "roundtrip": False})
        ka.give_verdict(self.dir, run="a-0007", fingerprint=self.fp, verdict="approve")
        d = ka.decide(self.dir, "a-0007", self.fp, "checks", {**ALL_PASSED, "roundtrip": False})
        self.assertEqual((d.approved, d.by), (True, "coordinator"))


class ShadowTier(Case):
    def test_shadow_records_an_opinion_but_never_approves(self):
        self.submit()
        d = ka.decide(self.dir, "a-0007", self.fp, "shadow", ALL_PASSED)
        self.assertEqual((d.approved, d.waiting), (False, True))
        ka.decide(self.dir, "a-0007", self.fp, "shadow", ALL_PASSED)
        shadows = [r for r in ka.records(self.dir) if r["kind"] == "shadow"]
        self.assertEqual(len(shadows), 1)
        self.assertEqual((shadows[0]["would_approve"], shadows[0]["fingerprint"]), (True, self.fp))
        self.assertEqual(self.approvals(), [])

    def test_agreement_is_counted_against_the_coordinators_verdicts(self):
        cases = [("a-0001", ALL_PASSED, "approve"), ("a-0002", {**ALL_PASSED, "canary": False}, "reject"),
                 ("a-0003", ALL_PASSED, "reject"),   # 检查说行，人说不行
                 ("a-0004", ALL_PASSED, "approve"), ("a-0005", ALL_PASSED, "approve")]
        for run, evidence, verdict in cases:
            self.submit(run, evidence)
            ka.decide(self.dir, run, self.fp, "shadow", evidence)
            ka.give_verdict(self.dir, run=run, fingerprint=self.fp, verdict=verdict, note="x")
        self.submit("a-0006")
        ka.decide(self.dir, "a-0006", self.fp, "shadow", ALL_PASSED)  # 还没有人的结论：不算
        self.assertEqual(ka.agreement(self.dir), {"compared": 5, "agreed": 4, "streak": 2, "agreed_rejections": 1})


class BrokenRecords(Case):
    def spoil(self, line: str) -> None:
        with open(self.dir / "approvals.jsonl", "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def test_a_line_that_cannot_be_read_approves_nothing_and_crashes_nothing(self):
        # 第八轮审查：approvals.jsonl 里坏了一行，原来每个读它的地方都抛 JSONDecodeError。
        self.submit()
        ka.give_verdict(self.dir, run="a-0007", fingerprint=self.fp, verdict="approve")
        self.assertTrue(ka.decide(self.dir, "a-0007", self.fp, "coordinator").approved)
        for bad in ("{坏的", "[1, 2]", "\"一句话\"", '{"kind": "verdict", "run": "a-0007"'):
            with self.subTest(bad):
                self.spoil(bad)
                d = ka.decide(self.dir, "a-0007", self.fp, "coordinator")
                self.assertEqual((d.approved, d.waiting), (False, True))
                self.assertIn("读不懂", d.note)
                d = ka.decide(self.dir, "a-0007", self.fp, "checks", ALL_PASSED)   # checks 档也不许借机自己批
                self.assertEqual((d.approved, d.waiting), (False, True))
                self.assertEqual(len(self.approvals()), 1)
                ka.pending(self.dir), ka.agreement(self.dir), ka.verdict_for(self.dir, "a-0007", self.fp)  # 都不抛
                with self.assertRaises(ka.Refused):   # 坏着的时候不收新的批准：先让人看这份记录
                    ka.give_verdict(self.dir, run="a-0007", fingerprint=self.fp, verdict="approve")
        self.assertEqual(ka.corrupt(self.dir), 4)

    def test_a_rejection_still_counts_when_another_line_is_broken(self):
        self.submit()
        ka.give_verdict(self.dir, run="a-0007", fingerprint=self.fp, verdict="reject", note="不行")
        self.spoil("{坏的")
        d = ka.decide(self.dir, "a-0007", self.fp, "coordinator")
        self.assertEqual((d.approved, d.waiting), (False, False))


class Mode(unittest.TestCase):
    def test_default_and_valid_values(self):
        self.assertEqual(ka.mode_from({}), ("coordinator", ""))
        for mode in ("coordinator", "shadow", "checks"):
            self.assertEqual(ka.mode_from({"kernel_line": {"approver": mode}}), (mode, ""))

    def test_anything_else_is_the_strictest_mode_with_a_complaint(self):
        for raw in ({"kernel_line": {"approver": "auto"}}, {"kernel_line": {"approver": True}}, {"kernel_line": "checks"},
                    {"kernel_line": {"approver": ["checks"]}}):
            mode, problem = ka.mode_from(raw)
            self.assertEqual(mode, "coordinator")
            self.assertIn("approver", problem)


class GuardInPlace(Case):
    def test_guard_counts_only_while_it_keeps_ticking(self):
        kernel_dir = self.home / "kernel"
        self.assertFalse(ka.guard_in_place(kernel_dir, now=1000.0))
        (kernel_dir / "guard").mkdir(parents=True)
        state = kernel_dir / "guard" / "state.json"
        state.write_text("{}")
        os.utime(state, (1000.0, 1000.0))
        self.assertTrue(ka.guard_in_place(kernel_dir, now=1000.0 + ka.GUARD_MAX_SILENCE_SECONDS))
        self.assertFalse(ka.guard_in_place(kernel_dir, now=1001.0 + ka.GUARD_MAX_SILENCE_SECONDS))

    def test_the_guard_must_vouch_for_the_kernel_that_is_running(self):
        # 状态文件新不新不够：看护记下的“最近一份好的”得就是现在运行的这一份，出事才有地方可回。
        kernel_dir = self.home / "kernel"
        f = kernel_dir / "guard" / "state.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        for text, ok in (('{"good": "k1"}', True), ('{"good": "k0"}', False), ('{"good": null}', False),
                         ("{}", False), ("{坏的", False), ('["k1"]', False)):
            with self.subTest(text=text):
                f.write_text(text)
                os.utime(f, (1000.0, 1000.0))
                self.assertEqual(ka.guard_in_place(kernel_dir, now=1001.0, base="k1"), ok)
                self.assertEqual(ka.guard_problem(kernel_dir, "k1", now=1001.0) == "", ok)
        f.write_text('{"good": "k1"}')
        os.utime(f, (1000.0, 1000.0))
        self.assertIn("没在跑", ka.guard_problem(kernel_dir, "k1", now=99999.0))
        (kernel_dir / "guard" / "stopped").write_text("{}")          # 紧急停止之后：看护什么都不做，不算在位
        self.assertIn("已停", ka.guard_problem(kernel_dir, "k1", now=1001.0))
        self.assertFalse(ka.guard_in_place(kernel_dir, now=1001.0))
        (kernel_dir / "guard" / "stopped").unlink()
        self.assertIn("k0", ka.guard_problem(kernel_dir, "k0", now=1001.0) or "k0")


class OnlyTheCommandWritesCoordinatorApprovals(unittest.TestCase):
    def test_no_other_kernel_code_calls_give_verdict(self):
        # 派活进程不会自己产生批准：除了这个模块自己的命令行入口，Kernel 里没有任何地方调用 give_verdict。
        callers = []
        for f in sorted((REPO / "kernel").glob("*.py")):
            for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
                name = node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""
                if name == "give_verdict" and f.name != "kernel_approval.py":
                    callers.append(f"{f.name}:{node.lineno}")
        self.assertEqual(callers, [])
        tree = ast.parse((REPO / "kernel" / "kernel_approval.py").read_text(encoding="utf-8"))
        inside = [fn.name for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef)
                  for node in ast.walk(fn) if isinstance(node, ast.Name) and node.id == "give_verdict"]
        self.assertEqual(sorted(set(inside)), ["main"])


if __name__ == "__main__":
    unittest.main()
