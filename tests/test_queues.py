"""项目自己的队列（ADR-0027 第 1c 步）：单提在项目自己的仓库，`sia approve front#3` 批准，和 SIA 的 #3 互不相干。

只用假智能体、假 GitHub（SIA 一份，每个项目一份，各编各的号）。没写 "queue": "own" 时和以前一样。
"""

import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from kernel import desks, github_channel, project_queues, projects, query, triage
from kernel.supervisor import Kernel
from tests import test_triage
from tests.test_orchestration import REPO
from tests.test_parallel import impl_writes, reviewer_note
from tests.test_seats import FAKE, FRONT, Case as SeatsCase

CLI = {"kind": "cli"}
QUEUE = "queue/someone/sia-front"  # 项目自己队列的记录放在哪
BEFORE = "ae19678"  # 上一版 Kernel（第 1c 步之前）


def writes(n: int, **more) -> dict:
    return impl_writes({f"sia/n{n}.py": f"X = {n}\n"}, **more)


class Case(SeatsCase):
    def own(self, implementers: dict, parallel: int | None = 2, start: int = 1, **more) -> None:
        """start：项目仓库里的单从几号编起。"""
        self.home.setup(implementers, parallel=parallel, **more)
        self.seed({"README.md": "前台\n", "app.txt": "旧的\n"})
        self.register()
        self.change(next=start, issues={}, prs={})
        r = self.home.sia("project", "queue", "front", "own")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def change(self, **values) -> None:
        f = self.project_gh().store
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({**self.project_gh()._load(), **values}))

    def front_item(self, title: str = "做首页", blocked_by=()) -> int:
        n = self.project_gh().create_issue(title, "验收条件：有 app.txt。", blocked_by=blocked_by)
        r = self.home.sia("approve", f"front#{n}")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("someone/sia-front", r.stdout)
        self.assertIn(title, r.stdout)
        return n

    def front_items(self) -> dict:
        f = self.home.kernel / "state" / "projects" / "front" / QUEUE / "items.json"
        return json.loads(f.read_text()) if f.exists() else {}

    def todo(self) -> list:
        f = self.home.kernel / "state" / "projects" / "front" / QUEUE / "github-todo.json"
        return json.loads(f.read_text()) if f.exists() else []

    def places(self) -> list:
        return [(desks.where(a), a["status"]) for a in self.home.attempts()]

    def wrong_places(self, numbers: set[int]) -> list[str]:
        """全部交付记录和状态文件里，旧 Kernel 会当成 SIA 编号去读、却放了项目编号的地方。"""
        found = []

        def look(at: str, x, key: str = "") -> None:
            if isinstance(x, dict):
                for name, v in x.items():
                    if name == "result":  # 实例自己写的原文，内核不照它认单
                        continue
                    bad = name in ("issue", "parent", "into") or (name == "number" and key == "item") \
                        or (name == "item" and not isinstance(v, dict)) or key == "issues"
                    if bad and isinstance(v, int) and v in numbers:
                        found.append(f"{at}：{key}.{name} = {v}")
                    look(at, v, name)
            elif isinstance(x, list):
                for v in x:
                    look(at, v, key)
        for f in [*(self.home.kernel / "state").rglob("*.json"), *(self.home.kernel / "channel").rglob("*.json")]:
            if f.name == "fake-github.json":
                continue
            look(str(f.relative_to(self.home.kernel)), json.loads(f.read_text()))
        for e in self.home.events():
            look(f"事件 {e['event']}", e)
        return found


