"""看护程序（ADR-0023 第 6 条；guard/）。

上半是判断逻辑（纯函数），下半是真正读文件、动进程的薄壳：用假的主目录和假的 Kernel 副本，不碰正式运行。
一条命令重跑：python3 -m unittest tests.test_guard -v
"""

from __future__ import annotations

import ast
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from guard import logic

REPO = Path(__file__).resolve().parent.parent
GUARD = REPO / "guard"
NOW = 1_800_000_000.0


def obs(current="k2", **over) -> dict:
    base = {"current": current, "stored": ["k1", "k2", "k3"], "dispatcher_alive": True, "reexec_pending_age": None,
            "heartbeat_age": None, "runs": []}
    return {**base, **over}


def run(number: int, kernel: str, status: str, phase: str = "done") -> dict:
    return {"number": number, "kernel": kernel, "status": status, "phase": phase}


def good(kernel: str = "k1") -> dict:
    """看护程序已经认 kernel 是“最近一份好的”（它过了试用期）。"""
    return {**logic.new_state(), "seen": kernel, "good": kernel}


def on_probation(since: float = NOW, after: int = 10) -> dict:
    state, _ = logic.tick(good("k1"), obs("k2", runs=[run(after, "k1", "succeeded")]), since)
    return state


def kinds(actions: list[dict]) -> list[str]:
    return [a["do"] for a in actions]


class Probation(unittest.TestCase):
    def test_first_look_does_not_take_the_running_kernel_for_good_it_has_to_earn_it(self):
        # 没有记录（第一次运行，或状态文件丢了、坏了）：不默默认它是好的。告警一次，让它过试用期；这期间出事只告警。
        state, actions = logic.tick(logic.new_state(), obs("k1"), NOW)
        self.assertEqual(state["good"], None)
        self.assertEqual((state["probation"]["kernel"], state["probation"]["fallback"]), ("k1", None))
        self.assertEqual(kinds(actions), ["alert"])
        self.assertIn("没有记下", actions[0]["text"])
        state, actions = logic.tick(state, obs("k1", heartbeat_age=99999), NOW + 1)
        self.assertEqual(actions, [])                          # 心跳过期要连着两次都过期才算
        state, actions = logic.tick(state, obs("k1", heartbeat_age=99999), NOW + 2)
        self.assertEqual(kinds(actions), ["alert"])            # 回不去：只告警
        self.assertIn("回不去", actions[0]["text"])
        state, _ = logic.tick(logic.tick(logic.new_state(), obs("k1"), NOW)[0],
                              obs("k1", runs=[run(n, "k1", "succeeded") for n in range(1, 6)]), NOW + 60)
        self.assertEqual((state["good"], state["probation"]), ("k1", None))

    def test_nothing_in_use_means_nothing_to_do(self):
        state, actions = logic.tick(logic.new_state(), obs(None), NOW)
        self.assertEqual((state, actions), ({**logic.new_state(), "last_tick": NOW}, []))

    def test_a_switch_starts_probation_with_the_last_good_one_as_fallback(self):
        state = on_probation()
        self.assertEqual(state["good"], "k1")
        self.assertEqual(state["probation"], {"kernel": "k2", "fallback": "k1", "since": NOW, "after": 10, "stale_ticks": 0})

    def test_a_healthy_kernel_stays_on_probation_until_it_has_earned_it(self):
        state = on_probation()
        state, actions = logic.tick(state, obs(runs=[run(11, "k2", "succeeded")] * 4), NOW + 60)
        self.assertEqual((state["good"], actions), ("k1", []))
        state, actions = logic.tick(state, obs(runs=[run(n, "k2", "succeeded") for n in range(11, 16)]), NOW + 120)
        self.assertEqual((state["good"], state["probation"]), ("k2", None))
        self.assertEqual(kinds(actions), ["log"])

    def test_time_alone_is_not_enough_one_run_must_have_succeeded(self):
        state = on_probation()
        day = logic.DEFAULTS["pass_seconds"]
        state, _ = logic.tick(state, obs(), NOW + day + 1)
        self.assertEqual(state["good"], "k1")
        state, _ = logic.tick(state, obs(runs=[run(11, "k2", "succeeded")]), NOW + day + 2)
        self.assertEqual(state["good"], "k2")

    def test_a_run_that_only_finished_a_segment_does_not_count(self):
        state = on_probation()
        state, _ = logic.tick(state, obs(runs=[run(n, "k2", "succeeded", "verify") for n in range(11, 20)]), NOW + 5)
        self.assertEqual(state["good"], "k1")

    def test_going_back_by_hand_ends_probation_quietly(self):
        state, actions = logic.tick(on_probation(), obs("k1"), NOW + 5)
        self.assertEqual((state["good"], state["probation"], kinds(actions)), ("k1", None, ["log"]))

    def test_a_second_switch_during_probation_still_falls_back_to_the_last_good_one(self):
        state, _ = logic.tick(on_probation(), obs("k3"), NOW + 5)
        self.assertEqual((state["probation"]["kernel"], state["probation"]["fallback"]), ("k3", "k1"))


