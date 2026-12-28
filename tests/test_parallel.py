"""一个 SIA 里同时进行多次尝试、排队换版本（任务单 #25；ADR-0016）。

只用假智能体和假 GitHub，不调用真实的 Claude Code，不花钱。测试缝与 tests/test_orchestration 相同：
在临时 SIA 主目录里运行 `sia` 命令（`sia serve` 由仓库里真实的种子编排方案推进），
看退出状态、报告、交付记录、版本库和假 GitHub。

一条命令重跑：python3 -m unittest tests.test_parallel -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from pathlib import Path

from kernel import limits, query, versions
from tests.test_orchestration import LIMITS, REPO, SELF_CHECK, SIA, Home as OrchHome

# 每个工作项一个动手方剧本：动手（可以慢一点，好让几次尝试在时间上重叠）→ 交审 → 收尾。


def impl_writes(files: dict, sleep: float = 0, ask: str | None = None) -> dict:
    first = {"result": {"skill": "implement", "args": "照工作项做"}, "sleep": sleep}
    if ask:
        first["ask"] = ask
    return {"turns": [first,
                      {"write_files": files, "commit": "实现", "result": {"handoff": "review"}, "sleep": sleep},
                      {"result": {"done": "做完了"}}]}


def reviewer_note(n: int, sleep: float = 0) -> dict:
    note = {"change-note.md": f"改了什么：完成工作项 #{n}。为什么：决定方要求。证据：测试通过。"}
    return {"turns": [{"result": {"verdict": "pass", "report": "好"}, "write_files": note, "sleep": sleep},
                      {"result": {"done": True}}]}


class Home(OrchHome):
    def setup(self, implementers: dict, reviewers: dict | None = None, parallel: int | None = 3,
              limits_: dict | None = None, decision: dict | None = None, code_dir: Path | None = None) -> None:
        """implementers / reviewers：{工作项编号: 剧本}。"""
        reviewers = reviewers or {n: reviewer_note(n) for n in implementers}
        cfg = {"limits": limits_ or LIMITS, "sia_code_dir": str(code_dir or REPO / "sia"),
               "agent": {"adapter": "fake", "behaviors": {
                   "implementer": {**SELF_CHECK["implementer"], "items": {str(n): b for n, b in implementers.items()}},
                   "reviewer": {**SELF_CHECK["reviewer"], "items": {str(n): b for n, b in reviewers.items()}}}},
               "github": {"kind": "fake"},
               "decision_maker": decision or {"kind": "fake"}}
        if parallel is not None:
            cfg["parallel_attempts"] = parallel
        self.kernel.mkdir(parents=True, exist_ok=True)
        (self.kernel / "config.json").write_text(json.dumps(cfg, ensure_ascii=False))

    def background(self, *args: str) -> subprocess.Popen:
        return subprocess.Popen([*SIA, "--home", str(self.path), *args], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def store(self) -> versions.VersionStore:
        return versions.VersionStore(self.kernel)

    def running_files(self) -> dict[str, str]:
        tree = self.store().tree(self.store().current())
        return {p.relative_to(tree).as_posix(): p.read_text() for p in tree.rglob("*.py")
                if "__pycache__" not in p.parts}

    def wait_for(self, check, timeout: float = 60) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.2)
        raise AssertionError("等了 60 秒也没等到")


def t(e: dict) -> datetime:
    return datetime.fromisoformat(e["time"])


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Home()
        self.addCleanup(self.home.cleanup)

    def approve(self, count: int) -> list[int]:
        return [self.home.file_and_approve(title=f"工作项 {i}", body=f"验收条件：第 {i} 项。") for i in range(count)]

    def serve(self, expect: int = 0) -> subprocess.CompletedProcess:
        r = self.home.sia("serve", "--until-idle", timeout=300)
        self.assertEqual(r.returncode, expect, r.stdout + r.stderr)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        return r


# ====================================================================== 四项互不相干的工作同时做（4 个工位）

class IndependentItems(Case):
    def test_four_items_overlap_in_time_and_all_land_in_the_running_version(self):
        self.home.setup({n: impl_writes({f"sia/feature{n}.py": f"N = {n}\n"}, sleep=1.5) for n in (1, 2, 3, 4)},
                       parallel=4)  # 正式运行的 SIA 配成 4 个工位
        self.approve(4)
        r = self.serve()
        self.assertIn("这一轮完成：#1、#2、#3、#4", r.stdout)

        ids = [a["id"] for a in self.home.attempts()]
        self.assertEqual(len(ids), 4)
        starts = [t(e) for e in self.home.events("attempt_started")]
        ends = [t(e) for e in self.home.events("attempt_ended")]
        self.assertLess(max(starts), min(ends), "四次尝试在时间上没有重叠")

        files = self.home.running_files()
        for n in (1, 2, 3, 4):
            self.assertEqual(files[f"sia/feature{n}.py"], f"N = {n}\n")
        self.assertEqual(self.home.store().numbers(), [1, 2, 3, 4, 5])
        for e in self.home.events("version_installed"):
            a = next(x for x in self.home.attempts() if x["id"] == e["attempt"])
            self.assertIn(f"完成工作项 #{a['item']['number']}", e["change_note"])
            self.assertIn(f"完成工作项 #{a['item']['number']}", self.home.store().meta(e["version"])["change_note"])
        # 后换上的几次是先合到当时的运行版本上、再检查的（#39 补充：排队走"合并 → 检查 → 换上"），
        # 所以每次尝试只做一遍防砖化检查，不会被先换上的一次次插队。
        rebased = {e["attempt"] for e in self.home.events("candidate_rebased")}
        self.assertTrue(rebased)
        for attempt in ids:
            self.assertEqual(len([e for e in self.home.events("self_check_started") if e["attempt"] == attempt]), 1)
        self.assertTrue(self.home.events("landing_queued"))
        self.assertTrue(all(i["state"] == "closed" for i in self.home.gh.list_issues()))

    def test_status_shows_how_many_attempts_run_and_where_each_is(self):
        self.home.setup({n: impl_writes({f"sia/f{n}.py": "X = 1\n"}, sleep=3) for n in (1, 2)}, parallel=2)
        self.approve(2)
        proc = self.home.background("serve", "--until-idle")
        self.addCleanup(proc.kill)
        self.home.wait_for(lambda: "同时在进行 2 次尝试" in self.home.sia("status").stdout)
        text = self.home.sia("status").stdout
        self.assertIn("第 1 次（干活）", text)
        self.assertIn("- 进行到：干活", text)
        proc.wait(timeout=300)
        events = self.home.events()
        self.assertTrue(all(e["attempt"] for e in events
                            if e["event"].startswith(("call_", "attempt_", "candidate_", "version_"))))


# ====================================================================== 两项改同一处

class SamePlace(Case):
    def test_both_changes_or_the_later_one_fails_with_a_reason_never_a_silent_loss(self):
        self.home.setup({1: impl_writes({"sia/shared.py": "WHO = 'one'\n"}, sleep=0.5),
                         2: impl_writes({"sia/shared.py": "WHO = 'two'\n"}, sleep=6)}, parallel=2)
        self.approve(2)
        self.serve()
        by_item = {a["item"]["number"]: a for a in self.home.attempts()}
        self.assertEqual(by_item[1]["status"], "succeeded")
        self.assertEqual(by_item[2]["status"], "failed")
        self.assertIn("盖掉别的尝试已经换上的改动", by_item[2]["reason"])
        self.assertIn("sia/shared.py", by_item[2]["reason"])
        self.assertEqual(self.home.running_files()["sia/shared.py"], "WHO = 'one'\n")
        # 合不上的先交回了动手方（新现场、内核的说明），不是直接放弃。
        conflict = self.home.events("merge_conflict")
        self.assertEqual([e["attempt"] for e in conflict], [by_item[2]["id"]])
        self.assertTrue((self.home.path / "work" / f"{by_item[2]['id']}-merge1" / "impl").is_dir())
        handed = [c for c in self.home.calls() if c["role"] == "implementer" and "合并冲突" in json.dumps(c, ensure_ascii=False)]
        self.assertTrue(handed)
        self.assertIn(2, [i["number"] for i in self.home.gh.list_issues() if "sia-failed" in i["labels"]])

    def test_changes_to_different_parts_of_one_file_are_merged(self):
        base = "".join(f"LINE_{i} = {i}\n" for i in range(12))
        one = base.replace("LINE_1 = 1", "LINE_1 = 'one'")
        two = base.replace("LINE_10 = 10", "LINE_10 = 'two'")
        self.home.setup({1: impl_writes({"sia/table.py": base}, sleep=0.3)}, parallel=1)
        self.approve(1)
        self.serve()  # 先让运行版本里有这个文件
        self.home.setup({2: impl_writes({"sia/table.py": one}, sleep=0.5),
                         3: impl_writes({"sia/table.py": two}, sleep=2)}, parallel=2)
        self.home.file_and_approve(title="二"), self.home.file_and_approve(title="三")
        self.serve()
        self.assertTrue(all(a["status"] == "succeeded" for a in self.home.attempts()))
        merged = self.home.running_files()["sia/table.py"]
        self.assertIn("LINE_1 = 'one'", merged)
        self.assertIn("LINE_10 = 'two'", merged)
        self.assertTrue(self.home.events("candidate_rebased"))


class MovedOthersLines(Case):
    """别的尝试换上的行在候选里不见了（多半是有意挪走或改写）：交回动手方、由把关方逐条确认（#39 补充）。"""

    def setup_moving(self, reviewer_confirms: bool) -> None:
        moved = {"sia/shared.py": "A = 2\n", "sia/moved.py": "B = 1\n"}
        # 第 2 项要在第 1 项换上之后才交：两项的时间差留足（机器挤时 2 秒不够，全量里出现过）。
        two = impl_writes({"sia/shared.py": "A = 2\n"}, sleep=8)
        two["when_prompt"] = {"合并冲突": impl_writes(moved), "别人的改动不见了": impl_writes(moved)}
        review = reviewer_note(2)
        if reviewer_confirms:
            confirm = reviewer_note(2)
            confirm["turns"][0]["write_files"] = {
                **confirm["turns"][0]["write_files"],
                "overwrite-check.md": "B = 1 挪到了 sia/moved.py，作用不变；A = 1 按本项要求有意改成 A = 2。"}
            review["when_prompt"] = {"别人的改动不见了": confirm}
        self.home.setup({1: impl_writes({"sia/shared.py": "A = 1\nB = 1\n"}, sleep=0.3), 2: two},
                        reviewers={1: reviewer_note(1), 2: review}, parallel=2)
        self.approve(2)

    def test_lines_moved_with_the_reviewers_confirmation_land(self):
        self.setup_moving(reviewer_confirms=True)
        self.serve()
        by_item = {a["item"]["number"]: a for a in self.home.attempts()}
        self.assertEqual((by_item[1]["status"], by_item[2]["status"]), ("succeeded", "succeeded"))
        files = self.home.running_files()
        self.assertEqual((files["sia/shared.py"], files["sia/moved.py"]), ("A = 2\n", "B = 1\n"))
        handed = self.home.events("overwrite_handed_back")
        self.assertEqual([e["attempt"] for e in handed], [by_item[2]["id"]])
        self.assertEqual(handed[0]["paths"], ["sia/shared.py"])
        self.assertTrue(self.home.events("overwrite_confirmed"))
        self.assertTrue(self.home.events("overwrite_accepted"))
        # 交回的说明里列出了不见了的行，动手方和把关方都看得到。
        for role in ("implementer", "reviewer"):
            calls = [c for c in self.home.calls() if c["role"] == role
                     and "别人的改动不见了" in json.dumps(c, ensure_ascii=False)]
            self.assertTrue(calls, role)
            self.assertIn("B = 1", json.dumps(calls[0], ensure_ascii=False))

    def test_without_the_reviewers_confirmation_nothing_of_others_is_lost(self):
        self.setup_moving(reviewer_confirms=False)
        self.serve()
        by_item = {a["item"]["number"]: a for a in self.home.attempts()}
        self.assertEqual((by_item[1]["status"], by_item[2]["status"]), ("succeeded", "failed"))
        self.assertIn("把关方也没有确认", by_item[2]["reason"])
        self.assertEqual(self.home.running_files()["sia/shared.py"], "A = 1\nB = 1\n")
        self.assertFalse(self.home.events("overwrite_accepted"))


