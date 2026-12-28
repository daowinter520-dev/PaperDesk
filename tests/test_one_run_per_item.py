"""一张工作项同一时刻最多一个没结束的 Run（正式运行 a-0114 的教训）。

a-0111 做 #262：过了审、在发布和排队换上的那几分钟里（状态"成功"、还没换上），新内核的派活进程把 #262 当成
空着的又派了一次（a-0114），白跑了 23 分钟。没结束 = 除了失败、放弃、成功且换上（或没有要换上的）之外的一切。

只用假智能体。一条命令重跑：python3 -m unittest tests.test_one_run_per_item -v
"""

from __future__ import annotations

import unittest

from tests.test_parallel import Case, impl_writes


class OneRunPerItem(Case):
    def kernel(self):
        from kernel.supervisor import Kernel
        return Kernel(str(self.home.path))

    def started_for(self, n: int, status: str, phase: str) -> dict:
        """像旧内核留下的那样：一次做 #n 的 Run，停在给定的状态和阶段。"""
        from kernel import workflow_host
        k = self.kernel()
        cfg, _ = k._config()
        item = workflow_host.next_item(k, workflow_host.channel(k))
        self.assertEqual(item["number"], n)
        a = k._new_attempt(f"#{n} {item['title']}", cfg, item)
        a.update(status=status, phase=phase)
        k._save(a)
        return a

    def test_a_run_waiting_to_land_or_for_an_answer_keeps_its_item(self):
        for status, phase in (("succeeded", "landing"), ("waiting", "work"), ("succeeded", "check")):
            with self.subTest(status=status, phase=phase):
                self.home.cleanup()
                self.setUp()
                self.home.setup({1: impl_writes({"sia/x.py": "X = 1\n"})}, parallel=2)
                n = self.approve(1)[0]
                self.started_for(n, status, phase)
                self.serve()
                self.assertEqual(len(self.home.attempts()), 1, "同一张工作项又派了一次")
                self.assertFalse(self.home.events("work_picked"))

    def test_a_duplicate_that_slipped_through_is_closed_before_it_calls_anyone(self):
        from kernel import workflow_host
        self.home.setup({1: impl_writes({"sia/x.py": "X = 1\n"})}, parallel=2)
        n = self.approve(1)[0]
        first = self.started_for(n, "succeeded", "landing")
        k = self.kernel()
        cfg, adapter = k._config()
        item = {**first["item"]}
        dup = k._new_attempt(f"#{n} 重复的", cfg, item)
        k._drive(dup, cfg, adapter)
        dup = k._attempt(dup["id"])
        self.assertEqual(dup["status"], "abandoned")
        self.assertIn(f"第 {first['number']} 次", dup["reason"])
        self.assertEqual([c for c in dup["calls"]], [])
        # 收掉重复的不碰这张工作项：批准还在，没有 sia-failed。
        self.assertTrue(workflow_host.Items(k.kernel_dir).get(n)["approved"])
        self.assertNotIn("sia-failed", self.home.gh.get_issue(n)["labels"])


if __name__ == "__main__":
    unittest.main()
