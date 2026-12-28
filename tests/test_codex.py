"""Codex 作为第二种智能体程序（任务单 #95；ADR-0017）。

只用假 Codex（kernel/fake_agent.py 加 `--format codex`，输出和 `codex exec --json` 同一个格式），不花钱：
成功、失败、超时、续做（提问后接着同一会话）、按工位交叉搭配、一家额度用完后新尝试改用另一家，
以及 Codex 实例的沙箱规则、启动参数、登录文件的处理。真实 Codex 的验收另记在 docs/research。

一条命令重跑：python3 -m unittest tests.test_codex -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from kernel import agents, launcher
from tests.test_orchestration import LIMITS, REVIEWER_PASS, Home as OrchHome, implementer_ok

CROSS = [{"implementer": "fake-codex", "reviewer": "fake"}, {"implementer": "fake", "reviewer": "fake-codex"}]


class Home(OrchHome):
    def slots(self, slots: list[dict], parallel: int | None = None, call_timeout: float | None = None) -> None:
        cfg = json.loads((self.kernel / "config.json").read_text())
        cfg["agent"].pop("adapter")
        cfg["agent"]["slots"] = slots
        if parallel:
            cfg["parallel_attempts"] = parallel
        if call_timeout:
            cfg["call_timeout_seconds"] = call_timeout
        (self.kernel / "config.json").write_text(json.dumps(cfg, ensure_ascii=False))


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Home()
        self.addCleanup(self.home.cleanup)

    def serve(self, expect: int = 0) -> subprocess.CompletedProcess:
        r = self.home.sia("serve", timeout=300)
        self.assertEqual(r.returncode, expect, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        return r

    def calls_by_role(self, role: str) -> list[dict]:
        return [c for c in self.home.calls() if c["role"] == role]


# ====================================================================== 交叉搭配：一家写、另一家审

class CrossPairs(Case):
    def test_codex_writes_claude_reviews(self):
        self.home.config(implementer=implementer_ok())
        self.home.slots([CROSS[0]])
        self.home.file_and_approve()
        self.serve()
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "succeeded")
        self.assertEqual(a["programs"], CROSS[0])
        self.assertEqual({c["role"]: c["program"] for c in a["calls"]},
                         {"implementer": "fake-codex", "reviewer": "fake"})
        # 编排协议不变：Codex 实例收到的是同一份提示，只是斜杠命令换成了"读技能说明照做"，前面加了内核说明。
        prompts = [c["prompt"] for c in self.calls_by_role("implementer")]
        self.assertTrue(prompts[0].startswith(agents.CODEX_PREAMBLE))
        skill = next(p for p in prompts if "请使用技能 implement" in p)
        self.assertIn("请使用技能 implement：先完整读一遍", skill)
        self.assertIn("engineering/implement/SKILL.md", skill)
        self.assertFalse(any(p.startswith("/mattpocock-skills:") for p in prompts))
        self.assertFalse(self.calls_by_role("reviewer")[0]["prompt"].startswith(agents.CODEX_PREAMBLE))
        text = self.home.sia("status").stdout
        self.assertIn("动手方（假 Codex）", text)
        self.assertIn("把关方（假 Claude）", text)
        self.assertIn("用量（按套餐算，两家分开）", text)
        self.assertIn("  - Codex：调用", text)
        self.assertIn("缓存读入 200", text)  # Codex 的缓存读入单独记（#38）
        # Codex 的调用不按美元计。
        self.assertTrue(all(c["cost_usd"] == "0" for c in a["calls"] if c["program"] == "fake-codex"))

    def test_claude_writes_codex_reviews(self):
        self.home.config(implementer=implementer_ok())
        self.home.slots([CROSS[1]])
        self.home.file_and_approve()
        self.serve()
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "succeeded")
        self.assertEqual({c["role"]: c["program"] for c in a["calls"]},
                         {"implementer": "fake", "reviewer": "fake-codex"})

    def test_each_slot_uses_its_own_pair(self):
        self.home.config(implementer={**implementer_ok(), "sleep": 1})
        self.home.slots(CROSS, parallel=2)
        self.home.file_and_approve(title="一"), self.home.file_and_approve(title="二")
        r = self.home.sia("serve", "--until-idle", timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        pairs = sorted((a["slot"], json.dumps(a["programs"], sort_keys=True)) for a in self.home.attempts())
        self.assertEqual(pairs, [(0, json.dumps(CROSS[0], sort_keys=True)), (1, json.dumps(CROSS[1], sort_keys=True))])
        self.assertTrue(all(a["status"] == "succeeded" for a in self.home.attempts()))

    def test_old_single_program_config_is_unchanged(self):
        self.home.config(implementer=implementer_ok())
        self.home.file_and_approve()
        self.serve()
        a = self.home.attempts()[0]
        self.assertEqual(a["programs"], {"implementer": "fake", "reviewer": "fake"})
        self.assertNotIn("按程序分开记", self.home.sia("status").stdout)


# ====================================================================== 假 Codex：失败、超时、续做

class FakeCodexCalls(Case):
    def test_failure_is_reported_in_codex_words(self):
        self.home.config(implementer={"turns": [{"error": True}]})
        self.home.slots([CROSS[0]])
        self.home.file_and_approve()
        self.serve()
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "failed")
        self.assertEqual(a["calls"][0]["outcome"], "error")
        self.assertIn("假 Codex 报错了", a["reason"])

    def test_timeout_is_still_the_kernels(self):
        self.home.config(implementer={"turns": [{"hang": True, "spawn_child": True}]})
        self.home.slots([CROSS[0]], call_timeout=3)
        self.home.file_and_approve()
        self.serve()
        a = self.home.attempts()[0]
        self.assertEqual(a["calls"][0]["outcome"], "timeout")
        self.assertEqual(a["status"], "failed")

    def test_answer_resumes_the_same_codex_session(self):
        impl = implementer_ok(extra_first=[{"ask": "要不要支持中文？", "result": {"skill": "implement"}}])
        impl["turns"] = impl["turns"][:1] + impl["turns"][2:]
        self.home.config(implementer=impl, decision={"answers": ["要。"]})
        self.home.slots([CROSS[0]])
        self.home.file_and_approve()
        self.serve()
        asked, answered = self.calls_by_role("implementer")[:2]
        self.assertTrue(asked["asked"])
        self.assertTrue(answered["answering"])
        self.assertEqual(answered["resumed"], asked["session"])  # 会话记录（CODEX_HOME/sessions 下）留了下来
        self.assertIn("要。", answered["session_prompts"][-1])
        self.assertFalse(answered["session_prompts"][-1].startswith(agents.CODEX_PREAMBLE))
        self.assertEqual(self.home.attempts()[0]["status"], "succeeded")


# ====================================================================== 一家的额度用完：新尝试改用另一家

class QuotaFallback(Case):
    def test_exhausted_program_pauses_the_attempt_and_new_attempts_use_the_other(self):
        self.home.config(implementer={"turns": [{"quota": True}]})
        self.home.slots([CROSS[0]])
        self.home.file_and_approve()
        r = self.serve(expect=3)
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "stopped")  # 额度用完不算失败：停下等重置（#38）
        self.assertEqual(a["stop_kind"], "plan")
        self.assertIn("假 Codex 套餐额度用完了", a["reason"])
        self.assertIn("不是这次工作做错了", a["reason"])
        self.assertTrue(self.home.events("program_exhausted"))
        self.assertIn("套餐额度用完", r.stdout)

        self.home.sia("abandon")
        self.home.config(implementer=implementer_ok())
        self.home.slots([CROSS[0]])
        self.home.file_and_approve(title="下一项")
        self.serve()
        b = self.home.attempts()[1]
        self.assertEqual(b["status"], "succeeded")
        self.assertEqual(b["programs"], {"implementer": "fake", "reviewer": "fake"})  # 不停工，改用另一家
        notes = self.home.events("programs_assigned")[-1]["notes"]
        self.assertIn("它暂停派活了，这次改用 假 Claude", notes[0])


# ====================================================================== 启动参数、读结果、登录文件

class CodexPieces(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-codex-")))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "attempt" / "impl").mkdir(parents=True)
        (self.tmp / "attempt" / "review").mkdir()
        self.inst = launcher.Instance("implementer", self.tmp / "attempt", self.tmp / "state", "codex",
                                      self.tmp / "codex-login")

    def test_argv_keeps_kernel_in_charge(self):
        argv = launcher.codex_argv(self.inst, "做点事")
        self.assertEqual(argv[:2], [str(launcher.CODEX_BINARY), "exec"])
        for flag in ("--json", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("-s") + 1], "danger-full-access")
        self.assertEqual(argv[argv.index("-m") + 1], launcher.CODEX_MODELS["implementer"])
        self.assertEqual(argv[-1], "做点事")
        sid = "01a25a24-1601-7c60-b1bb-d4e8913adeb8"
        resumed = launcher.codex_argv(self.inst, "回答", sid)
        self.assertEqual(resumed[-3:], ["resume", sid, "回答"])
        with self.assertRaises(ValueError):
            launcher.codex_argv(self.inst, "x", "--last")

    def test_parse_reads_answer_session_usage_and_failures(self):
        ok = "\n".join(json.dumps(e) for e in [
            {"type": "thread.started", "thread_id": "t-1"}, {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "command_execution", "command": "ls"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "做完了"}},
            {"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 4, "output_tokens": 3}}])
        out = agents.parse_codex_json(ok, 0)
        self.assertEqual((out.ok, out.output, out.session_id, out.session_total_usd), (True, "做完了", "t-1", Decimal("0")))
        self.assertEqual(out.usage, {"input_tokens": 10, "cached_input_tokens": 4, "output_tokens": 3})
        failed = "\n".join(json.dumps(e) for e in [
            {"type": "thread.started", "thread_id": "t-2"},
            {"type": "error", "message": "You've hit your usage limit."},
            {"type": "turn.failed", "error": {"message": "You've hit your usage limit."}}])
        out = agents.parse_codex_json(failed, 1)
        self.assertFalse(out.ok)
        self.assertTrue(agents.quota_exhausted(out))
        self.assertEqual(agents.parse_codex_json("garbage", 1).session_total_usd, None)

    def test_profile_adds_codex_rules_only_for_codex(self):
        codex = launcher.build_profile(self.inst)
        claude = launcher.build_profile(launcher.Instance("implementer", self.tmp / "attempt", self.tmp / "state"))
        for rule in ('com.apple.cfprefsd.agent', "(deny user-preference-write)", "(deny user-preference-read)",
                     '(preference-domain "com.openai.codex")', str(self.tmp / "codex-login" / "auth.json")):
            self.assertIn(rule, codex)
            self.assertNotIn(rule, claude)
        self.assertEqual(launcher.build_env(self.inst)["CODEX_HOME"], str(self.inst.codex_home))

    def test_login_links_and_adopting_a_refreshed_login(self):
        launcher.prepare_state(self.inst)
        login = self.tmp / "codex-login"
        for name in launcher.CODEX_LOGIN_FILES:
            self.assertEqual(os.readlink(self.inst.codex_home / name), str(login / name))
        self.assertEqual((self.inst.codex_home / "config.toml").read_text(), "")
        self.assertFalse(launcher.adopt_codex_login(self.inst))  # 还是链接：没什么要存回的
        link = self.inst.codex_home / "auth.json"
        link.unlink()
        link.write_text("新登录")  # Codex 换成了自己的新文件
        self.assertTrue(launcher.adopt_codex_login(self.inst))
        self.assertEqual((login / "auth.json").read_text(), "新登录")
        self.assertTrue(link.is_symlink())

    def test_real_codex_in_config_without_sia_login_is_refused_with_the_command(self):
        home = Home()
        self.addCleanup(home.cleanup)
        home.config(implementer=implementer_ok())
        home.slots([{"implementer": "codex", "reviewer": "fake"}])
        home.gh.create_issue("x", "y")
        r = home.sia("run", "做点事")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("SIA 专用的 Codex 登录还没有做", r.stdout)
        self.assertIn(f"CODEX_HOME={os.path.realpath(home.path)}/codex-login", r.stdout)

    def test_bad_slots_are_refused_in_plain_words(self):
        for bad in ([], [{"implementer": "codex"}], "codex", [{"implementer": "gpt", "reviewer": "codex"}]):
            with self.subTest(bad=bad):
                with self.assertRaises(Exception) as e:
                    agents.from_config({"slots": bad})
                self.assertIn("SIA 没有启动", str(e.exception))


# ====================================================================== 沙箱：偏好设置只开 Codex 自己的域

@unittest.skipUnless(Path("/usr/bin/sandbox-exec").exists(), "需要 macOS sandbox-exec")
class CodexSandbox(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-codex-sb-")))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "attempt" / "impl").mkdir(parents=True)
        (self.tmp / "attempt" / "review").mkdir()
        self.login = self.tmp / "codex-login"
        self.inst = launcher.Instance("implementer", self.tmp / "attempt", self.tmp / "state", "codex", self.login)
        launcher.prepare_state(self.inst)

    def run_in(self, *argv: str) -> subprocess.CompletedProcess:
        return launcher.run_sandboxed(self.inst, list(argv), timeout=30)

    def test_other_apps_preferences_cannot_be_read_or_written(self):
        self.assertNotEqual(self.run_in("/usr/bin/defaults", "read", "com.apple.dock").returncode, 0)
        self.assertNotEqual(self.run_in("/usr/bin/defaults", "write", "com.sia.probe", "x", "1").returncode, 0)
        r = subprocess.run(["/usr/bin/defaults", "read", "com.sia.probe"], capture_output=True)
        self.assertNotEqual(r.returncode, 0)  # 沙箱外也没有被写进去

    def test_only_the_login_files_are_writable_in_the_login_dir(self):
        r = self.run_in("/bin/sh", "-c", f"echo x >> {self.inst.codex_home}/auth.json.lock && echo ok")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_in("/bin/sh", "-c", f"echo x > {self.login}/other.txt")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse((self.login / "other.txt").exists())

    def test_codex_own_sandbox_cannot_nest_so_it_is_off(self):
        r = self.run_in("/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/bin/echo", "hi")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Operation not permitted", r.stderr)


if __name__ == "__main__":
    unittest.main()
