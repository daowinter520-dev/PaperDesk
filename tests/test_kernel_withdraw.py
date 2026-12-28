"""派活进程每一轮的 kernel_flow.catch_up：等批准的候选，只在它的 Run 确实结束了的时候才撤。

a-0362（2026-12-11）：候选交上去两秒后被撤、存着的那棵树被删，接着同一个 Run 因为“候选丢了”被拒。
原因：干活那一段收尾时 Run 的状态是 succeeded、阶段是 kernel_verify（还在提交候选、开 PR），
catch_up 只看状态，把它当成了“已经结束”。

一条命令重跑：python3 -m unittest tests.test_kernel_withdraw -v
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from kernel import kernel_approval, kernel_flow


class Withdraw(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="sia-kwd-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        (self.root / "records").mkdir()
        (self.root / "records" / "events.jsonl").write_text("")
        self.events, self.runs = [], []
        self.k = SimpleNamespace(kernel_dir=self.root, _attempts=lambda: self.runs,
                                 record=SimpleNamespace(event=lambda name, run, **kw: self.events.append((name, run, kw))))
        self.dm = SimpleNamespace(report=lambda text: None)
        self.d = kernel_flow.state_dir(self.k)

    def pending(self, run: str = "a-0001", **state) -> Path:
        if state:
            self.runs.append({"id": run, "kind": kernel_flow.KIND, "kernel_line": {}, **state})
        tree = kernel_flow._candidate(self.k, {"id": run})
        tree.mkdir(parents=True)
        (tree / "f.py").write_text("X = 1\n")
        kernel_approval.submit(self.d, run=run, fingerprint="ab" * 32, summary="s", evidence={})
        return tree

    def still_waiting(self) -> list[str]:
        return [p["run"] for p in kernel_approval.pending(self.d)]

    def test_a_run_between_finishing_its_work_and_waiting_keeps_its_candidate(self):
        # a-0362 的那一刻：干活那一段刚收尾，worker 正在交候选、开 PR
        tree = self.pending(status="succeeded", phase="kernel_verify")
        kernel_flow.catch_up(self.k, self.dm)
        self.assertEqual(self.still_waiting(), ["a-0001"])
        self.assertTrue(tree.is_dir())
        self.assertEqual(self.events, [])

    def test_a_run_that_is_waiting_running_or_stopped_keeps_its_candidate(self):
        for i, status in enumerate(("waiting", "running", "stopped", "limit_reached")):
            self.pending(f"a-000{i}", status=status, phase="kernel_waiting")
        kernel_flow.catch_up(self.k, self.dm)
        self.assertEqual(len(self.still_waiting()), 4)

    def test_a_run_that_cannot_be_found_is_not_taken_as_ended(self):
        tree = self.pending()
        kernel_flow.catch_up(self.k, self.dm)
        self.assertEqual(self.still_waiting(), ["a-0001"])
        self.assertTrue(tree.is_dir())

    def test_an_ended_run_is_withdrawn_and_the_event_says_why(self):
        for i, (status, phase) in enumerate((("abandoned", "kernel_waiting"), ("failed", "done"), ("succeeded", "done"))):
            tree = self.pending(f"a-000{i}", status=status, phase=phase)
        kernel_flow.catch_up(self.k, self.dm)
        self.assertEqual(self.still_waiting(), [])
        self.assertFalse(tree.exists())
        got = {run: kw for name, run, kw in self.events if name == "kernel_candidate_withdrawn"}
        self.assertEqual(sorted(got), ["a-0000", "a-0001", "a-0002"])
        self.assertIn("放弃", got["a-0000"]["reason"])
        self.assertEqual(got["a-0000"]["status"], "abandoned")
        self.assertEqual(got["a-0000"]["fingerprint"], "ab" * 6)


if __name__ == "__main__":
    unittest.main()
