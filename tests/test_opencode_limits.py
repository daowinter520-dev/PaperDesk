"""各项词元上限可独立取消，用量计量继续有效。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "SIA 内核需要 Unix 文件锁")
class OptionalTokenLimits(unittest.TestCase):
    def setUp(self):
        from kernel import agents
        self.agents = agents
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.key = self.root / "key"
        self.key.write_text("test-key-0123456789")
        self.key.chmod(0o600)
        self.raw = {"binary": "/opt/opencode/bin/opencode", "provider": "test", "model": "test-model",
                    "base_url": "https://example.invalid/v1", "key_file": str(self.key),
                    "limits": {"per_call": 10, "per_run": None, "per_day": None}}

    def test_explicit_null_allowed_but_invalid_numbers_rejected(self):
        from kernel.limits import ConfigError
        self.assertIsNone(self.agents.opencode_settings(self.raw).limits["per_day"])
        for change in ({"per_call": -1}, {"per_run": 0}, {"per_day": True}):
            raw = {**self.raw, "limits": {**self.raw["limits"], **change}}
            with self.assertRaises(ConfigError):
                self.agents.opencode_settings(raw)

    def test_missing_limits_still_rejected(self):
        from kernel.limits import ConfigError
        for field in ("per_call", "per_run", "per_day"):
            limits = dict(self.raw["limits"])
            del limits[field]
            with self.assertRaises(ConfigError):
                self.agents.opencode_settings({**self.raw, "limits": limits})

    def test_unlimited_totals_still_count_usage_and_show_status(self):
        settings = self.agents.opencode_settings(self.raw)
        ledger = self.agents.TokenLedger(self.root)
        ledger.add("run", 2000000)
        self.assertEqual(self.agents.token_gate(settings, self.root, "run"), ("", ""))
        self.assertEqual(ledger.used("run"), (2000000, 2000000))
        self.assertIn("每日词元不限", self.agents.token_status(self.root, {"opencode": self.raw}))

    def test_unlimited_call_still_counts_and_obeys_run_limit(self):
        self.raw["limits"].update(per_call=None, per_run=700000)
        settings = self.agents.opencode_settings(self.raw)
        gateway = self.agents.Gateway(settings, self.root, "run")

        def send(*args):
            body = json.dumps({"usage": {"prompt_tokens": 350000, "completion_tokens": 1}}).encode()
            return 200, {"Content-Type": "application/json"}, iter([body])

        for _ in range(2):
            reply = gateway.handle("POST", "/chat/completions", b"{}", send)
            self.assertEqual(reply.status, 200)
            list(reply.chunks)
            reply.done()
        self.assertEqual(self.agents.TokenLedger(self.root).used("run"), (700002, 700002))
        self.assertEqual(gateway.handle("POST", "/chat/completions", b"{}", send).status, 429)
        self.assertEqual(gateway.hit, "per_run")

    def test_per_call_limit_survives_unlimited_totals(self):
        settings = self.agents.opencode_settings(self.raw)
        self.agents.TokenLedger(self.root).add("run", 2000000)
        gateway = self.agents.Gateway(settings, self.root, "run")

        def send(*args):
            body = json.dumps({"usage": {"prompt_tokens": 8, "completion_tokens": 3}}).encode()
            return 200, {"Content-Type": "application/json"}, iter([body])

        reply = gateway.handle("POST", "/chat/completions", b"{}", send)
        self.assertEqual(reply.status, 200)
        list(reply.chunks)
        reply.done()
        self.assertEqual(gateway.handle("POST", "/chat/completions", b"{}", send).status, 429)
        self.assertEqual(gateway.hit, "per_call")
