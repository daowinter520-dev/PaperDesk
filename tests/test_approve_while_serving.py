"""SIA 运行期间批准新工作项、空工位自动补上；取工作项时 GitHub 临时连不上（任务单 #39）。

只用假智能体和假 GitHub。假 GitHub 的 "fail" 让接下来几次读操作像网络抖动一样失败。

一条命令重跑：python3 -m unittest tests.test_approve_while_serving -v
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import unittest

from tests.test_parallel import Case, Home, impl_writes, t


def plain(r) -> str:
    return r.stdout + r.stderr


class ApproveWhileServing(Case):
    def _approve_second_while_first_runs(self, parallel):
        self.home.setup({1: impl_writes({"sia/one.py": "A = 1\n"}, sleep=3),
                         2: impl_writes({"sia/two.py": "B = 2\n"})}, parallel=parallel)
        self.approve(1)
        proc = self.home.background("serve", "--until-idle")
        self.addCleanup(proc.kill)
        self.home.wait_for(lambda: any(a["status"] == "running" for a in self.home.attempts()))
        n = self.home.gh.create_issue("工作项 2", "验收条件：第 2 项。")
        r = self.home.sia("approve", str(n))
        self.assertEqual(r.returncode, 0, plain(r))
        self.assertIn(f"#{n} 已批准并锁定", r.stdout)
        out, err = proc.communicate(timeout=300)
        self.assertEqual(proc.returncode, 0, out + err)
        self.assertNotIn("Traceback", out + err)
        self.assertIn("#1", out)
        self.assertIn(f"#{n}", out)
        files = self.home.running_files()
        self.assertEqual(files["sia/one.py"], "A = 1\n")
        self.assertEqual(files["sia/two.py"], "B = 2\n")
        return {a["item"]["number"]: a["id"] for a in self.home.attempts()}

    def test_parallel_free_slot_is_filled_by_an_item_approved_while_serving(self):
        ids = self._approve_second_while_first_runs(parallel=2)
        started = {e["attempt"]: t(e) for e in self.home.events("attempt_started")}
        ended = {e["attempt"]: t(e) for e in self.home.events("attempt_ended")}
        # 第二项在第一项还没做完时就开工了：空着的工位当场补上，没有等整轮结束。
        self.assertLess(started[ids[2]], ended[ids[1]])

    def test_sequential_serve_also_picks_up_an_item_approved_while_serving(self):
        ids = self._approve_second_while_first_runs(parallel=None)
        started = {e["attempt"]: t(e) for e in self.home.events("attempt_started")}
        ended = {e["attempt"]: t(e) for e in self.home.events("attempt_ended")}
        self.assertLessEqual(ended[ids[1]], started[ids[2]])  # 并行数 1：一次一项，同一轮里接着做
        self.assertEqual(len(self.home.events("serve_started")), 1)


class ResidentQueue(Case):
    """并行时 serve 像任务队列一样常驻：队列空了也不退出，等新的批准；`sia stop` 让它停下。"""

    def test_idle_serve_waits_for_new_approvals_and_stops_on_request(self):
        self.home.setup({1: impl_writes({"sia/one.py": "A = 1\n"}), 2: impl_writes({"sia/two.py": "B = 2\n"})},
                        parallel=2)
        self.approve(1)
        proc = self.home.background("serve")
        self.addCleanup(proc.kill)
        self.home.wait_for(lambda: self.home.events("idle_waiting"))
        time.sleep(2)
        self.assertIsNone(proc.poll(), "队列空了，serve 不该退出")
        self.assertEqual(len(self.home.events("idle_waiting")), 1)  # 空闲只报告一次，不重复刷
        status = self.home.sia("status").stdout
        self.assertIn("工位：0 个在忙，共 2 个。队列里没有排着的工作项。", status)

        self.approve(1)  # 空闲时批准：马上接走
        self.home.wait_for(lambda: len(self.home.events("idle_waiting")) == 2)
        self.assertEqual([a["status"] for a in self.home.attempts()], ["succeeded"] * 2)
        self.assertEqual(self.home.running_files()["sia/two.py"], "B = 2\n")

        r = self.home.sia("stop")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out, err = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0, out + err)
        self.assertNotIn("Traceback", out + err)
        self.assertIn("已叫停", out)
        self.assertFalse((self.home.kernel / "state" / "stop").exists())

    def test_status_shows_busy_slots_and_the_queue(self):
        self.home.setup({n: impl_writes({f"sia/s{n}.py": "X = 1\n"}, sleep=60) for n in (1, 2, 3)}, parallel=2)
        numbers = self.approve(3)
        proc = self.home.background("serve")
        self.addCleanup(proc.kill)
        self.home.wait_for(lambda: len([a for a in self.home.attempts() if a["status"] == "running"]) == 2)
        status = self.home.sia("status").stdout
        self.assertIn(f"工位：2 个在忙，共 2 个。排队等工位的已批准工作项 1 项：#{numbers[2]}。", status)
        self.assertEqual(self.home.sia("stop").returncode, 0)
        proc.communicate(timeout=60)

    def test_sequential_serve_still_stops_when_nothing_is_left(self):
        self.home.setup({1: impl_writes({"sia/one.py": "A = 1\n"})}, parallel=None)
        self.approve(1)
        r = self.home.sia("serve", timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("这一轮完成：#1", r.stdout)
        self.assertNotIn("工位", self.home.sia("status").stdout)


class DispatcherRestart(Case):
    def test_restarted_serve_takes_over_running_slots_and_fills_free_ones(self):
        # 正式运行里遇到过：派活进程因 GitHub 的 EOF 退出，留下仍在跑的工位；重启 serve 不能被它们挡住（#39）。
        self.home.setup({1: impl_writes({"sia/one.py": "A = 1\n"}, sleep=6),
                         2: impl_writes({"sia/two.py": "B = 2\n"})}, parallel=2)
        self.approve(1)
        first = self.home.background("serve")
        self.addCleanup(first.kill)
        self.home.wait_for(lambda: self.home.events("call_started"))
        first.kill()  # 只杀派活进程；它派出去的总控进程照常在跑
        first.wait()
        self.approve(1)
        r = self.serve()
        self.assertEqual(self.home.events("workers_adopted")[0]["attempts"], [self.home.attempts()[0]["id"]])
        self.assertEqual([a["status"] for a in self.home.attempts()], ["succeeded"] * 2)
        ids = {a["item"]["number"]: a["id"] for a in self.home.attempts()}
        started = {e["attempt"]: t(e) for e in self.home.events("attempt_started")}
        ended = {e["attempt"]: t(e) for e in self.home.events("attempt_ended")}
        self.assertLess(started[ids[2]], ended[ids[1]])  # 没等接管下来的那一项做完，空工位就补上了
        files = self.home.running_files()
        self.assertEqual((files["sia/one.py"], files["sia/two.py"]), ("A = 1\n", "B = 2\n"))


class LandingInLine(Case):
    """做完审查的尝试排队走"合并 → 候选检查 → 防砖化检查 → 换上"，一次一个（#39 补充）。"""

    def slow_self_check(self, seconds: float) -> None:
        cfg_file = self.home.kernel / "config.json"
        cfg = json.loads(cfg_file.read_text())
        cfg["agent"]["behaviors"]["implementer"]["turns"][0]["sleep"] = seconds
        cfg_file.write_text(json.dumps(cfg, ensure_ascii=False))

    def test_stop_reaches_attempts_waiting_in_line_and_resume_lands_them(self):
        self.home.setup({n: impl_writes({f"sia/s{n}.py": f"X = {n}\n"}) for n in (1, 2)}, parallel=2)
        self.slow_self_check(5)
        self.approve(2)
        proc = self.home.background("serve", "--until-idle")
        self.addCleanup(proc.kill)
        self.home.wait_for(lambda: self.home.events("landing_queued"))
        self.assertIn("排队等换版本", self.home.sia("status").stdout)
        queued = self.home.events("landing_queued")[0]["attempt"]
        self.assertEqual(self.home.sia("stop").returncode, 0)
        out, err = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 3, out + err)
        statuses = {a["id"]: a["status"] for a in self.home.attempts()}
        self.assertEqual(statuses[queued], "stopped")
        self.assertFalse(self.home.events("self_check_started") and any(
            e["attempt"] == queued for e in self.home.events("self_check_started")))  # 排队时还没开始检查
        self.assertFalse((self.home.kernel / "state" / "stop").exists())

        self.slow_self_check(0)
        r = self.home.sia("resume", timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([a["status"] for a in self.home.attempts()], ["succeeded"] * 2)
        files = self.home.running_files()
        self.assertEqual((files["sia/s1.py"], files["sia/s2.py"]), ("X = 1\n", "X = 2\n"))
        self.assertEqual(len([e for e in self.home.events("self_check_started") if e["attempt"] == queued]), 1)

    def test_a_holder_that_died_does_not_block_the_line(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        self.home.setup({1: impl_writes({"sia/one.py": "A = 1\n"})}, parallel=2)
        line = self.home.kernel / "state" / "landing.json"
        line.parent.mkdir(parents=True, exist_ok=True)
        line.write_text(json.dumps([{"attempt": "a-9999", "pid": dead.pid}]))
        self.approve(1)
        r = self.serve()
        self.assertIn("这一轮完成：#1", r.stdout)
        self.assertEqual(json.loads(line.read_text()), [])


class GitHubBlips(Case):
    def test_two_failures_then_success_serve_finishes_normally(self):
        for parallel in (None, 2):
            with self.subTest(parallel=parallel):
                self.home = Home()
                self.addCleanup(self.home.cleanup)
                self.home.setup({1: impl_writes({"sia/one.py": "A = 1\n"})}, parallel=parallel)
                self.approve(1)
                self.home.gh.fail_next("list_issues", 2)
                r = self.serve(expect=0)
                self.assertIn("这一轮完成：#1", r.stdout)
                self.assertFalse(self.home.events("github_unavailable"))

    def test_github_down_stops_in_plain_words_without_traceback(self):
        for parallel in (None, 2):
            with self.subTest(parallel=parallel):
                self.home = Home()
                self.addCleanup(self.home.cleanup)
                self.home.setup({1: impl_writes({"sia/one.py": "A = 1\n"})}, parallel=parallel)
                self.approve(1)
                self.home.gh.fail_next("list_issues", -1)
                r = self.serve(expect=3)
                self.assertIn("GitHub 连不上，重试了几次都没成功", r.stdout)
                self.assertTrue(self.home.events("github_unavailable"))
                self.assertFalse(self.home.attempts())

    def test_parallel_dispatcher_keeps_running_slots_through_a_github_outage(self):
        self.home.setup({1: impl_writes({"sia/one.py": "A = 1\n"}, sleep=4),
                         2: impl_writes({"sia/two.py": "B = 2\n"})}, parallel=2)
        self.approve(1)
        proc = self.home.background("serve")
        self.addCleanup(proc.kill)
        self.home.wait_for(lambda: any(a["status"] == "running" for a in self.home.attempts()))
        self.home.gh.fail_next("list_issues", -1)
        n = self.home.gh.create_issue("工作项 2", "验收条件：第 2 项。")
        self.assertEqual(self.home.sia("approve", str(n)).returncode, 0)  # 批准让派活进程马上去取，撞上断网
        def said(what: str) -> int:
            return json.dumps(self.home.decision_log(), ensure_ascii=False).count(what)
        self.home.wait_for(lambda: said("GitHub 连不上"), 150)
        self.home.wait_for(lambda: self.home.events("github_unavailable") and not any(
            a["status"] == "running" for a in self.home.attempts()), 150)
        first = next(a for a in self.home.attempts() if a["item"]["number"] == 1)
        self.assertEqual(first["status"], "succeeded")  # 正在做的那一项照常做完、换上
        self.assertEqual(self.home.running_files()["sia/one.py"], "A = 1\n")
        # 常驻的派活进程不因为连不上就停下：没活在做了也接着试，只说一次；好了自己接着派。
        time.sleep(45)  # 至少再试一次
        self.assertIsNone(proc.poll(), "不该自己退出")
        self.assertEqual((said("GitHub 连不上"), said("队列空了")), (1, 0))
        self.home.gh.fail_next("list_issues", 0)
        self.home.wait_for(lambda: [a["status"] for a in self.home.attempts()] == ["succeeded"] * 2, 120)
        self.assertEqual((said("GitHub 又连上了"), len(self.home.events("github_unavailable"))), (1, 1))
        self.home.sia("stop")
        out, err = proc.communicate(timeout=60)
        self.assertNotIn("Traceback", out + err)


if __name__ == "__main__":
    unittest.main()
