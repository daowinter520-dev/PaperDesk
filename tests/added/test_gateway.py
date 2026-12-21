"""模型转发（ADR-0030）：密钥不进沙箱，词元到顶就停。这里不碰套接字；真的套接字、HTTPS 在 Linux 上查。"""

import json
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from kernel import agents, launcher
from kernel.limits import ConfigError

KEY = "zz-test-key-0123456789abcdef"
ASK = b'{"model":"m","input":"hi"}'
USAGE = {"input_tokens": 100, "output_tokens": 20, "input_tokens_details": {"cached_tokens": 30},
         "output_tokens_details": {"reasoning_tokens": 5}}
CHAT = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name).resolve()
        self.key = self.d / "key"
        self.key.write_text(KEY + "\n")
        self.key.chmod(0o600)
        self.sent = []

    def gateway(self, run="a-1", **limits):
        s = agents.OpenCode(Path("/x"), "gw", "m", "https://gateway.invalid/v1", self.key,
                            {"per_call": 10**6, "per_run": 10**6, "per_day": 10**6, **limits})
        return agents.Gateway(s, self.d / "kernel", run)

    def upstream(self, *chunks, status=200, kind="application/json", **headers):
        def send(path, sent, body):
            self.sent.append((path, sent, body))
            return status, {"Content-Type": kind, **headers}, iter(chunks)
        return send

    def ask(self, gw, send, method="POST", target="/responses", body=ASK):
        r = gw.handle(method, target, body, send)
        out = b"".join(r.chunks)
        r.done()
        r.done()
        return r, out

    def json_usage(self, usage=USAGE):
        return self.upstream(json.dumps({"output": [], "usage": usage}).encode())


class OnlyTwoPaths(Case):
    def test_everything_else_is_refused_and_not_sent(self):
        gw = self.gateway()
        for method, target in (("GET", "/responses"), ("POST", "/"), ("POST", "/models"), ("POST", "/responses/x"),
                               ("POST", "/responses?x=1"), ("POST", "/../responses"), ("CONNECT", "/responses"),
                               ("POST", "https://elsewhere.invalid/responses"), ("POST", "http://x/chat/completions")):
            r, _ = self.ask(gw, self.upstream(b"{}"), method, target)
            self.assertEqual(r.status, 403, (method, target))
        self.assertEqual(self.sent, [])
        for target in ("/responses", "/chat/completions"):
            self.assertEqual(self.ask(gw, self.json_usage(), target=target)[0].status, 200)
        self.assertEqual([x[0] for x in self.sent], ["/responses", "/chat/completions"])

    def test_a_redirect_is_not_passed_on(self):
        for status in (301, 302, 307, 308):
            r, out = self.ask(self.gateway(), self.upstream(b"go", status=status, Location="https://e.invalid"))
            self.assertEqual(r.status, 502)
            self.assertNotIn(b"e.invalid", out)

    def test_oversized_headers_and_bodies_are_refused(self):
        class Fake:
            command, path = "POST", "/responses"

            def __init__(self, **headers):
                self.headers = headers
        for headers, status in (({"X": "y" * 40_000, "Content-Length": "2"}, 431), ({}, 411),
                                ({"Transfer-Encoding": "chunked", "Content-Length": "2"}, 411),
                                ({"Content-Length": "-1"}, 411), ({"Content-Length": "999999999"}, 413)):
            self.assertEqual(agents._GatewayRequest._answer(Fake(**headers), self.gateway()).status, status, headers)


