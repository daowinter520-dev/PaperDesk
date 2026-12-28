"""派活闸（ADR-0021）：无人值守时只在真出问题时暂停派新活，按程序分开，从不打断正在做的 Run。

- 连续没做成：一家最近 N 次 Run 全都没做成 → 暂停给它派新活，等决定方 `sia unpause`；
- 套餐撞限：Run 按叫停处理（不算失败、不撤批准），这一家暂停派活，到恢复时间自动接着派、自动续做；
- 每个 Run 的上限、叫停、回退照旧（见 test_plan_usage、test_kernel_skeleton）。

只用假智能体。一条命令重跑：python3 -m unittest tests.test_gates -v
"""

from __future__ import annotations

import json
import time
import unittest

from tests.test_parallel import Case as ParallelCase, impl_writes

FAILS = {"turns": [{"error": True, "result": {"skill": "implement"}}]}


class Case(ParallelCase):
    def config(self, **values) -> None:
        f = self.home.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg.update(values)
        f.write_text(json.dumps(cfg, ensure_ascii=False))

    def two_programs(self) -> None:
        f = self.home.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg["agent"]["slots"] = [{"implementer": "fake", "reviewer": "fake"},
                                 {"implementer": "fake-codex", "reviewer": "fake-codex"}]
        f.write_text(json.dumps(cfg, ensure_ascii=False))

    def by_item(self) -> dict:
        return {a["item"]["number"]: a for a in self.home.attempts()}


class FailureStreak(Case):
    def test_a_streak_pauses_new_work_without_interrupting_the_run_in_progress_and_unpause_resumes(self):
        # 第 1 项慢、最后自己报错；第 2 项马上失败。
        slow = {"turns": [{"result": {"skill": "implement"}, "sleep": 3}, {"error": True, "result": {}}]}
        self.home.setup({1: slow, 2: FAILS, 3: impl_writes({"sia/three.py": "Z = 1\n"})}, parallel=2)
        self.config(pause_after_failures=1)
        one, two = self.approve(2)
        self.serve()
        by_item = self.by_item()
        self.assertEqual(by_item[two]["status"], "failed")
        paused = self.home.events("dispatch_paused")
        self.assertEqual([(e["program"], e["gate"]) for e in paused], [("fake", "failures")])
        # 闸在第 2 项失败时关上，正在做的第 1 项没被打断：之后照常调用，按它自己的结果收尾。
        ev = self.home.events()
        closed_at = ev.index(paused[0])
        self.assertTrue(any(e["event"] == "call_started" and e["attempt"] == by_item[one]["id"]
                            for e in ev[closed_at:]))
        self.assertEqual(by_item[one]["status"], "failed")
        self.assertIn("报错", by_item[one]["reason"])
        # 关着时：新批准的不派，`sia status` 说清楚哪道闸、依据的数字、怎样恢复。
        three = self.home.file_and_approve(title="第三项", body="验收条件：第三项。")
        self.serve()
        self.assertEqual(len(self.home.attempts()), 2)
        status = self.home.sia("status").stdout
        self.assertIn("SIA 暂停给 假 Claude 派新活", status)
        self.assertIn(f"最近 1 次 Run（第 {by_item[one]['number']} 次）全都没做成", status)
        self.assertIn("sia unpause", status)
        # 决定方恢复：从现在起重新数，接着派。
        r = self.home.sia("unpause")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("恢复派活了", r.stdout)
        self.serve()
        self.assertEqual(self.by_item()[three]["status"], "succeeded")
        self.assertNotIn("暂停给", self.home.sia("status").stdout)

    def test_successes_and_abandoned_runs_break_or_skip_the_count(self):
        from kernel import gates
        self.home.setup({1: FAILS, 2: impl_writes({"sia/ok.py": "X = 1\n"}), 3: FAILS}, parallel=2)
        self.config(pause_after_failures=2)
        self.approve(1)
        self.serve()
        self.home.file_and_approve(title="做得成的", body="验收条件：做得成。")
        self.serve()
        self.home.file_and_approve(title="又一个失败", body="验收条件：会失败。")
        self.serve()
        statuses = [a["status"] for a in self.home.attempts()]
        self.assertEqual(statuses, ["failed", "succeeded", "failed"])
        k = self.kernel()
        self.assertEqual(gates.failure_streak(k, 2), {})  # 中间换上过一次：不算连续

    def test_one_program_paused_leaves_the_other_working(self):
        self.home.setup({1: FAILS, 2: impl_writes({"sia/two.py": "Y = 1\n"})}, parallel=2)
        self.config(pause_after_failures=1)
        self.two_programs()
        self.approve(1)
        self.serve()
        self.assertEqual(self.home.attempts()[0]["status"], "failed")
        self.assertEqual(self.home.attempts()[0]["programs"]["implementer"], "fake")
        self.home.file_and_approve(title="第二项", body="验收条件：第二项。")
        self.serve()
        second = self.home.attempts()[1]
        self.assertEqual(second["status"], "succeeded", second["reason"])
        self.assertEqual(second["programs"]["implementer"], "fake-codex")  # 只给没被挡的那一家派

    def kernel(self):
        from kernel.supervisor import Kernel
        return Kernel(str(self.home.path))