# ====================================================================== 合并后检查不过

class MergedChecksFail(Case):
    def test_merged_tree_that_fails_its_checks_is_not_installed(self):
        test_absent = ("import importlib.util\nimport unittest\n\n\nclass Absent(unittest.TestCase):\n"
                       "    def test_flag_absent(self):\n"
                       "        self.assertIsNone(importlib.util.find_spec('sia.flag'))\n")
        self.home.setup({1: impl_writes({"sia/flag.py": "VALUE = 1\n"}, sleep=0.3),
                         2: impl_writes({"sia/tests/test_flag_absent.py": test_absent}, sleep=8)}, parallel=2)
        self.approve(2)
        self.serve()
        by_item = {a["item"]["number"]: a for a in self.home.attempts()}
        self.assertEqual(by_item[1]["status"], "succeeded")
        self.assertEqual(by_item[2]["status"], "failed")
        self.assertIn("运行版本保持不变", by_item[2]["reason"])
        installed = [e for e in self.home.events("version_installed")]
        self.assertEqual([e["attempt"] for e in installed], [by_item[1]["id"]])
        self.assertNotIn("sia/tests/test_flag_absent.py", self.home.running_files())
        rejected = [e for e in self.home.events("candidate_rejected") if e["attempt"] == by_item[2]["id"]]
        self.assertTrue(rejected)
        self.assertIn("test_flag_absent", rejected[-1]["reason"])
        # 合得上但合并后检查没过：先交回动手方（#39 补充）。动手方在新运行版本上交回来的还是没过，
        # 那就是它自己的改动不过检查（不再是合并造成的），按失败收尾。
        handed = [e for e in self.home.events("merged_checks_failed") if e["attempt"] == by_item[2]["id"]]
        self.assertEqual(len(handed), 1)

    def test_handed_back_attempt_adjusts_to_the_new_version_and_lands(self):
        test_absent = ("import importlib.util\nimport unittest\n\n\nclass Absent(unittest.TestCase):\n"
                       "    def test_flag_absent(self):\n"
                       "        self.assertIsNone(importlib.util.find_spec('sia.flag'))\n")
        test_present = test_absent.replace("assertIsNone", "assertIsNotNone")
        two = impl_writes({"sia/tests/test_flag_absent.py": test_absent}, sleep=8)  # 同上：等第 1 项换上
        two["when_prompt"] = {"合并后的检查没过": impl_writes({"sia/tests/test_flag_absent.py": test_present})}
        self.home.setup({1: impl_writes({"sia/flag.py": "VALUE = 1\n"}, sleep=0.3), 2: two}, parallel=2)
        self.approve(2)
        self.serve()
        by_item = {a["item"]["number"]: a for a in self.home.attempts()}
        self.assertEqual((by_item[1]["status"], by_item[2]["status"]), ("succeeded", "succeeded"))
        files = self.home.running_files()
        self.assertEqual(files["sia/flag.py"], "VALUE = 1\n")
        self.assertEqual(files["sia/tests/test_flag_absent.py"], test_present)
        self.assertEqual([e["attempt"] for e in self.home.events("merged_checks_failed")], [by_item[2]["id"]])
        handed = [c for c in self.home.calls() if c["role"] == "implementer"
                  and "合并后的检查没过" in json.dumps(c, ensure_ascii=False)]
        self.assertTrue(handed)
        self.assertIn("test_flag_absent", json.dumps(handed[0], ensure_ascii=False))  # 带上了没过的检查原文
        # GitHub 上（#28）：交回重做更新的是同一个 PR，两个 PR 都换上了、都合并了。
        prs = json.loads((self.home.kernel / "state" / "fake-github.json").read_text())["prs"].values()
        mine = [p for p in prs if p["head"] == f"sia/{by_item[2]['id']}"]
        self.assertEqual(len(mine), 1)
        self.assertEqual(sorted(p["state"] for p in prs), ["merged", "merged"])
        comments = "\n".join(mine[0]["comments"])
        for words in ("把关方的结论：通过", "交回动手方重做（第 1 次）", "候选版本更新了", "防砖化检查：通过"):
            self.assertIn(words, comments)
        self.assertIn(f"#{by_item[2]['item']['number']}", mine[0]["body"])