class SameNumberTwoQueues(Case):
    def test_each_goes_to_its_own_repository(self):
        self.own({1: writes(1)})
        n = self.item("SIA 的一号")
        m = self.front_item("前台的一号")
        self.assertEqual((n, m), (1, 1))
        r = self.serve()
        self.assertEqual(sorted(self.places()), [(("front", 1), "succeeded"), (("sia", 1), "succeeded")])
        sia, front = self.home.gh.get_issue(1), self.project_gh().get_issue(1)
        self.assertEqual((sia["state"], front["state"]), ("closed", "closed"))
        self.assertEqual((len(sia["comments"]), len(front["comments"])), (1, 1), "各关各的，各留一次言")
        self.assertIn("front#1", r.stdout)
        self.assertIn("sia/n1.py", self.files_on_main())
        a = next(a for a in self.home.attempts() if a.get("order"))
        self.assertIsNone(a["item"])
        self.assertIn("someone/sia-front#1", next(iter(self.project_gh()._load()["prs"].values()))["body"])
        self.assertEqual([(x.item, x.ref) for x in query.progress(self.home.path).runs],
                         [(1, ""), (None, "front#1")])

    def test_one_fails_the_other_is_untouched(self):
        from tests.test_gates import FAILS
        self.own({1: FAILS})
        self.front_item()
        n = self.home.gh.create_issue("SIA 的一号", "验收条件：做完。")
        self.serve()
        self.assertEqual(self.places(), [(("front", 1), "failed")])
        self.assertIn("sia-failed", self.project_gh().get_issue(1)["labels"])
        self.assertFalse(self.front_items()["1"]["approved"])
        self.assertEqual(self.home.gh.get_issue(n)["labels"], [])
        self.assertIn("front#1 没有做成", json.dumps(self.home.decision_log(), ensure_ascii=False))

    def test_a_bare_number_is_always_sias(self):
        self.own({})
        self.project_gh().create_issue("前台的", "…")
        r = self.home.sia("approve", "1")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.front_items(), {})
        for bad in ("front#x", "nobody#1", "front#", "#"):
            self.assertNotEqual(self.home.sia("approve", bad).returncode, 0, bad)
        self.home.gh.create_issue("SIA 的", "…")
        self.assertEqual(self.home.sia("approve", "1").returncode, 0)
        self.assertEqual(self.front_items(), {})
        self.assertEqual(self.home.sia("approve", "front:1").returncode, 0)
        self.assertTrue(self.front_items()["1"]["approved"])

    def test_one_at_a_time_works_through_both_queues(self):
        self.own({1: writes(1), 2: writes(2)}, parallel=None)
        self.front_item()
        self.item("SIA 的一号")
        self.serve()
        self.assertEqual(self.places(), [(("sia", 1), "succeeded"), (("front", 1), "succeeded")])

    def test_the_project_waits_for_its_own_seat(self):
        self.own({1: writes(1, sleep=2), 2: writes(2)})
        self.seats(FAKE, FRONT)
        self.front_item("甲"), self.front_item("乙"), self.item("SIA 的一号")
        self.serve()
        self.assertEqual([(desks.where(a), a["slot"]) for a in self.home.attempts()],
                         [(("sia", 1), 0), (("front", 1), 1), (("front", 2), 1)])

    def test_what_is_waiting_shows_in_the_status(self):
        self.own({})
        self.front_item()
        out = self.home.sia("status").stdout
        self.assertIn("front 的队列（someone/sia-front）：已批准、排着 1 项：front#1", out)
        self.assertIn("队列里没有排着的工作项", out)


