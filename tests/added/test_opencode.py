"""OpenCode 作为一种智能体程序（ADR-0030）：读结果、启动参数、续会话、用假的走完一次 Run。"""

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from kernel import agents, launcher, limits, plan_usage
from kernel.limits import ConfigError
from tests.linux_pretend import pretend_linux
from tests.test_codex import Home
from tests.test_orchestration import implementer_ok

SID = "ses_4f2a9c01dffeJq1xZbTnVwKpLm"


def ev(kind, **part):
    return json.dumps({"type": kind, "timestamp": 1, "sessionID": SID, "part": part}, ensure_ascii=False)


def finish(reason="stop", **tokens):
    return ev("step_finish", reason=reason, cost=0, tokens=tokens or {
        "input": 100, "output": 10, "reasoning": 2, "cache": {"read": 30, "write": 4}})


def parse(*lines, code=0):
    return agents.parse_opencode_json("\n".join(lines), code)


class Reading(unittest.TestCase):
    def test_a_normal_answer(self):
        r = parse(ev("step_start"), ev("text", text="你好"), ev("text", text="，做完了"), finish())
        self.assertEqual((r.ok, r.output, r.session_id), (True, "你好，做完了", SID))
        self.assertEqual(r.session_total_usd, Decimal("0"))
        self.assertEqual(r.tokens, {"input": 100, "output": 10, "reasoning": 2, "cache_read": 30, "cache_write": 4})

    def test_many_steps_with_tools(self):
        r = parse(ev("step_start"), ev("text", text="我先看看"), ev("tool_use", tool="read"), finish("tool-calls"),
                  ev("step_start"), ev("text", text="改好了"), finish())
        self.assertEqual((r.ok, r.output), (True, "改好了"))
        self.assertEqual(r.tokens["input"], 200)

    def test_what_is_not_done_says_which(self):
        error = json.dumps({"type": "error", "sessionID": SID,
                            "error": {"name": "APIError", "data": {"message": "网关说不行"}}})
        done = (ev("step_start"), ev("text", text="好"), finish())
        for lines, code, said in (
                ((*done, error), 0, "网关说不行"), ((error,), 1, "网关说不行"),
                ((ev("step_start"), ev("text", text="好"), finish("length")), 0, "length"),
                ((ev("step_start"), finish("tool-calls")), 0, "tool-calls"),
                ((*done, ev("step_start"), ev("text", text="半截")), 0, "没有收尾"),
                ((ev("step_start"), ev("text", text="半截")), 0, "没有收尾"),
                (done, 3, "退出码是 3")):
            r = parse(*lines, code=code)
            self.assertFalse(r.ok, lines)
            self.assertIn(said, r.output)
            self.assertEqual(r.session_id, SID)

    def test_empty_output_and_junk(self):
        self.assertEqual((parse().ok, parse().session_total_usd, parse().session_id), (False, None, ""))
        r = parse("不是 JSON", "[1]", "3", '{"type": "text"}', '{"type":"step_finish","part":7}', "[" * 5000,
                  ev("step_start"), ev("text", text="好"), finish(), "尾巴")
        self.assertEqual((r.ok, r.output), (True, "好"))