class Trouble(unittest.TestCase):
    def assertRolledBack(self, state: dict, actions: list[dict], why: str) -> None:
        self.assertEqual(kinds(actions), ["rollback", "restart_dispatcher", "alert"])
        self.assertEqual((actions[0]["from"], actions[0]["to"]), ("k2", "k1"))
        self.assertEqual(actions[1]["kernel"], "k1")
        self.assertIn(why, actions[2]["text"])
        self.assertEqual((state["good"], state["probation"], state["seen"]), ("k1", None, "k1"))
        self.assertEqual(state["tripped"]["kernel"], "k2")

    def test_new_kernel_never_came_up_after_the_dispatcher_switched_to_it(self):
        grace = logic.DEFAULTS["grace_seconds"]
        state = on_probation()
        waiting = obs(dispatcher_alive=False, reexec_pending_age=grace - 1)
        same, actions = logic.tick(state, waiting, NOW + 1)
        self.assertEqual((same["probation"], actions), (state["probation"], []))
        state, actions = logic.tick(state, {**waiting, "reexec_pending_age": grace}, NOW + 2)
        self.assertRolledBack(state, actions, "没有起来")

    def test_a_dispatcher_that_is_simply_not_running_is_not_rolled_back_but_someone_is_told(self):
        # 没有派活进程、没有“换过去没起来”的痕迹、也没有心跳文件：看护程序看不出新 Kernel 好不好。
        # 不是 Kernel 的错，不退回；但要告诉人一次，不能一直悄悄地什么都不做。
        grace = logic.DEFAULTS["grace_seconds"]
        state, actions = logic.tick(on_probation(), obs(dispatcher_alive=False), NOW + grace - 1)
        self.assertEqual(actions, [])
        state, actions = logic.tick(state, obs(dispatcher_alive=False), NOW + grace)
        self.assertEqual(kinds(actions), ["alert"])
        self.assertIn("看不出", actions[0]["text"])
        self.assertEqual(state["probation"]["kernel"], "k2")
        state, actions = logic.tick(state, obs(dispatcher_alive=False), NOW + grace + 60)
        self.assertEqual(actions, [])

    def test_stale_heartbeat_means_dead_or_hung(self):
        stale = logic.DEFAULTS["heartbeat_stale_seconds"]
        for alive in (True, False):
            with self.subTest(alive=alive):
                state, actions = logic.tick(on_probation(), obs(dispatcher_alive=alive, heartbeat_age=stale - 1), NOW + 1)
                self.assertEqual(actions, [])
                state, actions = logic.tick(state, obs(dispatcher_alive=alive, heartbeat_age=stale), NOW + 2)
                self.assertEqual(actions, [])                  # 第一次看到过期：先记下，不动
                state, actions = logic.tick(state, obs(dispatcher_alive=alive, heartbeat_age=stale + 60), NOW + 62)
                self.assertRolledBack(state, actions, "心跳")

    def test_one_stale_reading_followed_by_a_fresh_one_is_forgotten(self):
        state, _ = logic.tick(on_probation(), obs(heartbeat_age=99999), NOW + 1)
        state, _ = logic.tick(state, obs(heartbeat_age=5), NOW + 61)
        state, actions = logic.tick(state, obs(heartbeat_age=99999), NOW + 121)
        self.assertEqual(actions, [])

    def test_after_the_machine_slept_this_look_is_skipped(self):
        # 看护自己上一次检查是很久以前（合盖、重启）：心跳当然旧，换过去没报到的时间也当然长。这一次不算数。
        gap = logic.DEFAULTS["max_tick_gap_seconds"]
        state, _ = logic.tick(on_probation(), obs(heartbeat_age=99999), NOW + 1)       # 睡之前已经看到一次过期
        state, actions = logic.tick(state, obs(heartbeat_age=99999, dispatcher_alive=False, reexec_pending_age=99999),
                                    NOW + 1 + gap + 1)
        self.assertEqual(actions, [])
        self.assertEqual(state["probation"]["kernel"], "k2")
        state, actions = logic.tick(state, obs(heartbeat_age=99999), NOW + gap + 62)   # 醒来之后重新数：这是第一次
        self.assertEqual(actions, [])
        state, actions = logic.tick(state, obs(heartbeat_age=99999), NOW + gap + 122)
        self.assertRolledBack(state, actions, "心跳")

    def test_no_kernel_is_taken_for_good_on_a_look_that_could_not_judge_it(self):
        # 第八轮审查：睡过之后那一次不判“出事”，却照样能过试用期——派活死了、心跳一天没动的 Kernel 被记成好的。
        day = logic.DEFAULTS["pass_seconds"]
        one = [run(11, "k2", "succeeded")]
        dead = obs(runs=one, dispatcher_alive=False, heartbeat_age=90000)
        state, actions = logic.tick(on_probation(), dead, NOW + day + 10)            # 上一次检查是一天前：睡过
        self.assertEqual((state["good"], state["probation"]["kernel"]), ("k1", "k2"))
        five = [run(n, "k2", "succeeded") for n in range(11, 16)]
        state, _ = logic.tick(on_probation(), obs(runs=five, heartbeat_age=90000), NOW + 60)  # 没睡，但心跳是旧的
        self.assertEqual((state["good"], state["probation"]["kernel"]), ("k1", "k2"))
        state, _ = logic.tick(on_probation(), obs(runs=five, heartbeat_age=5), NOW + 60)       # 心跳是新的：照常过
        self.assertEqual(state["good"], "k2")
        state, _ = logic.tick(on_probation(), obs(runs=five), NOW + day + 10)                  # 睡过：这一次不记
        self.assertEqual(state["good"], "k1")

    def test_a_state_that_is_not_shaped_like_one_is_recognised(self):
        self.assertTrue(logic.well_formed(logic.new_state()))
        self.assertTrue(logic.well_formed(on_probation()))
        self.assertTrue(logic.well_formed({}))
        for bad in ({"good": "k0", "seen": "k1", "probation": ["x"]}, {"good": 3}, {"probation": {"kernel": "k1"}},
                    {"probation": {"kernel": "k1", "fallback": None, "since": "x", "after": 0}}, {"last_tick": "昨天"},
                    {"tripped": "k1"}, {"seen": ["k1"]}, {"probation": {"kernel": "k", "fallback": 1, "since": 1, "after": 0}},
                    {"probation": {"kernel": "k", "fallback": None, "since": 1, "after": True}}):
            self.assertFalse(logic.well_formed(bad), bad)

    def test_after_an_emergency_stop_nothing_is_rolled_back_or_restarted(self):
        # 人用看护程序的硬停机停了一切：看护不能因为“心跳停了”又把派活启动起来。
        stopped = obs(heartbeat_age=99999, dispatcher_alive=False, reexec_pending_age=99999, stopped=True)
        state = on_probation()
        for i in range(1, 5):
            state, actions = logic.tick(state, stopped, NOW + 60 * i)
            self.assertEqual(actions, [])
        self.assertEqual(state["probation"]["kernel"], "k2")
        # 派活又在跑了：看护自己不撤标记（只有人的命令能撤），只提醒一次“我现在什么都没在看”
        alive = {**stopped, "dispatcher_alive": True, "heartbeat_age": 1}
        state, actions = logic.tick(state, alive, NOW + 300)
        self.assertEqual(kinds(actions), ["alert"])
        self.assertIn("resume", actions[0]["text"])
        state, actions = logic.tick(state, alive, NOW + 360)
        self.assertEqual(actions, [])
        # 人撤了标记：照常看，之前攒的“过期”不算数
        state, actions = logic.tick(state, {**alive, "stopped": False, "heartbeat_age": 99999}, NOW + 420)
        self.assertEqual(actions, [])

    def test_first_runs_all_failing_trips_it(self):
        state = on_probation()
        two = [run(11, "k2", "failed"), run(12, "k2", "failed"), run(13, "k2", "running", "work")]
        state, actions = logic.tick(state, obs(runs=two), NOW + 1)
        self.assertEqual(actions, [])
        # Run 做没做成，实例说了算（故意做砸三次就够）：只告警，不退回——不然 Agent 能借它退掉任何新 Kernel，
        # 包括人刚换上的修复。
        failed = obs(runs=[*two[:2], run(13, "k2", "failed")])
        state, actions = logic.tick(state, failed, NOW + 2)
        self.assertEqual(kinds(actions), ["alert"])
        self.assertIn("3 次", actions[0]["text"])
        self.assertIn("没有退回", actions[0]["text"])
        self.assertEqual((state["good"], state["probation"]["kernel"], state["tripped"]), ("k1", "k2", None))
        state, actions = logic.tick(state, failed, NOW + 3)
        self.assertEqual(actions, [])                                    # 只说一次
        worse = obs(runs=[*failed["runs"], run(14, "k2", "failed")], heartbeat_age=99999)
        state, actions = logic.tick(state, worse, NOW + 4)
        state, actions = logic.tick(state, worse, NOW + 5)
        self.assertRolledBack(state, actions, "心跳")                     # 基础设施出事照样退回

    def test_one_success_among_the_failures_is_enough_to_stay(self):
        runs = [run(11, "k2", "failed"), run(12, "k2", "succeeded"), run(13, "k2", "failed"), run(14, "k2", "failed")]
        state, actions = logic.tick(on_probation(), obs(runs=runs), NOW + 1)
        self.assertEqual(actions, [])

    def test_runs_of_other_kernels_and_older_runs_do_not_count(self):
        runs = [run(8, "k2", "failed"), run(9, "k2", "failed"), run(10, "k2", "failed"),  # 试用期之前
                run(11, "k1", "failed"), run(12, "k1", "failed"), run(13, "k1", "failed"),  # 旧 Kernel 的 Run
                run(14, "k2", "stopped"), run(15, "k2", "abandoned"), run(16, "k2", "limit_reached")]
        state, actions = logic.tick(on_probation(), obs(runs=runs), NOW + 1)
        self.assertEqual(actions, [])

    def test_without_a_stored_fallback_it_only_alerts_once(self):
        state = on_probation()
        bad = obs(stored=["k2"], heartbeat_age=99999)
        state, actions = logic.tick(state, bad, NOW + 1)
        state, actions = logic.tick(state, bad, NOW + 2)
        self.assertEqual(kinds(actions), ["alert"])
        self.assertIn("回不去", actions[0]["text"])
        state, actions = logic.tick(state, bad, NOW + 3)
        self.assertEqual(actions, [])

    def test_a_good_kernel_is_not_watched_after_probation(self):
        state, actions = logic.tick(good("k1"), obs("k1", heartbeat_age=99999, dispatcher_alive=False), NOW + 1)
        self.assertEqual(actions, [])

    def test_switching_to_the_tripped_kernel_again_is_a_new_probation(self):
        state = on_probation()
        state, _ = logic.tick(state, obs(heartbeat_age=99999), NOW + 1)
        state, _ = logic.tick(state, obs(heartbeat_age=99999), NOW + 2)
        self.assertEqual(state["tripped"]["kernel"], "k2")
        state, _ = logic.tick(state, obs("k1"), NOW + 3)
        state, actions = logic.tick(state, obs("k2"), NOW + 4)
        self.assertEqual(state["probation"]["kernel"], "k2")
        self.assertEqual(actions[0]["do"], "log")


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone(timedelta(hours=8))).isoformat(timespec="seconds")