class NumbersNeverLeak(Case):
    """旧 Kernel 会当成 SIA 编号去读的地方，永远不放项目的编号。"""

    def test_from_approval_to_closing_with_everything_in_between(self):
        # 前台的 77：提问、改单、提后续单并建议批准、收尾时关不上再补关。
        review = {"turns": [{"result": {"verdict": "pass", "report": "好"},
                             "write_files": {"change-note.md": "改了什么：完成工作项 #77。为什么：要。证据：过了。"}},
                            {"result": {"file_issue": {"title": "后续：改一处", "body": "验收：改好。"}}},
                            {"result": {"suggest_label": {"issue": 78, "label": "ready-for-agent", "note": "可以"}}},
                            {"result": {"done": True}}]}
        work = writes(77, ask="用哪个颜色？")
        work["turns"].insert(1, {"result": {"amend": {"body": "验收条件：改过的。", "reason": "说清楚"}}})
        self.own({77: work, 78: writes(78)}, reviewers={77: review, 78: reviewer_note(78)}, start=77, decision=CLI)
        self.assertEqual(self.front_item(), 77)
        for reply in (("answer", "1", "蓝色"), ("accept", "2", "行"), ("accept", "3", "做")):
            self.serve(expect=3)
            self.assertEqual(self.home.sia(*reply).returncode, 0)
            inbox = self.home.kernel / "channel" / "inbox.json"
            self.assertIn("front#7", inbox.read_text())
        self.project_gh().fail_next("close", -1)
        self.serve()
        self.assertEqual(self.places(), [(("front", 77), "succeeded"), (("front", 78), "succeeded")])
        self.assertEqual({x["ref"] for x in self.todo()}, {"front#77", "front#78"})
        self.assertEqual(self.wrong_places({77, 78}), [])
        self.project_gh().fail_next("close", 0)
        self.serve()
        self.assertEqual(self.todo(), [])
        self.assertEqual({i["state"] for i in self.project_gh().list_issues()}, {"closed"})
        self.assertEqual(self.wrong_places({77, 78}), [])
        self.assertEqual(self.project_gh().get_issue(78)["labels"], ["needs-triage", "ready-for-agent"],
                         "项目自己的仓库里不用再贴 project: 标签")
        self.assertEqual(self.home.gh.list_issues(), [], "一张都没提到 SIA 的仓库")

    def test_a_spec_and_its_tickets(self):
        spec = {"result": {"submit_spec": {"title": "规格", "body": "两件事。"}}}
        tickets = {"result": {"submit_tickets": {"parent": 78, "tickets": [
            {"key": "a", "title": "甲", "body": "验收：甲。"},
            {"key": "b", "title": "乙", "body": "验收：乙。", "blocked_by": ["a"]}]}}}
        feature = {"turns": [{"result": {"skill": "to-spec"}}, spec, {"result": {"skill": "to-tickets"}}, tickets,
                             {"result": {"done": "拆好了"}}]}
        self.own({77: feature, 79: writes(79), 80: writes(80)}, start=77)
        self.front_item()
        self.serve()
        self.assertEqual(self.places(), [(("front", n), "succeeded") for n in (77, 79, 80)])
        self.assertEqual(self.project_gh().get_issue(80)["blocked_by"], [79])
        self.assertEqual(self.wrong_places({77, 78, 79, 80}), [])

    def test_the_scan_itself_notices(self):
        self.own({1: writes(1)})
        self.item()
        self.serve()
        self.assertTrue(self.wrong_places({1}))


class TheRepositoryMustBePrivate(Case):
    def setUp(self) -> None:
        super().setUp()
        desks._private.clear()

    def test_a_public_one_is_not_opened_and_not_approved_into(self):
        self.own({})
        n = self.project_gh().create_issue("首页", "…")
        self.change(private=False)
        self.assertIn("公开仓库", self.home.sia("project", "queue", "front", "own").stdout)
        r = self.home.sia("approve", f"front#{n}")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("公开仓库", r.stdout + r.stderr)
        self.change(private=True)
        self.project_gh().fail_next("visibility", -1)
        r = self.home.sia("approve", f"front#{n}")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("查不出", r.stdout + r.stderr)
        self.assertEqual(self.front_items(), {})

    def test_going_public_half_way_nothing_is_written_until_it_is_private_again(self):
        review = {"turns": [{"result": {"verdict": "pass", "report": "好"},
                             "write_files": {"change-note.md": "改了什么：完成工作项 #1。为什么：要。证据：过了。"}},
                            {"result": {"suggest_label": {"issue": 1, "label": "needs-info", "note": "缺图"}}},
                            {"result": {"file_issue": {"title": "后续", "body": "验收：改好。"}}},
                            {"result": {"done": True}}]}
        self.own({1: writes(1)}, reviewers={1: review})
        self.front_item()
        before = self.project_gh().get_issue(1)
        self.change(private=False)
        self.serve()
        after = self.project_gh().get_issue(1)
        self.assertEqual((after["state"], after["comments"], after["labels"]),
                         ("open", before["comments"], before["labels"]))
        self.assertEqual(len(self.project_gh().list_issues()), 1, "后续单没有建")
        self.assertEqual([x["op"] for x in self.todo()], ["comment", "add_label", "close"])
        self.assertFalse(self.front_items()["1"]["approved"], "没关成的不会再派一遍")
        self.assertEqual(len(self.home.attempts()), 1)
        self.change(private=True)
        self.serve()
        after = self.project_gh().get_issue(1)
        self.assertEqual((after["state"], self.todo()), ("closed", []))
        self.assertIn("needs-info", after["labels"])

    def test_the_answer_is_only_used_for_a_minute(self):
        self.own({})
        d = desks.named(Kernel(self.home.path), "front")
        n = d.gh.create_issue("首页", "…")
        self.change(private=False)
        d.gh.comment(n, "还在一分钟里")
        with mock.patch("kernel.desks.time.monotonic", return_value=10 ** 9):
            with self.assertRaises(desks.NotPrivate):
                d.gh.comment(n, "过了一分钟")
        self.assertEqual(d.gh.get_issue(n)["comments"], ["还在一分钟里"])


