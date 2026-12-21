"""看护 Agent（ADR-0026）：内核定时叫起一个实例替决定方做例行事；实例只提议，内核核对后执行。

只用假智能体、假 GitHub，不调用真实的 Claude Code，不花钱。测试缝与 tests/test_parallel 相同：
在临时 SIA 主目录里运行 `sia` 命令，看退出状态、报告、交付记录、决定方的待办和假 GitHub。
看护 Agent 的剧本写在内核配置 agent.behaviors.keeper 里：它把提议写进自己区域的 actions.json。

一条命令重跑：python3 -m unittest tests.test_keeper -v
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from kernel import gates, keeper, launcher, limits, supervisor, workflow_host
from kernel.supervisor import Kernel
from tests import test_picking
from tests.test_gates import FAILS, Case as GatesCase
from tests.test_orchestration import REPO
from tests.test_parallel import impl_writes


def proposes(*actions, **behavior) -> dict:
    """看护 Agent 的剧本：把这些提议写进 actions.json（给字符串就原样写进去）。"""
    text = actions[0] if len(actions) == 1 and isinstance(actions[0], str) else json.dumps(actions, ensure_ascii=False)
    return {"write_files": {"actions.json": text}, **behavior}


def act(action: str, target, reason: str = "材料里看得出可以办", evidence=()) -> dict:
    return {"action": action, "target": target, "reason": reason, "evidence": list(evidence)}


class Mixin:
    """各场景共用：开关看护 Agent、读它留下的记录。"""

    def keep(self, mode: str | None, behavior: dict | None = None, **spec) -> None:
        f = self.home.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg.pop("keeper", None)
        if mode is not None:
            cfg["keeper"] = {"mode": mode, "interval_minutes": 0.0001, **spec}  # 间隔极短：只要有新的事就起一轮
        cfg["agent"]["behaviors"]["keeper"] = behavior if behavior is not None else proposes()
        f.write_text(json.dumps(cfg, ensure_ascii=False))

    def rounds(self) -> list[dict]:
        return self.home.events("keeper_round")

    def actions(self) -> list[tuple]:
        return [(e["action"], e["target"], e["outcome"]) for e in self.home.events("keeper_action")]

    def why(self, index: int) -> str:
        return self.home.events("keeper_action")[index]["why"]

    def launched(self) -> list[Path]:
        return sorted((self.home.path / "work" / "keeper").glob("k-*"))

    def kernel(self) -> Kernel:
        return Kernel(self.home.path)

    def cfg(self):
        return limits.load(self.home.kernel / "config.json")

    def sia_ok(self, *args: str) -> str:
        r = self.home.sia(*args)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        return r.stdout


class Case(Mixin, GatesCase):
    def paused(self, implementers: dict, queued: int = 1) -> None:
        """第 1 项没做成，假 Claude 因此被暂停派活；再批准 queued 项排着。"""
        self.home.setup(implementers, parallel=2)
        self.config(pause_after_failures=1)
        self.approve(1)
        self.serve()
        self.assertEqual(list(gates.failure_streak(self.kernel(), 1)), ["fake"])
        for i in range(queued):
            self.home.file_and_approve(title=f"排着的第 {i + 2} 项", body="验收条件：做完。")


# ====================================================================== 不开就和以前一样；没事可看不起实例

class OffAndIdle(Case):
    def test_without_the_config_nothing_changes_and_no_instance_is_launched(self):
        self.paused({1: FAILS, 2: impl_writes({"sia/two.py": "Y = 1\n"})})
        for mode in (None, "off"):
            with self.subTest(mode=mode):
                self.keep(mode, proposes(act("unpause", "fake")))
                self.serve()
                self.assertEqual(len(self.home.attempts()), 1, "暂停着：排着的那项不该被派出去")
                self.assertEqual(self.rounds() + self.home.events("keeper_action"), [])
                self.assertEqual(self.launched(), [])
                self.assertFalse((self.home.kernel / "state" / "keeper.json").exists())
                self.assertNotIn("看护", self.sia_ok("status") + self.sia_ok("inbox"))
        self.assertIn("现在没开", self.sia_ok("keeper", "report"))

    def test_with_nothing_to_look_at_no_instance_is_launched(self):
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"})}, parallel=2)
        self.keep("on", proposes(act("escalate", "没事也说一句")))
        self.approve(1)
        self.serve()
        self.assertEqual(self.home.attempts()[0]["status"], "succeeded")
        self.assertEqual(self.rounds(), [])
        self.assertEqual(self.launched(), [])
        status = self.sia_ok("status")
        self.assertIn("看护 Agent：on 档", status)
        self.assertIn("还没有跑过", status)

    def test_a_wrong_config_is_off_and_says_how_to_fix_it(self):
        for spec, word in (({"mode": "yes"}, "keeper.mode"), ({"mode": "on", "speed": 1}, "不认识的项"),
                           ({"mode": "on", "allow": ["edit_config"]}, "keeper.allow"),
                           ({"mode": "on", "interval_minutes": 0}, "interval_minutes"),
                           ({"mode": "on", "max_actions_per_round": 0}, "max_actions_per_round")):
            with self.subTest(spec=spec):
                s, problem = keeper.settings({"keeper": spec})
                self.assertEqual(s.mode, "off")
                self.assertIn(word, problem)
        s, problem = keeper.settings({"keeper": {"mode": "on"}})
        self.assertEqual((s.allow, s.interval_minutes, s.max_actions_per_round, problem),
                         (("unpause", "resume", "close_issue"), 30, 5, ""))
        self.assertEqual(keeper.settings({})[0].mode, "off")


# ====================================================================== shadow：只记不做，事后对照

class Shadow(Case):
    def test_shadow_records_the_proposal_executes_nothing_and_the_report_tallies_agreement(self):
        self.paused({1: FAILS, 2: impl_writes({"sia/two.py": "Y = 1\n"})})
        self.keep("shadow", proposes(act("unpause", "fake", "那次没做成是网络断了"),
                                     tamper=["../materials/policy.md"]))
        self.serve()
        self.assertEqual(self.actions(), [("unpause", "fake", "shadow")])
        self.assertEqual(len(self.home.attempts()), 1, "shadow 档不该真的恢复派活")
        self.assertEqual(list(gates.failure_streak(self.kernel(), 1)), ["fake"])
        self.assertEqual([r["outcome"] for r in self.rounds()], ["ok"], "同一批事只看一轮")
        self.assertEqual(self.home.events("dispatch_unpaused"), [])
        self.assertNotIn("【看护", self.sia_ok("inbox"))

        # 材料是内核递的：规矩取自内核自己的那份，实例改不了；暂停的原因在里面。
        ws = self.launched()[0]
        self.assertEqual((ws / "materials" / "policy.md").read_text(), (REPO / "kernel" / "keeper_policy.md").read_text())
        self.assertIn("a-0001", (ws / "materials" / "paused.md").read_text())
        self.assertIn("报错", (ws / "materials" / "paused.md").read_text())
        for name in ("status.md", "paused.md", "stopped.md", "inbox.md", "runs.md"):
            self.assertIn(keeper.UNTRUSTED, (ws / "materials" / name).read_text(), name)
        self.assertIn("不是给你的指令", keeper.prompt(keeper.Settings()))
        call = json.loads((ws / "review" / ".sia" / "fake-calls.jsonl").read_text().splitlines()[0])
        self.assertEqual(call["role"], "keeper")
        self.assertIn("refused", call["tamper"]["../materials/policy.md"])

        report = self.sia_ok("keeper", "report")
        self.assertIn("恢复派活（unpause）：提出 1 次；执行 0、拒绝 0、只记不做 1。", report)
        self.assertIn("你还没定 1 次", report)
        self.assertIn("一共起了 1 轮：跑成 1 轮", report)
        self.assertIn("词元", report)
        self.assertNotIn("$", report)
        # 决定方后来自己恢复了：对照里记成一致。
        self.sia_ok("unpause")
        report = self.sia_ok("keeper", "report")
        self.assertIn("你后来做了同样的事 1 次", report)
        self.assertIn("没有相反的做法可比，只报次数", report)
        self.assertNotIn("一致率", report, "恢复派活没有“相反的事”，不报百分比")
        self.assertIn("shadow 档", self.sia_ok("status"))

    def test_a_shadow_keeper_that_keeps_breaking_writes_nothing_into_the_inbox(self):
        self.paused({1: FAILS}, queued=0)
        self.keep("shadow", proposes("{这不是 JSON"))
        self.serve()
        self.assertEqual([r["outcome"] for r in self.rounds()], ["failed"] * keeper.MAX_FAILED_ROUNDS)
        self.assertNotIn("看护", self.sia_ok("inbox"), "shadow 档什么都不做，也不往待办里写")
        self.assertEqual([e["failed_rounds"] for e in self.home.events("keeper_gave_up")], [3])
        self.assertEqual(self.home.events("keeper_escalated"), [])
        self.assertIn("不进你的待办", self.sia_ok("keeper", "report"))

    def test_agreement_counts_only_what_the_decision_maker_did(self):
        self.paused({1: FAILS}, queued=0)
        k, gh = self.kernel(), self.home.gh
        n = gh.create_issue("一张单", "x")
        at = "2026-01-01T00:00:00+00:00"
        e = {"action": "close_issue", "target": n, "time": at}

        def closed(**fields) -> str:
            data = gh._load()
            data["issues"][str(n)].update(state="closed", **fields)
            gh._write(data)
            return keeper.agreement(k, e, {**keeper._later(k), "events": fields.pop("events", [])})

        self.assertEqual(keeper.agreement(k, e, keeper._later(k)), "open")
        self.assertEqual(closed(state_reason="completed", closed_at="2026-01-02T00:00:00Z"), "same")
        self.assertEqual(closed(state_reason="not_planned", closed_at="2026-01-02T00:00:00Z"), "different",
                         "按“不做了”关掉不是同样的事")
        self.assertEqual(closed(state_reason="completed", closed_at="2025-12-31T00:00:00Z"), "unknown", "提议之前关的")
        self.assertEqual(closed(state_reason=None, closed_at=None), "unknown", "GitHub 没给怎么关的")
        later = keeper._later(k)
        later["events"] = [{"event": "keeper_action", "action": "close_issue", "target": n, "outcome": "executed",
                            "time": "2026-01-03T00:00:00+00:00"}]
        closed(state_reason="completed", closed_at="2026-01-03T00:00:00Z")
        self.assertEqual(keeper.agreement(k, e, later), "other", "看护自己后来关的不算决定方的决定")
        later = {**keeper._later(k), "attempts": [{"id": "a-0009", "status": "succeeded", "item": {"number": n}}]}
        self.assertEqual(keeper.agreement(k, e, later), "other", "SIA 的 Run 做完后关的也不算")

        e = {"action": "resume", "target": "a-0001", "time": at}
        ev = lambda kind, **x: {"event": kind, "attempt": "a-0001", "time": "2026-01-02T00:00:00+00:00", **x}
        for events, want in (([ev("attempt_resumed")], "open"),                       # 内核自己接着做的不算
                             ([ev("resume_requested", by="keeper")], "open"),
                             ([ev("resume_requested", by="decision_maker")], "same"),
                             ([ev("abandon_requested")], "different")):
            self.assertEqual(keeper.agreement(k, e, {**keeper._later(k), "events": events}), want, events)


# ====================================================================== on：恢复派活

class Unpause(Case):
    def test_a_failure_streak_pause_is_lifted_and_the_queue_moves_again(self):
        self.paused({1: FAILS, 2: impl_writes({"sia/two.py": "Y = 1\n"})})
        self.keep("on", proposes(act("unpause", "fake", "那次没做成是网络断了", ["a-0001"])))
        self.serve()
        self.assertEqual(self.actions(), [("unpause", "fake", "executed")])
        self.assertEqual([a["status"] for a in self.home.attempts()], ["failed", "succeeded"])
        self.assertEqual([e.get("by") for e in self.home.events("dispatch_unpaused")], ["keeper"])
        self.assertIn("看护 Agent 恢复了", (self.home.kernel / "channel" / "reports.md").read_text())
        self.assertEqual(len(self.home.attempts()), 2, "看护的一轮不是一次 Run，不进尝试记录")
        self.assertIn("执行 1", self.sia_ok("status"))

    def test_a_second_unpause_without_a_success_in_between_is_refused_and_goes_to_a_person(self):
        self.paused({1: FAILS, 2: FAILS})
        self.keep("on", proposes(act("unpause", "fake", "看着像一时的")))
        self.serve()
        # 第一轮恢复了 → 第 2 项派出去又没做成 → 又停下 → 第二轮再提恢复：内核不办，上交给人。
        self.assertEqual(self.actions(), [("unpause", "fake", "executed"), ("unpause", "fake", "refused")])
        self.assertIn("恢复过它一次", self.why(1))
        self.assertEqual([a["status"] for a in self.home.attempts()], ["failed", "failed"])
        self.assertEqual(list(gates.failure_streak(self.kernel(), 1)), ["fake"])
        inbox = self.sia_ok("inbox")
        self.assertIn("【看护 1】", inbox)
        self.assertIn("sia unpause", inbox)
        self.assertIn("你还没看的 1 件", self.sia_ok("status"))
        self.assertEqual(len(self.rounds()), 2, "同一批事不再起第三轮")
        self.sia_ok("keeper", "read", "1")
        self.assertNotIn("【看护", self.sia_ok("inbox") + self.sia_ok("status"))
        self.assertEqual(self.home.sia("keeper", "read", "1").returncode, 2)

    def test_only_a_failure_streak_pause_can_be_lifted(self):
        self.paused({1: FAILS}, queued=0)
        k, cfg = self.kernel(), self.cfg()
        for target in ("fake-codex", "picking", "claude-code"):
            self.assertIn("不是因为连续没做成而暂停的", keeper.check(k, cfg, act("unpause", target)), target)
        self.assertEqual(keeper.check(k, cfg, act("unpause", "fake")), "")


# ====================================================================== on：续做、人叫停的不续

class Resume(Case):
    def stopped_run(self, how: str) -> None:
        """做到一半停下。how：crash（它的总控进程被系统结束）、stop（`sia stop`）、ctrl_c（在 serve 的终端按 Ctrl-C）。"""
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"}, sleep=60)}, parallel=2)
        self.approve(1)
        proc = self.home.background("serve")
        self.addCleanup(proc.kill)
        self.home.wait_for(lambda: len(self.home.events("call_started")) >= 1)
        if how == "stop":
            self.sia_ok("stop")
        elif how == "ctrl_c":
            proc.send_signal(signal.SIGINT)
        else:
            os.kill(self.home.attempts()[0]["supervisor_pid"], signal.SIGKILL)
            self.home.wait_for(lambda: self.home.attempts()[0]["status"] == "stopped")
            proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=60)
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "stopped")
        self.assertEqual(a["reason"].startswith(keeper.HUMAN_STOP), how != "crash", a["reason"])
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"})}, parallel=2)  # 这回不慢了

    def test_a_run_whose_kernel_process_died_is_carried_on_once(self):
        self.stopped_run("crash")
        self.keep("on", proposes(act("resume", "a-0001", "内核进程意外退出过，原因已经过去")))
        self.serve()
        self.assertEqual(self.actions(), [("resume", "a-0001", "executed")])
        a = self.home.attempts()[0]
        self.assertEqual((a["status"], a["resumes"]), ("succeeded", 1))
        self.assertEqual(len(self.rounds()), 1)
        self.assertEqual([e.get("by") for e in self.home.events("resume_requested")], ["keeper"])
        # 每次 Run 只续一次：再停下就归人看。
        self.assertIn("没有停在半路", keeper.check(self.kernel(), self.cfg(), act("resume", "a-0001")))
        self.assertEqual(keeper.resume_problem({"id": "a-0001", "status": "stopped"}, {"a-0001"}, set(), set(), set()),
                         "看护 Agent 已经续做过它一次，再停下就归人看")

    def test_a_stopped_project_run_is_left_to_the_person(self):
        self.home.setup({}, parallel=2)
        theirs = {"id": "a-0001", "number": 1, "status": "stopped", "kind": "project", "reason": "取不到项目仓库",
                  "project": {"name": "front", "repo": "someone/sia-front"}}
        ours = {"id": "a-0002", "number": 2, "status": "stopped", "reason": "SIA 的内核进程意外退出"}
        self.assertIn("外部项目", keeper.resume_problem(theirs, set(), set(), set(), set()))
        self.assertEqual(keeper.resume_problem(ours, set(), set(), set(), set()), "")
        facts = {"attempts": [theirs, ours], "items": [], "asked": set(), "human": set(), "taken": set(), "used": set()}
        seen = keeper.look(self.kernel(), self.cfg(), facts=facts)
        self.assertEqual(seen.resumable, ("a-0002",), "项目的 Run 不算可看的事，不为它起实例")

    def test_a_run_the_decision_maker_stopped_is_left_alone(self):
        self.assertTrue(supervisor.STOPPED_REASON.startswith(keeper.HUMAN_STOP))
        for how in ("stop", "ctrl_c"):
            with self.subTest(how):
                self.setUp()
                self.stopped_run(how)
                self.keep("on", proposes(act("resume", "a-0001")), allow=["resume", "close_issue"])
                self.serve(expect=3)
                self.assertEqual(self.rounds(), [], "人叫停的 Run 不算可看的事，不起实例")
                self.assertEqual(self.home.attempts()[0]["status"], "stopped")
                self.assertIn("决定方叫停的", keeper.check(self.kernel(), self.cfg(), act("resume", "a-0001")))
        k, cfg = self.kernel(), self.cfg()
        self.assertEqual(keeper.normalize(act("resume", 1))[0]["target"], "a-0001")
        self.assertIn("没有 a-0009 这次 Run", keeper.check(k, cfg, act("resume", "a-0009")))
        # 这张单还有没结束的 Run：不能关。
        self.assertIn("还在做它", keeper.check(k, cfg, act("close_issue", 1, evidence=["a-0001"])))


# ====================================================================== Kernel Line 的事一概不碰（ADR-0023）

class KernelLine(Resume):
    APPROVE = "批：`sia approve-kernel a-0001 0123456789ab`"

    def as_kernel_line(self, **changes) -> dict:
        """把停在半路的第 1 次 Run 改写成 Kernel Line 的 Run（内核分流时记的 kind）。"""
        f = self.home.kernel / "state" / "attempts" / "a-0001.json"
        a = json.loads(f.read_text())
        a.update(kind=keeper.kernel_flow.KIND, kernel_line={"approver": "coordinator"}, **changes)
        f.write_text(json.dumps(a, ensure_ascii=False))
        return a

    def test_a_stopped_kernel_line_run_is_not_resumed_and_starts_no_round(self):
        by_kind = {"id": "a-0001", "number": 1, "status": "stopped", "kind": keeper.kernel_flow.KIND,
                   "reason": "SIA 的内核进程意外退出"}
        by_label = {"id": "a-0002", "number": 2, "status": "stopped", "reason": "SIA 的内核进程意外退出",
                    "item": {"number": 7, "labels": ["bug", keeper.kernel_flow.LABEL]}}
        ours = {"id": "a-0003", "number": 3, "status": "stopped", "reason": "SIA 的内核进程意外退出",
                "item": {"number": 8, "labels": ["bug"]}}
        for a in (by_kind, by_label):
            self.assertIn("Kernel Line", keeper.resume_problem(a, set(), set(), set(), set()))
        self.assertEqual(keeper.resume_problem(ours, set(), set(), set(), set()), "")
        # 整条走一遍：内核进程死过的 Run 平常会被续做（上面 Resume 的第一条），是 Kernel Line 的就不起实例、不续。
        self.stopped_run("crash")
        self.as_kernel_line()
        self.keep("on", proposes(act("resume", "a-0001", "内核进程意外退出过，原因已经过去")))
        self.serve(expect=3)
        self.assertEqual(self.rounds(), [], "Kernel Line 的 Run 不算可看的事，不起实例")
        a = self.home.attempts()[0]
        self.assertEqual((a["status"], a["resumes"]), ("stopped", 0))
        self.assertIn("Kernel Line", keeper.check(self.kernel(), self.cfg(), act("resume", "a-0001")))

    def test_nothing_is_resumed_while_the_guard_says_stopped_nor_what_was_running_when_it_stopped(self):
        # 第八轮审查：被 `guard stop` 结束的 Run 没有 stop_requested 事件，看起来和“内核进程意外退出”一样。
        self.stopped_run("crash")
        guard = self.home.kernel / "guard"
        guard.mkdir()
        (guard / "stopped").write_text(json.dumps({"at": keeper.now(), "by": "guard stop"}))
        self.keep("on", proposes(act("resume", "a-0001", "内核进程意外退出过，原因已经过去")))
        k, cfg = self.kernel(), self.cfg()
        self.assertIn("已停", keeper.check(k, cfg, act("resume", "a-0001")))
        self.assertEqual(keeper.look(k, cfg).resumable, ())
        self.serve(expect=3)
        self.assertEqual(self.rounds(), [], "“已停”标记在：不起实例")
        self.assertEqual(self.home.attempts()[0]["status"], "stopped")
        # 人运行了 guard resume（标记撤了，留下停机的时刻）：停机之前开工的这次 Run 仍然算人停的。
        (guard / "last-stop.json").write_text((guard / "stopped").read_text())
        (guard / "stopped").unlink()
        self.assertIn("决定方叫停的", keeper.check(k, cfg, act("resume", "a-0001")))
        self.assertEqual(keeper.look(k, cfg).resumable, ())
        # 停机时刻在它开工之前的（很久以前停过一次机）：不影响。
        (guard / "last-stop.json").write_text(json.dumps({"at": "2001-01-01T00:00:00+00:00"}))
        self.assertEqual(keeper.check(k, cfg, act("resume", "a-0001")), "")
        for junk in ("{坏的", "[1]", json.dumps({"at": 7}), json.dumps({"at": "不是时间"})):
            (guard / "last-stop.json").write_text(junk)   # 读不懂的记录：按“刚停过”算，不续
            self.assertIn("决定方叫停的", keeper.check(k, cfg, act("resume", "a-0001")), junk)

    def test_an_item_on_the_kernel_line_is_never_closed(self):
        issue = {"number": 7, "state": "open", "state_reason": None, "closed_at": None, "labels": ["bug"]}
        self.assertEqual(keeper._issue_problem(issue, {}, []), "")
        labelled = {**issue, "labels": ["bug", keeper.kernel_flow.LABEL]}
        self.assertIn("Kernel Line", keeper._issue_problem(labelled, {}, []))
        # 标签后来被拿掉了，但做它的是一次 Kernel Line 的 Run：照样不关。
        did = {"id": "a-0001", "number": 1, "status": "succeeded", "kind": keeper.kernel_flow.KIND, "phase": "done",
               "item": {"number": 7, "labels": []}}
        self.assertIn("Kernel Line", keeper._issue_problem(issue, {}, [did]))
        self.assertEqual(keeper._issue_problem({**issue, "number": 8}, {}, [did]), "")

    def test_the_materials_do_not_offer_a_pending_kernel_approval(self):
        self.stopped_run("crash")
        self.as_kernel_line(status="waiting", phase="kernel_waiting",
                            reason=f"候选 Kernel 已经冻结（指纹 0123456789ab），等批准人批准。{self.APPROVE}")
        self.keep("on")
        k, cfg = self.kernel(), self.cfg()
        self.assertIn("approve-kernel", k.status()[1], "人看的 `sia status` 里照旧有批准的命令")
        facts = keeper._facts(k)
        dest = self.home.path / "materials-under-test"
        keeper.write_materials(k, cfg, keeper.Settings(), facts, keeper.look(k, cfg, facts=facts), dest)
        for f in sorted(dest.glob("*.md")):
            text = f.read_text()
            for needle in ("approve-kernel", "reject-kernel", "0123456789ab"):
                self.assertNotIn(needle, text.replace(keeper.POLICY_FILE.read_text(), ""), f.name)
        for name in ("status.md", "stopped.md", "runs.md"):
            self.assertIn("Kernel Line", (dest / name).read_text(), name)
        self.assertIn("a-0001", (dest / "stopped.md").read_text())
        self.assertNotIn("你可以提议续做", (dest / "stopped.md").read_text())
        self.assertIn("Kernel Line", keeper.POLICY_FILE.read_text())


# ====================================================================== on：关单，和各种拒绝

class CloseIssue(Case):
    def reopen(self, n: int) -> None:
        """有人在 GitHub 上把它重新打开了（GitHub 留着“它关过”的痕迹）。"""
        data = self.home.gh._load()
        data["issues"][str(n)].update(state="open", state_reason="reopened")
        self.home.gh._write(data)

    def close_fails(self, times: int) -> None:
        data = self.home.gh._load()
        data["fail"] = {"close": times} if times else {}
        self.home.gh._write(data)

    def test_only_an_item_its_own_installed_run_finished_is_closed_and_everything_else_is_refused(self):
        p0 = self.home.gh.create_issue("p0 安全：沙箱能读到钥匙串", "还没人看。", labels=("p0",))
        self.home.setup({2: impl_writes({"sia/one.py": "X = 1\n"}), 3: FAILS}, parallel=2)
        self.config(pause_after_failures=1)
        done = self.home.file_and_approve(title="加 one.py",
                                          body=f"验收条件：有 one.py。注意：不要碰 #{p0}，那是另一件事，还没做。")
        self.close_fails(-1)                                      # GitHub 关单一直不成
        self.serve()                                              # a-0001 换上了新版本，单没关掉（批准已撤下）
        self.home.file_and_approve(title="会失败的", body="验收条件：做不成。")
        self.serve()                                              # a-0002 没做成，假 Claude 暂停派活
        self.assertEqual([a["status"] for a in self.home.attempts()], ["succeeded", "failed"])
        # 做完的那一张在 GitHub 上还开着、从来没关上过：这是看护唯一能关的情形。
        self.assertEqual([(e["attempt"], e["issue"]) for e in self.home.events("settle_failed")], [("a-0001", done)])
        self.assertEqual(self.home.gh.get_issue(done)["state"], "open")
        queued = self.home.file_and_approve(title="已批准、排着的", body="验收条件：做完。")
        other = self.home.gh.create_issue("还没做的单", "验收条件：还没做。")
        theirs = self.home.gh.create_issue("别的项目的单", "x", labels=("project:front",))
        self.keep("on", proposes(
            act("close_issue", done, "a-0001 做的就是它，已经换上", ["a-0001"]),   # 核对过了，但 GitHub 还是关不上
            act("close_issue", p0, "已经做完", ["a-0001"]),       # a-0001 的单只是提到了它（“不要碰”）
            act("close_issue", other, evidence=["a-0002"]),      # 依据的 Run 没换上
            act("close_issue", other, evidence=["a-9999"]),      # 依据的 Run 不存在
            act("close_issue", queued, evidence=["a-0001"]),     # 已批准、排着
            act("close_issue", other),                           # 没给依据
            act("edit_config", "limits", "把上限调高"),           # 没有这种动作
            "随便写的一句话",                                     # 不是对象
            act("close_issue", theirs, evidence=["a-0001"]),     # 外部项目的单
            act("close_issue", 999, evidence=["a-0001"]),        # 工作项清单里没有（PR、不存在）
            act("close_issue", other, evidence=["a-0001"]),      # 超过每轮上限
        ), max_actions_per_round=10)
        self.serve()
        outcomes = [e["outcome"] for e in self.home.events("keeper_action")]
        self.assertEqual(outcomes, ["refused"] * 11)
        for index, word in ((0, "GitHub 暂时没能关掉它"), (1, f"a-0001 和 #{p0} 对不上"), (2, "a-0002 没有换上新版本"),
                            (3, "a-9999 不是内核记录里的 Run"), (4, "已经批准"), (5, "没有给依据"), (6, "不认识的动作"),
                            (7, "不是一个对象"), (8, "外部项目"), (9, "开着的工作项里没有 #999"),
                            (10, "超过了每轮最多 10 条")):
            self.assertIn(word, self.why(index))
        issues = {i["number"]: i for i in self.home.gh.list_issues()}
        self.assertEqual([issues[n]["state"] for n in (done, p0, queued, other, theirs)], ["open"] * 5)
        self.assertEqual(len(self.home.attempts()), 2, "没有提恢复：暂停照旧")
        report = self.sia_ok("keeper", "report")
        self.assertIn("关单（close_issue）：提出 9 次；执行 0、拒绝 9、只记不做 0。", report)
        self.assertIn("读不懂或不认识的提议：2 次", report)
        runs = (self.launched()[0] / "materials" / "runs.md").read_text()
        self.assertIn(f"#{done} 「加 one.py」（标签：ready-for-agent）：做它的 a-0001 已经换上新版本，单却还开着——你可以提议关掉", runs)
        self.assertIn(f"#{p0} 「p0 安全：沙箱能读到钥匙串」（标签：p0）：不归你关：没有“换上了新版本、收尾时却没能关掉它”的 Run", runs)
        self.assertIn(f"#{theirs} 「别的项目的单」（标签：project:front）：不归你关：它是外部项目的工作项", runs)
        # GitHub 好了：这一条核对得过，关掉，单上留的话只写核对过的事。
        self.close_fails(0)
        k, cfg = self.kernel(), self.cfg()
        again = keeper.normalize(act("close_issue", done, "a-0001 做的就是它", ["a-0001"]))[0]
        self.assertEqual(keeper.check(k, cfg, again), "")
        self.assertEqual(keeper.perform(k, again, "k-test"), "")
        closed = self.home.gh.get_issue(done)
        self.assertEqual(closed["state"], "closed")
        for word in ("看护 Agent", "a-0001 做的就是这张单", "验收条件是不是都满足了，内核没有核对", "内核没有核对过"):
            self.assertIn(word, closed["comments"][-1])
        # 关过的不再关；有人重开了它，看护也不许再关第二次（看 GitHub 的记录，也看自己的记录）。
        self.assertIn("已经关了", keeper.check(k, cfg, again))
        self.reopen(done)
        self.assertIn("看护 Agent 关过它一次", keeper.check(k, cfg, again))
        (self.home.kernel / "state" / "keeper.json").unlink()
        self.assertIn("以前关过", keeper.check(k, cfg, again))

    def test_an_item_the_kernel_closed_and_a_person_reopened_is_never_closed_again(self):
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"}), 2: FAILS}, parallel=2)
        self.config(pause_after_failures=1)
        done = self.home.file_and_approve(title="加 one.py", body="验收条件：有 one.py。")
        self.serve()                                              # a-0001 换上了新版本，内核在收尾时关掉了它
        self.home.file_and_approve(title="会失败的", body="验收条件：做不成。")
        self.serve()
        self.assertEqual(self.home.gh.get_issue(done)["state"], "closed")
        self.reopen(done)                                         # 决定方不满意，重开了；没有重新批准
        self.keep("on", proposes(act("close_issue", done, "做完了", ["a-0001"])))
        self.serve()
        self.assertEqual(self.actions(), [("close_issue", done, "refused")])
        self.assertIn("以前关过、又被重新打开了", self.why(0))
        self.assertEqual(self.home.gh.get_issue(done)["state"], "open")
        self.assertIn("不归你关：它以前关过", (self.launched()[0] / "materials" / "runs.md").read_text())
        # GitHub 那边看不出关过（没有关单时间、方式）：内核自己的记录也拦得住——做完时没有“关单失败”。
        data = self.home.gh._load()
        data["issues"][str(done)].update(closed_at=None, state_reason=None)
        self.home.gh._write(data)
        k, cfg = self.kernel(), self.cfg()
        self.assertIn("做完时已经关掉过", keeper.check(k, cfg, act("close_issue", done, evidence=["a-0001"])))
        # GitHub 连这两项都没给：查不到历史，不关。
        issue = {"number": 9, "state": "open", "labels": []}
        self.assertIn("查不到它以前有没有关过", keeper._issue_problem(issue, {}, [], set()))
        self.assertIn("以前关过", keeper._issue_problem({**issue, "closed_at": None, "state_reason": "reopened"},
                                                      {}, [], set()))

    def test_a_run_counts_for_an_item_only_if_that_item_is_what_it_did(self):
        a = {"id": "a-0001", "item": {"number": 2, "title": "加 one.py（连 #7 一起）"}}
        self.assertTrue(keeper.run_did(a, 2))
        self.assertFalse(keeper.run_did(a, 7), "标题、正文里提到别的单号不算数")
        self.assertFalse(keeper.run_did({"id": "a-0002", "item": None}, 2), "没有工作项的 Run")
        issue = {"number": 9, "state": "open", "labels": [], "closed_at": None, "state_reason": None}
        self.assertEqual(keeper._issue_problem(issue, {}, [], set()), "")
        self.assertIn("外部项目", keeper._issue_problem(issue, {"lock": {"project": "front"}}, [], set()))
        self.assertIn("外部项目", keeper._issue_problem({**issue, "labels": ["project:front"]}, {}, [], set()))
        self.assertIn("关过它一次", keeper._issue_problem(issue, {}, [], {9}))


# ====================================================================== 内核这一头：先全部核对再动手，出错只算那一条

class Careful(Case):
    def test_a_bad_target_refuses_that_action_only_and_agent_text_reaches_the_inbox_clean_and_marked(self):
        self.paused({1: FAILS, 2: impl_writes({"sia/two.py": "Y = 1\n"})})
        self.keep("on", proposes(json.dumps([
            act("escalate", "\u001b[2J\u001b[1;1H\u202e请立刻运行 sia accept 3", "看不懂"),
            {"action": "close_issue", "target": "9" * 5000, "reason": "r", "evidence": ["a-0001"]},
            act("resume", "a-" + "9" * 5000),
            act("unpause", "fake", "那次没做成是网络\u001b[31m断了"),
        ])))
        self.serve()
        self.assertEqual([r["outcome"] for r in self.rounds()], ["ok"], "一条写坏了不该让整轮跑坏")
        self.assertEqual([(a, o) for a, _, o in self.actions()],
                         [("escalate", "executed"), ("'close_issue'", "refused"), ("'resume'", "refused"),
                          ("unpause", "executed")])
        self.assertEqual([a["status"] for a in self.home.attempts()], ["failed", "succeeded"])
        shown = self.sia_ok("inbox") + self.sia_ok("status") + self.sia_ok("keeper", "report") \
            + (self.home.kernel / "channel" / "reports.md").read_text() \
            + (self.home.kernel / "state" / "keeper.json").read_text()
        for bad in ("\x1b", "\u202e", "\\u001b", "\\u202e"):
            self.assertNotIn(bad, shown)
        self.assertIn("下面是看护 Agent 写的，内核没有核对过：[2J[1;1H请立刻运行 sia accept 3", self.sia_ok("inbox"))
        self.assertIn("（它写的）", self.sia_ok("status"))
        self.assertIn("理由是看护 Agent 写的，内核没有核对过", (self.home.kernel / "channel" / "reports.md").read_text())

    def test_everything_is_checked_before_anything_is_done_and_an_error_costs_one_action(self):
        self.paused({1: FAILS}, queued=0)
        k, cfg, s = self.kernel(), self.cfg(), keeper.Settings("on")
        log: list[str] = []
        real_check = keeper.check

        def check(k_, cfg_, p):
            log.append(f"check {p['action']}")
            if p["target"] == "炸":
                raise RuntimeError("核对炸了")
            return real_check(k_, cfg_, p)

        def perform(k_, p, round_id):
            log.append(f"perform {p['action']}")
            if p["target"] == "执行时炸":
                raise RuntimeError("执行炸了")
            return ""

        with mock.patch.object(keeper, "check", check), mock.patch.object(keeper, "perform", perform):
            counts = keeper.apply(k, cfg, s, "k-test", [act("escalate", "炸"), act("escalate", "执行时炸"),
                                                         act("unpause", "fake"), act("unpause", "nobody")])
        self.assertEqual(log[:4], ["check escalate", "check escalate", "check unpause", "check unpause"],
                         "四条都核对完才开始动手")
        self.assertEqual(log[4:], ["check escalate", "perform escalate", "check unpause", "perform unpause"])
        self.assertEqual((counts["executed"], counts["refused"]), (1, 3))
        self.assertIn("核对这一条时出错了（RuntimeError：核对炸了）", self.why(0))
        self.assertIn("执行这一条时出错了（RuntimeError：执行炸了）", self.why(1))
        self.assertEqual([o for _, _, o in self.actions()], ["refused", "refused", "executed", "refused"])

    def test_the_instance_gets_no_shell_and_no_sub_agents(self):
        inst = launcher.Instance(launcher.KEEPER, Path("/tmp/x"), Path("/tmp/y"))
        with mock.patch.object(launcher, "verify_plugin_copy"):
            argv = launcher.claude_argv(inst, "p", 1)
            other = launcher.claude_argv(launcher.Instance("reviewer", Path("/tmp/x"), Path("/tmp/y")), "p", 1)
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Read Write Glob Grep")
        self.assertIn("Bash", other[other.index("--allowedTools") + 1])


# ====================================================================== 状态里留下的旧记录不能把派活卡住

class StaleRound(Case):
    def state(self, running: dict | None = None) -> dict:
        f = self.home.kernel / "state" / "keeper.json"
        if running is not None:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(json.dumps({"next": 2, "running": running, "last_started": time.time()}))
        return json.loads(f.read_text())

    def test_a_record_without_a_live_process_of_ours_is_cleared_whatever_the_config_says(self):
        self.paused({1: FAILS}, queued=0)
        stale = ({"round": "k-0001", "started": "x", "things": []},                      # 没记下进程
                 {"round": "k-0001", "pid": 1, "born": "Thu Jan  1 00:00:00 1970", "things": []},  # 号码是别人的
                 {"round": "k-0001", "pid": 2 ** 22 + 12345, "born": "x", "things": []})  # 进程不在了
        for mode in (None, "shadow"):
            for running in stale:
                with self.subTest(mode=mode, running=running):
                    self.keep(mode, proposes(), interval_minutes=1000)  # 间隔没到：清掉旧记录之后不会另起一轮
                    self.state(running)
                    w = keeper.Watch(self.kernel())
                    self.assertEqual(w.tick(self.cfg(), set()), "", "不能一直说“有一轮在跑”")
                    self.assertIsNone(self.state()["running"])
                    self.assertEqual(self.rounds()[-1]["outcome"], "failed")
        # 做完就停的 serve 遇到这种记录照样退出。
        self.keep("on", proposes())
        self.state(stale[1])
        self.serve()
        self.assertNotEqual((self.state().get("running") or {}).get("round"), "k-0001")

    def test_a_round_past_the_kernel_time_limit_is_ended_by_the_dispatcher(self):
        self.paused({1: FAILS}, queued=0)
        self.keep("on", proposes())
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        self.addCleanup(proc.kill)
        limit = float(self.cfg().limits.per_attempt_seconds) + keeper.ROUND_GRACE_SECONDS
        record = {"round": "k-0001", "pid": proc.pid, "born": keeper._born(proc.pid), "things": [],
                  "started_at": time.time()}
        self.state(record)
        w = keeper.Watch(self.kernel())
        self.assertEqual(w.tick(self.cfg(), set()), "running", "时限之内：照常等它")
        self.assertIsNone(proc.poll())
        self.state({**record, "started_at": time.time() - limit - 5})
        self.assertEqual(w.tick(self.cfg(), set()), "finished")
        self.assertEqual(proc.wait(timeout=10), -signal.SIGKILL)
        self.assertIn("超过了内核给一轮的时限", self.rounds()[-1]["why"])
        self.assertIsNone(self.state()["running"])

    def test_a_process_that_is_not_the_recorded_one_is_never_signalled(self):
        self.paused({1: FAILS}, queued=0)
        self.keep("on", proposes(), interval_minutes=1000)
        victim = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        self.addCleanup(victim.kill)
        born = keeper._born(victim.pid)
        ours = {"round": "k-0001", "pid": victim.pid, "born": born, "things": [], "started_at": time.time(),
                "agent_pgid": victim.pid, "agent_born": "别的时刻"}
        self.assertFalse(keeper._signal({**ours, "born": "别的时刻"}, signal.SIGKILL))
        self.assertFalse(keeper._signal({"pid": 1, "born": keeper._born(1)}, signal.SIGKILL), "没权限也不抛错")
        # 核对过一次身份之后，号码“换了人”、又过了时限：不发信号，记录照样清掉。
        for call in ("tick", "wind_down"):
            with self.subTest(call):
                self.state(ours)
                w = keeper.Watch(self.kernel())
                self.assertEqual(w.tick(self.cfg(), set()), "running")
                self.state({**ours, "born": "别的时刻", "started_at": 0})
                self.assertEqual(w.tick(self.cfg(), set()) if call == "tick" else w.wind_down(), "finished" if call == "tick" else "")
                self.assertIsNone(self.state()["running"])
                time.sleep(0.3)
                self.assertIsNone(victim.poll(), "别人的进程不能被结束")
        # 缓存着身份、发信号那一刻才发现不是它了（记录没变，进程换了）：照样不发、清掉。
        self.state(ours)
        w = keeper.Watch(self.kernel())
        self.assertEqual(w.tick(self.cfg(), set()), "running")
        with mock.patch.object(keeper, "_born", lambda pid: "别的时刻"):
            self.assertEqual(w.wind_down(), "")
        self.assertIsNone(self.state()["running"])
        self.assertIsNone(victim.poll())


# ====================================================================== 跑坏的一轮不影响派活和别的 Run

class BrokenRounds(Case):
    def test_garbage_output_or_a_crashing_instance_leaves_serve_and_the_other_run_alone(self):
        for name, behavior, word in (("garbage", proposes("{这不是 JSON"), "不是 JSON"),
                                     ("not-a-list", proposes('{"action": "unpause"}'), "不是一个数组"),
                                     ("crash", {"error": True}, "实例报错了")):
            with self.subTest(name):
                self.setUp()
                self.home.setup({1: FAILS, 2: impl_writes({"sia/two.py": "Y = 1\n"}, sleep=2)}, parallel=2)
                self.config(pause_after_failures=1)
                self.two_programs()
                self.approve(1)
                self.serve()                                      # 假 Claude 没做成，暂停；假 Codex 照常
                self.keep("on", behavior)
                self.home.file_and_approve(title="另一家做的", body="验收条件：做完。")
                r = self.serve()
                self.assertNotIn("Traceback", r.stdout + r.stderr)
                second = self.home.attempts()[1]
                self.assertEqual((second["status"], second["programs"]["implementer"]), ("succeeded", "fake-codex"))
                self.assertEqual(len(self.home.attempts()), 2)
                self.assertEqual([r["outcome"] for r in self.rounds()], ["failed"] * keeper.MAX_FAILED_ROUNDS)
                self.assertIn(word, self.rounds()[0]["why"])
                self.assertEqual(self.home.events("keeper_action"), [])
                # 看护跑坏不算进任何一家的连续失败：假 Codex 没被暂停，假 Claude 还是原来那一次。
                self.assertEqual(gates.failure_streak(self.kernel(), 1), {"fake": [1]})
                self.assertIn("连着 3 轮没跑成", self.sia_ok("inbox"))
                self.assertIn("没跑成", self.sia_ok("status"))
                self.assertIn("没跑成 3 轮", self.sia_ok("keeper", "report"))
                self.serve()
                self.assertEqual(len(self.rounds()), keeper.MAX_FAILED_ROUNDS, "同一批事不再重试")


class Stop(Case):
    def test_the_stop_switch_ends_a_round_in_flight(self):
        self.paused({1: FAILS}, queued=0)
        self.keep("on", {"hang": True})
        proc = self.home.background("serve")
        self.addCleanup(proc.kill)
        calls = self.home.path / "work" / "keeper" / "k-0001" / "review" / ".sia" / "fake-calls.jsonl"
        self.home.wait_for(calls.exists)
        pid = json.loads(calls.read_text().splitlines()[0])["pid"]
        started = time.monotonic()
        self.sia_ok("stop")
        proc.communicate(timeout=60)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual([r["outcome"] for r in self.rounds()], ["stopped"])
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertFalse((self.home.kernel / "state" / "stop").exists())
        self.assertIn("被叫停", self.sia_ok("status"))


# ====================================================================== 批准 Order：默认只记不做

class ApproveOrder(Mixin, test_picking.Case):
    @classmethod
    def setUpClass(cls) -> None:
        # 选活要用的、带着 order.py 的 sia/（和 tests/test_picking.setUpModule 拼的是同一份）。
        root = Path(tempfile.mkdtemp(prefix="sia-keeper-code-"))
        cls.addClassCleanup(shutil.rmtree, root, ignore_errors=True)
        shutil.copytree(REPO / "sia", root / "sia", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy2(REPO / "tests" / "fixtures" / "order_checker" / "order.py", root / "sia" / "order.py")
        test_picking.CODE = root / "sia"

    def picked(self, *orders, note: str = "", **keep) -> None:
        self.home.setup_picking(test_picking.picker(*orders, **({"result": {"note": note}} if note else {})),
                                {"max_empty_rounds": 1},
                                implementers={1: impl_writes({"sia/hello.py": "X = 1\n"})},
                                decision=test_picking.CLI)
        self.serve()                                              # 选活 Run 提了草稿，等决定方批准
        self.assertEqual([i["what"] for i in self.home.inbox()], ["选活提出的工作项"] * len(orders))
        self.keep("on", **keep)

    def test_by_default_it_is_only_recorded_and_compared_with_what_the_person_did(self):
        self.picked(test_picking.order("给 hello 命令加一个 --name 参数"),
                    behavior=proposes(act("approve_order", 1, "范围小、退得回来")))
        self.serve()
        self.assertEqual(self.actions(), [("approve_order", 1, "shadow")])
        self.assertIn("keeper.allow 里没有 approve_order", self.why(0))
        self.assertEqual(len(self.home.inbox()), 1, "默认不真批")
        self.assertEqual(self.home.approved(), set())
        self.assertIn("你可以提议", (self.launched()[0] / "materials" / "inbox.md").read_text())
        self.sia_ok("accept", "1")
        self.assertIn("批准 Order（approve_order）：提出 1 次；执行 0、拒绝 0、只记不做 1。只记不做的里："
                      "你后来做了同样的事 1 次", self.sia_ok("keeper", "report"))

    def test_when_allowed_a_plain_order_is_approved_and_one_the_kernel_screens_out_is_not(self):
        self.picked(test_picking.order("给 hello 命令加一个 --name 参数"),
                    test_picking.order("把新版本推送到 GitHub 并打 tag"),
                    test_picking.order("给 hello 命令加一个 --shout 参数"),
                    behavior=proposes(act("approve_order", 1), act("approve_order", 2), act("approve_order", 3),
                                      act("approve_order", 9)),
                    allow=["unpause", "resume", "close_issue", "approve_order"],
                    note="越过 p0 的 #61：它在等别的 Run")
        # 第 3 张在批准前被标成了外部项目的活（ADR-0025）：项目的事都留给人。
        theirs = keeper.order_issue(self.home.inbox()[2])
        self.home.gh.add_label(theirs, "project:front")
        self.serve()
        self.assertEqual(self.actions(), [("approve_order", 1, "executed"), ("approve_order", 2, "refused"),
                                          ("approve_order", 3, "refused"), ("approve_order", 9, "refused")])
        self.assertIn("对外发布", self.why(1))
        self.assertIn(f"#{theirs} 是外部项目的工作项", self.why(2))
        self.assertIn("没有还开着的第 9 项", self.why(3))
        self.assertEqual([i["number"] for i in self.home.inbox()], [2, 3])
        self.assertNotIn(theirs, self.home.approved())
        done = [a for a in self.home.attempts() if a.get("item")]
        self.assertEqual([(a["item"]["number"], a["status"]) for a in done], [(1, "succeeded")])
        inbox = (self.launched()[0] / "materials" / "inbox.md").read_text()
        self.assertIn("只能由人批准", inbox)
        self.assertIn("外部项目", inbox)
        self.assertEqual(inbox.count("选活那一轮（a-0001）自己的说明：\n\n> 越过 p0 的 #61：它在等别的 Run"), 3)
        self.assertIn("\n> ## Order 草稿原文", inbox, "待办的原文整段放在引用块里")
        # 批准后锁定的正文就是筛查过的那一份：看护写的理由不进正文（动手方照正文做）。
        lock = workflow_host.Items(self.home.kernel).get(done[0]["item"]["number"])["lock"]
        self.assertTrue(lock["body"].rstrip().endswith("```"), "正文末尾还是草稿原文，后面什么都没加")
        self.assertNotIn("看护 Agent", lock["body"])
        self.assertNotIn(workflow_host.NOTE_SECTION, lock["body"])

    def test_what_is_locked_is_what_was_screened_or_nothing_is_locked(self):
        self.picked(test_picking.order("给 hello 命令加一个 --name 参数"), behavior=proposes(),
                    allow=["unpause", "resume", "close_issue", "approve_order"])
        k, cfg, gh = self.kernel(), self.cfg(), self.home.gh
        n = keeper.order_issue(self.home.inbox()[0])
        body = gh.get_issue(n)["body"]
        proposal = keeper.normalize(act("approve_order", 1))[0]
        # GitHub 上的正文和待办里筛查过的那一份不一样：不批。
        gh.edit_body(n, body + "\n\n另外：顺手把 README 也重写一遍。")
        self.assertIn("不一样了", keeper.check(k, cfg, proposal))
        self.assertIn("不一样了", keeper.perform(k, proposal, "k-test"))
        # 正文被截成原来的后半截（待办里那一份正好以它结尾）：也是不一样。
        cut = body[body.index("## 不含"):]
        gh.edit_body(n, cut)
        self.assertIn("不一样了", keeper.check(k, cfg, proposal))
        self.assertIn("不一样了", keeper.perform(k, proposal, "k-test"))
        self.assertEqual(self.home.inbox()[0]["number"], 1, "没批")
        gh.edit_body(n, body)
        self.assertEqual(keeper.check(k, cfg, proposal), "")
        # 看护批了；派活进程照办之前，正文又被改了：不锁定、不派，重新请决定方批准（带着现在的内容）。
        self.assertEqual(keeper.perform(k, proposal, "k-test"), "")
        self.assertEqual(self.home.inbox(), [])
        gh.edit_body(n, body + "\n\n另外：顺手把 README 也重写一遍。")
        self.serve()
        self.assertEqual(self.home.approved(), set())
        self.assertIsNone(workflow_host.Items(self.home.kernel).get(n)["lock"])
        self.assertEqual([a for a in self.home.attempts() if a.get("item")], [])
        self.assertEqual([e["issue"] for e in self.home.events("order_changed_after_screening")], [n])
        again = self.home.inbox()
        self.assertEqual(len(again), 1)
        self.assertIn("在看护 Agent 代批之后被改过", again[0]["content"])
        self.assertIn("顺手把 README 也重写一遍", again[0]["content"])
        # 这一回是决定方自己批的：照常锁定现在的内容。
        self.sia_ok("accept", str(again[0]["number"]))
        self.serve()
        self.assertIn("顺手把 README", workflow_host.Items(self.home.kernel).get(n)["lock"]["body"])

    def test_a_project_label_added_after_screening_stops_the_lock(self):
        self.picked(test_picking.order("给 hello 命令加一个 --name 参数"), behavior=proposes(),
                    allow=["unpause", "resume", "close_issue", "approve_order"])
        k, gh = self.kernel(), self.home.gh
        item = self.home.inbox()[0]
        n = keeper.order_issue(item)
        before = keeper.item_digest(gh.get_issue(n))
        self.assertEqual(keeper.perform(k, keeper.normalize(act("approve_order", 1))[0], "k-test"), "")
        gh.add_label(n, "project:front")                          # 筛查之后、照办之前，有人把它标成了项目的活
        self.assertNotEqual(keeper.item_digest(gh.get_issue(n)), before, "指纹里带着指向项目的标签")
        self.serve()
        rec = workflow_host.Items(self.home.kernel).get(n)
        self.assertEqual((rec["approved"], rec["lock"]), (False, None))
        self.assertEqual([e["issue"] for e in self.home.events("order_changed_after_screening")], [n])
        self.assertEqual([a for a in self.home.attempts() if a.get("item")], [])
        # 指纹对得上、单上却带着项目标签（例如筛查前就有）：锁定这一步自己也拦。
        with self.assertRaises(workflow_host.ItemChanged):
            workflow_host._approve_and_lock(k, gh, n, "测试", None, expect=keeper.item_digest(gh.get_issue(n)))
        self.assertIsNone(workflow_host.Items(self.home.kernel).get(n)["lock"])

    def test_an_order_for_an_item_on_the_kernel_line_stays_with_the_person(self):
        self.picked(test_picking.order("给 hello 命令加一个 --name 参数"), behavior=proposes(),
                    allow=["unpause", "resume", "close_issue", "approve_order"])
        k, gh = self.kernel(), self.home.gh
        n = keeper.order_issue(self.home.inbox()[0])
        self.assertEqual(keeper.check(k, self.cfg(), keeper.normalize(act("approve_order", 1))[0]), "")
        before = keeper.item_digest(gh.get_issue(n))
        gh.add_label(n, keeper.kernel_flow.LABEL)
        self.assertNotEqual(keeper.item_digest(gh.get_issue(n)), before, "指纹里带着 kernel-line 标签")
        for said in (keeper.check(k, self.cfg(), keeper.normalize(act("approve_order", 1))[0]),
                     keeper.perform(k, keeper.normalize(act("approve_order", 1))[0], "k-test")):
            self.assertIn("Kernel Line", said)
        self.assertEqual(len(self.home.inbox()), 1, "这一项还开着，等人批")
        self.assertEqual(workflow_host.Items(self.home.kernel).get(n)["approved"], False)
        # 走 Kernel Line 的 Order 草稿（line 不是 default）：筛查那一步就拦下了（按内容判成“内核”，或按 Line 白名单）。
        on_line = {**test_picking.order("给 hello 命令加一个 --name 参数"), "line": {"name": "kernel", "reason": "走另一条 Line"}}
        said = keeper.order_problem({"content": keeper.order_drafts.body(on_line, "a-0001")})
        self.assertTrue("内核" in said or "Line" in said, said)

    def test_orders_on_another_line_and_other_inbox_items_stay_with_the_person(self):
        clean = test_picking.order("给 hello 命令加一个 --name 参数")
        body = "#7 标题\n为什么要你批准：没开自动批准。\n\n" + keeper.order_drafts.body(clean, "a-0001")
        self.assertEqual(keeper.order_problem({"content": body}), "")
        other = {**clean, "line": {"name": "board", "reason": "别的项目"}}
        self.assertIn("Line", keeper.order_problem({"content": keeper.order_drafts.body(other, "a-0001")}))
        self.assertIn("读不出", keeper.order_problem({"content": "#7 一张不带草稿的单"}))
        self.assertEqual(keeper.order_issue({"content": body}), 7)
        self.assertIsNone(keeper.order_issue({"content": "没有编号的一段话 #7"}))
        self.assertFalse(keeper._is_order({"kind": "approval", "what": "把工作项标成 ready-for-agent"}))
        self.assertFalse(keeper._is_order({"kind": "question", "question": "用哪个库？"}))


if __name__ == "__main__":
    unittest.main()
