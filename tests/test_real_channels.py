"""接入真实运行所需的内核部分，只用假智能体，不花钱：

- 真实决定方通道（"decision_maker": {"kind": "cli"}）：实例提问、或要决定方批准时，尝试停在"等决定方"，
  不计时长、不花钱；决定方用 `sia inbox` 看、逐项答复；`sia resume` 后回答交回同一会话，已做过的事不重做。
- 真实 GitHub 通道（"github": {"kind": "gh"}）：用一个假的 gh 程序检查内核怎样调用 gh；
  另有一项设 SIA_LIVE_GITHUB=1 才运行的实测，在真实仓库里建一个测试 issue、走完各种操作后关闭。
- 每次尝试只留一条结束记录；过程记录按尝试编号长期留存；技能副本校验失败给大白话的拒绝；
  副本里的 .DS_Store 不算改动；`sia approve` 与正在运行的 SIA 互斥。

一条命令重跑：python3 -m unittest tests.test_real_channels -v
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from decimal import Decimal
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from kernel import agents, decision, launcher, limits, supervisor, workflow_host  # noqa: E402
from kernel.github_channel import FakeGitHub, GhGitHub  # noqa: E402
from kernel.records import Record  # noqa: E402
from tests.test_orchestration import Home, implementer_ok  # noqa: E402

SPEC = {"title": "hello 命令的规格", "body": "验收条件：运行 hello 输出 hi。"}


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Home()
        self.addCleanup(self.home.cleanup)

    def config(self, implementer: dict, **kw) -> None:
        self.home.config(implementer=implementer, decision={"kind": "cli"}, **kw)

    def sia(self, *args: str, expect: int) -> str:
        r = self.home.sia(*args)
        self.assertEqual(r.returncode, expect, r.stdout + r.stderr)
        return r.stdout

    def inbox(self) -> list[dict]:
        f = self.home.kernel / "channel" / "inbox.json"
        return json.loads(f.read_text())["items"] if f.exists() else []


# ====================================================================== 真实决定方通道


class DecisionMakerOnTheCommandLine(Case):
    def test_question_waits_for_the_decision_maker_then_goes_back_to_the_same_session(self):
        impl = implementer_ok(extra_first=[{"ask": "hello 要不要支持中文输出？", "result": {"skill": "implement"}}])
        impl["turns"] = impl["turns"][:1] + impl["turns"][2:]
        self.config(impl)
        n = self.home.file_and_approve()
        out = self.sia("serve", expect=3)
        paused_wall = time.monotonic()
        self.assertIn("等决定方", out)
        self.assertIn("sia inbox", out)
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "waiting")
        self.assertIsNone(a["supervisor_pid"])  # 等待期间没有进程在跑
        waited_at = a["active_seconds"]
        # 决定方看得到问题；没答之前续做被拒绝，也没有多调用智能体。
        box = self.sia("inbox", expect=0)
        self.assertIn("hello 要不要支持中文输出？", box)
        self.assertIn("sia answer 1", box)
        calls_before = len(self.home.calls())
        self.assertIn("还在等决定方回答", self.sia("resume", expect=2))
        self.assertEqual(len(self.home.calls()), calls_before)
        self.assertIn("没有等你处理的第 9 项", self.sia("answer", "9", "随便", expect=2))
        self.assertIn("请用 sia answer", self.sia("accept", "1", expect=2))
        time.sleep(2)  # 等待的这段时间不算进时长
        reply = self.sia("answer", "1", "要，输出\"你好\"。", expect=0)
        self.assertIn("sia resume", reply)
        self.assertEqual(self.sia("inbox", expect=0).strip(), "没有等你回答或批准的事。")
        out = self.sia("resume", expect=0)
        since_pause = time.monotonic() - paused_wall
        self.assertIn(f"已关闭 #{n}", out)  # serve 开始的工作项，续做完照样收尾
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "succeeded")
        # 停下以后墙钟至少走了 2 秒（上面的 sleep）加几条命令；计时只多了续做那一段。
        self.assertLess(a["active_seconds"] - waited_at, since_pause - 2)
        self.assertEqual(self.home.gh.get_issue(n)["state"], "closed")
        impl_calls = [c for c in self.home.calls() if c["role"] == "implementer"]
        asked, answered = impl_calls[0], impl_calls[1]
        self.assertEqual(answered["resumed"], asked["session"])
        self.assertIn("要，输出\"你好\"。", answered["session_prompts"][-1])
        ended = self.home.events("attempt_ended")
        self.assertEqual([(e["attempt"], e["status"]) for e in ended], [("a-0001", "succeeded")])
        self.assertEqual([e["status"] for e in self.home.events("attempt_paused")], ["waiting"])

    def test_approval_waits_and_a_rejection_goes_back_without_redoing_the_issue(self):
        impl = implementer_ok(extra_first=[{"result": {"submit_spec": SPEC}}])
        self.config(impl)
        n = self.home.file_and_approve()
        self.sia("serve", expect=3)
        items = self.inbox()
        self.assertEqual([(i["kind"], i["what"]) for i in items], [("approval", "规格")])
        self.assertIn("sia reject 1", self.sia("inbox", expect=0))
        self.assertEqual(len(self.home.gh.list_issues()), 2)  # 工作项 + 规格
        self.assertIn("要写上内容", self.sia("reject", "1", expect=2))
        self.sia("reject", "1", "范围太大，只做 hello。", expect=0)
        self.sia("resume", expect=0)
        self.assertEqual(len(self.home.gh.list_issues()), 2)  # 续做没有再建一次规格
        op = [h for h in self.home.attempts()[0]["history"] if h.get("kernel") == "submit_spec"]
        self.assertEqual(len(op), 1)
        self.assertFalse(op[0]["ok"])
        self.assertIn("范围太大，只做 hello。", op[0]["output"])
        nxt = [c for c in self.home.calls() if c["role"] == "implementer"][1]
        self.assertIn("范围太大，只做 hello。", nxt["prompt"])
        self.assertEqual(self.home.attempts()[0]["status"], "succeeded")
        self.assertEqual(self.home.gh.get_issue(n)["state"], "closed")

    def test_accept_locks_the_spec(self):
        self.config(implementer_ok(extra_first=[{"result": {"submit_spec": SPEC}}]))
        self.home.file_and_approve()
        self.sia("serve", expect=3)
        self.sia("accept", "1", expect=0)
        self.sia("resume", expect=0)
        op = [h for h in self.home.attempts()[0]["history"] if h.get("kernel") == "submit_spec"][0]
        self.assertTrue(op["ok"])
        locked = json.loads((self.home.kernel / "state" / "items.json").read_text())
        self.assertIn(str(op["data"]["issue"]), locked)

    def test_abandon_while_waiting(self):
        self.config(implementer_ok(extra_first=[{"ask": "要不要做？"}]))
        self.home.file_and_approve()
        self.sia("serve", expect=3)
        self.assertEqual(len(self.inbox()), 1)
        self.sia("abandon", expect=0)
        self.assertEqual(self.home.attempts()[0]["status"], "abandoned")
        # 放弃了的尝试，它的问题不再挂在待办里，也不能再答。
        self.assertEqual(self.sia("inbox", expect=0).strip(), "没有等你回答或批准的事。")
        self.assertIn("没有等你处理的第 1 项", self.sia("answer", "1", "做", expect=2))

    def test_fake_decision_maker_has_no_inbox(self):
        self.home.config(implementer=implementer_ok())
        self.assertIn("假决定方", self.sia("inbox", expect=0))
        self.assertIn("假决定方", self.sia("answer", "1", "x", expect=2))


class StubKernel:
    """只够内核操作用的内核：GitHub 和决定方由测试给。"""

    def __init__(self, root: Path) -> None:
        self.kernel_dir = root
        self.record = Record(root)
        self.saved = 0

    def _save(self, a: dict) -> None:
        self.saved += 1


class FlakyGitHub(FakeGitHub):
    """第 fail_on 次建 issue 时出一次错（像网络断了），之后正常。"""

    def __init__(self, store: Path, fail_on: int) -> None:
        super().__init__(store)
        self.creates, self.fail_on = 0, fail_on

    def create_issue(self, *args, **kw) -> int:
        self.creates += 1
        if self.creates == self.fail_on:
            raise limits.ConfigError("GitHub 暂时连不上")
        return super().create_issue(*args, **kw)


class KernelOpsRecoverWithoutRedoing(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.k = StubKernel(self.root / "kernel")
        self.gh = FlakyGitHub(self.root / "gh", fail_on=2)
        self.dm = decision.FakeDecisionMaker({}, self.k.kernel_dir)
        for name, value in (("channel", self.gh), ("decision_maker", self.dm)):
            patcher = unittest.mock.patch.object(workflow_host, name, lambda k, v=value: v)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_tickets_created_before_a_failure_are_not_created_again(self):
        a = {"id": "a-0001", "phase": "work", "history": []}
        op = {"op": "submit_tickets", "parent": 7, "tickets": [
            {"key": "a", "title": "第一张", "body": "做 a"},
            {"key": "b", "title": "第二张", "body": "做 b", "blocked_by": ["a"]}]}
        first = workflow_host.kernel_op(self.k, a, op)
        self.assertFalse(first["ok"])
        self.assertIn("GitHub 暂时连不上", first["output"])
        self.assertGreater(self.k.saved, 0)  # 建好的第一张一建好就存下了
        again = workflow_host.kernel_op(self.k, a, op)
        self.assertTrue(again["ok"], again["output"])
        self.assertEqual(sorted(i["title"] for i in self.gh.list_issues()), ["第一张", "第二张"])
        self.assertEqual(again["data"]["issues"]["b"], 2)
        self.assertEqual(self.gh.get_issue(2)["blocked_by"], [1])

    def test_check_phase_never_touches_github_or_the_decision_maker(self):
        a = {"id": "a-0001", "phase": "check", "check": {"history": []}}
        out = workflow_host.kernel_op(self.k, a, {"op": "file_issue", "title": "t", "body": "b"})
        self.assertFalse(out["ok"])
        self.assertIn("防砖化检查期间", out["output"])
        self.assertEqual(self.gh.list_issues(), [])
        a["check"]["history"].append({"role": "implementer", "question": "要不要问人？", "session": ""})
        step = workflow_host.pending_resume(self.k, a)
        self.assertIn("防砖化检查", step["prompt"])
        self.assertFalse((self.k.kernel_dir / "channel" / "decision-log.jsonl").exists())

    def test_a_github_failure_while_settling_is_reported_plainly(self):
        n = self.gh.create_issue("x", "y")
        self.gh.close = lambda *a, **kw: (_ for _ in ()).throw(limits.ConfigError("GitHub 暂时连不上"))
        workflow_host.Items(self.k.kernel_dir).set_approved(n, True)
        a = {"id": "a-0001", "status": "succeeded", "reason": "做完了", "item": {"number": n}}
        text = workflow_host.settle_item(self.k, a, "")
        self.assertIn("没能关掉", text)
        self.assertFalse(workflow_host.Items(self.k.kernel_dir).get(n).get("approved"))


# ====================================================================== 记录与小修


class RecordsAndHousekeeping(Case):
    def test_one_end_record_per_attempt_and_process_records_by_attempt(self):
        self.home.config(implementer=implementer_ok())
        self.home.file_and_approve()
        self.sia("serve", expect=0)
        ended = self.home.events("attempt_ended")
        self.assertEqual([(e["attempt"], e["status"]) for e in ended], [("a-0001", "succeeded")])
        # 干活一段、防砖化检查一段，各有一条段落记录，但只有一条结束记录。
        self.assertEqual([e["phase"] for e in self.home.events("segment_ended")], ["work", "check"])
        logs = self.home.kernel / "runs" / "a-0001"
        files = sorted(p.name for p in logs.iterdir())
        calls = self.home.attempts()[0]["calls"]
        agent_logs = [f for f in files if f.endswith(("implementer.out", "reviewer.out"))]
        self.assertEqual(len(agent_logs), len(calls))  # 每次调用一份，续接同一会话也不覆盖
        self.assertEqual(len([f for f in files if f.endswith("-checks.out")]), 1)  # 内核跑的候选检查也留了记录
        self.assertIn("001-orchestrator.out", files)
        self.assertIn(str(logs), self.sia("status", expect=0))

    def test_a_call_that_overshoots_its_budget_is_charged_in_full_and_flagged(self):
        # 真实 Claude Code 的子智能体可以让一次调用超出 --max-budget-usd（#15 实测）；假智能体模拟这一点。
        impl = implementer_ok()
        impl["turns"][0] = {**impl["turns"][0], "cost": 6.0}
        self.home.config(implementer=impl)
        self.home.file_and_approve()
        self.sia("serve", expect=3)
        over = self.home.events("call_over_budget")
        self.assertEqual([(e["max_budget_usd"], e["cost_usd"]) for e in over], [("5.0", "6.0")])
        a = self.home.attempts()[0]
        self.assertEqual((a["status"], a["spent_usd"]), ("limit_reached", "6.0"))
        self.assertNotIn("$", self.sia("status", expect=0))  # 超出照实记在内部记录和事件里，报告不写美元（#38）

    def test_approve_works_while_sia_is_running(self):
        # SIA 运行期间也能批准（#39）：批准记录自带文件锁，不必等运行锁。
        self.home.config(implementer=implementer_ok())
        n = self.home.gh.create_issue("x", "y")
        self.home.kernel.mkdir(parents=True, exist_ok=True)
        with open(self.home.kernel / "supervisor.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            out = self.sia("approve", str(n), expect=0)
        self.assertIn(f"#{n} 已批准并锁定", out)
        self.assertIn("ready-for-agent", self.home.gh.get_issue(n)["labels"])


class SkillCopyCheck(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-copy-")))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_ds_store_is_not_a_change(self):
        copy = self.tmp / "copy"
        shutil.copytree(launcher.PLUGIN_COPY, copy)
        (copy / ".DS_Store").write_bytes(b"\0\0\0\1Bud1")
        (copy / "skills" / ".DS_Store").write_bytes(b"x")
        launcher.verify_plugin_copy(copy)  # 不抛异常
        (copy / "skills" / "extra.md").write_text("x")
        with self.assertRaises(launcher.PluginCopyChanged):
            launcher.verify_plugin_copy(copy)

    def test_changed_copy_gives_a_plain_refusal_not_a_crash(self):
        home = self.tmp / "home"
        (home / "kernel").mkdir(parents=True)
        (home / "kernel" / "config.json").write_text(json.dumps({
            "limits": {"per_attempt_usd": 1, "per_attempt_minutes": 1, "total_usd": 1},
            "agent": {"adapter": "claude-code"}}))
        saved = launcher.PLUGIN_SHA256
        launcher.PLUGIN_SHA256 = "0" * 64
        try:
            k = supervisor.Kernel(home)
            code, text = k.run("随便")
            self.assertEqual(code, supervisor.EXIT_REFUSED)
            self.assertIn("技能副本", text)
            self.assertIn("被改动过", text)
            code, text = k.resume()
            self.assertEqual(code, supervisor.EXIT_REFUSED)
            self.assertIn("技能副本", text)
        finally:
            launcher.PLUGIN_SHA256 = saved
        self.assertFalse((home / "work").exists())  # 什么都没开始

    def test_copy_changed_mid_attempt_ends_the_call_as_an_error(self):
        class Tampered(agents.ClaudeCodeAdapter):
            def argv(self, *a, **kw):
                raise launcher.PluginCopyChanged("SIA 没有启动 Claude Code：内核持有的技能副本被改动过。")

        k = supervisor.Kernel(self.tmp / "home2")
        a = {"id": "a-0001", "workspace": str(self.tmp / "ws"), "history": []}
        ending, result, _, _ = k._call_agent(a, Tampered(), "implementer", "x", Decimal("1"), None, lambda: 1.0)
        self.assertEqual(ending, "error")
        self.assertIn("技能副本被改动过", result.output)


class InstanceUsesHomebrewTools(unittest.TestCase):
    def test_path_prefers_homebrew_and_gh_is_found_not_hardcoded(self):
        self.assertTrue(launcher.BASE_PATH.startswith("/opt/homebrew/bin:"))
        self.assertEqual(launcher.GH_BIN, shutil.which("gh", path=launcher.BASE_PATH))
        if launcher.GH_BIN:
            self.assertIn(f"!{launcher.GH_BIN} auth git-credential", launcher.GITCONFIG)
        src = (REPO / "kernel").rglob("*.py")
        hardcoded = [str(p) for p in src if "/opt/homebrew/bin/gh" in p.read_text()]
        self.assertEqual(hardcoded, [])


class InstanceRunsTheKernelsPython(unittest.TestCase):
    """实例在沙箱里敲 python3（或 python）得到的，就是内核自己的解释器，并且能正常运行。"""

    def test_python3_in_the_sandbox_is_the_kernels_interpreter(self):
        root = launcher.HOME / f".sia-pytest-{os.getpid()}"
        self.addCleanup(shutil.rmtree, root, True)
        attempt = root / "attempt"
        (attempt / "impl").mkdir(parents=True)
        (attempt / "review").mkdir()
        inst = launcher.Instance("implementer", attempt, root / "state")
        code = "import os, sys; print(os.path.realpath(sys.executable)); print(sys.version)"
        for name in ("python3", "python"):
            p = launcher.run_sandboxed(inst, ["/bin/sh", "-c", f"command -v {name}; {name} -c '{code}'"])
            self.assertEqual(p.returncode, 0, p.stderr)
            where, real, version = p.stdout.splitlines()[:3]
            self.assertEqual(where, str(inst.bin / name))
            self.assertEqual(real, os.path.realpath(sys.executable))
            self.assertEqual(version, sys.version.splitlines()[0])


# ====================================================================== 真实 GitHub 通道（假 gh）


FAKE_GH = r'''#!/usr/bin/env python3
import json, sys
log, args = sys.argv[0] + ".log", sys.argv[1:]
stdin = "" if sys.stdin.isatty() else sys.stdin.read()
with open(log, "a") as f:
    f.write(json.dumps({"args": args, "stdin": stdin}) + "\n")
if args[:2] == ["issue", "create"]:
    print("https://github.com/o/r/issues/42")
elif args[:2] == ["issue", "view"]:
    if args[2] == "404":
        sys.stderr.write("GraphQL: Could not resolve to an issue or pull request with the number of 404.")
        sys.exit(1)
    print(json.dumps({"number": int(args[2]), "title": "t", "body": "b", "state": "OPEN",
                      "labels": [{"name": "needs-triage"}], "blockedBy": {"nodes": [{"number": 7}]},
                      "comments": [{"body": "c1"}]}))
elif args[:2] == ["issue", "list"]:
    print(json.dumps([{"number": 3, "title": "t", "body": "b", "state": "OPEN", "labels": [],
                       "blockedBy": {"nodes": []}, "comments": []}]))
elif args[:2] == ["label", "list"]:
    print(json.dumps([{"name": "needs-triage"}]))
elif args[:2] == ["pr", "create"]:
    print("https://github.com/o/r/pull/77")
elif args[:2] == ["pr", "list"]:
    print("[]")
elif args[:2] == ["pr", "view"]:
    print(json.dumps({"number": int(args[2]), "title": "t", "body": "b", "headRefName": "sia/a-0001",
                      "baseRefName": "sia-live", "state": "MERGED", "comments": [{"body": "c"}]}))
elif args[:2] == ["issue", "edit"] and "boom" in args:
    sys.stderr.write("HTTP 422 something broke")
    sys.exit(1)
'''


class GhChannelWithFakeGh(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sia-gh-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.gh_path = self.tmp / "gh"
        self.gh_path.write_text(FAKE_GH.replace("/usr/bin/env python3", sys.executable))
        self.gh_path.chmod(self.gh_path.stat().st_mode | stat.S_IEXEC)
        self.gh = GhGitHub("o/r", gh=str(self.gh_path))

    def log(self) -> list[dict]:
        f = Path(str(self.gh_path) + ".log")
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def test_operations_become_gh_commands_on_the_one_repo(self):
        n = self.gh.create_issue("标题", "正文\n第二行", labels=("sia-spec",), blocked_by=(7, 8))
        self.assertEqual(n, 42)
        issue = self.gh.get_issue(5)
        self.assertEqual(issue, {"number": 5, "title": "t", "body": "b", "labels": ["needs-triage"],
                                 "state": "open", "blocked_by": [7], "comments": ["c1"],
                                 "closed_at": None, "state_reason": None})
        self.assertIsNone(self.gh.get_issue(404))
        self.assertEqual([i["number"] for i in self.gh.list_issues()], [3])
        self.gh.edit_body(5, "新正文")
        self.gh.add_label(5, "needs-triage")
        self.gh.remove_label(5, "needs-triage")
        self.gh.remove_label(5, "not-there")  # 没有这个标签就什么也不做
        self.gh.comment(5, "评论")
        self.gh.close(5, "收尾")
        calls = self.log()
        self.assertTrue(all(c["args"][-2:] == ["-R", "o/r"] for c in calls))
        cmds = [c["args"][:-2] for c in calls]
        self.assertIn(["label", "create", "sia-spec", "--description", "SIA 用的标签（内核按需建）"], cmds)
        create = next(c for c in calls if c["args"][:2] == ["issue", "create"])
        self.assertEqual(create["stdin"], "正文\n第二行")  # 正文经标准输入，不进命令行
        self.assertIn("--blocked-by", create["args"])
        self.assertEqual(create["args"][create["args"].index("--blocked-by") + 1], "7,8")
        edits = [c["args"][:4] for c in calls if c["args"][:2] == ["issue", "edit"]]
        self.assertIn(["issue", "edit", "5", "--add-label"], edits)
        self.assertEqual(sum(1 for e in edits if e[3] == "--remove-label"), 1)
        self.assertIn(["issue", "close", "5"], cmds)
        self.assertEqual([c["stdin"] for c in calls if c["args"][:2] == ["issue", "comment"]], ["评论", "收尾"])

    def test_pr_operations_become_gh_commands_on_the_one_repo(self):
        self.assertEqual(self.gh.open_pr("标题", "正文", "sia/a-0001", "sia-live"), 77)
        self.assertIsNone(self.gh.find_pr("sia/a-0001"))
        self.assertEqual(self.gh.get_pr(77)["state"], "merged")
        self.gh.edit_pr(77, "新标题", "新正文")
        self.gh.pr_comment(77, "评论")
        self.gh.merge_pr(77, "abc123", "第 2 版：说明", "合并说明")
        self.gh.close_pr(77, "原因")
        calls = self.log()
        self.assertTrue(all(c["args"][-2:] == ["-R", "o/r"] for c in calls))
        cmds = [c["args"][:-2] for c in calls]
        self.assertIn(["pr", "create", "--base", "sia-live", "--head", "sia/a-0001", "--title", "标题",
                       "--body-file", "-"], cmds)
        self.assertIn(["pr", "merge", "77", "--merge", "--match-head-commit", "abc123", "--subject", "第 2 版：说明",
                       "--body-file", "-"], cmds)
        self.assertIn(["pr", "close", "77"], cmds)
        self.assertEqual([c["stdin"] for c in calls if c["args"][:2] in (["pr", "create"], ["pr", "edit"],
                                                                         ["pr", "comment"], ["pr", "merge"])],
                         ["正文", "新正文", "评论", "合并说明", "原因"])  # 正文都经标准输入
        # 推送用 git，凭据由 gh 的登录提供：配置里只有 gh 的位置，没有任何凭据。
        url, auth = self.gh.git_remote()
        self.assertEqual(url, "https://github.com/o/r.git")
        self.assertEqual(auth[-1], f"credential.https://github.com.helper=!{self.gh_path} auth git-credential")

    def test_failures_are_plain_refusals(self):
        with self.assertRaises(limits.ConfigError) as cm:
            self.gh._run("issue", "edit", "5", "boom")
        self.assertIn("GitHub 操作没有成功", str(cm.exception))
        self.assertIn("HTTP 422", str(cm.exception))
        for bad in ("", "no-slash", "a/b; rm -rf /", None):
            with self.assertRaises(limits.ConfigError):
                GhGitHub(bad, gh=str(self.gh_path))


@unittest.skipUnless(os.environ.get("SIA_LIVE_GITHUB") == "1",
                     "设置 SIA_LIVE_GITHUB=1 才在真实仓库里建测试 issue（测完关闭）")
class GhChannelLive(unittest.TestCase):
    """真实 GitHub：建一个标题带测试前缀的 issue，走完读、列、改正文、加减标签、评论、关闭。"""

    REPO = "William2333ZZ/sia"

    def test_round_trip_on_the_real_repo(self):
        gh = GhGitHub(self.REPO)
        n = gh.create_issue("[SIA 测试，可忽略] 真实 GitHub 通道实测",
                            "任务单 #15 的自动测试建的 issue，测完会关闭。", labels=("needs-triage",))
        print(f"\n建了测试 issue #{n}", file=sys.stderr)
        try:
            self.assertEqual(gh.get_issue(n)["state"], "open")
            self.assertIn(n, [i["number"] for i in gh.list_issues()])
            gh.edit_body(n, "改过的正文。")
            gh.add_label(n, "question")
            gh.remove_label(n, "needs-triage")
            gh.comment(n, "测试评论。")
            issue = gh.get_issue(n)
            self.assertEqual(issue["body"], "改过的正文。")
            self.assertEqual(issue["labels"], ["question"])
            self.assertEqual(issue["comments"], ["测试评论。"])
        finally:
            gh.close(n, "测试结束，关闭。")
        self.assertEqual(gh.get_issue(n)["state"], "closed")


if __name__ == "__main__":
    unittest.main()
