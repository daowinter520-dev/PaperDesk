"""按订阅套餐统计用量、设上限（任务单 #38）。

- 两家的额度读数、词元数照各自的说法读出来（字段按实测钉住，见 docs/research/plan-usage-measurements.md）；
- 每次调用记下调用前后的读数和词元数；`sia status` 写出两家套餐现在用了多少；报告里不写美元；
- 某个窗口用到上限：停下等重置（不算失败、批准保留），重置后自动接着做；这期间不派新活；
- 一次尝试让额度涨得太多：停在上限，等决定方调高；
- 额度用完（status 不是 allowed）：停下等重置，不算失败。

只用假智能体。一条命令重跑：python3 -m unittest tests.test_plan_usage -v
"""

from __future__ import annotations

import json
import time
import unittest
from pathlib import Path

from kernel import plan_usage
from tests.test_parallel import Case as ParallelCase, impl_writes, reviewer_note

# 正式运行记录里的原样一行（Claude Code 2.x，2026-12-09）。
CLAUDE_LINE = ('{"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 1797084000, '
               '"rateLimitType": "seven_day", "overageStatus": "rejected", "overageDisabledReason": "out_of_credits", '
               '"isUsingOverage": false, "unifiedWindows": {"seven_day": {"utilization": 0.61, '
               '"resetsAt": 1797084000, "status": "allowed"}}}}')
# 真实 Codex（codex-cli，2026-12-09）会话记录里 token_count 事件的 rate_limits（credits 等字段略）。
CODEX_LINE = json.dumps({"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
    "limit_id": "codex", "primary": {"used_percent": 69.0, "window_minutes": 10080, "resets_at": 1796887638},
    "secondary": None, "plan_type": "pro", "rate_limit_reached_type": None}}})


class Readings(unittest.TestCase):
    def test_claude_rate_limit_event(self):
        r = plan_usage.claude_reading("noise\n" + CLAUDE_LINE + "\n")
        self.assertEqual(r["status"], "allowed")
        self.assertEqual(r["windows"], {"seven_day": {"used_percent": 61.0, "resets_at": 1797084000}})

    def test_codex_session_record(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "sessions" / "2026" / "rollout-2026-12-09-abc123.jsonl"
            f.parent.mkdir(parents=True)
            f.write_text(CODEX_LINE + "\n")
            r = plan_usage.codex_reading(Path(d), "abc123")
        self.assertEqual(r["windows"], {"seven_day": {"used_percent": 69.0, "resets_at": 1796887638}})
        self.assertFalse(plan_usage.exhausted(r))

    def test_codex_cached_input_is_split_out(self):
        t = plan_usage.codex_tokens({"input_tokens": 1323707, "cached_input_tokens": 1285760, "output_tokens": 8949,
                                     "reasoning_output_tokens": 235})
        self.assertEqual(t, {"input": 37947, "cache_read": 1285760, "cache_write": 0, "output": 8949, "reasoning": 235})

    def test_claude_tokens_for_this_call_only(self):
        line = json.dumps({"type": "result", "usage": {"input_tokens": 1}, "model_usage_since_last_result": {
            "opus": {"inputTokens": 4, "outputTokens": 589, "cacheReadInputTokens": 79718,
                     "cacheCreationInputTokens": 767},
            "haiku": {"inputTokens": 1, "outputTokens": 1, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}}})
        self.assertEqual(plan_usage.claude_tokens(line),
                         {"input": 5, "cache_read": 79718, "cache_write": 767, "output": 590})

    def test_limits_default_and_refuse_nonsense(self):
        d = plan_usage.load_limits({})
        self.assertEqual(d["claude-code"].per_attempt_calls, plan_usage.DEFAULT_PER_ATTEMPT_CALLS)
        # 早先按窗口百分比停下的写法已经去掉：旧配置里有也不报错（ADR-0021）。
        old = plan_usage.load_limits({"plan_limits": {"codex": {"stop_at_percent": 90, "per_attempt_points": 15}}})
        self.assertEqual(old["codex"].per_attempt_calls, plan_usage.DEFAULT_PER_ATTEMPT_CALLS)
        with self.assertRaises(Exception):
            plan_usage.load_limits({"plan_limits": {"codex": {"per_attempt_calls": 0}}})


def with_plan(behavior: dict, windows: dict, resets_at: float | None = None, status: str = "allowed",
              turns: tuple[int, ...] | None = None) -> dict:
    """给剧本里的轮次加上套餐读数（不写 turns 就是每一轮）。"""
    plan = {"windows": windows, "resets_at": int(resets_at or time.time() + 7 * 86400), "status": status}
    for i, t in enumerate(behavior["turns"]):
        if turns is None or i in turns:
            t["plan"] = plan
    return behavior


class Case(ParallelCase):
    def set_plan_limits(self, **limits) -> None:
        f = self.home.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg["plan_limits"] = {"claude-code": limits}
        f.write_text(json.dumps(cfg, ensure_ascii=False))


class RecordedPerCall(Case):
    def test_each_call_keeps_readings_and_tokens_and_status_shows_the_plan(self):
        self.home.setup({1: with_plan(impl_writes({"sia/x.py": "X = 1\n"}), {"seven_day": 40, "five_hour": 10})},
                        reviewers={1: with_plan(reviewer_note(1), {"seven_day": 41, "five_hour": 12})}, parallel=2)
        self.approve(1)
        r = self.serve()
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "succeeded", a["reason"])
        work = [c for c in a["calls"] if c["role"] == "implementer"]
        self.assertIsNone(work[0]["quota"]["before"])  # 第一次读到这一家：调用前不知道
        self.assertEqual(work[0]["quota"]["after"]["windows"]["seven_day"]["used_percent"], 40.0)
        self.assertEqual(work[1]["quota"]["before"]["windows"]["seven_day"]["used_percent"], 40.0)
        self.assertEqual(work[0]["tokens"], {"input": 100, "cache_read": 1000, "cache_write": 50, "output": 20})
        status = self.home.sia("status").stdout
        self.assertIn("套餐用量（整个账号）：Claude ", status)
        self.assertIn("七天窗口用了 41%", status)
        self.assertIn("五小时窗口用了 12%", status)
        self.assertNotIn("$", status + r.stdout)
        self.assertIn("七天窗口 40% → 41%", status)