class ProjectsInTrouble(Case):
    def test_its_repository_is_down_sia_goes_on(self):
        self.own({1: writes(1), 2: writes(2)})
        self.front_item()
        for op in ("list_issues", "get_issue"):
            self.project_gh().fail_next(op, -1)
        self.item("SIA 的一号"), self.item("SIA 的二号")
        self.serve()
        self.assertEqual(sorted(self.places()), [(("sia", 1), "succeeded"), (("sia", 2), "succeeded")])
        self.assertEqual([e.get("project") for e in self.home.events("github_unavailable")], ["front"])
        for op in ("list_issues", "get_issue"):
            self.project_gh().fail_next(op, 0)
        self.serve()
        self.assertIn((("front", 1), "succeeded"), self.places())

    def test_a_blocker_in_another_repository_is_not_dispatched(self):
        self.own({1: writes(1)})
        n = self.front_item()
        data = self.project_gh()._load()
        data["issues"][str(n)]["blocked_elsewhere"] = [5]
        self.change(**data)
        self.serve()
        self.assertEqual(self.home.attempts(), [])
        self.assertEqual([e["ref"] for e in self.home.events("order_not_dispatched")], ["front#1"])

    def test_real_github_says_where_a_blocker_is(self):
        gh = github_channel.GhGitHub("me/front", gh="/usr/bin/true", tell_elsewhere=True)
        raw = {"number": 3, "title": "t", "body": "b", "state": "OPEN"}

        def blocked(*nodes) -> list:
            return gh._issue({**raw, "blockedBy": {"nodes": list(nodes)}}).get("blocked_elsewhere", [])
        self.assertEqual(blocked({"number": 5, "url": "https://github.com/me/front/issues/5"}), [])
        self.assertEqual(blocked({"number": 5, "repository": {"nameWithOwner": "me/Front"}}), [])
        self.assertEqual(blocked({"number": 5, "url": "https://github.com/me/sia/issues/5"}), [5])
        self.assertEqual(blocked({"number": 5}), [5], "看不出在哪")

    def test_taken_off_the_register_the_run_still_settles_its_own_item(self):
        self.own({1: writes(1, ask="用哪个颜色？")}, decision=CLI)
        self.front_item()
        self.serve(expect=3)
        f = self.home.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg["projects"]["front"]["queue"] = "sia"
        f.write_text(json.dumps(cfg))
        self.home.sia("answer", "1", "蓝色")
        self.serve()
        self.assertEqual(self.places(), [(("front", 1), "succeeded")])
        self.assertEqual(self.project_gh().get_issue(1)["state"], "closed")

    def test_approvals_left_behind_are_listed_not_dispatched(self):
        self.own({1: writes(1)})
        self.front_item()
        self.home.sia("project", "queue", "front", "sia")
        self.serve()
        self.assertEqual(self.home.attempts(), [])
        self.assertIn("front#1", self.home.sia("status").stdout)
        self.home.sia("project", "queue", "front", "own")
        self.serve()
        self.assertEqual(self.places(), [(("front", 1), "succeeded")])