class TheKey(Case):
    def test_upstream_gets_the_real_one(self):
        self.ask(self.gateway(), self.json_usage())
        ((_, headers, body),) = self.sent
        self.assertEqual(headers["Authorization"], f"Bearer {KEY}")
        self.assertEqual(body, ASK)

    def test_it_never_comes_back_however_it_is_cut(self):
        text = f'{{"error":"bad key {KEY}, twice {KEY}{KEY}"}}'.encode()
        for size in (1, 2, 3, 7, 28, 29, 1000):
            cut = [text[i:i + size] for i in range(0, len(text), size)]
            r, out = self.ask(self.gateway(), self.upstream(*cut, status=401))
            self.assertEqual(r.status, 401)
            self.assertNotIn(KEY.encode(), out)
            self.assertEqual(out, text.replace(KEY.encode(), b"[key]"))
        r, _ = self.ask(self.gateway(), self.upstream(b"{}", kind=f"text/{KEY}\r\nX: y"))
        self.assertNotIn(KEY, r.kind)
        self.assertNotIn("\n", r.kind)

    def test_what_ends_like_the_key_still_arrives(self):
        _, out = self.ask(self.gateway(), self.upstream(b"abc", KEY[:9].encode()))
        self.assertEqual(out, b"abc" + KEY[:9].encode())

    def test_a_failure_to_connect_does_not_tell(self):
        def send(*_):
            raise OSError(f"could not send {KEY}")
        r, out = self.ask(self.gateway(), send)
        self.assertEqual(r.status, 502)
        self.assertNotIn(KEY.encode(), out)

    def test_compressed_answers_are_not_passed_on(self):
        r, _ = self.ask(self.gateway(), self.upstream(b"x", **{"Content-Encoding": "gzip"}))
        self.assertEqual(r.status, 502)

    def test_a_bad_key_file_is_refused_without_its_content(self):
        for mode in (0o644, 0o640, 0o400, 0o700):
            self.key.chmod(mode)
            with self.assertRaises(ConfigError) as e:
                self.gateway()
            self.assertNotIn(KEY, str(e.exception))
        self.key.chmod(0o600)
        for text in ("", "short", "two words here", "a\nb" * 9, "钥匙钥匙钥匙"):
            self.key.write_text(text)
            with self.assertRaises(ConfigError) as e:
                self.gateway()
            self.assertNotIn("two words", str(e.exception))
        link = self.d / "link"
        link.symlink_to(self.key)
        for bad in (link, self.d / "none", self.d):
            with self.assertRaises(ConfigError):
                agents.read_key(bad)

    def test_a_key_the_instances_can_read_stops_the_start(self):
        home, tools = self.d / "home", self.d / "tools"
        (tools / "bin").mkdir(parents=True)
        (tools / "opencode").write_text("x")
        (home / "kernel").mkdir(parents=True)

        def problem(key):
            return agents.opencode_problem(agents.OpenCode(tools / "opencode", "gw", "m", "", key, {}), (tools,), home)
        with mock.patch.object(launcher, "SYSTEM", "linux"):
            self.assertEqual(problem(self.key), "")
            for where, fine in ((tools, False), (home, False), (home / "work", False), (home / "kernel", True)):
                where.mkdir(exist_ok=True)
                f = where / "key"
                f.write_text(KEY)
                f.chmod(0o600)
                self.assertEqual(problem(f) == "", fine, where)
                self.assertNotIn(KEY, problem(f))
            (self.d / "link").symlink_to(self.key)
            self.assertNotEqual(problem(self.d / "link"), "")
            self.key.chmod(0o644)
            self.assertIn("600", problem(self.key))

    def test_nothing_the_sandbox_is_started_with_holds_it(self):
        s = agents.opencode_settings({"binary": "/opt/oc/opencode", "provider": "gw", "model": "m",
                                      "base_url": "https://gateway.invalid/v1", "key_file": str(self.key),
                                      "limits": {"per_call": 1, "per_run": 1, "per_day": 1}})
        (self.d / "ws" / "impl").mkdir(parents=True)
        (self.d / "ws" / "review").mkdir()
        inst = launcher.Instance("implementer", self.d / "ws", self.d / "state", "opencode", keychain=False)
        argv = agents.OpenCodeAdapter(s).argv(inst, "/mattpocock-skills:tdd 做首页", 1)
        self.assertIn(agents.GATEWAY_BOOT, argv)
        at = argv.index("/usr/bin/env")
        self.assertEqual(argv[4:at], [str(self.d / "state" / "model.sock"), "8765"])
        env = dict(x.split("=", 1) for x in argv[at + 1:] if x.startswith("OPENCODE_"))
        self.assertEqual({k for k, v in env.items() if v == "true"},
                         {f"OPENCODE_DISABLE_{x}" for x in ("AUTOUPDATE", "MODELS_FETCH", "LSP_DOWNLOAD",
                                                            "DEFAULT_PLUGINS", "CLAUDE_CODE", "PROJECT_CONFIG")})
        config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        self.assertEqual(config["permission"], {"*": "allow", "webfetch": "deny", "websearch": "deny"})
        self.assertEqual(config["provider"]["gw"]["options"], {"baseURL": "http://127.0.0.1:8765", "apiKey": "not-a-key"})
        rest = argv[at + 1 + len(env):]
        self.assertEqual(rest[:-1], ["/opt/oc/opencode", "run", "--format", "json", "--model", "gw/m"])
        self.assertIn("请使用技能 tdd", rest[-1])
        sid = "ses_abcdefgh12345678"
        self.assertEqual(agents.OpenCodeAdapter(s).argv(inst, "好", 1, sid)[-3:], ["--session", sid, "好"])
        everything = " ".join(argv) + json.dumps(launcher.build_env(inst))
        self.assertNotIn(KEY, everything)
        self.assertNotIn("gateway.invalid", everything)
        self.assertIsNone(re.search(r"\bsk-|Bearer", everything))