class ReadingsDecideNothing(Case):
    def test_a_window_near_full_neither_stops_a_run_nor_pauses_dispatch(self):
        # 套餐读数只给人看（ADR-0021）：窗口用到 99% 也照常做、照常派。
        impl = with_plan(impl_writes({"sia/x.py": "X = 1\n"}), {"seven_day": 99})
        self.home.setup({1: impl, 2: impl_writes({"sia/y.py": "Y = 1\n"})}, parallel=2)
        self.approve(2)
        self.serve()
        self.assertEqual([a["status"] for a in self.home.attempts()], ["succeeded", "succeeded"])
        self.assertIn("七天窗口用了 99%", self.home.sia("status").stdout)


class PerAttemptCap(Case):
    def test_a_run_that_calls_a_program_too_often_stops_at_the_limit(self):
        self.home.setup({1: impl_writes({"sia/x.py": "X = 1\n"})}, parallel=2)
        self.set_plan_limits(per_attempt_calls=2)
        self.approve(1)
        self.serve(expect=3)
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "limit_reached")
        self.assertIn("调用 Claude 2 次", a["reason"])
        self.assertIn("per_attempt_calls", a["reason"])
        # 决定方调高（不用重启 SIA，正在做的下一次核对就按新的算），续做到完成。
        self.set_plan_limits(per_attempt_calls=50)
        self.assertEqual(self.home.sia("resume").returncode, 0)
        self.assertEqual(self.home.attempts()[0]["status"], "succeeded")


class Exhausted(Case):
    def test_claude_saying_the_plan_is_used_up_is_a_wait_not_a_failure(self):
        resets = int(time.time() + 3 * 3600)
        impl = impl_writes({"sia/x.py": "X = 1\n"})
        impl["turns"][0].update(quota=True, plan={"windows": {"five_hour": 100}, "resets_at": resets,
                                                  "status": "rejected"})
        self.home.setup({1: impl}, parallel=2)
        self.approve(1)
        self.serve(expect=3)
        a = self.home.attempts()[0]
        self.assertEqual((a["status"], a["stop_kind"]), ("stopped", "plan"))
        self.assertEqual(a["plan_wait"], {"program": "claude-code", "until": resets})
        self.assertNotIn(1, [i["number"] for i in self.home.gh.list_issues() if "sia-failed" in i["labels"]])