# ====================================================================== 底线 5：等决定方时别的照常做

class WaitingDoesNotBlockOthers(Case):
    def test_answer_while_others_run_resumes_the_attempt_that_asked(self):
        self.home.setup({1: impl_writes({"sia/asked.py": "A = 1\n"}, ask="要不要加注释？"),
                         2: impl_writes({"sia/slow.py": "B = 1\n"}, sleep=4)},
                        parallel=2, decision={"kind": "cli"})
        self.approve(2)
        proc = self.home.background("serve", "--until-idle")
        self.addCleanup(proc.kill)
        self.home.wait_for(lambda: "第 1 项" in self.home.sia("inbox").stdout)
        inbox = self.home.sia("inbox").stdout
        asker = next(a for a in self.home.attempts() if a["item"]["number"] == 1)
        self.assertIn(f"尝试 {asker['id']}", inbox)
        other = next(a for a in self.home.attempts() if a["item"]["number"] == 2)
        self.assertEqual(other["status"], "running")  # 一次在等，另一次照常在做
        r = self.home.sia("answer", "1", "不用")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out, err = proc.communicate(timeout=300)
        self.assertEqual(proc.returncode, 0, out + err)
        attempts = {a["item"]["number"]: a for a in self.home.attempts()}
        self.assertEqual(len(attempts), 2)  # 恢复的是原来那一次，不是新开一次
        self.assertEqual(attempts[1]["status"], "succeeded")
        self.assertEqual(attempts[1]["resumes"], 1)
        self.assertEqual(attempts[2]["resumes"], 0)
        self.assertEqual({e["attempt"] for e in self.home.events("attempt_resumed")}, {attempts[1]["id"]})
        answered = [c for c in self.home.calls() if c.get("answering")]
        self.assertTrue(answered and "不用" in answered[0]["session_prompts"][-1])
        files = self.home.running_files()
        self.assertIn("sia/asked.py", files)
        self.assertIn("sia/slow.py", files)