class Counting(Case):
    def total(self, gw):
        return agents.spent(gw.tokens)

    def test_plain_answers(self):
        for usage, tokens in ((USAGE, (70, 30, 20, 5)), (CHAT, (100, 0, 20, 0))):
            gw = self.gateway()
            self.ask(gw, self.json_usage(usage))
            t = gw.tokens
            self.assertEqual((t["input"], t["cache_read"], t["output"], t["reasoning"]), tokens)
            self.assertEqual(self.total(gw), 120)

    def test_streams_in_any_pieces(self):
        responses = (b'event: response.created\ndata: {"response":{"usage":null}}\n\n'
                     b'data: {"type":"response.completed","response":' + json.dumps({"usage": USAGE}).encode() + b'}\n\n')
        chat = (b'data: {"choices":[]}\n\ndata: ' + json.dumps({"choices": [], "usage": CHAT}).encode()
                + b'\n\ndata: [DONE]\n\n')
        for text in (responses, chat, chat.replace(b"\n", b"\r\n"), chat[:chat.rindex(b"\n\ndata: [DONE]")]):
            for size in (1, 5, 10_000):
                gw = self.gateway()
                _, out = self.ask(gw, self.upstream(*(text[i:i + size] for i in range(0, len(text), size)),
                                                    kind="text/event-stream; charset=utf-8"))
                self.assertEqual(out, text)
                self.assertEqual(self.total(gw), 120, text)

    def test_without_usage_it_is_estimated_from_the_bytes(self):
        gw = self.gateway()
        self.ask(gw, self.upstream(b"x" * 301), body=b"y" * 300)
        self.assertEqual((gw.tokens["input"], gw.tokens["output"]), (100, 101))

    def test_an_answer_the_agent_walks_away_from_still_counts(self):
        gw = self.gateway()
        r = gw.handle("POST", "/responses", b"y" * 300, self.upstream(b"x" * 300, b"x" * 300))
        r.done()
        self.assertEqual(self.total(gw), 100)
        r = gw.handle("POST", "/responses", b"y" * 300, self.upstream(b"x" * 300, b"x" * 300))
        next(r.chunks)
        r.chunks.close()
        r.done()
        self.assertEqual(self.total(gw), 300)

    def test_what_the_gateway_turned_down_costs_nothing(self):
        gw = self.gateway()
        self.ask(gw, self.upstream(b"no", status=429))

        def down(*_):
            raise ConnectionRefusedError
        self.ask(gw, down)
        self.assertEqual(self.total(gw), 0)

        def cut(*_):
            raise TimeoutError
        self.ask(gw, cut)
        self.assertEqual(self.total(gw), 9, "发出去了才断的，按请求的大小算")

    def test_odd_usage_does_not_break_it(self):
        for odd in ({"input_tokens": -5}, {"input_tokens": "9"}, [], "x", {"input_tokens": True}, None):
            gw = self.gateway()
            self.ask(gw, self.upstream(json.dumps({"usage": odd}).encode()))
            self.assertGreater(self.total(gw), 0)


