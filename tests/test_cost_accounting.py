"""花费记账（任务单 #35），只用假智能体，不花钱。

Claude Code 用 `--resume` 续会话时，结果行里的 total_cost_usd 是整个会话到这次为止的累计数
（tests/test_live_claude.py 第 4 项实测钉住）。内核记每次调用自己的花费：与同一会话上一次累计数的差额。
假智能体和真实的一样报累计数，所以这里测得到。

一条命令重跑：python3 -m unittest tests.test_cost_accounting -v
"""

from __future__ import annotations

import json
import sys
import unittest
from decimal import Decimal
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from kernel import agents  # noqa: E402
from kernel.records import OLD_COST_NOTE, attempt_text  # noqa: E402
from tests.test_orchestration import NOTE, Home, implementer_ok  # noqa: E402

IMPL_COST, REVIEW_COST = Decimal("0.25"), Decimal("0.5")


def costed(script: dict, cost: Decimal) -> dict:
    return {"turns": [{**t, "cost": float(cost)} for t in script["turns"]]}


def implementer_resumed_three_times() -> dict:
    """动手方：先提问（新会话），答复交回同一会话后按 implement，交审，收尾：同一会话一共 4 次调用。"""
    impl = implementer_ok(extra_first=[{"ask": "hello 要不要支持中文？", "result": {"skill": "implement"}}])
    impl["turns"] = impl["turns"][:1] + impl["turns"][2:]
    return costed(impl, IMPL_COST)


REVIEWER = costed({"turns": [{"result": {"verdict": "pass", "report": "好"}, "write_files": NOTE},
                             {"result": {"done": True}}]}, REVIEW_COST)


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Home()
        self.addCleanup(self.home.cleanup)

    def run_item(self, per_attempt_usd: float = 5.0) -> dict:
        self.home.config(implementer=implementer_resumed_three_times(), reviewer=REVIEWER)
        cfg = json.loads((self.home.kernel / "config.json").read_text())
        cfg["limits"]["per_attempt_usd"] = per_attempt_usd
        (self.home.kernel / "config.json").write_text(json.dumps(cfg, ensure_ascii=False))
        self.home.file_and_approve()
        self.home.sia("serve")
        return self.home.attempts()[0]


class ResumedSessionsAreChargedOnce(Case):
    def test_attempt_cost_is_the_sum_of_each_sessions_last_total(self):
        a = self.run_item()
        work = [c for c in a["calls"] if c["role"] == "implementer"][:4]
        self.assertEqual(len({c["session"] for c in work}), 1)  # 同一会话：新开一次、续了三次
        resumed = [c for c in self.home.calls() if c["role"] == "implementer" and c["resumed"]]
        self.assertGreaterEqual(len(resumed), 3)
        # 每次调用记的是它自己的花费，结果行报的是会话累计数。
        self.assertEqual([Decimal(c["cost_usd"]) for c in work], [IMPL_COST] * 4)
        self.assertEqual([Decimal(c["session_total_usd"]) for c in work],
                         [IMPL_COST * n for n in range(1, 5)])
        last_totals = {}
        for c in a["calls"]:
            last_totals[c["session"]] = Decimal(c["session_total_usd"])
        self.assertEqual(Decimal(a["spent_usd"]), sum(last_totals.values()))
        self.assertEqual(Decimal(a["spent_usd"]), sum(Decimal(c["cost_usd"]) for c in a["calls"]))
        self.assertFalse(self.home.events("call_cost_uncertain"))
        # 报告里每次调用显示的是这一次的花费，不是会话累计数；新算法不加"旧算法"的说明。
        text = attempt_text(a)
        # 美元数只记在内部记录里备查，给人看的报告按套餐说用量（#38）。
        self.assertNotIn("$", text)
        self.assertIn("1. 动手方：完成，用时", text)
        self.assertNotIn(OLD_COST_NOTE, text)
        # 版本清单里这一版的花费也是新算法的数。
        installed = self.home.events("version_installed")
        self.assertEqual(Decimal(installed[0]["cost_usd"]), Decimal(a["spent_usd"]))

    def test_limit_uses_per_call_cost(self):
        # 同一会话 4 次、每次 $0.25：新算法到第 4 次只花了 $1.00；旧算法会记 0.25+0.5+0.75+1.0 = $2.50。
        # 上限 $1.60 下，旧算法在第 4 次前就会停，新算法照常做完这一项（单次上限也按剩下的额度传）。
        a = self.run_item(per_attempt_usd=1.6)
        work = [i for i, c in enumerate(a["calls"]) if c["role"] == "implementer"]
        self.assertGreaterEqual(len(work), 4)
        fourth = a["calls"][work[3]]
        before = sum(Decimal(c["cost_usd"]) for c in a["calls"][:work[3]])
        self.assertEqual(before, IMPL_COST * 3 + REVIEW_COST)  # 旧算法这里已经记到 $2.00，超过上限
        self.assertEqual(Decimal(fourth["max_budget_usd"]), Decimal("1.6") - before)
        work = [a["calls"][i] for i in work]
        passed = [c for c in self.home.calls() if c["role"] == "implementer"]
        self.assertEqual(passed[3]["max_budget_usd"], work[3]["max_budget_usd"])