class Config(unittest.TestCase):
    GOOD = {"binary": "/opt/oc/bin/opencode", "provider": "gw", "model": "some/model-1",
            "base_url": "https://gateway.invalid/v1", "key_file": "/opt/oc/key",
            "limits": {"per_call": 10, "per_run": 20, "per_day": 30}}

    def test_what_is_missing_is_said(self):
        agent = {"adapter": "opencode"}
        for raw in (None, {}, {**self.GOOD, "binary": "opencode"}, {**self.GOOD, "provider": "G W"},
                    {**self.GOOD, "model": "-x"}, {**self.GOOD, "api": "grpc"}):
            with self.assertRaises(ConfigError) as e:
                agents.from_config(agent if raw is None else {**agent, "opencode": raw})
            self.assertIn("opencode", str(e.exception))

    def test_the_section_at_the_top_of_the_config_reaches_the_team(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "config.json"
            f.write_text(json.dumps({"limits": {"per_attempt_usd": 1, "per_attempt_minutes": 1},
                                     "agent": {"adapter": "opencode"}, "opencode": self.GOOD}))
            team = agents.from_config(limits.load(f).agent)
        self.assertEqual(team.adapters["opencode"].settings.model, "some/model-1")
        self.assertIn("opencode", plan_usage.load_limits({}))

    def test_nobody_stands_in_for_it(self):
        self.assertNotIn("opencode", agents.OTHER)
        self.assertNotIn("opencode", agents.OTHER.values())

    def test_it_needs_linux_and_a_program_the_sandbox_can_see(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d).resolve()
            (d / "opencode").write_text("x")
            (d / "o").mkdir()
            (d / "opencode").rename(d / "o" / "opencode")
            (d / "key").write_text("k" * 20)
            (d / "key").chmod(0o600)

            def settings(binary):
                return agents.OpenCode(binary, "gw", "m", "https://gateway.invalid", d / "key", {})
            s, home, read = settings(d / "o" / "opencode"), d / "home", (d / "o",)
            with mock.patch.object(launcher, "SYSTEM", "darwin"):
                self.assertIn("Linux", agents.opencode_problem(s, read, home))
            with mock.patch.object(launcher, "SYSTEM", "linux"):
                self.assertEqual(agents.opencode_problem(s, read, home), "")
                self.assertIn("sandbox_read", agents.opencode_problem(s, (), home))
                self.assertIn("找不到", agents.opencode_problem(settings(d / "no"), read, home))


class Starting(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name).resolve()
        (self.d / "ws" / "impl").mkdir(parents=True)
        (self.d / "ws" / "review").mkdir()
        self.inst = launcher.Instance("implementer", self.d / "ws", self.d / "state", "opencode", keychain=False)
        self.adapter = agents.OpenCodeAdapter(agents.opencode_settings(Config.GOOD))

    def test_resuming_keeps_only_its_sessions(self):
        launcher.prepare_state(self.inst)
        kept = self.inst.home / ".local/share/opencode/storage/a.json"
        for f in (kept, self.inst.home / ".config/opencode/plugin/x.ts", self.inst.home / ".local/share/other/y",
                  self.inst.home / ".cache/z"):
            f.parent.mkdir(parents=True)
            f.write_text("x")
        launcher.prepare_state(self.inst, keep_session=SID)
        left = [p.relative_to(self.inst.home).as_posix() for p in self.inst.home.rglob("*") if p.is_file()]
        self.assertEqual(sorted(left), [".claude/settings.json", ".gitconfig", ".local/share/opencode/storage/a.json"])

    def test_a_link_in_the_way_keeps_nothing(self):
        launcher.prepare_state(self.inst)
        outside = self.d / "outside" / "opencode"
        outside.mkdir(parents=True)
        (self.inst.home / ".local").mkdir()
        (self.inst.home / ".local/share").symlink_to(self.d / "outside")
        launcher.prepare_state(self.inst, keep_session=SID)
        self.assertFalse((self.inst.home / ".local").exists())
        self.assertTrue(outside.is_dir())

    def test_odd_session_ids_are_refused(self):
        for bad in ("ses_../x", "ses_", "--help", "ses_abc def12", SID + "\n"):
            with self.assertRaises(ValueError):
                launcher.checked_session_id(bad)
        self.assertEqual(launcher.checked_session_id(SID), SID)

    def test_a_prompt_too_long_for_one_argument_is_refused(self):
        with self.assertRaises(ConfigError):
            self.adapter.argv(self.inst, "字" * 50_000, Decimal("1"))


class OneRun(unittest.TestCase):
    def test_asks_resumes_and_finishes(self):
        pretend_linux(self)
        home = Home()
        self.addCleanup(home.cleanup)
        home.config(implementer={**implementer_ok(), "ask": "用哪种颜色？"}, decision={"answers": ["红的"]})
        home.slots([{"implementer": "fake-opencode", "reviewer": "fake-opencode"}])
        home.file_and_approve()
        r = home.sia("serve", timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        (a,) = home.attempts()
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertTrue(all(c["session"].startswith("ses_") for c in a["calls"]))
        self.assertTrue(all(c["tokens"]["input"] == 700 for c in a["calls"]))
        calls = [c for c in home.calls() if c["role"] == "implementer"]
        self.assertTrue(any(c["resumed"] == calls[0]["session"] and c["answering"] for c in calls), calls)
        self.assertIn("你是 OpenCode", calls[0]["prompt"])


if __name__ == "__main__":
    unittest.main()
