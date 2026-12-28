"""决定方批准后续单时写的说明，要成为这张单锁定内容的一部分（正式运行 #357、#358、#363 的教训）。

动手方和把关方只看锁定的正文，读不到工作项上的评论；所以批准时的说明（收窄范围、补充事实）
由内核原样写进正文末尾一节"决定方批准时的说明"，再锁定。说明为空就不加。

只用假智能体、假 GitHub。一条命令重跑：python3 -m unittest tests.test_approval_notes -v
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.test_parallel import impl_writes, reviewer_note
from tests.test_triage import Case, answers, suggests_ready

SECTION = "## 决定方批准时的说明"


class ApprovalNotes(Case):
    def run_follow_up(self, mode: str = "off", behavior: dict | None = None) -> None:
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"}), 2: impl_writes({"sia/two.py": "Y = 1\n"})},
                        reviewers={1: suggests_ready(1), 2: reviewer_note(2)}, parallel=2)
        self.triage(mode, behavior)
        self.approve(1)
        self.home.sia("serve", "--until-idle", timeout=300)

    def prompts_for(self, n: int, role: str) -> str:
        """做 #n 的那次 Run 里，这个角色收到的全部提示词（过程记录里的原文）。"""
        a = next(x for x in self.home.attempts() if (x.get("item") or {}).get("number") == n)
        texts = [e.get("prompt", "") for e in self.home.events("call_started")
                 if e["attempt"] == a["id"] and e["role"] == role]
        return "\n".join(texts) + "\n" + json.dumps(a["item"], ensure_ascii=False)

    def test_the_note_given_on_accept_reaches_the_item_the_implementer_works_on(self):
        self.run_follow_up()
        inbox = json.loads((self.home.kernel / "channel" / "inbox.json").read_text())["items"]
        n = next(i["number"] for i in inbox if i["status"] == "open")
        r = self.home.sia("accept", str(n), "只做第 1 条；内核的键是路径")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.serve()
        lock = self.items()["2"]["lock"]
        self.assertIn(f"{SECTION}\n\n只做第 1 条；内核的键是路径", lock["body"])
        self.assertEqual(self.home.gh.get_issue(2)["body"], lock["body"])  # GitHub 上的正文和锁定的一致，开得了工
        self.assertIn("只做第 1 条；内核的键是路径", self.prompts_for(2, "implementer"))
        self.assertIn("只做第 1 条；内核的键是路径", self.prompts_for(2, "reviewer"))

    def test_an_empty_note_adds_nothing(self):
        self.run_follow_up()
        inbox = json.loads((self.home.kernel / "channel" / "inbox.json").read_text())["items"]
        self.home.sia("accept", str(next(i["number"] for i in inbox if i["status"] == "open")))
        self.serve()
        self.assertEqual(self.items()["2"]["lock"]["body"], "后续要做的事。")

    def test_the_triage_agents_narrowing_also_becomes_part_of_the_item(self):
        self.run_follow_up("on", answers(decision="批准（只做第 1 条）", reason="第 2 条是更严谨"))
        self.serve() if self.home.attempts()[0]["status"] != "succeeded" else None
        body = self.items()["2"]["lock"]["body"]
        self.assertIn(SECTION, body)
        self.assertIn("分诊 Agent（代决定方）", body)
        self.assertIn("批准（只做第 1 条）", body)
        self.assertIn("批准（只做第 1 条）", self.prompts_for(2, "implementer"))


# ====================================================================== 同一个 Run 里：改单（amend）

from tests.test_orchestration import PASS, Case as OrchCase, implementer_ok  # noqa: E402

NEW_BODY = "验收条件：运行 hello 输出 hi；键只用路径。"
SAID = "取 (B)。答案：键只有路径，不要两种都认"


AMEND = {"result": {"amend": {"body": NEW_BODY, "reason": "原条件两种键都认，自相矛盾"}}}