# ====================================================================== 底线 6：叫停一次停下全部

class StopAll(Case):
    def test_one_stop_stops_every_attempt_and_resume_carries_all_of_them_on(self):
        slow = {n: impl_writes({f"sia/s{n}.py": "X = 1\n"}, sleep=60) for n in (1, 2, 3)}
        self.home.setup(slow)
        self.approve(3)
        proc = self.home.background("serve")
        self.addCleanup(proc.kill)
        self.home.wait_for(lambda: len([a for a in self.home.attempts() if a["status"] == "running"]) == 3
                           and len(self.home.events("call_started")) >= 3)
        started = time.monotonic()
        r = self.home.sia("stop")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out, err = proc.communicate(timeout=60)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(proc.returncode, 3, out + err)
        self.assertIn("已叫停", out)
        self.assertEqual([a["status"] for a in self.home.attempts()], ["stopped"] * 3)
        self.assertFalse((self.home.kernel / "state" / "stop").exists())

        self.home.setup({n: impl_writes({f"sia/s{n}.py": "X = 1\n"}) for n in (1, 2, 3)})  # 这回不慢了
        r = self.home.sia("resume", timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([a["status"] for a in self.home.attempts()], ["succeeded"] * 3)
        self.assertEqual([a["resumes"] for a in self.home.attempts()], [1, 1, 1])
        self.assertEqual(len(self.home.attempts()), 3)

    def test_abandon_asks_which_one_when_several_are_paused(self):
        self.home.setup({n: impl_writes({f"sia/s{n}.py": "X = 1\n"}, sleep=60) for n in (1, 2)}, parallel=2)
        self.approve(2)
        proc = self.home.background("serve")
        self.addCleanup(proc.kill)
        self.home.wait_for(lambda: len(self.home.events("call_started")) >= 2)
        self.home.sia("stop")
        proc.communicate(timeout=60)
        r = self.home.sia("abandon")
        self.assertEqual(r.returncode, 2)
        self.assertIn("sia abandon 1", r.stdout)
        r = self.home.sia("abandon", "2")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([a["status"] for a in self.home.attempts()], ["stopped", "abandoned"])


# ====================================================================== 底线 8：并行数由配置决定，默认 1

class ParallelCount(Case):
    def test_without_the_setting_items_are_done_one_after_another(self):
        self.home.setup({n: impl_writes({f"sia/f{n}.py": "X = 1\n"}, sleep=0.5) for n in (1, 2)}, parallel=None)
        self.approve(2)
        self.serve()
        started, ended = self.home.events("attempt_started"), self.home.events("attempt_ended")
        self.assertLessEqual(t(ended[0]), t(started[1]))
        self.assertEqual(self.home.events("worker_started"), [])  # 没走并行的派活
        self.assertEqual(limits.load(self.home.kernel / "config.json").parallel_attempts, 1)

    def test_a_wrong_parallel_count_is_refused_plainly(self):
        for bad in (0, -1, "2", 1.5, True):
            with self.subTest(bad=bad):
                self.home.setup({1: impl_writes({})}, parallel=bad)
                r = self.home.sia("serve")
                self.assertEqual(r.returncode, 2)
                self.assertIn("parallel_attempts", r.stdout)
                self.assertNotIn("Traceback", r.stdout + r.stderr)


# ====================================================================== 底线 9、10：正式启动时的种子与旧内核的主目录

def extract_tag(dest: Path, *paths: str) -> Path:
    data = subprocess.run(["git", "-C", str(REPO), "archive", "seed-launch-1", *paths], capture_output=True,
                          check=True).stdout
    with tarfile.open(fileobj=BytesIO(data)) as tar:
        tar.extractall(dest, filter="data")
    return dest


class LaunchedSeedAndOldHomes(Case):
    def setUp(self) -> None:
        super().setUp()
        self.old = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-launch-1-")))
        self.addCleanup(shutil.rmtree, self.old, ignore_errors=True)
        extract_tag(self.old)

    def test_the_launched_seed_runs_unchanged_in_parallel(self):
        self.home.setup({n: impl_writes({f"sia/f{n}.py": f"N = {n}\n"}, sleep=1) for n in (1, 2)},
                        parallel=2, code_dir=self.old / "sia")
        self.approve(2)
        self.serve()
        self.assertEqual([a["status"] for a in self.home.attempts()], ["succeeded"] * 2)
        seed = self.home.store().tree(1) / "sia" / "workflow.py"
        self.assertEqual(seed.read_bytes(), (self.old / "sia" / "workflow.py").read_bytes())
        self.assertEqual({"sia/f1.py", "sia/f2.py"} - set(self.home.running_files()), set())

    def test_a_home_left_by_the_launched_kernel_keeps_working(self):
        self.home.setup({1: impl_writes({"sia/old.py": "OLD = 1\n"})}, parallel=None, code_dir=self.old / "sia")
        self.approve(1)
        old_sia = [sys.executable, str(self.old / "bin" / "sia"), "--home", str(self.home.path)]
        r = subprocess.run([*old_sia, "serve"], capture_output=True, text=True, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.home.store().current(), 2)

        r = self.home.sia("status")
        self.assertEqual(r.returncode, 0)
        self.assertIn("第 1 次尝试", r.stdout)
        self.home.setup({n: impl_writes({f"sia/new{n}.py": "NEW = 1\n"}, sleep=1) for n in (2, 3)},
                        parallel=2, code_dir=self.old / "sia")
        self.home.file_and_approve(title="二"), self.home.file_and_approve(title="三")
        self.serve()
        self.assertEqual([a["status"] for a in self.home.attempts()], ["succeeded"] * 3)
        self.assertEqual([v.version for v in query.versions(self.home.path)], [1, 2, 3, 4])
        self.assertEqual({"sia/old.py", "sia/new2.py", "sia/new3.py"} - set(self.home.running_files()), set())


if __name__ == "__main__":
    unittest.main()