class ReadingTheRecord(unittest.TestCase):
    def test_reexec_without_a_following_start_is_pending(self):
        events = [{"time": iso(NOW - 900), "event": "serve_started"},
                  {"time": iso(NOW - 600), "event": "dispatcher_reexec", "kernel": "k2"}]
        self.assertAlmostEqual(logic.reexec_pending_age(events, "k2", NOW), 600, delta=1)
        self.assertIsNone(logic.reexec_pending_age(events, "k3", NOW))
        events.append({"time": iso(NOW - 590), "event": "serve_started"})
        self.assertIsNone(logic.reexec_pending_age(events, "k2", NOW))

    def test_unreadable_times_are_treated_as_long_ago(self):
        events = [{"time": "不是时间", "event": "dispatcher_reexec", "kernel": "k2"}]
        self.assertGreater(logic.reexec_pending_age(events, "k2", NOW), 10 ** 6)


class Targets(unittest.TestCase):
    PS = ["  101 /usr/bin/python3 /h/kernel/kernels/k1/bin/sia --home /h serve",
          "  102 /usr/bin/python3 -I -c boot /h/kernel/kernels/k1 /h a-0001 run",
          "  103 /usr/bin/python3 /x/bin/sia --home /other serve",
          "  104 /usr/bin/python3 /h/kernel/guard stop --home /h",
          "  105 /usr/bin/sandbox-exec -p (allow file-read* (subpath \"/h/work/a-0001\")) claude",
          "  106 vim /h2/notes"]

    def test_only_processes_of_this_home_and_never_the_guard_itself(self):
        rows = logic.parse_ps(self.PS)
        attempts = [{"id": "a-0001", "status": "running", "supervisor_pid": 102, "agent_pgid": 105},
                    {"id": "a-0002", "status": "running", "supervisor_pid": 106, "agent_pgid": 999},  # 进程号被别人用了
                    {"id": "a-0003", "status": "succeeded", "supervisor_pid": 103, "agent_pgid": None}]
        t = logic.stop_targets(attempts, rows, "/h", self_pid=104)
        self.assertEqual(t, {"pids": [101, 102], "pgids": [105], "unsure": []})

    def test_an_agent_group_whose_leader_has_exited_is_still_ended(self):
        # 第五轮审查：智能体进程组带头的那个退了，组里还有进程——原来整组被跳过。
        rows = logic.parse_ps(self.PS + ["  201 node helper", "  202 node other", "  300 unrelated", "  301 child of 300"])
        rows[-4] = (201, "node /h/work/a-0001/impl/helper.js")  # 组里有一个带着这个主目录
        groups = {201: 150, 202: 150, 300: 300, 301: 300, 105: 105}
        attempts = [{"id": "a-0001", "status": "running", "supervisor_pid": 102, "agent_pgid": 150},   # 带头的 150 不在了
                    {"id": "a-0002", "status": "running", "supervisor_pid": 106, "agent_pgid": 300},   # 300 在，但不是这个主目录的
                    {"id": "a-0003", "status": "running", "supervisor_pid": 106, "agent_pgid": 999},   # 组里一个进程都没有
                    {"id": "a-0004", "status": "succeeded", "supervisor_pid": 103, "agent_pgid": 150}]
        t = logic.stop_targets(attempts, rows, "/h", self_pid=104, pgid_of=groups)
        self.assertEqual(t, {"pids": [101, 102], "pgids": [150], "unsure": []})
        self.assertEqual(logic.parse_pgids(["  201   150", " 300 300", "junk"]), {201: 150, 300: 300})

    def test_nothing_is_spared_for_what_its_command_line_says_about_the_guard(self):
        # 第八轮审查：提示词在智能体的命令行里；里面写一句“kernel/guard and tests”，原来整个进程组就被放过了。
        rows = logic.parse_ps([
            "  101 /usr/bin/python3 /h/kernel/kernels/k1/bin/sia --home /h serve 看一下 kernel/guard 和测试",
            "  102 /usr/bin/python3 -I -c boot /h/kernel/kernels/k1 /h a-0001 run /guard ",
            "  104 /usr/bin/python3 /h/kernel/guard stop --home /h",
            "  105 /usr/bin/sandbox-exec -p (allow file-read* (subpath \"/h/work/a-0001\")) claude -p look at kernel/guard and tests",
            "  107 /usr/bin/python3 /h/kernel/guard tick --home /h",
            "  108 /usr/bin/python3 -m guard tick --home /h",
            "  109 /usr/bin/python3 /h/kernel/guard/__main__.py tick --home /h"])
        attempts = [{"id": "a-0001", "status": "running", "supervisor_pid": 102, "agent_pgid": 105},
                    # 记下的号码恰好是另一次看护检查的进程：那是看护自己，不动
                    {"id": "a-0002", "status": "running", "supervisor_pid": 107, "agent_pgid": 108},
                    {"id": "a-0003", "status": "running", "supervisor_pid": 109, "agent_pgid": None}]
        t = logic.stop_targets(attempts, rows, "/h", self_pid=104)
        self.assertEqual((t["pids"], t["pgids"]), ([101, 102], [105]))
        self.assertEqual(logic.dispatcher_pids(rows, "/h", self_pid=104), [101])

    def test_a_leaderless_group_is_ended_only_if_one_of_its_members_is_ours(self):
        # 带头的退了：组里要有一个进程的命令行带着这个主目录才动；一个都没有的不动，但要说出来。
        rows = logic.parse_ps(self.PS + ["  201 node /h/work/a-0001/impl/helper.js", "  202 node other",
                                         "  301 node somebody-else", "  302 node somebody-else"])
        groups = {201: 150, 202: 150, 301: 160, 302: 160}
        attempts = [{"id": "a-0001", "status": "running", "supervisor_pid": 102, "agent_pgid": 150},
                    {"id": "a-0002", "status": "running", "supervisor_pid": 106, "agent_pgid": 160}]
        t = logic.stop_targets(attempts, rows, "/h", self_pid=104, pgid_of=groups)
        self.assertEqual((t["pids"], t["pgids"], t["unsure"]), ([101, 102], [150], [160]))

    def test_dispatchers_are_the_serve_processes_of_this_home(self):
        self.assertEqual(logic.dispatcher_pids(logic.parse_ps(self.PS), "/h", self_pid=104), [101])