class Slow(Case):
    """项目仓库一直不回应、回应得乱七八糟：SIA 派活和心跳都不耽误。"""

    BOOT = ("import sys, time; sys.path.insert(0, sys.argv[1])\nfrom pathlib import Path\n"
            "from kernel import github_channel, parallel\nfrom kernel.supervisor import Kernel\n"
            "for op in ('list_issues', 'get_issue'):\n"
            "    def slow(self, *a, real=getattr(github_channel.FakeGitHub, op)):\n"
            "        if 'projects' in self.store.parts: time.sleep(600)\n"
            "        return real(self, *a)\n"
            "    setattr(github_channel.FakeGitHub, op, slow)\n"
            "print(parallel.serve(Kernel(sys.argv[2]), until_idle=False))")

    def test_nothing_comes_back_sia_goes_on_and_the_heart_beats(self):
        self.own({1: writes(1), 2: writes(2)})
        self.front_item()
        self.home.sia("project", "queue", "front", "own")
        todo = self.home.kernel / "state" / "projects" / "front" / QUEUE / "github-todo.json"
        todo.write_text(json.dumps([{"op": "close", "ref": "front#1", "attempt": None}] * 5))
        p = subprocess.Popen([sys.executable, "-c", self.BOOT, str(REPO), str(self.home.path)],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=REPO)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.communicate()))
        beat, oldest = self.home.kernel / "state" / "dispatcher-heartbeat", [0.0]

        self.home.wait_for(lambda: self.home.kernel.joinpath("records", "events.jsonl").exists()
                           and self.home.events("login_check_passed"))
        time.sleep(1)  # 已经在等项目仓库回话了，这时才来 SIA 的单
        self.item("SIA 的一号"), self.item("SIA 的二号")

        def both_done() -> bool:
            if beat.exists():
                oldest[0] = max(oldest[0], time.time() - beat.stat().st_mtime)
            return [at for at, st in sorted(self.places()) if st == "succeeded"] == [("sia", 1), ("sia", 2)]
        self.home.wait_for(both_done, 120)
        self.assertLess(oldest[0], 10)
        self.assertEqual(self.home.sia("stop").returncode, 0)
        self.assertNotIn("Traceback", p.communicate(timeout=30)[0])

    def test_rubbish_comes_back(self):
        for parallel in (2, None):
            with self.subTest(parallel=parallel):
                if parallel is None:
                    self.setUp()
                self.own({1: writes(1)}, parallel=parallel)
                self.front_item()
                todo = self.home.kernel / "state" / "projects" / "front" / QUEUE / "github-todo.json"
                todo.write_text(json.dumps([{"op": "close", "ref": "front#1", "attempt": None}]))
                self.project_gh().store.write_text("<html>")
                self.item("SIA 的一号")
                self.serve()
                self.assertEqual(self.places(), [(("sia", 1), "succeeded")])
                self.assertEqual([e.get("project") for e in self.home.events("github_unavailable")], ["front"])

    def test_a_queue_that_stays_down_is_said_once_and_so_is_its_return(self):
        self.own({})
        self.front_item()
        k = Kernel(self.home.path)
        d = desks.for_dispatch(k, "front", "someone/sia-front")
        self.project_gh().fail_next("list_issues", 4)

        def said(what: str) -> int:
            return json.dumps(self.home.decision_log(), ensure_ascii=False).count(what)
        self.assertEqual(project_queues.look(d), (None, False))
        self.assertEqual(said("看不了了"), 0, "断一下就好的不打扰")
        with mock.patch.object(project_queues, "TELL_AFTER_SECONDS", 0):
            for _ in range(3):
                project_queues.look(desks.for_dispatch(k, "front", "someone/sia-front"))
        self.assertEqual((said("看不了了"), len(self.home.events("github_unavailable"))), (1, 1))
        self.assertIn("front 的队列从", self.home.sia("status").stdout)
        self.assertTrue(project_queues.look(d)[1])
        self.assertEqual((said("又看得了"), len(self.home.events("project_queue_back"))), (1, 1))
        self.assertNotIn("front 的队列从", self.home.sia("status").stdout)

    def test_what_was_seen_is_checked_again_before_it_is_dispatched(self):
        self.own({})
        n = self.front_item()
        k = Kernel(self.home.path)
        q = project_queues.Queues(k)

        def seen(**more):
            q.refresh()
            q._found["front"] = (time.monotonic(), {"number": n, "title": "做首页", "body": "验收条件：有 app.txt。",
                                                    "repo": "someone/sia-front", **more})
            with mock.patch.object(q, "_start", return_value=False):
                return q.next([])
        self.assertEqual(seen()["number"], n)
        self.assertIsNone(seen(body="改过的"))
        q.refresh()
        q.desks["front"].items.set_approved(n, False)
        self.assertIsNone(seen())

    def test_a_config_broken_while_serving_does_not_lose_the_queue(self):
        self.own({1: writes(1)})
        f = self.home.kernel / "config.json"
        good = f.read_text()
        p = self.home.background("serve")
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.communicate()))
        self.home.wait_for(lambda: self.home.events("login_check_passed"))
        n = self.project_gh().create_issue("做首页", "验收条件：有 app.txt。")
        f.write_text("{坏的")
        self.home.wait_for(lambda: self.home.events("config_reload_failed"))
        desks.Desk(Kernel(self.home.path), name="front", repo="someone/sia-front").items.lock(
            n, "做首页", "验收条件：有 app.txt。", "批准", "front")
        desks.Desk(Kernel(self.home.path), name="front", repo="someone/sia-front").items.set_approved(n, True)
        self.home.wait_for(lambda: self.places() == [(("front", n), "succeeded")], 120)
        f.write_text(good)
        self.home.sia("stop")
        self.assertNotIn("Traceback", "".join(p.communicate(timeout=60)))


