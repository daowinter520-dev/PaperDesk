"""分诊 Agent（ADR-0022）：off / shadow / on 三档。

- off：现状，所有事进决定方的待办，分诊 Agent 不参与；
- shadow：它先给出决定、规则、理由，显示在待办那一项旁边，仍由决定方拍板；内核记下是否一致，`sia triage` 看一致率和分歧；
- on：它的决定直接生效，上交类除外（内核写死的类别、它上交的、答复不合格式的、不是这次 Run 提的单、答到上限的、
  没有决定规则的），决定方可以 `sia overrule` 改判；
- 每个决定都由内核写成工作项上的评论；它的用量记在这次 Run 上；它写不了实现区。

只用假智能体。一条命令重跑：python3 -m unittest tests.test_triage -v
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.test_landing_rules import Case as LandingCase, reviewer_files_issue
from tests.test_parallel import impl_writes, reviewer_note

POLICY = "# 决定方分诊规则\n\n## 规则\n\n### A. 后续单只分两类\n\n### C. 同一处的并进下一件\n\n### G. 极小的后续不单独占 Run\n\n### L. 必须上交给人的类别\n"
ROLE = "# 分诊 Agent 角色说明\n\n答复三行：决定 / 规则 / 理由。\n"


def answers(decision: str = "批准", rules: str = "规则 A", reason: str = "范围小、验收清楚。") -> dict:
    text = "".join(f"{k}：{v}\n" for k, v in (("决定", decision), ("规则", rules), ("理由", reason)) if v)
    return {"turns": [{"write_files": {"answer.md": text}}]}


def suggests_ready(n: int, title: str = "后续：把一处提示改清楚", note: str = "可以做", issue: int = 2) -> dict:
    review = reviewer_files_issue(n, title)
    review["turns"].insert(2, {"result": {"suggest_label": {"issue": issue, "label": "ready-for-agent",
                                                             "note": note}}})
    return review


class Case(LandingCase):
    def triage(self, mode: str, behavior: dict | None, policy: str | None = POLICY, **spec) -> None:
        f = self.home.kernel / "config.json"
        cfg = json.loads(f.read_text())
        d = Path(tempfile.mkdtemp(prefix="sia-triage-docs-"))
        (d / "role.md").write_text(ROLE)
        if policy is not None:
            (d / "policy.md").write_text(policy)
        cfg["decision_maker"] = {"kind": "cli", "triage": mode, "role": str(d / "role.md"),
                                 "policy": str(d / "policy.md"), "goal": str(d / "goal.md"), **spec}
        if behavior is not None:
            cfg["agent"]["behaviors"]["triage"] = behavior
        f.write_text(json.dumps(cfg, ensure_ascii=False))

    def follow_up(self, mode: str, behavior: dict | None, title: str = "后续：把一处提示改清楚", **spec) -> None:
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"}), 2: impl_writes({"sia/two.py": "Y = 1\n"})},
                        reviewers={1: suggests_ready(1, title), 2: reviewer_note(2)}, parallel=2)
        self.triage(mode, behavior, **spec)
        self.approve(1)
        self.home.sia("serve", "--until-idle", timeout=300)

    def inbox(self) -> str:
        return self.home.sia("inbox").stdout

    def open_number(self) -> int:
        items = json.loads((self.home.kernel / "channel" / "inbox.json").read_text())["items"]
        return next(i["number"] for i in items if i["status"] == "open")

    def items(self) -> dict:
        return json.loads((self.home.kernel / "state" / "items.json").read_text())

    def triage_calls(self) -> list:
        return [c for a in self.home.attempts() for c in a["calls"] if c["role"] == "triage"]


class Off(Case):
    def test_off_is_todays_behaviour(self):
        self.follow_up("off", answers())
        self.assertEqual(self.home.attempts()[0]["status"], "waiting")
        self.assertNotIn("分诊 Agent", self.inbox())
        self.assertEqual(self.triage_calls(), [])
        self.assertIn("没开", self.home.sia("triage").stdout)


class Shadow(Case):
    def test_the_suggestion_sits_next_to_the_item_and_agreement_is_counted(self):
        self.follow_up("shadow", answers())
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "waiting")  # 仍由决定方拍板
        self.assertIn("▸ 分诊 Agent 的建议：批准；规则 A；理由：范围小、验收清楚。", self.inbox())
        self.assertEqual(len(self.triage_calls()), 1)  # 用量记在这次 Run 上
        self.assertFalse((Path(a["workspace"]) / "impl" / "answer.md").exists())  # 写不了实现区
        r = self.home.sia("accept", str(self.open_number()), "同意，小而明确")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.serve()
        self.assertTrue(self.items()["2"]["approved"] or self.home.gh.get_issue(2)["state"] == "closed")
        # 决定方在待办里答的，也由内核写成评论留痕。
        comments = "\n".join(self.home.gh.get_issue(2)["comments"])
        self.assertIn("决定方对「把 #2 标成 ready-for-agent」的决定：批准", comments)
        self.assertIn("说明：同意，小而明确", comments)
        stats = self.home.sia("triage").stdout
        self.assertIn("和你一致 1 件（一致率 100%），不一致 0 件", stats)

    def test_a_disagreement_is_listed(self):
        self.follow_up("shadow", answers())
        self.home.sia("reject", str(self.open_number()), "先攒着")
        stats = self.home.sia("triage").stdout
        self.assertIn("不一致 1 件", stats)
        self.assertIn("#2 它：批准（规则 A）；你：不批（先攒着）", stats)

    def test_a_question_gets_a_suggestion_and_the_answers_are_shown_side_by_side(self):
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"}, ask="要不要给新函数加注释？")}, parallel=2)
        self.triage("shadow", answers(decision="加一行简短注释", rules="规则 G", reason="小事"))
        self.approve(1)
        self.home.sia("serve", "--until-idle", timeout=300)
        self.assertIn("▸ 分诊 Agent 的建议：加一行简短注释；规则 G", self.inbox())
        self.home.sia("answer", str(self.open_number()), "不用加")
        self.serve()
        self.assertEqual(self.home.attempts()[0]["status"], "succeeded")
        self.assertIn("它：加一行简短注释；你：不用加", self.home.sia("triage").stdout)
        self.assertIn("说明：不用加", "\n".join(self.home.gh.get_issue(1)["comments"]))


class On(Case):
    def test_its_approval_takes_effect_leaves_a_trace_and_can_be_overruled(self):
        self.follow_up("on", answers(), )
        by_item = {a["item"]["number"]: a for a in self.home.attempts()}
        self.assertEqual(by_item[1]["status"], "succeeded")
        self.assertIn(2, by_item)  # 不等人：批准后照样等来源换上再派（#100），然后做了
        ev = self.home.events()
        installed = next(i for i, e in enumerate(ev) if e["event"] == "version_installed")
        started = next(i for i, e in enumerate(ev) if e["event"] == "attempt_started" and e.get("item") == 2)
        self.assertLess(installed, started)
        comments = "\n".join(self.home.gh.get_issue(2)["comments"])
        self.assertIn("分诊 Agent（代决定方）对「把 #2 标成 ready-for-agent」的决定：批准", comments)
        self.assertIn("规则：规则 A", comments)
        self.assertIn("【分诊 1】批准", self.inbox())

    def test_overrule(self):
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"})},
                        reviewers={1: suggests_ready(1)}, parallel=2)
        self.triage("on", answers(decision="不批准并攒着（等 #1）", rules="规则 A、规则 G", reason="太小"))
        self.approve(1)
        self.serve()
        self.assertFalse(self.items().get("2", {}).get("approved"))
        r = self.home.sia("overrule", "1", "这一项现在就要做")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.items()["2"]["approved"])
        self.assertIn("决定方改判：批准", "\n".join(self.home.gh.get_issue(2)["comments"]))
        self.assertNotEqual(self.home.sia("overrule", "1", "再改").returncode, 0)

    def test_close_closes_the_issue(self):
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"})},
                        reviewers={1: suggests_ready(1)}, parallel=2)
        self.triage("on", answers(decision="不批准并关掉", rules="规则 A、规则 G", reason="只是措辞"))
        self.approve(1)
        self.serve()
        self.assertEqual(self.home.gh.get_issue(2)["state"], "closed")

    def test_it_answers_a_question_directly(self):
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"}, ask="要不要给新函数加注释？")}, parallel=2)
        self.triage("on", answers(decision="加一行简短注释", rules="规则 G", reason="小事"))
        self.approve(1)
        self.serve()
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertIn("加一行简短注释", json.dumps(a["answers"], ensure_ascii=False))


class Materials(Case):
    def test_the_kernel_hands_in_the_facts(self):
        """演练（docs/research/triage-rehearsal.md）：只看标题只能对一半，内核要把材料递全。"""
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"})},
                        reviewers={1: suggests_ready(1, note="来源已换上，可以做", issue=3)}, parallel=2)
        self.triage("shadow", answers())
        self.approve(1)
        other = self.home.gh.create_issue("排着的另一件", "正文")  # #2；把关方提的后续单是 #3
        self.serve_until_idle()
        rec = json.loads((self.home.kernel / "channel" / "triage.json").read_text())["items"][0]
        m = rec["matter"]
        for part in ("问题类别：批不批", "#3 的正文原文", "把关方建议原文：\n来源已换上，可以做",
                     "来源 Run 的状态：第 1 次 Run（a-0001），进行中（还没换上）",
                     "当前未关闭的工作项（编号、标题、状态）：", f"#{other} 排着的另一件（",
                     "同一来源 Run 此前提过的后续单：", "把关方建议里对来源状态等事实的自述不作数"):
            self.assertIn(part, m)

    def test_the_runs_in_progress_and_their_items_are_handed_in(self):
        """正式运行：分诊 Agent 说它看不到进行中的工作项清单。内核从自己的记录递进去，GitHub 连不上也有。"""
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"})},
                        reviewers={1: suggests_ready(1, issue=2)}, parallel=2)
        self.triage("shadow", answers())
        self.approve(1)
        self.serve_until_idle()
        m = json.loads((self.home.kernel / "channel" / "triage.json").read_text())["items"][0]["matter"]
        self.assertIn("进行中的 Run（还没结束的，内核记录）：", m)
        self.assertIn("- 第 1 次 Run（a-0001）：做工作项 #1", m)

    def serve_until_idle(self):
        self.home.sia("serve", "--until-idle", timeout=300)


class MergeAndMissing(Case):
    def test_merge_into_an_open_item(self):
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"})},
                        reviewers={1: suggests_ready(1, issue=3)}, parallel=2)
        self.triage("on", answers(decision="并入 #2", rules="规则 C", reason="同一处"))
        self.approve(1)
        target = self.home.gh.create_issue("目标单", "原来的正文")  # #2；把关方提的后续单是 #3
        self.serve()
        self.assertIn("并入 #3", self.home.gh.get_issue(target)["body"])
        self.assertIn("原来的正文", self.home.gh.get_issue(target)["body"])
        self.assertEqual(self.home.gh.get_issue(3)["state"], "closed")

    def test_merge_into_an_unknown_item_goes_to_a_person(self):
        self.follow_up("on", answers(decision="并入 #99", rules="规则 C", reason="同一处"))
        self.assertEqual(self.home.attempts()[0]["status"], "waiting")
        self.assertIn("要并入的 #99 不在未关闭工作项清单里", self.inbox())

    def test_missing_material_is_counted_apart(self):
        self.follow_up("shadow", answers(decision="缺材料：#2 的验收条件", rules="规则 A", reason="正文没写"))
        self.home.sia("reject", str(self.open_number()), "先不做")
        stats = self.home.sia("triage").stdout
        self.assertIn("它上交给人的 0 件；说缺材料的 1 件", stats)  # 批单类
        self.assertIn("#2 的验收条件", stats)


class OnStillGoesToAPerson(Case):
    def held(self, behavior, title: str = "后续：把一处提示改清楚", **spec) -> str:
        self.follow_up("on", behavior, title, **spec)
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "waiting", a["reason"])
        return self.inbox()

    def test_when_it_hands_over(self):
        self.assertIn("分诊 Agent 的建议：上交给人；规则 L",
                      self.held(answers(decision="上交给人", rules="规则 L", reason="拿不准 (a)")))

    def test_kernel_matters_by_the_title(self):
        self.assertIn("（内核：涉及内核变更，这类由人决定）", self.held(answers(), "后续：放宽内核的时长上限"))

    def test_kernel_files_named_in_the_suggestion(self):
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"}), 2: impl_writes({"sia/two.py": "Y = 1\n"})},
                        reviewers={1: suggests_ready(1, note="会动 kernel/workflow_host.py 的一处"),
                                   2: reviewer_note(2)}, parallel=2)
        self.triage("on", answers())
        self.approve(1)
        self.home.sia("serve", "--until-idle", timeout=300)
        self.assertEqual(self.home.attempts()[0]["status"], "waiting")
        self.assertIn("会动内核的文件（kernel/workflow_host.py）", self.inbox())

    def test_a_missing_reason(self):
        self.assertIn("不是固定的三行格式", self.held(answers(reason="")))

    def test_a_rule_that_does_not_exist(self):
        self.assertIn("决定规则里没有的规则 Z", self.held(answers(rules="规则 Z")))

    def test_without_a_policy(self):
        self.assertIn("没有分诊 Agent 的角色说明或决定规则", self.held(answers(), policy=None))

    def test_the_per_run_cap(self):
        self.assertIn("到了上限", self.held(answers(), max_per_run=0))
        self.assertEqual(self.triage_calls(), [])


class PerCategory(Case):
    def triage_split(self, labels: str, questions: str, behavior: dict) -> None:
        self.triage("off", behavior)
        f = self.home.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg["decision_maker"]["triage"] = {"labels": labels, "questions": questions}
        f.write_text(json.dumps(cfg, ensure_ascii=False))

    def test_labels_on_questions_off(self):
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"}, ask="要不要给新函数加注释？")},
                        reviewers={1: suggests_ready(1)}, parallel=2)
        self.triage_split("on", "off", answers())
        self.approve(1)
        self.home.sia("serve", "--until-idle", timeout=300)
        self.assertNotIn("分诊 Agent 的建议", self.inbox())  # 提问照旧直接给人
        self.assertEqual(self.triage_calls(), [])
        self.home.sia("answer", str(self.open_number()), "不用加")
        self.serve()
        self.assertEqual(len(self.triage_calls()), 1)  # 批单那件由它定了
        rec = json.loads((self.home.kernel / "channel" / "triage.json").read_text())["items"][0]
        self.assertEqual((rec["kind"], rec["final"]["by"], rec["final"]["decision"]), ("approval", "triage", "approve"))
        self.assertIn(2, {(a.get("item") or {}).get("number") for a in self.home.attempts()})

    def test_stats_are_split_and_questions_get_the_source_state(self):
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"}, ask="要不要给新函数加注释？")}, parallel=2)
        self.triage_split("off", "shadow", answers(decision="缺材料：#1 的来源 Run 状态", rules="规则 A", reason="x"))
        self.approve(1)
        self.home.sia("serve", "--until-idle", timeout=300)
        rec = json.loads((self.home.kernel / "channel" / "triage.json").read_text())["items"][0]
        self.assertIn("来源 Run 的状态：#1 不是哪次 Run 提的后续单", rec["matter"])
        self.assertIn("前提（blocked_by）：没有。", rec["matter"])
        stats = self.home.sia("triage").stdout
        self.assertIn("批不批后续单（labels）现在是 off 档，Run 中途提问（questions）现在是 shadow 档", stats)
        self.assertIn("批不批后续单（labels）：\n- 还没有处理过。", stats)
        self.assertIn("说缺材料的 1 件", stats)


class TonightsObservations(Case):
    """正式运行 seed-launch-13 之后的观察：内核提醒递给分诊 Agent、字面筛查的命中留样本、对照结果可更正。"""

    def test_the_kernel_reminder_is_handed_to_the_triage_agent(self):
        review = suggests_ready(1)
        review["turns"][1]["result"]["file_issue"]["body"] = "验收：改 kernel/supervisor.py 的 status，并同步 docs/adr/0022。"
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"})}, reviewers={1: review}, parallel=2)
        self.triage("shadow", answers())
        self.approve(1)
        self.home.sia("serve", "--until-idle", timeout=300)
        rec = json.loads((self.home.kernel / "channel" / "triage.json").read_text())["items"][0]
        self.assertIn("内核提醒：正文要求改受保护的路径（kernel/supervisor.py）", rec["matter"])
        self.assertIn("SIA 的实例改不了", rec["matter"])

    def test_each_literal_hit_keeps_the_word_and_its_sentence(self):
        self.follow_up("on", answers(), "后续：放宽内核的时长上限。别的不动")
        rec = json.loads((self.home.kernel / "channel" / "triage.json").read_text())["items"][0]
        self.assertEqual([(h["category"], h["word"]) for h in rec["screen_hits"]], [("kernel", "内核"), ("limits", "放宽")])
        self.assertEqual(rec["screen_hits"][0]["sentence"], "后续：放宽内核的时长上限。")
        stats = self.home.sia("triage").stdout
        self.assertIn("字面筛查命中（共 1 件", stats)
        self.assertIn("「内核」（kernel）：后续：放宽内核的时长上限。", stats)

    def test_the_decision_maker_can_correct_a_comparison(self):
        self.follow_up("shadow", answers())
        self.home.sia("reject", str(self.open_number()), "另开替代单")
        self.assertIn("不一致 1 件", self.home.sia("triage").stdout)
        r = self.home.sia("triage-note", "1", "agree", "我另开了替代单，决定其实一样")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        stats = self.home.sia("triage").stdout
        self.assertIn("和你一致 1 件（一致率 100%）（其中 1 件是你更正过的）", stats)
        self.assertIn("【分诊 1】改记为一致（原来记的是不一致）：我另开了替代单", stats)
        self.assertNotEqual(self.home.sia("triage-note", "9", "agree", "x").returncode, 0)
        self.assertNotEqual(self.home.sia("triage-note", "1", "disagree").returncode, 0)  # 没写原因


class Config(unittest.TestCase):
    def test_a_wrong_mode_is_refused_plainly(self):
        from kernel import decision
        from kernel.limits import ConfigError
        with self.assertRaises(ConfigError) as e:
            decision.from_config({"decision_maker": {"kind": "cli", "triage": "yes"}}, Path("/tmp"))
        self.assertIn("shadow", str(e.exception))
        with self.assertRaises(ConfigError):
            decision.from_config({"decision_maker": {"kind": "cli", "triage": {"labels": "maybe"}}}, Path("/tmp"))
        decision.from_config({"decision_maker": {"kind": "cli", "triage": {"labels": "shadow"}}}, Path("/tmp"))


if __name__ == "__main__":
    unittest.main()