class LedgerWhenUnsure(unittest.TestCase):
    """拿不准时宁可多记，并给出说明。"""

    def outcome(self, total, sid="s1"):
        return agents.CallOutcome(True, None if total is None else Decimal(total), "", sid)

    def test_new_session_then_resumes(self):
        led = agents.SessionLedger({})
        self.assertEqual(led.charge(self.outcome("0.10"), None), agents.Charge(Decimal("0.10")))
        self.assertEqual(led.charge(self.outcome("0.25"), "s1"), agents.Charge(Decimal("0.15")))
        self.assertEqual(led.totals, {"s1": "0.25"})

    def test_unknown_previous_total_charges_the_whole_total(self):
        # 旧内核写的尝试没有账本：续它的会话时不知道之前记到多少。
        c = agents.SessionLedger({}).charge(self.outcome("0.40"), "s1")
        self.assertEqual(c.cost_usd, Decimal("0.40"))
        self.assertIn("可能多记", c.note)

    def test_total_going_down_charges_the_whole_total(self):
        c = agents.SessionLedger({"s1": "0.50"}).charge(self.outcome("0.20"), "s1")
        self.assertEqual(c.cost_usd, Decimal("0.20"))
        self.assertIn("还小", c.note)

    def test_resume_that_opens_a_new_session(self):
        led = agents.SessionLedger({"s1": "0.50"})
        c = led.charge(self.outcome("0.07", sid="s2"), "s1")
        self.assertEqual(c.cost_usd, Decimal("0.07"))
        self.assertIn("新会话", c.note)
        self.assertEqual(led.totals, {"s1": "0.50", "s2": "0.07"})

    def test_missing_result_line_is_made_up_on_the_next_resume(self):
        led = agents.SessionLedger({"s1": "0.10"})
        c = led.charge(self.outcome(None), "s1")  # 被叫停：没有结果行
        self.assertEqual(c.cost_usd, Decimal("0"))
        self.assertIn("补上", c.note)
        self.assertEqual(led.charge(self.outcome("0.45"), "s1").cost_usd, Decimal("0.35"))

    def test_missing_result_line_without_a_session(self):
        c = agents.SessionLedger({}).charge(self.outcome(None, sid=""), None)
        self.assertEqual(c.cost_usd, Decimal("0"))
        self.assertIn("可能少记", c.note)

    def test_init_event_gives_the_session_when_there_is_no_result(self):
        out = agents.parse_claude_json(json.dumps({"type": "system", "subtype": "init", "session_id": "abc"}), 1)
        self.assertIsNone(out.session_total_usd)
        self.assertEqual(out.session_id, "abc")


class OldHomesKeepWorking(Case):
    """旧内核写的尝试（没有 cost_basis / session_totals）：照读、照用，原数不改，报告注明偏多。"""

    def make_old(self) -> dict:
        a = self.run_item()
        state = self.home.kernel / "state" / "attempts" / f"{a['id']}.json"
        old = json.loads(state.read_text())
        old.pop("cost_basis")
        old.pop("session_totals")
        for c in old["calls"]:
            for k in ("session", "session_total_usd", "cost_note"):
                c.pop(k, None)
        old["spent_usd"] = "9.99"  # 旧算法的数，保持原样
        state.write_text(json.dumps(old, ensure_ascii=False))
        return old

    def test_status_reads_old_attempts_and_says_the_cost_is_high(self):
        self.make_old()
        r = self.home.sia("status")
        self.assertEqual(r.returncode, 0, r.stderr)
        # 旧主目录照样读得出；美元数（偏多的旧算法记的）留在内部记录里，不再给人看（#38）。
        self.assertIn("第 1 次尝试", r.stdout)
        self.assertNotIn("$9.99", r.stdout)

    def test_new_attempt_after_an_old_one(self):
        self.make_old()
        self.home.file_and_approve(title="再做一项", body="验收条件：x。")
        r = self.home.sia("serve")
        self.assertIn(r.returncode, (0, 1), r.stdout + r.stderr)
        old, new = self.home.attempts()[:2]
        self.assertEqual(old["spent_usd"], "9.99")
        self.assertEqual(new["cost_basis"], "per_call")
        status = self.home.sia("status").stdout
        self.assertNotIn(OLD_COST_NOTE, status)  # 美元不再给人看，旧算法的说明也就不用了（#38）
        self.assertIn("第 2 次尝试", status)


if __name__ == "__main__":
    unittest.main()
