"""编排方案的底线（任务单 #14；规格 #1 验收条件 5、5a、5c、5d 的加载来源部分）。

只用假智能体和假决定方，GitHub 用内核的假 GitHub 通道；不调用真实的 Claude Code，不花钱，不联网。

决定方（用户本人的方向："编排不要太死板，就是把claude当作人来的这种信任"）把 #14 里规定固定步骤
顺序的验收条件放宽为"底线被守住"：走哪条路、用哪些技能由实例（这里是按剧本行动的假智能体）
自己决定。所以这些测试检查的是：实例做出选择后 SIA 照办、而且照办的方式守住底线；
不检查"实例是否按规定顺序调用了某个技能"。

一条命令重跑：python3 -m unittest tests.test_orchestration -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from kernel import launcher  # noqa: E402
from kernel.github_channel import FakeGitHub  # noqa: E402

SIA = [sys.executable, str(REPO / "bin" / "sia")]
LIMITS = {"per_attempt_usd": 5.0, "per_attempt_minutes": 10, "total_usd": 50.0}

# ADR-0008 的分工表，在测试里独立写一遍（不从被测代码里取）。
ADR_0008 = {
    "grill-with-docs": "implementer", "to-spec": "implementer", "to-tickets": "implementer",
    "implement": "implementer", "tdd": "implementer", "diagnosing-bugs": "implementer", "pr": "implementer",
    "code-review": "reviewer", "triage": "reviewer", "retro": "reviewer",
}
PREFIX = "/mattpocock-skills:"

PLAN = "我的计划：先改 feature.py，再补测试。这是第 1 次尝试，上一轮被打回是因为漏了边界。"
COMMIT_MSG = "按计划实现（自我说明：我认为这样最稳妥；第 1 次尝试）"


def implementer_ok(extra_first=None):
    """一个普通的动手方剧本：动手 → 交审 → 通过后收尾。"""
    turns = [
        {"result": {"skill": "implement", "args": "照工作项做"}},
        {"write_files": {"feature.py": "def f():\n    return 1\n", ".sia/plan.md": PLAN},
         "commit": COMMIT_MSG, "result": {"handoff": "review"}},
        {"result": {"done": "做完了"}},
    ]
    return {"turns": (extra_first or []) + turns}


NOTE = {"change-note.md": "改了什么：加了 hello 命令。为什么：决定方要求。证据：测试通过。"}
PASS = {"result": {"verdict": "pass", "report": "没找到不该通过的理由"}, "write_files": NOTE}
REVIEWER_PASS = {"turns": [PASS, {"result": {"done": True}}]}


# 防砖化检查（任务单 #13）：内核让候选版本用自己的编排方案做一道标准小自改题。那一段里的
# 提示词没有"工作项 #N"，假智能体就用下面这份外层剧本；测试给的剧本只用于工作项本身。
SELF_CHECK = {
    "implementer": {"turns": [{"result": {"skill": "implement"}},
                              {"follow_self_check": True, "commit": "做自改题", "result": {"handoff": "review"}},
                              {"result": {"done": "做完了"}}]},
    "reviewer": {"turns": [{"result": {"verdict": "pass", "report": "好"}}, {"result": {"done": True}}]},
}


def for_work_items(role: str, behavior: dict) -> dict:
    items = {str(n): behavior for n in range(1, 21)}
    items.update(behavior.get("items", {}))
    return {**SELF_CHECK[role], "items": items}


class Home:
    def __init__(self) -> None:
        self.path = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-orch-")))
        self.kernel = self.path / "kernel"
        self.gh = FakeGitHub(self.kernel / "state" / "fake-github.json")

    def cleanup(self) -> None:
        shutil.rmtree(self.path, ignore_errors=True)

    def config(self, implementer: dict, reviewer: dict | None = None, decision: dict | None = None) -> None:
        cfg = {"limits": LIMITS, "sia_code_dir": str(REPO / "sia"),
               "agent": {"adapter": "fake", "behaviors": {
                   "implementer": for_work_items("implementer", implementer),
                   "reviewer": for_work_items("reviewer", reviewer or REVIEWER_PASS)}},
               "github": {"kind": "fake"},
               "decision_maker": {"kind": "fake", **(decision or {})}}
        self.kernel.mkdir(parents=True, exist_ok=True)
        (self.kernel / "config.json").write_text(json.dumps(cfg, ensure_ascii=False))

    def sia(self, *args: str, timeout: float = 120) -> subprocess.CompletedProcess:
        return subprocess.run([*SIA, "--home", str(self.path), *args], capture_output=True, text=True,
                              timeout=timeout)

    def file_and_approve(self, title="给 SIA 加一条 hello 命令", body="验收条件：运行 hello 输出 hi。",
                         blocked_by=()) -> int:
        n = self.gh.create_issue(title, body, blocked_by=blocked_by)
        r = self.sia("approve", str(n))
        assert r.returncode == 0, r.stdout + r.stderr
        return n

    def events(self, kind: str | None = None) -> list[dict]:
        f = self.kernel / "records" / "events.jsonl"
        ev = [json.loads(x) for x in f.read_text().splitlines() if x.strip()]
        return [e for e in ev if kind is None or e["event"] == kind]

    def calls(self) -> list[dict]:
        """工作项本身的调用（不含防砖化检查那一段）。"""
        out = []
        for f in sorted((self.path / "work").glob("*/*/.sia/fake-calls.jsonl")):
            if f.parent.parent.parent.name.endswith("-check"):
                continue
            out += [json.loads(x) for x in f.read_text().splitlines() if x.strip()]
        return out

    def attempts(self) -> list[dict]:
        d = self.kernel / "state" / "attempts"
        return sorted((json.loads(p.read_text()) for p in d.glob("*.json")), key=lambda a: a["number"])

    def decision_log(self) -> list[dict]:
        f = self.kernel / "channel" / "decision-log.jsonl"
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def git_log(self, repo: Path) -> list[str]:
        r = subprocess.run(["git", "-C", str(repo), "log", "--format=%s%n%b%n%an%n%ad"],
                           capture_output=True, text=True, check=True)
        return [x for x in r.stdout.splitlines() if x.strip()]


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Home()
        self.addCleanup(self.home.cleanup)

    def serve(self, expect: int = 0) -> subprocess.CompletedProcess:
        r = self.home.sia("serve")
        self.assertEqual(r.returncode, expect, r.stdout + r.stderr)
        return r


# ====================================================================== 验收 1：斜杠命令与分工表


class SlashCommandsFollowTheDivisionOfLabour(Case):
    def test_implementer_is_briefed_not_scripted(self):
        # 第一轮给的是角色说明，不是某个技能的斜杠命令：走哪条路由实例自己判断。
        self.home.config(implementer=implementer_ok())
        self.home.file_and_approve()
        self.serve()
        first = self.home.calls()[0]
        self.assertEqual(first["skill"], "")
        for must in ("动手方", "由你判断", "grill-with-docs", "决定方", "交给把关方", "子智能体", "验收条件"):
            self.assertIn(must, first["prompt"])

    def test_every_skill_is_started_by_slash_command_for_the_role_in_adr_0008(self):
        self.home.config(
            implementer=implementer_ok(extra_first=[
                {"result": {"skill": "grill-with-docs", "args": "先问清楚"}},
                {"result": {"skill": "code-review"}},  # 动手方想自己启动把关方的技能
            ]),
            reviewer={"turns": [{"result": {"verdict": "pass", "report": "好"}, "write_files": NOTE},
                                {"result": {"skill": "retro", "args": "复盘"}},
                                {"result": {"done": True}}]})
        self.home.file_and_approve()
        self.serve()
        calls = self.home.calls()
        skills = [(c["role"], c["skill"]) for c in calls if c["skill"]]
        self.assertEqual(skills, [("implementer", "grill-with-docs"), ("implementer", "implement"),
                                  ("reviewer", "code-review"), ("reviewer", "retro")])
        for c in calls:
            prompt = c["session_prompts"][-1]
            if c["skill"]:
                self.assertTrue(prompt.startswith(PREFIX + c["skill"]), prompt[:80])
                self.assertEqual(ADR_0008[c["skill"]], c["role"])
        # 动手方要求启动 code-review：SIA 没有启动，而是告诉它这个技能归把关方。
        refused = [c for c in calls if c["role"] == "implementer" and "归把关方" in c["session_prompts"][-1]]
        self.assertEqual(len(refused), 1)

    def test_skill_turns_continue_the_same_session(self):
        self.home.config(implementer=implementer_ok(extra_first=[{"result": {"skill": "grill-with-docs"}}]))
        self.home.file_and_approve()
        self.serve()
        impl = [c for c in self.home.calls() if c["role"] == "implementer"]
        self.assertEqual(len({c["session"] for c in impl}), 1, "动手方的各轮应在同一会话里")
        rev = [c for c in self.home.calls() if c["role"] == "reviewer"]
        self.assertNotIn(rev[0]["session"], {c["session"] for c in impl}, "两个实例的会话相互独立")


# ====================================================================== 验收 2：小改进与大改进（由实例自己判断）


class SmallAndLargeImprovements(Case):
    def test_small_improvement_chosen_by_the_instance_is_done_in_one_attempt_without_spec(self):
        self.home.config(implementer=implementer_ok(extra_first=[
            {"result": {"skill": "grill-with-docs"}}]))
        n = self.home.file_and_approve()
        r = self.serve()
        self.assertIn(f"#{n}", r.stdout)
        self.assertEqual(self.home.gh.get_issue(n)["state"], "closed")
        self.assertEqual([a["status"] for a in self.home.attempts()], ["succeeded"])
        self.assertEqual([i["number"] for i in self.home.gh.list_issues()], [n], "小改进不拆规格和任务单")

    def test_instance_may_skip_grilling_and_go_straight_to_tdd(self):
        # 没有写死的顺序：实例认为是明确的小改动，直接 tdd，也能做完。
        impl = implementer_ok()
        impl["turns"][0] = {"result": {"skill": "tdd", "args": "先写测试"}}
        self.home.config(implementer=impl)
        self.home.file_and_approve()
        self.serve()
        self.assertEqual([c["skill"] for c in self.home.calls() if c["skill"]], ["tdd", "code-review"])
        self.assertEqual(self.home.attempts()[0]["status"], "succeeded")

    def test_large_improvement_spec_then_tickets_then_tickets_done_in_dependency_order(self):
        spec = {"title": "规格：hello 命令族", "body": "验收：hello、hello --name 都能用。"}
        tickets = {"parent": 2, "tickets": [
            {"key": "t1", "title": "加 hello", "body": "验收：hello 输出 hi。"},
            {"key": "t2", "title": "加 --name", "body": "验收：hello --name x 输出 hi x。", "blocked_by": ["t1"]}]}
        feature = {"turns": [{"result": {"skill": "grill-with-docs"}},
                             {"result": {"skill": "to-spec"}},
                             {"result": {"submit_spec": spec}},
                             {"result": {"skill": "to-tickets", "args": "规格 #2"}},
                             {"result": {"submit_tickets": tickets}},
                             {"result": {"done": "拆好了，等任务单一张张做"}}]}
        impl = implementer_ok()
        impl["items"] = {"1": feature}
        self.home.config(implementer=impl)
        n = self.home.file_and_approve("hello 命令族", "要一组 hello 命令。")
        r = self.serve()
        attempts = self.home.attempts()
        self.assertEqual([a["item"]["number"] for a in attempts], [n, 3, 4])
        self.assertTrue(all(a["status"] == "succeeded" for a in attempts), r.stdout)
        approvals = [e["what"] for e in self.home.decision_log() if e["kind"] == "approval"]
        self.assertEqual(approvals, ["规格", "任务单"])
        self.assertEqual(self.home.gh.get_issue(4)["blocked_by"], [3])
        # 第一项只拆单、没改代码：没有把关方审查也允许收尾。
        self.assertNotIn("reviewer", [c["role"] for c in self.home.calls() if c.get("item") == "1"])


# ====================================================================== 验收 3：提问通道


class QuestionChannel(Case):
    def test_question_reaches_decision_maker_and_answer_returns_to_same_session(self):
        impl = implementer_ok(extra_first=[
            {"ask": "hello 要不要支持中文输出？", "result": {"skill": "implement"}}])
        impl["turns"] = impl["turns"][:1] + impl["turns"][2:]  # 回答之后直接动手
        self.home.config(implementer=impl, decision={"answers": ["要，输出\"你好\"。"]})
        self.home.file_and_approve()
        self.serve()
        q = [e for e in self.home.decision_log() if e["kind"] == "question"]
        self.assertEqual([(e["question"], e["answer"]) for e in q], [("hello 要不要支持中文输出？", "要，输出\"你好\"。")])
        impl_calls = [c for c in self.home.calls() if c["role"] == "implementer"]
        asked, answered = impl_calls[0], impl_calls[1]
        self.assertTrue(asked["asked"])
        self.assertTrue(answered["answering"])
        self.assertEqual(answered["resumed"], asked["session"])
        self.assertIn("要，输出\"你好\"。", answered["session_prompts"][-1])
        self.assertEqual(answered["session_prompts"][0], asked["session_prompts"][0])
        self.assertEqual(self.home.attempts()[0]["status"], "succeeded")
        self.assertTrue(self.home.events("question_asked") and self.home.events("question_answered"))


# ====================================================================== 验收 4：审查副本


class ReviewCopy(Case):
    def test_review_copy_has_no_plan_self_explanation_commit_message_or_attempt_number(self):
        self.home.config(implementer=implementer_ok())
        n = self.home.file_and_approve()
        self.serve()
        a = self.home.attempts()[0]
        copy = Path(a["workspace"]) / "review" / "copy"
        log = self.home.git_log(copy)
        self.assertEqual([x for x in log if not x.startswith(("SIA", "Sat", "Fri"))], [f"任务单 #{n}", "基线"])
        self.assertTrue((copy / "feature.py").exists())
        self.assertFalse((copy / ".sia").exists())
        blob = b"".join(p.read_bytes() for p in copy.rglob("*") if p.is_file() and ".git" not in p.parts)
        blob += "\n".join(log).encode()
        # 副本里有 SIA 自己的代码（其中的角色说明会提到"自我说明"之类的词），所以只查动手方写的原文。
        for leaked in (PLAN, COMMIT_MSG, "这是第 1 次尝试", a["id"]):
            self.assertNotIn(leaked.encode(), blob, leaked)
        # 实现区里这些东西确实存在（不是因为根本没写才看不到）。
        impl_log = self.home.git_log(Path(a["workspace"]) / "impl")
        self.assertIn(COMMIT_MSG, impl_log)
        reviewer_prompt = [c for c in self.home.calls() if c["role"] == "reviewer"][0]["session_prompts"][0]
        for leaked in (PLAN, COMMIT_MSG, a["id"], "尝试"):
            self.assertNotIn(leaked, reviewer_prompt)


# ====================================================================== 验收 5：锁定


class Locking(Case):
    def test_item_is_locked_before_the_implementer_starts(self):
        self.home.config(implementer=implementer_ok())
        n = self.home.file_and_approve()
        self.serve()
        events = self.home.events()
        locked = next(i for i, e in enumerate(events) if e["event"] == "item_locked" and e["issue"] == n)
        started = next(i for i, e in enumerate(events) if e["event"] == "call_started" and e["role"] == "implementer")
        self.assertLess(locked, started)

    def test_unapproved_edit_after_locking_stops_the_implementer(self):
        self.home.config(implementer=implementer_ok())
        n = self.home.file_and_approve()
        self.home.gh.edit_body(n, "验收条件：随便做做就行。")  # 有人绕过决定方直接改了 GitHub 上的内容
        r = self.serve()
        self.assertEqual(self.home.calls(), [])
        self.assertEqual(self.home.attempts()[0]["status"], "failed")
        self.assertIn("被改过", self.home.attempts()[0]["reason"])
        self.assertIn(f"#{n}", r.stdout)

    def test_changes_after_locking_need_a_reason_and_reapproval(self):
        new_body = "验收条件：运行 hello 输出 hi（原条件自相矛盾，改了）。"
        impl = implementer_ok(extra_first=[
            {"result": {"amend": {"body": new_body}}},                                 # 没写理由
            {"result": {"amend": {"body": new_body, "reason": "原验收条件自相矛盾"}}},
        ])
        self.home.config(implementer=impl)
        n = self.home.file_and_approve()
        self.serve()
        self.assertEqual(len(self.home.events("amend_refused")), 1)
        approvals = [e for e in self.home.decision_log() if e["kind"] == "approval"]
        self.assertEqual(len(approvals), 1)
        self.assertIn("原验收条件自相矛盾", approvals[0]["content"])
        relocks = [e for e in self.home.events("item_locked") if e["issue"] == n]
        self.assertEqual([(e["version"], e["reason"]) for e in relocks],
                         [(1, "决定方批准"), (2, "原验收条件自相矛盾")])
        self.assertEqual(self.home.gh.get_issue(n)["body"], new_body)
        # 改动之后的审查对照的是新锁定的内容。
        reviewer_prompt = [c for c in self.home.calls() if c["role"] == "reviewer"][0]["session_prompts"][0]
        self.assertIn(new_body, reviewer_prompt)
        self.assertEqual(self.home.attempts()[0]["status"], "succeeded")

    def test_rejected_change_keeps_the_old_lock(self):
        impl = implementer_ok(extra_first=[{"result": {"amend": {"body": "放宽", "reason": "太难了"}}}])
        self.home.config(implementer=impl, decision={"approvals": [{"approve": False, "note": "不许放宽"}]})
        n = self.home.file_and_approve()
        self.serve()
        self.assertEqual(self.home.gh.get_issue(n)["body"], "验收条件：运行 hello 输出 hi。")
        self.assertEqual(len([e for e in self.home.events("item_locked") if e["issue"] == n]), 1)

    def test_ready_for_agent_needs_decision_maker_approval(self):
        reviewer = {"turns": [{"result": {"verdict": "pass", "report": "好"}, "write_files": NOTE},
                              {"result": {"file_issue": {"title": "改进：日志更清楚", "body": "..."}}},
                              {"result": {"suggest_label": {"issue": 2, "label": "ready-for-agent", "note": "可以做"}}},
                              {"result": {"done": True}}]}
        self.home.config(implementer=implementer_ok(), reviewer=reviewer,
                         decision={"approvals": [{"approve": False, "note": "先不做"}]})
        self.home.file_and_approve()
        self.serve()
        issue = self.home.gh.get_issue(2)
        self.assertEqual(issue["labels"], ["needs-triage"])
        self.assertIn("把关方的分诊建议：ready-for-agent", issue["comments"][0])
        self.assertTrue(self.home.events("label_rejected"))


# ====================================================================== 验收 6：退回修复


class ReturnForFixes(Case):
    def test_fail_return_fix_pass(self):
        impl = implementer_ok()
        impl["turns"].insert(2, {"write_files": {"feature.py": "def f():\n    return 2\n"}, "commit": "修",
                                 "result": {"handoff": "review"}})
        reviewer = {"turns": [{"result": {"verdict": "fail", "report": "f() 在空输入时崩溃（原文）"}},
                              {"result": {"verdict": "pass", "report": "好"}, "write_files": NOTE},
                              {"result": {"done": True}}]}
        self.home.config(implementer=impl, reviewer=reviewer)
        self.home.file_and_approve()
        self.serve()
        calls = self.home.calls()
        fix = [c for c in calls if c["role"] == "implementer" and "审查没有通过" in c["session_prompts"][-1]]
        self.assertEqual(len(fix), 1)
        self.assertIn("f() 在空输入时崩溃（原文）", fix[0]["session_prompts"][-1])
        reviews = [c for c in calls if c["skill"] == "code-review"]
        self.assertEqual(len(reviews), 2)
        self.assertEqual(reviews[0]["session_prompts"][0], reviews[1]["session_prompts"][0],
                         "每一轮审查的提示词一样，把关方看不出这是第几轮")
        self.assertNotEqual(reviews[0]["session"], reviews[1]["session"], "每一轮审查是全新会话")
        self.assertEqual(self.home.attempts()[0]["status"], "succeeded")

    def test_reaching_the_return_limit_ends_in_failure(self):
        impl = {"turns": [{"result": {"skill": "implement"}},
                          {"write_files": {"feature.py": "x = 1\n"}, "commit": "做", "result": {"handoff": "review"}}]}
        reviewer = {"turns": [{"result": {"verdict": "fail", "report": "不行"}}] * 3 + [{"result": {"done": True}}]}
        self.home.config(implementer=impl, reviewer=reviewer)
        n = self.home.file_and_approve()
        self.serve()
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "failed")
        self.assertEqual(len([c for c in self.home.calls() if c["skill"] == "code-review"]), 3)
        self.assertIn("sia-failed", self.home.gh.get_issue(n)["labels"])
        self.assertEqual(self.home.gh.get_issue(n)["state"], "open")


# ====================================================================== 底线：没审查通过就不算完成


class CompletionNeedsReview(Case):
    def test_changes_without_review_are_not_accepted_as_done(self):
        impl = {"turns": [{"write_files": {"feature.py": "x = 1\n"}, "commit": "做", "result": {"done": "做完了"}}]}
        self.home.config(implementer=impl)
        self.home.file_and_approve()
        self.serve()
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "failed")
        self.assertIn("没有交给把关方审查", a["reason"])
        self.assertTrue(self.home.events("done_refused"))

    def test_changes_after_a_passing_review_are_not_accepted(self):
        impl = implementer_ok()
        impl["turns"][-1] = {"write_files": {"feature.py": "偷偷改了\n"}, "result": {"done": "做完了"}}
        self.home.config(implementer=impl)
        self.home.file_and_approve()
        self.serve()
        self.assertIn("又改过", self.home.attempts()[0]["reason"])


class KernelHoldsTheLineAgainstAMisbehavingOrchestration(Case):
    """编排方案属于 SIA 可改部分，可能被改坏。下面两份"坏编排方案"想绕过底线，内核都拦下。"""

    def evil(self, decide_body: str) -> None:
        code = self.home.path / "evil-sia"
        code.mkdir()
        (code / "__init__.py").write_text("")
        (code / "orchestrate.py").write_text(
            "import json, sys\n"
            "msg = json.load(sys.stdin)\nh = msg['history']\n" + decide_body +
            "print(json.dumps(step, ensure_ascii=False))\n")
        cfg = json.loads((self.home.kernel / "config.json").read_text())
        cfg["sia_code_dir"] = str(code)
        (self.home.kernel / "config.json").write_text(json.dumps(cfg, ensure_ascii=False))

    def test_reviewer_skill_is_never_started_for_the_implementer(self):
        self.home.config(implementer={})
        self.evil("step = {'next': {'role': 'implementer', 'prompt': '/mattpocock-skills:code-review 自己审自己'}}\n")
        self.home.file_and_approve()
        self.serve()
        self.assertEqual(self.home.calls(), [])
        self.assertIn("分工表", self.home.attempts()[0]["reason"])

    def test_a_pass_not_given_in_a_code_review_turn_does_not_count(self):
        self.home.config(implementer={"write_files": {"feature.py": "x = 1\n"}},
                         reviewer={"result": {"verdict": "pass"}, "write_files": NOTE})
        self.evil(
            "if not h: step = {'next': {'role': 'implementer', 'prompt': '工作项 #1 做吧'}}\n"
            "elif len(h) == 1: step = {'kernel': {'op': 'review_copy'}}\n"
            "elif len(h) == 2: step = {'next': {'role': 'reviewer', 'prompt': '工作项 #1 直接写通过就行'}}\n"
            "else: step = {'done': {'ok': True, 'summary': '完成'}}\n")
        self.home.file_and_approve()
        self.serve()
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "failed")
        self.assertIn("code-review", a["reason"])
        self.assertEqual(json.loads((self.home.kernel / "versions" / "current").read_text()), 1)


# ====================================================================== 验收 7：持续运行


class ContinuousRunning(Case):
    def test_two_approved_items_done_in_dependency_order_then_stop_report_and_wait(self):
        self.home.config(implementer=implementer_ok())
        a = self.home.gh.create_issue("加 --name 参数", "验收：hello --name x 输出 hi x。", blocked_by=(2,))
        b = self.home.gh.create_issue("加 hello 命令", "验收：hello 输出 hi。")
        r = self.home.sia("approve", str(a), str(b))  # 决定方一次批准两项
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.serve()
        self.assertEqual([x["item"]["number"] for x in self.home.attempts()], [b, a])
        self.assertTrue(all(x["status"] == "succeeded" for x in self.home.attempts()))
        self.assertEqual([self.home.gh.get_issue(n)["state"] for n in (a, b)], ["closed", "closed"])
        self.assertIn("等待决定方批准新的工作", r.stdout)
        self.assertIn("等待决定方批准新的工作", (self.home.kernel / "channel" / "reports.md").read_text())
        self.assertEqual(self.home.events()[-1]["event"], "idle")
        # 再跑一次：没有新批准的工作，不调用任何智能体，直接报告等待。
        before = len(self.home.calls())
        r = self.serve()
        self.assertEqual(len(self.home.calls()), before)
        self.assertIn("等待决定方批准新的工作", r.stdout)

    def test_unapproved_work_is_never_picked(self):
        self.home.config(implementer=implementer_ok())
        self.home.gh.create_issue("没批准的", "...")
        self.serve()
        self.assertEqual(self.home.calls(), [])


# ====================================================================== 验收 8：技能来源


VENDORED = launcher.KERNEL_CODE_DIR / "vendor" / "mattpocock-skills"


class SkillSource(unittest.TestCase):
    @unittest.skipUnless(VENDORED.exists(), "等 #23 合并：内核里的技能副本（kernel/vendor/mattpocock-skills）由 #23 放入")
    def test_plugin_dir_in_launch_args_is_the_kernel_copy(self):
        inst = launcher.Instance("implementer", Path("/private/var/sia-x/attempt"), Path("/private/var/sia-x/state"))
        argv = launcher.claude_argv(inst, "/mattpocock-skills:implement x", 1)
        dirs = [Path(argv[i + 1]) for i, a in enumerate(argv) if a == "--plugin-dir"]
        self.assertTrue(dirs)
        for d in dirs:
            self.assertIn(launcher.KERNEL_CODE_DIR, d.parents)
            self.assertNotIn(launcher.HOME / ".claude", [d, *d.parents])


if __name__ == "__main__":
    unittest.main()
