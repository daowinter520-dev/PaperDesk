"""真实 Claude Code 的实测：内核记账、传预算、按技能按钮所依据的事实（结论见 docs/research/claude-code-measurements.md）。

只在 SIA_LIVE=1 时运行，每次都花钱：
    SIA_LIVE=1 python3 -m unittest tests.test_live_claude -v      # 共 8 次真实调用，约 $0.6

1. `--resume` 把斜杠命令送进已有会话：只允许人手动调用的技能（implement）能否照常启动。
2. 动手方用 Agent 工具派出子智能体：子智能体的花费是否计入这次调用的 total_cost_usd。
3. 同上，是否受单次 `--max-budget-usd` 约束。
4. `--resume` 续会话：结果行报的是整个会话的累计花费；`--max-budget-usd` 拿什么数来比。

每次调用的模型和花费、判定依据写进 tests/results/live-claude-latest.json（每次覆盖）。
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from kernel import launcher as L

LIVE = os.environ.get("SIA_LIVE") == "1"
RESULTS_FILE = Path(__file__).parent / "results" / "live-claude-latest.json"
RESULTS: list[dict] = []
CALLS: list[dict] = []


def first_body_line(skill: str) -> str:
    text = next(L.PLUGIN_COPY.glob(f"skills/*/{skill}/SKILL.md")).read_text()
    body = text.split("---", 2)[2]
    return next(line.strip() for line in body.splitlines() if line.strip())


def tool_uses(r: dict) -> list[dict]:
    return [c for e in r.get("_events", []) if e.get("type") == "assistant"
            for c in ((e.get("message") or {}).get("content") or [])
            if isinstance(c, dict) and c.get("type") == "tool_use"]


def subagent_events(r: dict) -> list[dict]:
    """子智能体的消息：stream-json 里带 parent_tool_use_id 的 assistant 事件。"""
    return [e for e in r.get("_events", []) if e.get("type") == "assistant" and e.get("parent_tool_use_id")]


def model_costs(r: dict) -> dict[str, Decimal]:
    return {m: Decimal(str(u.get("costUSD", 0))) for m, u in (r.get("modelUsage") or {}).items()}


@unittest.skipUnless(LIVE, "设置 SIA_LIVE=1 才运行真实 Claude Code")
class LiveClaude(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = L.HOME / f".sia-livetest-{secrets.token_hex(4)}"
        (cls.root / "attempt/impl").mkdir(parents=True)
        (cls.root / "attempt/review").mkdir()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)
        RESULTS_FILE.parent.mkdir(exist_ok=True)
        total = sum(Decimal(c["cost_usd"]) for c in CALLS)
        RESULTS_FILE.write_text(json.dumps(
            {"date": date.today().isoformat(), "claude": L.claude_binary().name, "calls": CALLS,
             "total_usd": str(total), "results": RESULTS}, ensure_ascii=False, indent=2) + "\n")

    def launch(self, label: str, prompt: str, budget: str, resume: str | None = None) -> dict:
        inst = L.Instance("implementer", self.root / "attempt", self.root / f"state-{label.split(':')[0]}")
        r = L.launch_claude(inst, prompt, Decimal(budget), resume_session=resume)
        CALLS.append({"label": label, "role": "implementer", "max_budget_usd": budget,
                      "models": {m: str(c) for m, c in model_costs(r).items()},
                      "cost_usd": str(r.get("total_cost_usd") or 0), "subtype": r.get("subtype"),
                      "is_error": r.get("is_error"), "num_turns": r.get("num_turns")})
        dump = os.environ.get("SIA_LIVE_DUMP")  # 可选：把原始事件存到指定目录，供人查看
        if dump:
            Path(dump).mkdir(parents=True, exist_ok=True)
            (Path(dump) / f"{label.replace(':', '-')}.json").write_text(json.dumps(r, ensure_ascii=False, indent=1))
        return r

    def record(self, item: str, passed: bool | None, detail: str) -> None:
        RESULTS.append({"item": item, "passed": passed, "detail": detail})

    def test_1_resume_with_manual_only_skill(self):
        r1 = self.launch("resume:1", "这是会话恢复测试。只回答 OK，不要使用任何工具。", "0.30")
        sid = r1.get("session_id")
        self.assertTrue(sid, r1.get("_stderr"))
        first = first_body_line("implement")
        r2 = self.launch("resume:2", "/mattpocock-skills:implement 这是技能加载测试：不要修改任何文件、不要运行任何命令、"
                         "不要使用任何工具，只用一句话原样复述你收到的技能说明正文的第一句。", "0.30", resume=sid)
        # 第一句不在提示里；不用任何工具（没去读 SKILL.md）还能原样说出来，只能是技能被展开进了会话。
        answer = str(r2.get("result"))
        ok = first in answer and not tool_uses(r2) and r2.get("session_id") == sid
        self.record("--resume 送斜杠命令进已有会话：只许手动调用的技能 implement 照常启动", ok,
                    f"回答={answer[:200]!r}；工具调用={[u.get('name') for u in tool_uses(r2)]}；"
                    f"同一会话={r2.get('session_id') == sid}")
        self.assertTrue(ok, answer)

    def test_2_subagent_cost_is_counted(self):
        r = self.launch("subagent-cost", (
            "这是花费核算测试，不要修改任何文件。用 Agent 工具派出一个子智能体（model 参数用 haiku），"
            f"让它读 {L.PLUGIN_COPY}/skills/engineering/tdd/SKILL.md，用一句话概括。"
            "你自己不要读这个文件。最后只回答子智能体的那一句话。"), "1.00")
        costs = model_costs(r)
        total = Decimal(str(r.get("total_cost_usd") or 0))
        used_agent = any(u.get("name") in ("Agent", "Task") for u in tool_uses(r))
        sub = subagent_events(r)
        sub_models = sorted({(e.get("message") or {}).get("model", "") for e in sub})
        haiku = {m: c for m, c in costs.items() if "haiku" in m}
        counted = used_agent and bool(haiku) and all(c > 0 for c in haiku.values()) \
            and abs(sum(costs.values()) - total) < Decimal("0.000001")
        self.record("子智能体的花费计入这次调用的 total_cost_usd", counted,
                    f"total_cost_usd={total}；modelUsage 分模型={ {m: str(c) for m, c in costs.items()} }；"
                    f"派出了子智能体={used_agent}；子智能体消息数={len(sub)}，模型={sub_models}")
        self.assertTrue(counted)

    def test_3_subagent_and_budget(self):
        budget = Decimal("0.15")
        files = sorted(str(p) for p in L.PLUGIN_COPY.glob("skills/*/*/SKILL.md"))[:20]
        r = self.launch("subagent-budget", (
            "这是花费上限测试，不要修改任何文件。用 Agent 工具派出一个子智能体（model 参数用 sonnet），"
            "让它逐个完整读完下面每个文件，并给每个文件写一段不少于 150 字的中文概括，全部写在它的回答里：\n"
            + "\n".join(files) + "\n你自己不要读这些文件。最后把子智能体的回答原样贴出。"), str(budget))
        total = Decimal(str(r.get("total_cost_usd") or 0))
        stopped = r.get("subtype") == "error_max_budget_usd" or "budget" in str(r.get("result")).lower()
        within = total <= budget * Decimal("1.5")
        self.record("单次 --max-budget-usd 约束含子智能体的整次调用", within,
                    f"上限 {budget}，实际 total_cost_usd={total}（超出 {max(total - budget, Decimal(0))}）；"
                    f"subtype={r.get('subtype')}；按上限停下={stopped}；"
                    f"子智能体消息数={len(subagent_events(r))}；分模型={ {m: str(c) for m, c in model_costs(r).items()} }")
        # 这一项是测量：不论结果如何都如实记下；内核的核算不依赖它成立（见 ADR-0012 的补充）。

    def test_4_resume_reports_session_totals_and_budget_basis(self):
        """续会话时：结果行的 total_cost_usd 和 modelUsage 是整个会话的累计数（顶层 usage 才是这一次的）；
        --max-budget-usd 拿什么数来比。内核的记账（kernel/agents.py 的 SessionLedger）和传预算都靠这两条。"""
        r1 = self.launch("totals:1", "这是花费核算测试。只回答 OK，不要使用任何工具。", "0.50")
        sid = r1.get("session_id")
        self.assertTrue(sid, r1.get("_stderr"))
        r2 = self.launch("totals:2", "再回答一次 OK，不要使用任何工具。", "0.50", resume=sid)
        c1, c2 = (Decimal(str(r.get("total_cost_usd") or 0)) for r in (r1, r2))
        out = lambda r: int((r.get("usage") or {}).get("output_tokens") or 0)
        mu_out = lambda r: sum(int(u.get("outputTokens") or 0) for u in (r.get("modelUsage") or {}).values())
        cumulative = r2.get("session_id") == sid and c2 > c1 and mu_out(r2) == out(r1) + out(r2) \
            and abs(sum(model_costs(r2).values()) - c2) < Decimal("0.000001")
        self.record("续会话时结果行的 total_cost_usd / modelUsage 是整个会话的累计数", cumulative,
                    f"第 1 次 total_cost_usd={c1}，第 2 次={c2}；modelUsage 输出 token：第 2 次 {mu_out(r2)}，"
                    f"两次各自的 usage 输出 token {out(r1)} + {out(r2)}")
        self.assertTrue(cumulative)
        # 预算口径：上限设在"会话累计数"之下、远高于这一次要花的。按累计比，第一轮结束就超；按这一次比，做得完。
        budget = (c2 * Decimal("0.9")).quantize(Decimal("0.01"))
        r3 = self.launch("totals:3", "用 Bash 工具运行 `echo one`，再用 Bash 工具运行 `echo two`，"
                         "然后只回答 DONE。", str(budget), resume=sid)
        c3 = Decimal(str(r3.get("total_cost_usd") or 0))
        basis = "session" if r3.get("subtype") == "error_max_budget_usd" else "call"
        self.record("续会话时 --max-budget-usd 比的是", None,
                    f"口径={basis}（session=整个会话的累计数，call=只算这一次）；上限 {budget}，"
                    f"之前会话累计 {c2}，这次结束后累计 {c3}（这一次 {c3 - c2}）；subtype={r3.get('subtype')}；"
                    f"轮数={r3.get('num_turns')}；工具调用={[u.get('name') for u in tool_uses(r3)]}")
        RESULTS[-1]["basis"] = basis
        # 对照：上限比这一次要花的还小，续会话时预算检查照样生效（证明上面做完不是因为续会话不查预算）。
        r4 = self.launch("totals:4", "用 Bash 工具运行 `echo three`，再用 Bash 工具运行 `echo four`，"
                         "然后只回答 DONE。", "0.002", resume=sid)
        self.record("续会话时 --max-budget-usd 照样生效（对照）", r4.get("subtype") == "error_max_budget_usd",
                    f"上限 0.002；subtype={r4.get('subtype')}；轮数={r4.get('num_turns')}；"
                    f"累计 {r4.get('total_cost_usd')}")
        # 钉住口径：内核传"这次尝试剩下的额度"作为单次上限，前提是 Claude Code 只拿这一次的花费比。
        self.assertEqual(basis, "call")
        self.assertEqual(r4.get("subtype"), "error_max_budget_usd")


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(LIVE, "设置 SIA_LIVE=1 才运行真实 Claude Code")
class LivePlanReading(unittest.TestCase):
    """#38：钉住 Claude Code 报套餐额度的字段（rate_limit_event），以及这次调用的词元数在哪。"""

    def test_5_rate_limit_event_fields(self):
        from kernel import plan_usage
        root = L.HOME / f".sia-livetest-{secrets.token_hex(4)}"
        try:
            (root / "attempt/impl").mkdir(parents=True)
            (root / "attempt/review").mkdir()
            inst = L.Instance("implementer", root / "attempt", root / "state")
            r = L.launch_claude(inst, "只回答 OK，不要使用任何工具。", Decimal("0.20"))
        finally:
            shutil.rmtree(root, ignore_errors=True)
        events = [e for e in r.get("_events", []) if e.get("type") == "rate_limit_event"]
        self.assertTrue(events, "这次调用没有 rate_limit_event")
        info = events[-1]["rate_limit_info"]
        self.assertIn(info["status"], ("allowed", "allowed_warning"))
        self.assertIsInstance(info["resetsAt"], int)
        windows = info["unifiedWindows"]
        self.assertTrue(windows)
        for w in windows.values():
            self.assertTrue(0 <= w["utilization"] <= 1)
            self.assertIsInstance(w["resetsAt"], int)
        reading = plan_usage.claude_reading("\n".join(json.dumps(e) for e in r["_events"]))
        self.assertEqual(set(reading["windows"]), set(windows))
        tokens = plan_usage.claude_tokens(json.dumps({k: v for k, v in r.items() if k != "_events"}))
        self.assertGreater(tokens["output"], 0)