class CodexReadings(Case):
    def test_codex_readings_come_from_its_session_record(self):
        impl = with_plan(impl_writes({"sia/x.py": "X = 1\n"}), {"seven_day": 69, "five_hour": 5})
        self.home.setup({1: impl}, parallel=2)
        f = self.home.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg["agent"]["slots"] = [{"implementer": "fake-codex", "reviewer": "fake"}]
        f.write_text(json.dumps(cfg, ensure_ascii=False))
        self.approve(1)
        self.serve()
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "succeeded", a["reason"])
        codex = [c for c in a["calls"] if c["program"] == "fake-codex"]
        self.assertEqual(codex[0]["quota"]["after"]["windows"]["seven_day"]["used_percent"], 69.0)
        self.assertEqual(codex[0]["quota"]["after"]["windows"]["five_hour"]["used_percent"], 5.0)
        self.assertEqual(codex[0]["tokens"]["cache_read"], 200)
        status = self.home.sia("status").stdout
        self.assertIn("套餐用量（整个账号）：Codex ", status)
        self.assertIn("七天窗口用了 69%", status)


if __name__ == "__main__":
    unittest.main()


# ====================================================================== 给 sia board 的只读进度数据（ADR-0015 补充）

BOARD_ENTRY = '''import json, sys

def main(message):
    print(json.dumps(message["data"]["progress"], ensure_ascii=False))
    return 0

if __name__ == "__main__":
    sys.exit(main(json.load(sys.stdin)))
'''


class BoardData(Case):
    def test_progress_has_runs_stations_times_questions_capacity_and_quota(self):
        asks = with_plan(impl_writes({"sia/x.py": "X = 1\n"}, ask="X 要等于几？"), {"seven_day": 33})
        self.home.setup({1: asks, 2: with_plan(impl_writes({"sia/y.py": "Y = 1\n"}), {"seven_day": 34})},
                        parallel=3, decision={"kind": "cli"})
        self.approve(2)
        self.serve(expect=3)
        # 让运行版本带上一个把进度数据原样打印出来的命令入口（SIA 自己的命令，ADR-0015）。
        store = self.home.store()
        tmp = self.home.path / "board-tree" / "tree"
        store.fresh_copy(tmp, store.current())
        (tmp / "sia" / "commands.py").write_text(BOARD_ENTRY)
        store.install(tmp, "测试：打印进度数据", "0", "t", store.current())
        r = self.home.sia("board")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        p = json.loads(r.stdout)
        runs = {x["item"]: x for x in p["runs"]}
        self.assertEqual(runs[1]["status"], "waiting")
        self.assertEqual(runs[1]["station"], "干活")
        self.assertTrue(runs[1]["started_at"])
        self.assertEqual(runs[1]["ended_at"], "")
        self.assertEqual(runs[2]["status"], "succeeded")
        self.assertTrue(runs[2]["ended_at"] >= runs[2]["started_at"])
        self.assertEqual([(q["run"], q["kind"], q["text"]) for q in p["questions"]],
                         [(runs[1]["id"], "question", "X 要等于几？")])
        self.assertEqual((p["lines"][0]["capacity"], p["lines"][0]["busy"]), (3, 0))
        self.assertEqual(len(p["lines"][0]["slots"]), 3)
        claude = next(q for q in p["quota"] if q["program"] == "claude-code")
        seven = [w["used_percent"] for w in claude["windows"] if w["name"] == "seven_day"]
        self.assertIn(seven, ([33.0], [34.0]))  # 两次 Run 同时在跑：最后记下的是谁的读数都行
        self.assertGreater(claude["calls"], 0)
        self.assertIn(["cache_read", claude["calls"] * 1000], [list(t) for t in claude["tokens"]])
        self.assertNotIn("usd", r.stdout)  # 进度数据不带美元