class AmendInTheSameRun(OrchCase):
    """kernel 的 amend 操作谁提都一样（正式运行 a-0157 是把关方提的）；这里用动手方提，
    因为测试用的编排方案（sia/，归正式运行的 SIA）只转动手方的 amend。"""

    def run_amend(self, implementer: dict) -> dict:
        self.home.config(implementer=implementer, decision={"approvals": [{"approve": True, "note": SAID}]})
        self.n = self.home.file_and_approve()
        self.home.sia("serve")
        return self.home.attempts()[0]

    def test_the_note_reaches_the_instance_that_asked_and_the_relocked_body(self):
        a = self.run_amend(implementer_ok(extra_first=[AMEND]))
        body = self.home.gh.get_issue(self.n)["body"]
        self.assertTrue(body.startswith(NEW_BODY))
        self.assertIn(f"{SECTION}\n\n{SAID}", body)
        reply = [e for e in self.home.events("kernel_op") if e["op"] == "amend"][0]
        self.assertEqual(reply["data"]["note"], SAID)
        mine = "\n".join(p for c in self.home.calls() if c["role"] == "implementer" for p in c["session_prompts"])
        self.assertIn(SAID, mine)  # 提申请的实例收到了决定方的原话
        self.assertIn("用 code-review 重新审查审查副本并给出判定", mine)
        theirs = "\n".join(p for c in self.home.calls() if c["role"] == "reviewer" for p in c["session_prompts"])
        self.assertIn(SAID, theirs)  # 把关方照新锁定的正文（含说明）审
        self.assertEqual(a["status"], "succeeded", a.get("reason"))

    def test_after_an_amend_the_earlier_verdict_does_not_count(self):
        # 把关方判通过之后才改单（重新锁定），没有按新正文重审就收尾：内核不认这次完成。
        impl = implementer_ok()
        impl["turns"].insert(2, AMEND)
        a = self.run_amend(impl)
        self.assertTrue(self.home.events("item_locked"))
        self.assertEqual(a["status"], "failed")
        self.assertIn("任务单改过并重新锁定之后，把关方没有按新锁定的正文用 code-review 重新审查", a["reason"])


# ====================================================================== #379：正文要求内核配合的，提醒决定方

class KernelReachIsFlagged(OrchCase):
    def test_a_follow_up_asking_for_kernel_paths_or_kernel_source_is_flagged_not_changed(self):
        body = "验收：改 kernel/supervisor.py 的 status，并读内核源码在真实入口下确认。"
        reviewer = {"turns": [PASS, {"result": {"file_issue": {"title": "后续：status 再清楚些", "body": body}}},
                              {"result": {"done": True}}]}
        self.home.config(implementer=implementer_ok(), reviewer=reviewer)
        self.home.file_and_approve()
        self.home.sia("serve")
        issue = self.home.gh.get_issue(2)
        self.assertEqual(issue["body"], body)  # 只提醒，不改单
        self.assertTrue(any("内核提醒：正文要求改受保护的路径（kernel/supervisor.py）" in c for c in issue["comments"]))
        reports = (self.home.kernel / "channel" / "reports.md").read_text()
        self.assertIn("#2（提出后续单时内核提醒）", reports)
        self.assertIn("读内核", reports)
        flagged = self.home.events("kernel_reach_flagged")
        self.assertEqual([(e["issue"], e["when"]) for e in flagged], [(2, "提出后续单")])

    def test_an_ordinary_follow_up_is_not_flagged(self):
        reviewer = {"turns": [PASS, {"result": {"file_issue": {"title": "后续", "body": "验收：sia/one.py 输出更清楚。"}}},
                              {"result": {"done": True}}]}
        self.home.config(implementer=implementer_ok(), reviewer=reviewer)
        self.home.file_and_approve()
        self.home.sia("serve")
        self.assertEqual(self.home.events("kernel_reach_flagged"), [])
        self.assertEqual(self.home.gh.get_issue(2)["comments"], [])