class StandsAlone(unittest.TestCase):
    def test_guard_imports_nothing_but_the_standard_library(self):
        for f in sorted(GUARD.glob("*.py")):
            for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
                names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                         else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
                for name in names:
                    top = name.split(".")[0]
                    self.assertTrue(top in sys.stdlib_module_names or top == "logic",
                                    f"{f.name} 导入了 {name}：看护程序不能依赖任何一份 Kernel 的代码")


# ====================================================================== 薄壳：假的主目录

STUB = """#!/usr/bin/env python3
import sys, time, pathlib
home = pathlib.Path(sys.argv[sys.argv.index("--home") + 1])
with open(home / "started.log", "a") as f:
    f.write(pathlib.Path(__file__).resolve().parent.parent.name + " " + " ".join(sys.argv[1:]) + "\\n")
time.sleep(30)
"""


class FakeHome:
    def __init__(self) -> None:
        self.path = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-guard-")))
        self.kernel = self.path / "kernel"
        for kid in ("k1", "k2"):
            (self.kernel / "kernels" / kid / "bin").mkdir(parents=True)
            (self.kernel / "kernels" / kid / "bin" / "sia").write_text(STUB)
        (self.kernel / "records").mkdir()
        (self.kernel / "state" / "attempts").mkdir(parents=True)
        self.set_current("k1", None)

    def set_current(self, current: str, previous: str | None) -> None:
        (self.kernel / "kernels" / "current.json").write_text(
            json.dumps({"current": current, "previous": previous, "repo": "/somewhere"}))

    def current(self) -> dict:
        return json.loads((self.kernel / "kernels" / "current.json").read_text())

    def event(self, kind: str, ago: float, **details) -> None:
        with open(self.kernel / "records" / "events.jsonl", "a") as f:
            f.write(json.dumps({"time": iso(time.time() - ago), "event": kind, "attempt": None, **details}) + "\n")

    def events(self, kind: str) -> list[dict]:
        f = self.kernel / "records" / "events.jsonl"
        lines = f.read_text().splitlines() if f.exists() else []
        return [e for e in map(json.loads, lines) if e["event"] == kind]

    def attempt(self, number: int, **fields) -> None:
        a = {"id": f"a-{number:04d}", "number": number, "status": "running", "phase": "work", **fields}
        (self.kernel / "state" / "attempts" / f"{a['id']}.json").write_text(json.dumps(a))

    def guard(self, *args: str, program: Path = GUARD) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(program), *args, "--home", str(self.path)],
                              capture_output=True, text=True, timeout=60)

    def state(self) -> dict:
        return json.loads((self.kernel / "guard" / "state.json").read_text())

    def started(self) -> list[str]:
        f = self.path / "started.log"
        return f.read_text().splitlines() if f.exists() else []