class MovingOver(Case):
    def edited(self, **front) -> None:
        """绕过 `sia project queue`，直接改配置。"""
        f = self.home.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg["projects"]["front"].update(front)
        f.write_text(json.dumps(cfg))

    def test_not_while_approved_ones_are_still_open_in_sias_repository(self):
        self.own({1: writes(1), 2: writes(2)})
        self.home.sia("project", "queue", "front", "sia")
        old = self.file_for()
        r = self.home.sia("project", "queue", "front", "own")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(f"已批准的 #{old}", r.stdout + r.stderr)
        self.assertFalse(projects.registered(Kernel(self.home.path))["front"].own_queue)
        self.home.gh.close(old, "挪到那边")
        self.assertEqual(self.home.sia("project", "queue", "front", "own").returncode, 0)
        n = self.home.gh.create_issue("又一张", "…", labels=("project:front",))
        r = self.home.sia("approve", str(n))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("someone/sia-front", r.stdout + r.stderr)

    def test_not_while_one_is_still_being_done(self):
        self.own({1: writes(1, ask="用哪个颜色？")}, decision=CLI)
        self.home.sia("project", "queue", "front", "sia")
        self.file_for()
        self.serve(expect=3)
        r = self.home.sia("project", "queue", "front", "own")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("第 1 次 Run（#1）", r.stdout + r.stderr)
        self.assertNotIn("已批准的", r.stdout + r.stderr, "同一张不说两遍")
        self.home.sia("abandon", "1")
        self.home.gh.close(1, "")
        self.assertEqual(self.home.sia("project", "queue", "front", "own").returncode, 0)

    def test_forced_over_by_hand_a_run_in_flight_files_its_followups_over_there(self):
        review = {"turns": [{"result": {"verdict": "pass", "report": "好"},
                             "write_files": {"change-note.md": "改了什么：完成工作项 #1。为什么：要。证据：过了。"}},
                            {"result": {"file_issue": {"title": "后续", "body": "验收：改好。"}}},
                            {"result": {"suggest_label": {"issue": 1, "label": "ready-for-agent", "note": "可以"}}},
                            {"result": {"done": True}}]}
        self.own({1: writes(1, ask="用哪个颜色？")}, reviewers={1: review}, decision=CLI, start=77)
        self.home.sia("project", "queue", "front", "sia")
        old = self.file_for()
        self.serve(expect=3)
        self.edited(queue="own")
        self.home.sia("answer", "1", "蓝色")
        self.serve()
        self.assertEqual(self.places(), [(("sia", old), "succeeded")])
        self.assertEqual(self.home.gh.get_issue(old)["state"], "closed")
        self.assertEqual([i["number"] for i in self.home.gh._load()["issues"].values()], [old])
        self.assertEqual(self.project_gh().get_issue(77)["labels"], ["needs-triage"])
        self.assertEqual(self.front_items()["77"], {"approved": False, "lock": None, "source": "a-0001"})
        self.assertEqual(self.wrong_places({77}), [])
        inbox = json.loads((self.home.kernel / "channel" / "inbox.json").read_text())["items"]
        self.assertEqual(len(inbox), 1, "批不了的不去问决定方")
        ops = [e for e in self.home.events("kernel_op") if e["op"] in ("file_issue", "suggest_label")]
        self.assertEqual([(e["op"], e["ok"]) for e in ops], [("file_issue", True), ("suggest_label", False)])

    def test_a_followup_filed_before_is_not_asked_about(self):
        from kernel import workflow_host
        self.own({})
        n = self.home.gh.create_issue("后续", "…", labels=("project:front",))
        k = Kernel(self.home.path)
        with mock.patch.object(workflow_host, "decision_maker", side_effect=AssertionError("问了决定方")):
            with self.assertRaisesRegex(workflow_host.OpError, "someone/sia-front"):
                workflow_host._op_suggest_label(k, {"id": "a-0001", "op_memo": {"done": {}}},
                                                {"issue": n, "label": "ready-for-agent"})
        self.assertEqual(self.home.gh.get_issue(n)["comments"], [])

    def test_pointing_the_project_at_another_repository_leaves_the_approvals_behind(self):
        self.own({1: writes(1)})
        self.front_item()
        self.edited(repo="someone/else")
        self.serve()
        self.assertEqual(self.home.attempts(), [])
        self.assertIn("front#1（someone/sia-front）", self.home.sia("status").stdout)
        self.edited(repo="Someone/SIA-front")
        self.serve()
        self.assertEqual(self.places(), [(("front", 1), "succeeded")])

    def test_registering_again_keeps_the_queue(self):
        self.own({})
        self.register(check="true")
        self.assertTrue(projects.registered(Kernel(self.home.path))["front"].own_queue)

    def test_sia_is_not_a_project_name(self):
        self.home.setup({}, parallel=2)
        self.assertNotEqual(self.home.sia("project", "add", "sia", "a/b", "--check", "x").returncode, 0)