class Caps(Case):
    def test_each_cap_stops_it(self):
        for cap, text in (("per_call", "每次调用"), ("per_run", "每次 Run"), ("per_day", "每天")):
            with self.subTest(cap):
                self.setUp()
                gw = self.gateway(**{cap: 200})
                for _ in range(2):
                    self.assertEqual(self.ask(gw, self.json_usage())[0].status, 200)
                r, out = self.ask(gw, self.json_usage())
                self.assertEqual((r.status, gw.hit, len(self.sent)), (429, cap, 2))
                self.assertIn(text, out.decode())
                self.assertIn("240", gw.hit_text)
                self.assertFalse(gw.cut())
                with mock.patch.object(agents, "AFTER_CAP_SECONDS", 0):
                    self.assertTrue(gw.cut())

    def test_run_and_day_outlive_the_call_and_the_process(self):
        self.ask(self.gateway(), self.json_usage())
        self.assertEqual(self.ask(self.gateway(per_call=100), self.json_usage())[0].status, 200, "每次调用从头数")
        self.assertEqual(agents.TokenLedger(self.d / "kernel").used("a-1"), (240, 240))
        self.assertEqual(self.ask(self.gateway(per_run=200), self.json_usage())[0].status, 429)
        self.assertEqual(self.ask(self.gateway("a-2", per_run=200), self.json_usage())[0].status, 200)
        self.assertEqual(self.ask(self.gateway("a-3", per_day=200), self.json_usage())[0].status, 429)

    def test_a_new_day_starts_from_zero_but_a_run_does_not(self):
        self.ask(self.gateway(), self.json_usage())
        f = self.d / "kernel" / "state" / "tokens.json"
        f.write_text(json.dumps({**json.loads(f.read_text()), "day": "2020-01-01"}))
        self.assertEqual(agents.TokenLedger(self.d / "kernel").used("a-1"), (120, 0))
        self.assertGreater(agents.tomorrow(), time.time())
        self.assertLess(agents.tomorrow(), time.time() + 90_001)

    def test_a_broken_record_is_not_taken_for_zero(self):
        f = self.d / "kernel" / "state" / "tokens.json"
        gw = self.gateway()
        self.ask(gw, self.json_usage())
        for text in ("", "{", "[]", '{"day": "x"}'):
            f.write_text(text)
            with self.assertRaises(ConfigError):
                self.gateway()
            self.assertEqual(self.ask(gw, self.json_usage())[0].status, 429)

    def test_before_a_call_it_says_which_cap(self):
        self.ask(self.gateway(), self.json_usage())
        for limits, cap in (({}, ""), ({"per_run": 120}, "per_run"), ({"per_day": 120}, "per_day")):
            self.assertEqual(agents.token_gate(self.gateway(**limits).settings, self.d / "kernel", "a-1")[0], cap)

    def test_status_says_how_much_today(self):
        self.ask(self.gateway(), self.json_usage())
        raw = {"opencode": {"binary": "/b", "provider": "gw", "model": "m", "base_url": "https://g.invalid",
                            "key_file": str(self.key), "limits": {"per_call": 1, "per_run": 1, "per_day": 500}}}
        self.assertIn("今天用了 120 词元（每天的上限 500）", agents.token_status(self.d / "kernel", raw))
        raw["opencode"]["limits"]["per_day"] = 100
        self.assertIn("到顶了", agents.token_status(self.d / "kernel", raw))
        self.assertEqual(agents.token_status(self.d / "kernel", {}), "")

    def test_the_caps_and_an_https_gateway_must_be_written(self):
        good = {"binary": "/b", "provider": "gw", "model": "m", "base_url": "https://g.invalid/v1", "key_file": "/k",
                "limits": {"per_call": 1, "per_run": 1, "per_day": 1}}
        agents.opencode_settings(good)
        for change in ({"limits": {}}, {"limits": {**good["limits"], "per_day": 0}}, {"key_file": "k"},
                       {"limits": {**good["limits"], "per_run": True}}, {"base_url": "http://g.invalid"},
                       {"base_url": "https://u:p@g.invalid"}, {"base_url": "https://g.invalid?x"}, {"base_url": 3},
                       {"base_url": "https://g.invalid:x"}):
            with self.assertRaises(ConfigError):
                agents.opencode_settings({**good, **change})


if __name__ == "__main__":
    unittest.main()