class OneAtATime(Case):
    def test_serial_serve_stops_after_the_streak_too(self):
        self.home.setup({1: FAILS, 2: FAILS, 3: impl_writes({"sia/z.py": "Z = 1\n"})}, parallel=None)
        self.config(pause_after_failures=2)
        self.approve(3)
        r = self.home.sia("serve", timeout=300)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("最近 2 次 Run", r.stdout)
        self.assertEqual(len(self.home.attempts()), 2)


class QuotaHit(Case):
    def test_a_quota_hit_pauses_that_program_and_everything_resumes_by_itself(self):
        # 重置时间留足：两次 serve 加上中间的核对要在它之前做完。机器挤时 5 秒不够（全量里出现过）。
        resets = int(time.time() + 20)
        impl = impl_writes({"sia/x.py": "X = 1\n"})
        impl["turns"][0].update(quota=True, plan={"windows": {"five_hour": 100}, "resets_at": resets,
                                                  "status": "rejected"})
        self.home.setup({1: impl, 2: impl_writes({"sia/y.py": "Y = 1\n"})}, parallel=2)
        one = self.approve(1)[0]
        self.serve(expect=3)
        a = self.home.attempts()[0]
        self.assertEqual((a["status"], a["stop_kind"]), ("stopped", "plan"))  # 叫停，不是失败
        self.assertTrue(json.loads((self.home.kernel / "state" / "items.json").read_text())[str(one)]["approved"])
        two = self.home.file_and_approve(title="第二项", body="验收条件：第二项。")
        self.serve(expect=3)
        self.assertEqual(len(self.home.attempts()), 1)  # 撞限的这一家不派新活
        self.assertEqual([e["gate"] for e in self.home.events("dispatch_paused")], ["quota"])
        self.assertIn("报套餐额度用完了", self.home.sia("status").stdout)
        time.sleep(max(0.0, resets - time.time()) + 0.5)
        self.serve()
        by_item = self.by_item()
        self.assertEqual(by_item[one]["status"], "succeeded", by_item[one]["reason"])
        self.assertEqual(by_item[one]["resumes"], 1)
        self.assertEqual(by_item[two]["status"], "succeeded", by_item[two]["reason"])


class GitHubWritesCatchUp(Case):
    """正式运行 a-0111：换上之后关单时 GitHub 抖了一下（graphql: EOF），#262 一直开着，要人手工补关。"""

    def test_a_brief_hiccup_is_retried_and_a_longer_outage_is_caught_up_later(self):
        self.home.setup({1: impl_writes({"sia/x.py": "X = 1\n"}), 2: impl_writes({"sia/y.py": "Y = 1\n"})}, parallel=2)
        one = self.approve(1)[0]
        self.home.gh.fail_next("close", 2)  # 抖两下：重试就过去了
        self.serve()
        self.assertEqual(self.home.gh.get_issue(one)["state"], "closed")
        self.assertEqual(len([c for c in self.home.gh.get_issue(one)["comments"] if "SIA 完成了这一项" in c]), 1)
        # 一直关不掉：记进待补做清单，status 里看得到；GitHub 好了，派活进程下一轮自己补关。
        two = self.home.file_and_approve(title="第二项", body="验收条件：第二项。")
        self.home.gh.fail_next("close", -1)
        self.serve()
        self.assertEqual(self.home.gh.get_issue(two)["state"], "open")
        self.assertIn("GitHub 上还有 1 件收尾没补成", self.home.sia("status").stdout)
        self.home.gh.fail_next("close", 0)
        self.serve()
        self.assertEqual(self.home.gh.get_issue(two)["state"], "closed")
        self.assertTrue(self.home.events("github_todo_done"))
        self.assertNotIn("收尾没补成", self.home.sia("status").stdout)


if __name__ == "__main__":
    unittest.main()