class TriageOnlySuggests(Case):
    triage = test_triage.Case.triage

    def test_nothing_about_a_project_takes_effect_by_itself(self):
        review = test_triage.suggests_ready(1)
        self.own({1: writes(1)}, reviewers={1: review})
        self.triage("on", test_triage.answers())
        self.front_item()
        self.serve(expect=3)
        self.assertEqual(self.home.attempts()[0]["status"], "waiting")
        records = json.loads((self.home.kernel / "channel" / "triage.json").read_text())["items"]
        self.assertEqual([r.get("final") for r in records], [None])
        self.assertIn("由人决定", records[0]["human_only"])
        self.assertFalse(self.front_items().get("2", {}).get("approved", False))

    def test_a_question_too(self):
        with tempfile.TemporaryDirectory() as d:
            dm = triage.TriageDecisionMaker(Path(d), {"kind": "cli", "triage": "on"}, lambda *a: ("决定：行\n规则：规则 A\n理由：行", "### A. x", ""))
            from kernel.decision import Waiting
            with self.assertRaises(Waiting):
                dm.ask("用哪个？", "", "a-0001:work:1:question", attempt={"id": "a-0001", "order": {"desk": "front"}})
            self.assertEqual(dm.ask("用哪个？", "", "a-0002:work:1:question", attempt={"id": "a-0002"}), "行")


def old_kernel() -> Path | None:
    p = subprocess.run(["git", "-C", str(REPO), "archive", BEFORE], capture_output=True)
    if p.returncode != 0:
        return None
    d = Path(tempfile.mkdtemp(prefix="sia-old-kernel-"))
    with tarfile.open(fileobj=io.BytesIO(p.stdout)) as t:
        t.extractall(d, filter="tar")
    return d


