"""第二批：换上那一段和派活的几条规矩（任务单 #100、#90，以及正式运行里暴露的几件事）。

- 后续工作项要等提出它的那次 Run 换上才派；没换上就撤下批准（#100）；
- 碰了归内核的文件：交回动手方改正，交回后仍然碰才拒绝；
- 合并冲突的文件在运行版本里已被删掉：写明是第几版删的；
- 决定方的答复，之后给动手方和把关方的材料里都附上；
- 只动 docs/research 的候选不做防砖化检查（#90）；
- 排队行不列已关闭的 issue；
- "别人的改动不见了"单独计数、合并冲突交回时初步列出不见的行、因合并交回过的再次过审后优先换上（a-0064）。

只用假智能体、假 GitHub。一条命令重跑：python3 -m unittest tests.test_landing_rules -v
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import unittest
from pathlib import Path

from kernel import supervisor, version_flow, versions
from tests.test_parallel import Case as ParallelCase, impl_writes, reviewer_note


def reviewer_files_issue(n: int, title: str) -> dict:
    note = reviewer_note(n)
    note["turns"] = [note["turns"][0], {"result": {"file_issue": {"title": title, "body": "后续要做的事。"}}},
                     {"result": {"done": True}}]
    return note


class Case(ParallelCase):
    def kernel(self) -> supervisor.Kernel:
        return supervisor.Kernel(self.home.path)

    def wait(self, cond, what: str, timeout: float = 120) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return
            time.sleep(0.2)
        self.fail(f"等不到：{what}")


# ====================================================================== #100 后续工作项等来源 Run 换上

class FollowUpsWaitForTheirSource(Case):
    def test_follow_up_is_held_until_its_source_lands_then_dispatched(self):
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"}, sleep=3), 2: impl_writes({"sia/two.py": "Y = 1\n"})},
                        reviewers={1: reviewer_files_issue(1, "后续"), 2: reviewer_note(2)}, parallel=2)
        self.approve(1)
        p = self.home.background("serve", "--until-idle")
        self.wait(lambda: any(i["number"] == 2 for i in self.home.gh.list_issues()), "第 1 次 Run 提出后续项")
        self.home.sia("approve", "2")
        a1 = self.home.attempts()[0]
        if a1["status"] == "running" or a1.get("phase") != "done":
            self.assertIn("#2（等第 1 次尝试换上）", self.home.sia("status").stdout)
        out, err = p.communicate(timeout=300)
        self.assertNotIn("Traceback", out + err)
        by_item = {a["item"]["number"]: a for a in self.home.attempts()}
        self.assertEqual(by_item[1]["status"], "succeeded")
        self.assertEqual(by_item[2]["status"], "succeeded")
        ev = self.home.events()
        installed = next(i for i, e in enumerate(ev) if e["event"] == "version_installed" and e["attempt"] == by_item[1]["id"])
        started = next(i for i, e in enumerate(ev) if e["event"] == "attempt_started" and e.get("item") == 2)
        self.assertLess(installed, started)

    def test_follow_up_of_a_source_that_did_not_land_loses_its_approval(self):
        failing = impl_writes({"sia/one.py": "X = 1\n"}, sleep=2)
        failing["turns"][-1] = {"result": {"give_up": "做不了"}}
        review = reviewer_files_issue(1, "后续")
        review["turns"][0] = {"result": {"verdict": "fail", "report": "不行"}}
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"}, sleep=2), 2: impl_writes({"sia/two.py": "Y = 1\n"})},
                        reviewers={1: review, 2: reviewer_note(2)}, parallel=2)
        self.approve(1)
        k = self.kernel()
        # 直接模拟：第 1 次 Run 提出了 #2、决定方批准了，然后第 1 次 Run 失败了。
        self.home.gh.create_issue("后续", "后续要做的事。")
        from kernel import workflow_host
        self.home.sia("approve", "2")
        workflow_host.Items(k.kernel_dir).set_source(2, "a-0001")
        self.home.setup({1: failing, 2: impl_writes({"sia/two.py": "Y = 1\n"})},
                        reviewers={1: review, 2: reviewer_note(2)}, parallel=2)
        self.serve(expect=0)
        by_item = {a["item"]["number"]: a for a in self.home.attempts()}
        self.assertEqual(by_item[1]["status"], "failed")
        self.assertNotIn(2, by_item)
        self.assertFalse(workflow_host.Items(k.kernel_dir).get(2)["approved"])
        withdrawn = self.home.events("approval_withdrawn")
        self.assertIn("它依赖的那一版没有换上", withdrawn[0]["why"])


class FollowUpsApprovedByAccept(Case):
    """正式运行里的两次（a-0094、a-0095）：后续项经把关方的分诊建议、决定方 accept 批准，
    以及旧内核提的后续没有记来源——都要等来源 Run 换上。"""

    def test_follow_up_approved_through_the_triage_suggestion_waits_too(self):
        review = reviewer_files_issue(1, "后续")
        review["turns"].insert(2, {"result": {"suggest_label": {"issue": 2, "label": "ready-for-agent",
                                                                 "note": "可以做"}}})
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"}), 2: impl_writes({"sia/two.py": "Y = 1\n"})},
                        reviewers={1: review, 2: reviewer_note(2)}, parallel=2)
        self.approve(1)
        self.serve()
        by_item = {a["item"]["number"]: a for a in self.home.attempts()}
        self.assertEqual((by_item[1]["status"], by_item[2]["status"]), ("succeeded", "succeeded"))
        self.assertTrue(any(e["issue"] == 2 for e in self.home.events("item_approved")))
        ev = self.home.events()
        installed = next(i for i, e in enumerate(ev) if e["event"] == "version_installed" and e["attempt"] == by_item[1]["id"])
        started = next(i for i, e in enumerate(ev) if e["event"] == "attempt_started" and e.get("item") == 2)
        self.assertLess(installed, started)

    def test_follow_up_without_a_recorded_source_is_found_in_the_records(self):
        from kernel import workflow_host
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"})}, parallel=2)
        self.approve(1)
        k = self.kernel()
        cfg, _ = k._config()
        a = k._new_attempt("提后续的那次", cfg)
        n = self.home.gh.create_issue("后续", "后续要做的事。")
        k.record.event("kernel_op", a["id"], op="file_issue", ok=True, data={"issue": n}, output="")  # 旧内核也记这一条
        self.home.sia("approve", str(n))
        rec = workflow_host.Items(k.kernel_dir).get(n)
        self.assertNotIn("source", rec)
        self.assertEqual(workflow_host.source_state(k, n, rec)[0], "waiting")
        self.assertIn(f"#{n}（等第 {a['number']} 次尝试换上）", self.home.sia("status").stdout)
        # 那次 Run 失败之后决定方才批准的：明知如此，不撤批准。
        k._finish(a, "failed", "测试")
        time.sleep(1.1)
        self.home.sia("approve", str(n))
        rec = workflow_host.Items(k.kernel_dir).get(n)
        self.assertFalse(workflow_host.source_waiting(k, n, rec))
        self.assertTrue(workflow_host.Items(k.kernel_dir).get(n)["approved"])


# ====================================================================== 碰了归内核的文件：先交回

class KernelFilesAreHandedBack(Case):
    def test_touching_a_kernel_file_is_handed_back_and_fixed(self):
        wrong = impl_writes({"docs/adr/0099-my-decision.md": "# 我的决定\n", "sia/x.py": "X = 1\n"})
        wrong["when_prompt"] = {"碰了归内核的文件": {"turns": [
            {"delete_files": ["docs/adr/0099-my-decision.md"],
             "write_files": {"docs/adr/1001-my-decision.md": "# 我的决定\n"}, "commit": "改编号",
             "result": {"handoff": "review"}},
            {"result": {"done": "做完了"}}]}}
        self.home.setup({1: wrong}, parallel=2)
        self.approve(1)
        self.serve()
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertTrue(self.home.events("kernel_files_handed_back"))
        tree = self.home.store().tree(self.home.store().current())
        self.assertTrue((tree / "docs/adr/1001-my-decision.md").is_file())
        self.assertFalse((tree / "docs/adr/0099-my-decision.md").exists())

    def test_still_touching_after_the_hand_back_is_rejected(self):
        wrong = impl_writes({"docs/adr/0099-my-decision.md": "# 我的决定\n"})
        self.home.setup({1: wrong}, parallel=2)
        self.approve(1)
        self.serve()
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "failed")
        self.assertIn("已经交回动手方改过一次，仍然碰了", a["reason"])


# ====================================================================== 决定方的答复两方都看到

class AnswersReachBothSides(Case):
    def test_reviewer_sees_the_answer_given_to_the_implementer(self):
        self.home.setup({1: impl_writes({"sia/x.py": "X = 1\n"}, ask="X 要不要等于 1？")}, parallel=2,
                        decision={"kind": "fake", "answers": ["要，X 必须等于 1。"]})
        self.approve(1)
        self.serve()
        reviewer = [c for c in self.home.calls() if c["role"] == "reviewer"]
        self.assertTrue(reviewer)
        self.assertIn("决定方在这次 Run 里的答复", reviewer[0]["prompt"])
        self.assertIn("要，X 必须等于 1。", reviewer[0]["prompt"])
        self.assertEqual(self.home.attempts()[0]["answers"][0]["answer"], "要，X 必须等于 1。")


# ====================================================================== #90 只动研究记录不做防砖化检查

class ResearchOnlySkipsTheSelfCheck(Case):
    def test_research_only_candidate_lands_without_the_self_check(self):
        self.home.setup({1: impl_writes({"docs/research/topic.md": "# 研究\n"})}, parallel=2)
        self.approve(1)
        self.serve()
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertIn("没有做防砖化检查", a["reason"])
        self.assertFalse(self.home.events("self_check_started"))
        self.assertTrue(self.home.events("self_check_skipped"))
        from kernel import query
        self.assertFalse(query.versions(self.home.path)[-1].self_check)

    def test_one_more_code_file_brings_the_self_check_back(self):
        self.home.setup({1: impl_writes({"docs/research/topic.md": "# 研究\n", "sia/x.py": "X = 1\n"})}, parallel=2)
        self.approve(1)
        self.serve()
        self.assertTrue(self.home.events("self_check_started"))
        from kernel import query
        self.assertTrue(query.versions(self.home.path)[-1].self_check)


# ====================================================================== 排队行不列已关闭的 issue

class ClosedIssuesLeaveTheQueue(Case):
    def test_closed_approved_issue_is_dropped_from_the_queue(self):
        self.home.setup({1: impl_writes({"sia/x.py": "X = 1\n"})}, parallel=2)
        n = self.approve(1)[0]
        extra = self.home.file_and_approve(title="被手动关掉的")
        self.home.gh.close(extra, "决定方手动关掉")
        self.assertIn(f"#{extra}", self.home.sia("status").stdout)
        self.serve()
        status = self.home.sia("status").stdout
        self.assertNotIn(f"#{extra}", status.split("\n\n")[1] if "\n\n" in status else status)
        self.assertTrue(any(e["issue"] == extra for e in self.home.events("approval_cleared")))
        self.assertEqual([a["item"]["number"] for a in self.home.attempts()], [n])


# ====================================================================== 换上那一段的规矩（直接对版本库做）

class LandingRules(Case):
    """在一个真实的主目录里准备好版本库和一次停在换上那一段的尝试，直接调用换上那一段的代码。"""

    def setUp(self) -> None:
        super().setUp()
        self.home.setup({1: impl_writes({"sia/x.py": "X = 1\n"})}, parallel=2)
        self.k = self.kernel()
        self.cfg, _ = self.k._config()
        self.st = versions.VersionStore(self.k.kernel_dir)

    def version(self, files: dict, delete: tuple[str, ...] = ()) -> int:
        """在当前运行版本上改几个文件，存成新的一版。"""
        tmp = self.home.path / "tmp-tree" / "tree"  # install 会删掉它的上一级目录
        shutil.rmtree(tmp.parent, ignore_errors=True)
        tmp.parent.mkdir()
        self.st.fresh_copy(tmp, self.st.current())
        for rel, text in files.items():
            (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
            (tmp / rel).write_text(text)
        for rel in delete:
            (tmp / rel).unlink()
        return self.st.install(tmp, "测试", "0", "t", self.st.current())

    def attempt_with_candidate(self, files: dict, delete: tuple[str, ...] = ()) -> dict:
        a = self.k._new_attempt("测试", self.cfg)
        impl = Path(a["workspace"]) / "impl"
        for rel, text in files.items():
            (impl / rel).parent.mkdir(parents=True, exist_ok=True)
            (impl / rel).write_text(text)
        for rel in delete:
            (impl / rel).unlink()
        cand = self.st.stage(a["id"], impl)
        from kernel import ownership
        ownership.strip(cand)
        a.update(status="succeeded", phase="verify", change_note="测试", work_calls=0)
        self.k._save(a)
        return a

    def seed(self) -> None:
        self.k._lock()
        from kernel import version_flow as vf
        vf.prepare(self.k, {"workspace": str(self.home.path / "work" / "seed")}, self.cfg)

    def test_conflict_on_a_file_the_running_version_deleted_says_which_version(self):
        self.seed()
        base = self.version({"sia/old.py": "A = 1\n"})
        a = self.attempt_with_candidate({"sia/old.py": "A = 2\n"})
        a["base_version"] = base
        self.version({"sia/other.py": "B = 1\n"})
        gone = self.version({}, delete=("sia/old.py",))
        version_flow._catch_up(self.k, a, supervisor)
        self.assertEqual(a["phase"], "work")
        self.assertIn(f"这个文件已被第 {gone} 版删除", a["merge_note"])
        self.assertTrue(a["landing_priority"])

    def test_conflict_hand_back_also_lists_lines_of_others_that_look_lost(self):
        self.seed()
        base = self.version({"sia/a.py": "A = 1\n", "sia/b.py": "B = 1\n"})
        a = self.attempt_with_candidate({"sia/a.py": "A = 2\n"}, delete=("sia/b.py",))  # 删掉了 b.py
        a["base_version"] = base
        self.version({"sia/a.py": "A = 3\n", "sia/b.py": "B = 1\nOTHER = 5\n"})  # 别人往 b.py 加了一行
        version_flow._catch_up(self.k, a, supervisor)
        self.assertIn("合并冲突", a["merge_note"])
        self.assertIn("初步核对", a["merge_note"])
        self.assertIn("A = 3", a["merge_note"])  # 合不上的文件里别人的那一行
        self.assertIn("sia/b.py", a["overwrite_pending"])  # 别人改过、你删掉的文件

    def test_overwrite_is_handed_back_even_after_merge_hand_backs_ran_out(self):
        self.seed()
        base = self.version({"sia/b.py": "B = 1\n"})
        a = self.attempt_with_candidate({"sia/b.py": "B = 2\n"})
        a.update(base_version=base, merge_rounds=version_flow.MAX_HAND_BACKS, first_base=base)
        cand = self.st.candidates / a["id"] / "tree"
        out = version_flow._overwrite_found(self.k, a, supervisor, self.st, cand, base, {"sia/b.py": ["B = 1"]})
        self.assertIsNone(out)  # 交回了，不是拒绝
        self.assertEqual((a["overwrite_rounds"], a["merge_rounds"]), (1, version_flow.MAX_HAND_BACKS))
        self.assertEqual(a["phase"], "work")
        a2 = self.attempt_with_candidate({"sia/b.py": "B = 2\n"})
        a2.update(base_version=base, overwrite_rounds=version_flow.MAX_OVERWRITE_HAND_BACKS)
        cand = self.st.candidates / a2["id"] / "tree"
        code, _ = version_flow._overwrite_found(self.k, a2, supervisor, self.st, cand, base, {"sia/b.py": ["B = 1"]})
        self.assertEqual(code, supervisor.EXIT_FAILED)

    def test_priority_attempt_goes_right_behind_the_one_landing_now(self):
        line_file = self.k.kernel_dir / "state" / "landing.json"
        line_file.parent.mkdir(parents=True, exist_ok=True)
        import os
        line_file.write_text(json.dumps([{"attempt": "a-0101", "pid": os.getpid()},
                                         {"attempt": "a-0102", "pid": os.getpid()}]))
        self.addCleanup(line_file.unlink, missing_ok=True)
        self.k.worker = True
        self.k.stop_switch.write_text("all")  # 不真的等：排进去就停
        a = self.k._new_attempt("测试", self.cfg)
        a["landing_priority"] = True
        with version_flow._landing_turn(self.k, a, supervisor) as turn:
            self.assertFalse(turn)
        ev = self.home.events("landing_priority")
        self.assertEqual(ev[-1]["ahead"], ["a-0101"])


if __name__ == "__main__":
    unittest.main()


# ====================================================================== 上限和续做：SIA 常驻运行时（正式运行 a-0080 的教训）

class LimitsWhileServing(Case):
    def set_limits(self, **values) -> None:
        f = self.home.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg["limits"].update(values)
        f.write_text(json.dumps(cfg, ensure_ascii=False))

    def resident(self) -> subprocess.Popen:
        p = self.home.background("serve")
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.poll() is None and p.wait()))
        return p

    def stop_resident(self, p: subprocess.Popen) -> None:
        self.home.sia("stop")
        out, err = p.communicate(timeout=120)
        self.assertNotIn("Traceback", out + err)

    def test_resume_while_serving_hands_the_run_to_the_dispatcher(self):
        costly = impl_writes({"sia/x.py": "X = 1\n"})
        costly["turns"][0]["cost"] = 0.6
        self.home.setup({1: costly}, parallel=2,
                        limits_={"per_attempt_usd": 0.5, "per_attempt_minutes": 30, "total_usd": 50})
        self.approve(1)
        self.serve(expect=3)
        self.assertEqual(self.home.attempts()[0]["status"], "limit_reached")
        self.set_limits(per_attempt_usd=10)
        p = self.resident()
        time.sleep(1)  # 让常驻的 SIA 先拿到运行锁
        r = self.home.sia("resume", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("已交给它续做", r.stdout)
        self.wait(lambda: self.home.attempts()[0]["status"] == "succeeded"
                  and self.home.attempts()[0].get("phase") == "done", "续做完成")
        self.stop_resident(p)
        self.assertTrue(self.home.events("resume_requested"))
        self.assertEqual(self.home.attempts()[0]["resumes"], 1)


# ====================================================================== 交审前的检查（a-0092 / #210 的内核变更申请）

class ChecksBeforeReview(Case):
    """编排方案用 {"op": "run_checks"} 让内核在沙箱里对实现区跑仓库自带的检查，拿到通过与否和截断的输出。"""

    def test_run_checks_reports_pass_and_fail_and_leaves_the_work_area_alone(self):
        from kernel import workflow_host
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"})}, parallel=2)
        k = self.kernel()
        cfg, _ = k._config()
        a = k._new_attempt("试跑检查", cfg)
        impl = Path(a["workspace"]) / "impl"
        entry = workflow_host.kernel_op(k, a, {"op": "run_checks", "step": "precheck"})
        self.assertTrue(entry["ok"], entry)
        self.assertTrue(entry["data"]["passed"], entry)
        self.assertIn("Ran ", entry["data"]["output"])
        (impl / "sia" / "test_broken.py").write_text(
            "import unittest\n\nclass T(unittest.TestCase):\n    def test_x(self):\n        self.fail('坏了')\n")
        entry = workflow_host.kernel_op(k, a, {"op": "run_checks"})
        self.assertTrue(entry["ok"])
        self.assertFalse(entry["data"]["passed"])
        self.assertIn("没通过", entry["data"]["summary"])
        self.assertLessEqual(len(entry["data"]["output"]), workflow_host.PRECHECK_OUTPUT_CHARS)
        # 实现区没被动过，副本也收拾掉了。
        self.assertTrue((impl / "sia" / "test_broken.py").exists())
        self.assertFalse((Path(a["workspace"]).parent / f"{a['id']}-precheck").exists())