class Shell(unittest.TestCase):
    def setUp(self) -> None:
        self.home = FakeHome()
        self.addCleanup(shutil.rmtree, self.home.path, ignore_errors=True)
        self.addCleanup(self._kill_strays)

    def _kill_strays(self) -> None:
        subprocess.run(["pkill", "-9", "-f", str(self.home.path)], capture_output=True)

    def seed(self, kernel: str = "k1") -> None:
        """k1 已经过了试用期，是“最近一份好的”。"""
        f = self.home.kernel / "guard" / "state.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(good(kernel)))

    def tick(self) -> subprocess.CompletedProcess:
        r = self.home.guard("tick")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def wait_for(self, cond, what: str, timeout: float = 15) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return
            time.sleep(0.1)
        self.fail(f"等不到：{what}")

    def test_first_tick_alerts_and_does_not_take_the_current_kernel_for_good(self):
        self.tick()
        self.assertEqual(self.home.state()["good"], None)
        self.assertEqual(self.home.state()["probation"]["kernel"], "k1")
        self.assertIn("没有记下", (self.home.kernel / "guard" / "ALERT.md").read_text())
        self.assertEqual(self.home.current()["current"], "k1")

    def test_a_broken_state_file_alerts_and_never_rolls_back(self):
        self.seed()
        self.home.set_current("k2", "k1")
        (self.home.kernel / "guard" / "state.json").write_text("{坏的")
        self.home.event("dispatcher_reexec", ago=600, kernel="k2", why="rolling")  # 换成有记录时这会退回
        r = self.tick()
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertEqual(self.home.current()["current"], "k2")                     # 不知道哪份是好的：不动
        self.assertEqual(self.home.events("guard_rolled_back"), [])
        alert = (self.home.kernel / "guard" / "ALERT.md").read_text()
        self.assertIn("读不懂", alert)
        self.assertEqual(self.home.state()["good"], None)
        self.assertTrue(list((self.home.kernel / "guard").glob("state.json.broken-*")))  # 坏的那份留着给人看

    def test_a_kernel_that_never_came_up_is_rolled_back_and_the_dispatcher_restarted(self):
        self.seed()
        self.home.set_current("k2", "k1")
        self.home.event("dispatcher_reexec", ago=600, kernel="k2", why="rolling")
        r = self.tick()
        cur = self.home.current()
        self.assertEqual((cur["current"], cur["previous"]), ("k1", "k2"))
        self.assertEqual(cur["repo"], "/somewhere")  # 别的字段原样留着
        self.assertEqual(cur["guard"]["rolled_back_from"], "k2")
        self.wait_for(lambda: self.home.started() == ["k1 --home " + str(self.home.path) + " serve"], "从好的那份重新启动派活")
        rolled = self.home.events("guard_rolled_back")
        self.assertEqual((rolled[0]["kernel"], rolled[0]["previous"]), ("k1", "k2"))
        alert = (self.home.kernel / "guard" / "ALERT.md").read_text()
        self.assertIn("k2", alert)
        self.assertIn("没有起来", alert)
        self.assertIn("没有起来", r.stdout)
        # 再看一眼：已经回去了，不再动
        self.tick()
        self.assertEqual(len(self.home.events("guard_rolled_back")), 1)
        self.assertEqual(len(self.home.started()), 1)

    def test_a_kernel_that_came_up_is_left_alone(self):
        self.seed()
        self.home.set_current("k2", "k1")
        self.home.event("dispatcher_reexec", ago=600, kernel="k2", why="rolling")
        self.home.event("serve_started", ago=599)
        with open(self.home.kernel / "supervisor.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.tick()
        self.assertEqual(self.home.current()["current"], "k2")
        self.assertEqual(self.home.state()["probation"]["kernel"], "k2")
        self.assertEqual(self.home.started(), [])

    def test_failing_runs_only_alert_a_stale_heartbeat_rolls_back_and_replaces_the_running_dispatcher(self):
        self.seed()
        self.home.set_current("k2", "k1")
        old = subprocess.Popen([sys.executable, str(self.home.kernel / "kernels" / "k2" / "bin" / "sia"),
                                "--home", str(self.home.path), "serve"])
        self.addCleanup(lambda: (old.kill(), old.wait()))
        self.wait_for(lambda: len(self.home.started()) == 1, "旧的派活进程起来")
        self.tick()  # 进入试用期
        for n in (1, 2, 3):
            self.home.attempt(n, kernel="k2", status="failed", phase="done")
        self.tick()
        self.assertEqual(self.home.current()["current"], "k2")          # Run 全失败：只告警
        self.assertIn("没有退回", (self.home.kernel / "guard" / "ALERT.md").read_text())
        beat = self.home.kernel / "state" / "dispatcher-heartbeat"
        beat.write_text("")
        os.utime(beat, (time.time() - 3600, time.time() - 3600))        # 心跳停了一小时：连着两次看到才退回
        self.tick()
        self.assertEqual(self.home.current()["current"], "k2")
        self.tick()
        self.assertEqual(self.home.current()["current"], "k1")
        self.assertIsNotNone(old.wait(timeout=20))  # 跑着坏 Kernel 的派活进程被结束
        self.wait_for(lambda: len(self.home.started()) == 2, "从好的那份重新启动派活")
        self.assertTrue(self.home.started()[1].startswith("k1 "))

    def test_the_emergency_stop_is_not_undone_by_the_next_look(self):
        self.seed()
        self.home.set_current("k2", "k1")
        self.home.event("dispatcher_reexec", ago=600, kernel="k2", why="rolling")   # 平时这会退回并重启派活
        beat = self.home.kernel / "state" / "dispatcher-heartbeat"
        beat.write_text("")
        os.utime(beat, (time.time() - 3600, time.time() - 3600))
        r = self.home.guard("stop")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(beat.exists())                                  # 停机时心跳文件一并拿掉
        for _ in range(3):
            self.tick()
        self.assertEqual(self.home.current()["current"], "k2")
        self.assertEqual(self.home.started(), [])                        # 没有任何东西被重新启动
        self.assertEqual(self.home.events("guard_rolled_back"), [])
        # 看护自己重启、连状态都丢了：“已停”仍然有效（它是一个单独的文件，不在状态里）
        (self.home.kernel / "guard" / "state.json").unlink()
        beat.write_text("")
        os.utime(beat, (time.time() - 3600, time.time() - 3600))
        for _ in range(3):
            self.tick()
        self.assertEqual(self.home.started(), [])
        self.assertTrue((self.home.kernel / "guard" / "stopped").exists())
        self.assertIn("已停", self.home.guard("status").stdout)
        # 只有人的命令能撤
        r = self.home.guard("resume")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((self.home.kernel / "guard" / "stopped").exists())

    def test_stop_marks_first_does_not_wait_forever_for_the_lock_and_removes_the_heartbeat_last(self):
        from guard import __main__ as shell
        p = shell.Paths(self.home.path)
        p.dir.mkdir(parents=True, exist_ok=True)
        beat = self.home.kernel / "state" / "dispatcher-heartbeat"
        beat.write_text("")
        with open(p.own_lock, "a") as held:                                # 一次检查卡住了，一直占着锁
            fcntl.flock(held, fcntl.LOCK_EX)
            started = time.monotonic()
            proc = subprocess.Popen([sys.executable, str(GUARD), "stop", "--home", str(self.home.path)],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            deadline = time.monotonic() + 5
            while not p.stopped.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(p.stopped.exists())                            # 标记最先写，不等锁
            self.assertIsNone(proc.poll())                                 # 先等一会儿锁
            self.assertTrue(beat.exists())
            self.assertEqual(proc.wait(timeout=40), 0, proc.stdout.read()) # 等不到也照停，不会一直卡着
            self.assertLess(time.monotonic() - started, shell.STOP_LOCK_WAIT_SECONDS + 15)
        self.assertFalse(beat.exists())
        self.assertTrue(p.stopped.exists())
        source = (GUARD / "__main__.py").read_text()
        body = source[source.index("def cmd_stop"):source.index("def cmd_resume")]
        self.assertLess(body.index("p.stopped"), body.index("LOCK_NB"))                 # 先写标记，再拿锁
        self.assertLess(body.index("end_processes("), body.index("heartbeat.unlink"))   # 先杀，确认死了，再删心跳

    def test_a_look_already_under_way_does_not_restart_after_a_stop(self):
        # 一次检查拖了很久，stop 等不到锁照样停了、留了标记；那次检查接着往下走，不能再退回、再启动派活。
        from guard import __main__ as shell
        self.seed()
        self.home.set_current("k2", "k1")
        self.home.event("dispatcher_reexec", ago=600, kernel="k2", why="rolling")   # 平时这会退回并重启派活
        beat = self.home.kernel / "state" / "dispatcher-heartbeat"
        beat.write_text("")
        os.utime(beat, (time.time() - 3600, time.time() - 3600))
        p = shell.Paths(self.home.path)
        real = shell.observe
        seen = []

        def observe_then_someone_stops(paths, now):
            obs = real(paths, now)
            seen.append(obs["stopped"])
            p.stopped.write_text("{}")                                    # 看完之后、动手之前，人停了机
            return obs
        shell.observe = observe_then_someone_stops
        self.addCleanup(setattr, shell, "observe", real)
        for _ in range(4):
            if p.stopped.exists():
                p.stopped.unlink()
            self.assertEqual(shell.cmd_tick(p), 0)
        self.assertEqual(seen, [False] * 4)
        self.assertEqual(self.home.current()["current"], "k2")
        self.assertEqual(self.home.started(), [])
        self.assertEqual(self.home.events("guard_rolled_back"), [])

    def test_what_is_said_and_recorded_matches_what_happened_when_the_restart_is_called_off(self):
        # 第七轮审查：退回做了、重启被叫停，告警却还说“已重新启动派活”。话和状态都按实际结果来。
        from guard import __main__ as shell
        self.seed()
        self.home.set_current("k2", "k1")
        self.home.event("dispatcher_reexec", ago=600, kernel="k2", why="rolling")
        beat = self.home.kernel / "state" / "dispatcher-heartbeat"
        beat.write_text("")
        os.utime(beat, (time.time() - 3600, time.time() - 3600))
        p = shell.Paths(self.home.path)
        real = shell.apply_rollback

        def rollback_then_someone_stops(paths, action):
            done = real(paths, action)
            p.stopped.write_text("{}")                                    # 退回之后、重启之前，人停了机
            return done
        shell.apply_rollback = rollback_then_someone_stops
        self.addCleanup(setattr, shell, "apply_rollback", real)
        for _ in range(4):
            self.assertEqual(shell.cmd_tick(p), 0)
            if self.home.current()["current"] == "k1":
                break
            p.stopped.unlink(missing_ok=True)
        self.assertEqual(self.home.current()["current"], "k1")           # 退回是真的
        self.assertEqual(self.home.started(), [])                         # 派活没有启动
        alert = (self.home.kernel / "guard" / "ALERT.md").read_text()
        self.assertIn("派活**没有**重新启动", alert)
        self.assertNotIn("并从它重新启动了派活", alert)
        self.assertIn("resume", alert)
        tripped = json.loads(p.state.read_text())["tripped"]
        self.assertEqual(tripped["kernel"], "k2")
        self.assertIs(tripped["restarted"], False)

    def test_a_dispatcher_started_just_as_someone_stops_is_ended_again(self):
        # 复核标记和真的启动派活之间还有一小段：启动之后立刻再看一次，有标记就把刚启动的结束掉。
        from guard import __main__ as shell
        self.seed()
        p = shell.Paths(self.home.path)
        p.dir.mkdir(parents=True, exist_ok=True)
        real = subprocess.Popen
        started = []

        def popen_then_someone_stops(*args, **kwargs):
            if not (args and isinstance(args[0], list) and args[0][-1:] == ["serve"]):
                return real(*args, **kwargs)                              # ps 之类的照常
            proc = real([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
            started.append(proc)
            p.stopped.write_text("{}")
            return proc
        shell.subprocess.Popen = popen_then_someone_stops
        self.addCleanup(setattr, shell.subprocess, "Popen", real)
        self.addCleanup(lambda: [(x.kill(), x.wait()) for x in started if x.poll() is None])
        self.assertFalse(shell.apply_restart(p, "k1"))
        self.assertEqual(len(started), 1)
        self.assertIsNotNone(started[0].wait(timeout=10))                 # 刚启动的那个被结束了
        shell.subprocess.Popen = real
        p.stopped.unlink()
        source = (GUARD / "__main__.py").read_text()
        body = source[source.index("def apply_restart"):source.index("def apply_alert")]
        self.assertLess(body.index("Popen("), body.index("p.stopped.exists()"))

    def test_stop_still_ends_everything_when_the_mark_cannot_be_written(self):
        from guard import __main__ as shell
        p = shell.Paths(self.home.path)
        p.dir.mkdir(parents=True, exist_ok=True)
        beat = self.home.kernel / "state" / "dispatcher-heartbeat"
        beat.write_text("")
        p.stopped.mkdir()                                                  # 标记的位置被一个目录占了：写不进去
        (p.stopped / "x").write_text("")
        r = self.home.guard("stop")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(beat.exists())
        self.assertIn("没写成", r.stdout)

    def test_someone_else_switching_in_the_meantime_wins(self):
        # 看护程序要回退的那一刻，当前那份已经不是它以为的那份：不动。
        self.seed()
        self.home.set_current("k2", "k1")
        self.tick()
        state = self.home.state()
        self.home.set_current("k1", "k2")
        from guard import __main__ as shell
        done = shell.apply_rollback(shell.Paths(self.home.path), {"do": "rollback", "from": "k2", "to": "k1", "why": "x"})
        self.assertFalse(done)
        self.assertNotIn("guard", self.home.current())
        self.assertEqual(state["probation"]["kernel"], "k2")

    def test_hard_stop_ends_everything_of_this_home_without_any_kernel_code(self):
        sleeper = [sys.executable, "-c", "import time; time.sleep(120)"]
        dispatcher = subprocess.Popen([*sleeper, "bin/sia", "--home", str(self.home.path), "serve"])
        worker = subprocess.Popen([*sleeper, str(self.home.path), "a-0001", "run"])
        agent = subprocess.Popen([*sleeper, str(self.home.path / "work")], start_new_session=True)
        stubborn = subprocess.Popen([sys.executable, "-c",
                                     "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)",
                                     str(self.home.path), "a-0002", "run"])
        bystander = subprocess.Popen(sleeper)
        # 看护 Agent 的一轮（ADR-0026）：不是尝试，记在 state/keeper.json 里；命令行里没有 bin/sia。
        keeper_round = subprocess.Popen([*sleeper, "/store/k1", str(self.home.path), "k-0001", "{}"])
        keeper_agent = subprocess.Popen([*sleeper, str(self.home.path / "work" / "keeper")], start_new_session=True)
        procs = (dispatcher, worker, agent, stubborn, bystander, keeper_round, keeper_agent)
        self.addCleanup(lambda: [(p.kill(), p.wait()) for p in procs if p.poll() is None])
        time.sleep(0.5)
        self.home.attempt(1, supervisor_pid=worker.pid, agent_pgid=agent.pid)
        self.home.attempt(2, supervisor_pid=stubborn.pid, agent_pgid=None)
        self.home.attempt(3, supervisor_pid=bystander.pid, agent_pgid=bystander.pid, status="succeeded")
        (self.home.kernel / "state").mkdir(exist_ok=True)
        (self.home.kernel / "state" / "keeper.json").write_text(json.dumps(
            {"next": 2, "running": {"round": "k-0001", "pid": keeper_round.pid, "agent_pgid": keeper_agent.pid}}))
        shutil.rmtree(self.home.kernel / "kernels")  # 一份 Kernel 都没有，照样停得下来
        r = self.home.guard("stop")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for p in (dispatcher, worker, agent, stubborn, keeper_round, keeper_agent):
            self.assertIsNotNone(p.wait(timeout=5))
        self.assertEqual(stubborn.returncode, -signal.SIGKILL)
        self.assertIsNone(bystander.poll())
        self.assertIn("6", r.stdout)

    def test_a_keeper_record_that_is_broken_or_names_someone_else_ends_nobody(self):
        sleeper = [sys.executable, "-c", "import time; time.sleep(120)"]
        bystander = subprocess.Popen(sleeper, start_new_session=True)
        self.addCleanup(lambda: (bystander.kill(), bystander.wait()))
        time.sleep(0.3)
        state = self.home.kernel / "state"
        state.mkdir(exist_ok=True)
        for text in ("{坏的", "[1]", json.dumps({"running": "x"}), json.dumps({"running": {"pid": "7", "agent_pgid": True}}),
                     json.dumps({"running": {"pid": bystander.pid, "agent_pgid": bystander.pid}})):
            (state / "keeper.json").write_text(text)
            r = self.home.guard("stop")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertNotIn("Traceback", r.stdout + r.stderr)
            self.assertIsNone(bystander.poll(), text)

    def holder(self) -> subprocess.Popen:
        """占着这个主目录的 supervisor.lock、命令行里却没有这个主目录的进程（用 SIA_HOME、相对路径、符号链接起的派活）。"""
        code = ("import fcntl, os, sys, time\nf = open(os.environ['LOCK'], 'w')\nfcntl.flock(f, fcntl.LOCK_EX)\n"
                "print('ok', flush=True)\ntime.sleep(120)")
        proc = subprocess.Popen([sys.executable, "-c", code, "bin/sia", "serve"], stdout=subprocess.PIPE, text=True,
                                env={**os.environ, "LOCK": str(self.home.kernel / "supervisor.lock")})
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        self.assertEqual(proc.stdout.readline().strip(), "ok")
        return proc

    def test_hard_stop_finds_the_dispatcher_by_the_lock_it_holds(self):
        proc = self.holder()
        r = self.home.guard("stop")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIsNotNone(proc.wait(timeout=5))
        self.assertIn(str(proc.pid), r.stdout)

    def test_hard_stop_says_so_loudly_when_something_still_holds_the_lock(self):
        shell = self.load_shell()
        shell.LSOF = "/nonexistent/lsof"   # 这台机器上查不出谁占着锁
        proc = self.holder()
        self.assertEqual(shell.cmd_stop(shell.Paths(self.home.path)), 1)
        self.assertIsNone(proc.poll())
        self.assertIn("没有停干净", "".join(self.said))
        self.assertIn("supervisor.lock", "".join(self.said))
        self.assertTrue((self.home.kernel / "guard" / "stopped").exists())

    def test_a_state_file_of_the_wrong_shape_alerts_instead_of_crashing_every_minute(self):
        self.seed()
        self.home.set_current("k2", "k1")
        f = self.home.kernel / "guard" / "state.json"
        f.write_text(json.dumps({"good": "k0", "seen": "k1", "probation": ["x"]}))
        r = self.tick()
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertIn("读不懂", (self.home.kernel / "guard" / "ALERT.md").read_text())
        self.assertEqual(self.home.state()["good"], None)
        self.assertEqual(self.home.current()["current"], "k2")
        self.assertTrue(list((self.home.kernel / "guard").glob("state.json.broken-*")))

    def load_shell(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("guard_main_under_test", GUARD / "__main__.py")
        shell = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(shell)
        self.said = []
        shell.print = lambda *a, **k: self.said.append(" ".join(map(str, a)))
        return shell

    def test_a_tick_that_crashes_leaves_an_alert_once_and_fails(self):
        shell = self.load_shell()

        def boom(p):
            raise TypeError("list indices must be integers")
        shell.COMMANDS["tick"] = boom
        for _ in range(3):
            self.assertEqual(shell.main(["tick", "--home", str(self.home.path)]), 1)
        alert = (self.home.kernel / "guard" / "ALERT.md").read_text()
        self.assertEqual(alert.count("看护程序自己出错了"), 1, "同一个错只告警一次，不是每分钟一条")
        self.assertIn("TypeError", alert)
        self.assertIn("现在没有在看护", alert)

    def test_launchd_job_carries_the_path_and_proxy_it_was_installed_with_and_no_secret(self):
        env = {"PATH": "/opt/homebrew/bin:/usr/bin:/bin", "HTTPS_PROXY": "http://127.0.0.1:7890", "http_proxy": "http://127.0.0.1:7890",
               "ALL_PROXY": "socks5://user:hunter2@proxy.example:1080", "NO_PROXY": "localhost,<&>", "ANTHROPIC_API_KEY": "sk-secret",
               "GH_TOKEN": "ghp_secret"}
        r = subprocess.run([sys.executable, str(GUARD), "launchd", "--home", str(self.home.path)], capture_output=True,
                           text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        import plistlib
        job = plistlib.loads(r.stdout.encode())
        self.assertEqual(job["EnvironmentVariables"], {"PATH": env["PATH"], "HTTPS_PROXY": env["HTTPS_PROXY"],
                                                       "http_proxy": env["http_proxy"], "NO_PROXY": "localhost,<&>"})
        for secret in ("hunter2", "sk-secret", "ghp_secret"):
            self.assertNotIn(secret, r.stdout + r.stderr)
        self.assertIn("ALL_PROXY", r.stderr)                          # 带着用户名密码的没写进去，并且说了

    def test_install_puts_a_standalone_copy_in_the_home_and_it_runs_from_there(self):
        r = self.home.guard("install")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        installed = self.home.kernel / "guard"
        self.assertEqual(sorted(p.name for p in installed.glob("*.py")), ["__init__.py", "__main__.py", "logic.py"])
        r = subprocess.run([sys.executable, str(installed), "tick", "--home", str(self.home.path)],
                           capture_output=True, text=True, cwd="/", env={"PATH": "/usr/bin:/bin"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.home.state()["probation"]["kernel"], "k1")
        r = subprocess.run([sys.executable, str(installed), "status", "--home", str(self.home.path)],
                           capture_output=True, text=True, cwd="/")
        self.assertIn("k1", r.stdout)

    def test_launchd_prints_a_job_that_ticks_every_minute_and_loads_nothing(self):
        r = self.home.guard("launchd")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        for needle in ("<plist", "StartInterval", "<integer>60</integer>", "tick", str(self.home.path)):
            self.assertIn(needle, r.stdout)

    def test_a_broken_current_file_is_reported_not_crashed_on(self):
        (self.home.kernel / "kernels" / "current.json").write_text("{坏的")
        r = self.home.guard("tick")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