class BackToTheKernelBefore(Case):
    """退回第 1c 步之前的 Kernel：不崩，SIA 的单一张没被动，项目的那个 Run 作废、没有合并。"""

    def setUp(self) -> None:
        super().setUp()
        self.old = old_kernel()
        if self.old is None:
            self.skipTest(f"这里取不到上一版 Kernel（{BEFORE}）")
        self.addCleanup(shutil.rmtree, self.old, True)

    def back(self, parallel: int | None, *then: tuple) -> None:
        self.own({1: writes(1, ask="用哪个颜色？"), 2: writes(2)}, parallel=parallel, decision=CLI)
        m = self.front_item()
        self.serve(expect=3)
        n = self.home.gh.create_issue("SIA 的一号", "验收条件：做完。")  # 和那个停着的项目 Run 同号，还没批准
        self.assertEqual((m, n), (1, 1))
        waiting = self.front_item("第二张")
        self.home.sia("answer", "1", "蓝色")

        def old(*args: str) -> subprocess.CompletedProcess:
            r = subprocess.run([sys.executable, str(self.old / "bin" / "sia"), "--home", str(self.home.path), *args],
                               capture_output=True, text=True, timeout=300)
            self.assertNotIn("Traceback", r.stdout + r.stderr)
            return r
        old("status")
        before = self.home.gh.get_issue(1), self.items_of_sia()
        for args in then:
            old(*args)
        a = self.home.attempts()[0]
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertIn("ADR-0027 之后的 Kernel", a["reason"])
        self.assertEqual(before, (self.home.gh.get_issue(1), self.items_of_sia()), "SIA 的 #1 没被动")
        self.assertEqual(self.project_gh()._load()["prs"], {})
        self.assertNotIn("sia/n1.py", self.files_on_main())
        old("status")
        self.assertTrue(self.front_items()[str(waiting)]["approved"])
        # 换回来：SIA 的照做，项目那两张自己重派。
        self.assertEqual(self.home.sia("approve", "1").returncode, 0)
        for _ in range(4):
            self.home.sia("serve", "--until-idle", timeout=300)
            left = [i["number"] for i in json.loads((self.home.kernel / "channel" / "inbox.json").read_text())["items"]
                    if i["status"] == "open"]
            for number in left:
                self.home.sia("answer", str(number), "蓝色")
            if left and parallel is None:
                self.home.sia("resume", timeout=300)
        done = {at for at, st in self.places() if st == "succeeded"}
        self.assertEqual(done, {("sia", 1), ("front", 1), ("front", 2)})

    def items_of_sia(self) -> str | None:
        f = self.home.kernel / "state" / "items.json"
        return f.read_text() if f.exists() else None

    def test_in_parallel(self):
        self.back(2, ("resume", "1"), ("serve", "--until-idle"))

    def test_in_parallel_straight_to_serving(self):
        self.back(2, ("serve", "--until-idle"))

    def test_one_at_a_time(self):
        self.back(None, ("resume",), ("serve", "--until-idle"))


class ByTheRules(unittest.TestCase):
    def test_how_a_number_is_written(self):
        for text, want in (("541", ("sia", 541)), ("#541", ("sia", 541)), ("front#3", ("front", 3)),
                           ("front:3", ("front", 3))):
            self.assertEqual(desks.parse(text), want)
        for bad in ("", "front", "front#0", "Front#3", "front#3x", "-1", "front##3"):
            with self.assertRaises(ValueError):
                desks.parse(bad)

    def test_tagged_and_back(self):
        a = {"order": {"desk": "front", "number": 3}}
        for data in ({"issue": 3, "approved": True}, {"issues": {"x": 4, "y": 5}}, {"op": "submit_tickets", "parent": 3},
                     {"op": "amend", "issue": 3, "body": "…"}, {"issue": "胡写的"}, {}):
            self.assertEqual(desks.untag(a, desks.tag(a, data)), data)
            self.assertEqual(desks.tag({"item": {"number": 3}}, data), data)
        self.assertNotIn("issue", desks.tag(a, {"issue": 3}))

    def test_every_write_to_a_project_repository_goes_past_the_private_check(self):
        """GitHubChannel 上每一个会往单上写东西的操作，都在要先查私有的名单里。"""
        here = {name for name in vars(github_channel.GitHubChannel) if not name.startswith("_")}
        reads = {"get_issue", "list_issues", "visibility"}
        prs = {"git_remote", "open_pr", "find_pr", "get_pr", "edit_pr", "pr_comment", "merge_pr", "close_pr"}
        self.assertEqual(here - reads - prs, set(desks._PrivateOnly.WRITES))


if __name__ == "__main__":
    unittest.main()
