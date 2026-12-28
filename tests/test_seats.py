"""席位分给 Agency（ADR-0027 第 1b 步）：项目有自己的席位，派活进程定席位，一个席位同时只有一个 Run。

只用假智能体、假 GitHub。项目的单还提在 SIA 的仓库、用 project:<名字> 标签指过去。
没写 agency 时和以前一样，由 tests/test_replay.py 守着。
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from kernel import agents, projects, seats
from kernel.limits import ConfigError
from tests import test_picking, test_projects
from tests.test_orchestration import REPO
from tests.test_parallel import impl_writes

setUpModule = test_picking.setUpModule

FAKE = {"implementer": "fake", "reviewer": "fake"}
CODEX = {"implementer": "fake-codex", "reviewer": "fake-codex"}
FRONT = {**FAKE, "agency": "front"}

# 在自己的进程里跑 `sia serve`，好让测试在要紧的那一刻把派活进程杀掉、或把总控拖慢。
DISPATCHER = """
import os, sys
sys.path.insert(0, sys.argv[1])
from kernel import parallel, seats
from kernel.supervisor import Kernel
how, delay, seats.TAKEOVER_SECONDS = sys.argv[3], float(sys.argv[4]), float(sys.argv[5])
real = parallel._spawn
def spawn(k, attempt_id, action, token=None):
    if action != how.split("-")[0]:
        return real(k, attempt_id, action, token)
    if how.endswith("-before"):
        os._exit(9)                       # 席位写好了，总控还没起
    parallel.WORKER_BOOT = (f"import time; time.sleep({delay}); import sys; sys.path.insert(0, sys.argv[1]); "
                            f"from kernel import seats; seats.TAKEOVER_SECONDS = {seats.TAKEOVER_SECONDS}; "
                            + parallel.WORKER_BOOT)
    real(k, attempt_id, action, token)
    os._exit(9)                           # 总控起了、还没接手
if how != "none":
    parallel._spawn = spawn
print(parallel.serve(Kernel(sys.argv[2]), until_idle=False))
"""


def slow(files: dict, seconds: float = 3) -> dict:
    out = impl_writes(files)
    out["turns"][0]["sleep"] = seconds
    return out


class Case(test_projects.Case):
    def seats(self, *slots: dict, **more) -> None:
        f = self.home.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg["agent"]["slots"] = list(slots)
        cfg["parallel_attempts"] = len(slots)
        cfg.update(more)
        f.write_text(json.dumps(cfg, ensure_ascii=False))

    def item(self, title: str = "SIA 的活") -> int:
        return self.home.file_and_approve(title=title, body="验收条件：做完。")

    def runs(self) -> dict[int, dict]:
        return {a["item"]["number"]: a for a in self.home.attempts() if a.get("item")}

    def span(self, run: str) -> tuple[datetime, datetime]:
        at = {e["event"]: datetime.fromisoformat(e["time"]) for e in self.home.events() if e.get("attempt") == run
              and e["event"] in ("attempt_started", "attempt_ended")}
        return at["attempt_started"], at["attempt_ended"]

    def overlap(self, one: int, two: int) -> bool:
        (a, b), (c, d) = (self.span(self.runs()[n]["id"]) for n in (one, two))
        return a < d and c < b

    def front(self, implementers: dict, *slots: dict) -> None:
        self.home.setup(implementers, parallel=2)
        self.seed({"README.md": "前台\n", "app.txt": "旧的\n"})
        self.register()
        self.seats(*(slots or (FAKE, FRONT)))


class EachOnItsOwnSeat(Case):
    def test_a_project_waits_for_its_own_seat_and_sia_for_its_own(self):
        self.front({1: slow({"app.txt": "一\n"}), 2: impl_writes({"app.txt": "二\n"}),
                    3: slow({"sia/three.py": "X = 3\n"}), 4: impl_writes({"sia/four.py": "X = 4\n"})})
        one, two = self.file_for(title="首页"), self.file_for(title="列表页")
        three, four = self.item("SIA 甲"), self.item("SIA 乙")
        self.serve()
        runs = self.runs()
        self.assertEqual({n: (a["status"], a["slot"]) for n, a in runs.items()},
                         {one: ("succeeded", 1), two: ("succeeded", 1),
                          three: ("succeeded", 0), four: ("succeeded", 0)})
        self.assertTrue(self.overlap(one, three), "两边各做各的")
        self.assertFalse(self.overlap(one, two))
        self.assertFalse(self.overlap(three, four))
        self.assertEqual(runs[one]["programs"], FAKE, "程序里不混进 agency")
        self.assertIn("席位：SIA 1 个（没写 agency 或写了 sia 的；没分到席位的项目也用它）、front 1 个。", self.home.sia("status").stdout)

    def test_a_project_without_seats_uses_the_common_pool(self):
        self.front({1: impl_writes({"app.txt": "一\n"}), 2: impl_writes({"sia/two.py": "X = 2\n"})},
                   FAKE, {**FAKE, "agency": "nobody"})
        one, two = self.file_for(), self.item()
        self.serve()
        self.assertEqual({n: (a["status"], a["slot"]) for n, a in self.runs().items()},
                         {one: ("succeeded", 0), two: ("succeeded", 0)})
        self.assertIn("nobody 1 个（这个项目没有登记，空着）", self.home.sia("status").stdout)

    def test_a_run_stopped_half_way_comes_back_on_its_agencys_seat(self):
        self.front({1: impl_writes({"app.txt": "一\n"}, ask="用哪个颜色？"), 2: impl_writes({"list.txt": "二\n"})})
        f = self.home.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg["decision_maker"] = {"kind": "cli"}
        f.write_text(json.dumps(cfg, ensure_ascii=False))
        one, two = self.file_for(title="首页"), self.file_for(title="列表页")
        self.serve(expect=3)  # 第一张停在提问上，席位空出来给第二张
        self.assertEqual({n: a["status"] for n, a in self.runs().items()}, {one: "waiting", two: "succeeded"})
        self.assertEqual(self.home.sia("answer", "1", "蓝色").returncode, 0)
        self.serve()
        self.assertEqual((self.runs()[one]["status"], self.runs()[one]["slot"]), ("succeeded", 1))


class WhatIsDoneFirst(Case):
    def setUp(self) -> None:
        super().setUp()
        self.home.cleanup()
        self.home = test_picking.Home()
        self.addCleanup(self.home.cleanup)

    def picking(self, implementers: dict) -> None:
        self.home.setup_picking(test_picking.picker(), {"max_empty_rounds": 1}, implementers=implementers)
        self.seed({"README.md": "前台\n", "app.txt": "旧的\n"})
        self.register()
        self.seats(FAKE, FRONT)

    def test_sias_own_seat_picks_work_while_the_projects_queue_waits_for_the_projects_seat(self):
        self.picking({1: slow({"app.txt": "一\n"}, 8), 2: impl_writes({"app.txt": "二\n"})})
        one, two = self.file_for(title="首页"), self.file_for(title="列表页")
        self.serve()
        pick = self.home.picking_runs()
        self.assertEqual([a["slot"] for a in pick], [0])
        started = {e["attempt"]: e["time"] for e in self.home.events("attempt_started")}
        self.assertLess(started[pick[0]["id"]], started[self.runs()[two]["id"]], "第二张项目的单还排着时就选活了")
        self.assertEqual(self.runs()[one]["status"], "succeeded")

    def test_an_idle_project_seat_is_not_used_for_picking_and_sias_items_come_before_it(self):
        self.picking({1: slow({"sia/one.py": "X = 1\n"}), 2: impl_writes({"sia/two.py": "X = 2\n"})})
        one, two = self.item("SIA 甲"), self.item("SIA 乙")
        self.serve()
        order = [(a.get("kind"), (a["item"] or {}).get("number"), a["slot"]) for a in self.home.attempts()]
        self.assertEqual(order, [(None, one, 0), (None, two, 0), ("picking", None, 0)])

    def test_a_project_on_the_common_pool_comes_before_picking(self):
        self.picking({1: impl_writes({"app.txt": "一\n"}), 2: impl_writes({"sia/two.py": "X = 2\n"})})
        self.seats(FAKE, {**FAKE, "agency": "other"})
        one, two = self.file_for(), self.item()
        self.serve()
        self.assertEqual([(a.get("kind"), (a["item"] or {}).get("number")) for a in self.home.attempts()],
                         [("project", one), (None, two), ("picking", None)])


class GatesPerAgency(Case):
    def blocked(self, program: str) -> None:
        f = self.home.kernel / "state" / "programs.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({program: {"until": time.time() + 3600, "attempt": "a-0000"}}))

    def try_with(self, blocked: str) -> set[int]:
        self.front({1: impl_writes({"app.txt": "一\n"}), 2: impl_writes({"sia/two.py": "X = 2\n"})},
                   FAKE, {**CODEX, "agency": "front"})
        self.blocked(blocked)
        self.file_for(), self.item()
        self.serve()
        return set(self.runs())

    def test_the_projects_seat_gated_sia_goes_on(self):
        self.assertEqual(self.try_with("fake-codex"), {2})

    def test_sias_seat_gated_the_project_goes_on(self):
        self.assertEqual(self.try_with("fake"), {1})


class BadConfig(Case):
    def test_wrong_seats_are_refused_in_plain_words(self):
        self.home.setup({}, parallel=2)
        for slots, parallel, said in (([FAKE, FRONT], 3, "一个不多一个不少"), ([FRONT], 1, "一个不多一个不少"),
                                      ([FRONT, FRONT], 2, "至少要留一个给 SIA"), ([FAKE, {**FAKE, "agency": 3}], 2, "一串工位")):
            self.seats(*slots, parallel_attempts=parallel)
            r = self.home.sia("serve", "--until-idle")
            self.assertNotEqual(r.returncode, 0, slots)
            self.assertIn(said, r.stdout + r.stderr)

    def test_a_misspelt_key_or_a_name_no_project_can_have_is_refused(self):
        self.home.setup({}, parallel=2)
        for slot, said in (({**FAKE, "agancy": "front"}, "agancy"), ({**FAKE, "agency": "Front Desk"}, "Front Desk")):
            self.seats(FAKE, slot)
            r = self.home.sia("serve", "--until-idle")
            self.assertNotEqual(r.returncode, 0, slot)
            self.assertIn(said, r.stdout + r.stderr)

    def test_the_agency_name_is_not_taken_for_a_program(self):
        self.home.setup({}, parallel=2)
        self.seats(FAKE, FRONT)
        from kernel.supervisor import Kernel
        self.assertEqual(projects._programs(Kernel(self.home.path), {}), {"fake"})


class BrokenWhileServing(Case):
    """运行中把配置改坏：派活进程照改之前的接着派，说一声，不崩。"""

    def check(self, broken: str, slots: tuple = (FAKE, FRONT)) -> None:
        self.home.setup({n: impl_writes({f"sia/n{n}.py": f"X = {n}\n"}) for n in (1, 2)}, parallel=2)
        self.seats(*slots)
        f = self.home.kernel / "config.json"
        good = f.read_text()
        p = self.home.background("serve")
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.communicate()))
        self.home.wait_for(lambda: (self.home.kernel / "records" / "events.jsonl").exists()
                           and self.home.events("login_check_passed"))
        f.write_text(broken if broken.startswith("{{") else json.dumps({**json.loads(good), **json.loads(broken)}))
        self.home.wait_for(lambda: self.home.events("config_reload_failed"))
        if broken == "{{":  # 读都读不出来时 `sia approve` 自己就拒绝：只看派活进程活着、说清楚了
            time.sleep(3)
            self.assertIsNone(p.poll())
            self.assertIn("内核配置现在有错", self.home.sia("status").stdout)
            return
        one = self.item("改坏之后批准的")
        self.home.wait_for(lambda: self.runs().get(one, {}).get("status") == "succeeded", 90)
        self.assertIn("内核配置现在有错", self.home.sia("status").stdout)
        self.assertEqual(len(self.home.events("config_reload_failed")), 1)
        f.write_text(good)
        self.home.wait_for(lambda: self.home.events("config_reloaded"))
        two = self.item("改好之后批准的")
        self.home.wait_for(lambda: self.runs().get(two, {}).get("status") == "succeeded", 90)
        self.assertNotIn("内核配置现在有错", self.home.sia("status").stdout)
        self.home.sia("stop")
        out, err = p.communicate(timeout=60)
        self.assertNotIn("Traceback", out + err)
        self.assertFalse((self.home.kernel / "state" / "config-in-use.json").exists())

    def test_seats_that_do_not_add_up(self):
        self.check('{"parallel_attempts": 3}')

    def test_a_bad_number_with_no_seats_assigned(self):
        self.check('{"parallel_attempts": 0}', (FAKE, FAKE))

    def test_not_even_json(self):
        self.check("{{", (FAKE, FAKE))


class ARunStartedWhileItIsBroken(Case):
    def test_mending_the_config_does_not_stop_it_and_it_sees_later_changes(self):
        work = slow({"sia/n1.py": "X = 1\n"}, 5)
        work["turns"][0]["cost"] = 0.6
        self.home.setup({1: work}, parallel=2, limits_={"per_attempt_usd": 5.0, "per_attempt_minutes": 10})
        f = self.home.kernel / "config.json"
        good = json.loads(f.read_text())
        p = self.home.background("serve")
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.communicate()))
        self.home.wait_for(lambda: (self.home.kernel / "records" / "events.jsonl").exists()
                           and self.home.events("login_check_passed"))
        f.write_text(json.dumps({**good, "parallel_attempts": 0}))
        self.home.wait_for(lambda: self.home.events("config_reload_failed"))
        one = self.item()
        self.home.wait_for(lambda: self.home.events("call_started"))
        # 改好，同时把花费上限调低：在跑的 Run 不受"坏过"影响，也照样看得到新的上限
        f.write_text(json.dumps({**good, "limits": {**good["limits"], "per_attempt_usd": 0.5}}))
        self.home.wait_for(lambda: self.home.events("config_reloaded"))
        self.home.wait_for(lambda: self.runs()[one]["status"] != "running", 90)
        self.home.sia("stop")
        self.assertNotIn("Traceback", "".join(p.communicate(timeout=60)))
        a = self.runs()[one]
        self.assertEqual(a["status"], "limit_reached", a["reason"])

    def test_it_is_done_as_if_nothing_had_happened(self):
        self.home.setup({1: slow({"sia/n1.py": "X = 1\n"}, 5)}, parallel=2)
        f = self.home.kernel / "config.json"
        good = f.read_text()
        p = self.home.background("serve")
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.communicate()))
        self.home.wait_for(lambda: (self.home.kernel / "records" / "events.jsonl").exists()
                           and self.home.events("login_check_passed"))
        f.write_text(json.dumps({**json.loads(good), "parallel_attempts": 0}))
        self.home.wait_for(lambda: self.home.events("config_reload_failed"))
        one = self.item()
        self.home.wait_for(lambda: self.home.events("call_started"))
        f.write_text(good)
        self.home.wait_for(lambda: self.runs()[one]["status"] != "running", 90)
        self.home.wait_for(lambda: self.runs()[one].get("phase") == "done", 90)
        self.home.sia("stop")
        self.assertNotIn("Traceback", "".join(p.communicate(timeout=60)))
        a = self.runs()[one]
        self.assertEqual((a["status"], a["resumes"]), ("succeeded", 0), a["reason"])


class WhenNothingNewCanStart(Case):
    """真配置没问题、但从头起一个进程会起不来（例如 Codex 的登录没了），以及换 Kernel 碰上配置坏着。"""

    BOOT = ("import sys; sys.path.insert(0, sys.argv[1])\nfrom pathlib import Path\n"
            "from kernel import kernels, limits, parallel\nfrom kernel.supervisor import Kernel\n"
            "k = Kernel(sys.argv[2]); flag = k.kernel_dir / 'flag'\n{}\n"
            "print(parallel.serve(k, until_idle=False))")

    def dispatcher(self, patch: str) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c", self.BOOT.format(patch), str(REPO), str(self.home.path)],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=REPO)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.communicate()))
        self.home.wait_for(lambda: (self.home.kernel / "records" / "events.jsonl").exists()
                           and self.home.events("login_check_passed"))
        return p

    def stop(self, p: subprocess.Popen) -> None:
        self.assertIsNone(p.poll(), "派活进程不该自己退出")
        self.home.sia("stop")
        self.assertNotIn("Traceback", p.communicate(timeout=60)[0])

    def test_nothing_is_dispatched_until_it_is_mended(self):
        self.home.setup({1: impl_writes({"sia/n1.py": "X = 1\n"})}, parallel=2)
        p = self.dispatcher("from kernel import login_check\nlogin_check.RECHECK_SECONDS = 1\nreal = Kernel._config\n"
                            "def _config(self):\n    if flag.exists(): raise limits.ConfigError('Codex 登录没了')\n"
                            "    return real(self)\nKernel._config = _config")
        (self.home.kernel / "flag").write_text("")
        one = self.item()
        self.home.wait_for(lambda: "Codex 登录没了" in json.dumps(self.home.decision_log(), ensure_ascii=False))
        time.sleep(3)
        self.assertEqual(self.home.attempts(), [])
        said = json.dumps(self.home.decision_log(), ensure_ascii=False).count("Codex 登录没了")
        self.assertEqual(said, 1, "只说一次")
        (self.home.kernel / "flag").unlink()
        self.home.wait_for(lambda: self.runs().get(one, {}).get("phase") == "done", 90)
        self.stop(p)

    def test_a_worker_that_cannot_start_does_not_leave_its_run_running(self):
        self.home.setup({1: impl_writes({"sia/n1.py": "X = 1\n"})}, parallel=2)
        p = self.dispatcher("parallel.WORKER_BOOT = 'raise SystemExit(5)'")
        one = self.item()
        self.home.wait_for(lambda: self.runs().get(one, {}).get("status") == "stopped")
        self.assertIn("没能开始", self.runs()[one]["reason"])
        self.stop(p)

    def test_the_kernel_is_not_switched_while_the_config_is_broken(self):
        self.home.setup({}, parallel=2)
        p = self.dispatcher("def gone(k, target, why):\n    k.record.event('dispatcher_reexec', None, kernel=target.name)\n"
                            "    kernels.should_reexec = lambda k: None\n"
                            "kernels.reexec = gone\nkernels.should_reexec = lambda k: Path('k9') if flag.exists() else None")
        f = self.home.kernel / "config.json"
        good = f.read_text()
        f.write_text(json.dumps({**json.loads(good), "parallel_attempts": 0}))
        self.home.wait_for(lambda: self.home.events("config_reload_failed"))
        (self.home.kernel / "flag").write_text("")
        self.home.wait_for(lambda: self.home.events("kernel_switch_waiting"))
        time.sleep(1.5)
        self.assertEqual(len(self.home.events("kernel_switch_waiting")), 1)
        self.assertEqual(self.home.events("dispatcher_reexec"), [])
        self.assertIn("换 Kernel 也在等它改好", self.home.sia("status").stdout)
        f.write_text(good)
        self.home.wait_for(lambda: self.home.events("dispatcher_reexec"))
        self.stop(p)

    def test_the_guard_says_why_the_restarted_dispatcher_left_again(self):
        from guard import __main__ as guard
        p = guard.Paths(self.home.path)
        sia = p.store / "k1" / "bin" / "sia"
        sia.parent.mkdir(parents=True)
        sia.write_text("print('SIA 没有启动：内核配置写错了')\nraise SystemExit(2)\n")
        self.assertTrue(guard.apply_restart(p, "k1"))
        self.assertIn("内核配置写错了", guard.why_it_left(p))
        sia.write_text("import time; time.sleep(60)\n")
        self.addCleanup(lambda: (p.restarted.kill(), p.restarted.wait()))
        self.assertTrue(guard.apply_restart(p, "k1"))
        with mock.patch.object(guard, "START_WAIT_SECONDS", 1):
            self.assertEqual(guard.why_it_left(p), "")


class SwitchedOnWhileARunIsStarting(Case):
    def test_it_does_not_seat_itself_but_is_given_a_seat(self):
        self.home.setup({1: impl_writes({"app.txt": "一\n"})}, parallel=2)
        self.seed({"README.md": "前台\n", "app.txt": "旧的\n"})
        self.register()
        self.seats(FAKE, FAKE)
        one = self.file_for()
        code = ("import sys; sys.path.insert(0, sys.argv[1])\nfrom kernel import parallel\n"
                "from kernel.supervisor import Kernel\nreal, boot = parallel._spawn, parallel.WORKER_BOOT\n"
                "def spawn(k, i, action, *more):\n"
                "    parallel.WORKER_BOOT = ('import time; time.sleep(6); ' if action == 'start' else '') + boot\n"
                "    return real(k, i, action, *more)\n"
                "parallel._spawn = spawn\nprint(parallel.serve(Kernel(sys.argv[2]), until_idle=False))")
        p = subprocess.Popen([sys.executable, "-c", code, str(REPO), str(self.home.path)], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, cwd=REPO)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.communicate()))
        self.home.wait_for(lambda: self.runs() and self.home.events("worker_started"))
        self.seats(FAKE, FRONT)
        self.home.wait_for(lambda: self.runs()[one].get("phase") == "done"
                           or self.runs()[one]["status"] == "failed", 90)
        self.home.sia("stop")
        out = p.communicate(timeout=60)[0]
        self.assertNotIn("Traceback", out)
        a = self.runs()[one]
        self.assertEqual((a["status"], a["slot"]), ("succeeded", 1), a["reason"])
        self.assertTrue(a.get("seat_holder", {}).get("token"), "席位是派活进程给的，不是它自己坐下的")


# ====================================================================== 派活进程死在要紧的那一刻

class TheDispatcherDies(Case):
    """写了席位、总控还没接手的那一刻派活进程死了：新的派活进程不把席位给别人，也不把同一次 Run 起两遍。"""

    def dispatcher(self, how: str = "none", delay: float = 0, takeover: float = 30) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c", DISPATCHER, str(REPO), str(self.home.path), how, str(delay),
                              str(takeover)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=REPO)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait(), p.stdout.close()))
        return p

    def stop(self, p: subprocess.Popen) -> None:
        self.home.sia("stop")
        p.wait(60)
        self.assertNotIn("Traceback", p.stdout.read())

    def done(self, n: int) -> bool:
        a = self.runs().get(n)
        return bool(a) and a["status"] in ("succeeded", "failed") and a.get("phase", "done") == "done"

    def at(self, kind: str, run: str) -> list[int]:
        """第几条记录（时间只精确到秒，比先后不够用）。"""
        return [i for i, e in enumerate(self.home.events()) if e["event"] == kind and e.get("attempt") == run]

    def waiting_run(self) -> tuple[int, int]:
        """一次 Run 停在提问上、已经答了；另一张排着，等同一个席位。"""
        self.front({1: impl_writes({"app.txt": "一\n"}, ask="用哪个颜色？"), 2: impl_writes({"list.txt": "二\n"})})
        f = self.home.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg["decision_maker"] = {"kind": "cli"}
        f.write_text(json.dumps(cfg, ensure_ascii=False))
        one = self.file_for(title="首页")
        self.serve(expect=3)
        two = self.file_for(title="列表页")
        self.home.sia("answer", "1", "蓝色")
        return one, two

    def test_killed_after_starting_a_resume_worker(self):
        one, two = self.waiting_run()
        dead = self.dispatcher("resume-after", delay=4)
        self.assertEqual(dead.wait(60), 9)
        self.assertIsNone(self.runs()[one]["seat_holder"]["worker"], "杀早了：总控还没接手")
        p = self.dispatcher()
        self.home.wait_for(lambda: self.done(one) and self.done(two), 120)
        self.stop(p)
        first = self.runs()[one]
        self.assertEqual(first["status"], "succeeded", first["reason"])
        self.assertEqual([e["action"] for e in self.home.events("worker_started") if e["attempt"] == first["id"]],
                         ["start", "resume"], "同一次 Run 没有再起一遍")
        self.assertLess(self.at("attempt_ended", first["id"])[0],
                        self.at("attempt_started", self.runs()[two]["id"])[0], "席位没有给别人")
        self.assertEqual(self.runs()[two]["slot"], 1)

    def test_killed_after_starting_a_new_run(self):
        self.front({1: impl_writes({"app.txt": "一\n"}), 2: impl_writes({"app.txt": "二\n"})})
        one, two = self.file_for(title="首页"), self.file_for(title="列表页")
        dead = self.dispatcher("start-after", delay=4)
        self.assertEqual(dead.wait(60), 9)
        first = self.runs()[one]["id"]
        p = self.dispatcher()
        self.home.wait_for(lambda: self.done(two), 120)
        self.stop(p)
        self.assertEqual(self.runs()[one]["status"], "stopped")  # 和今天一样：记成停下，等决定方续做
        self.assertEqual(len(self.at("worker_started", first)), 1)
        self.assertLess(self.at("worker_code", first)[0], self.at("attempt_started", self.runs()[two]["id"])[0],
                        "前一个总控来过、走了，席位才给别人")

    def test_killed_before_the_worker_even_started(self):
        one, two = self.waiting_run()
        dead = self.dispatcher("resume-before", takeover=3)
        self.assertEqual(dead.wait(60), 9)
        p = self.dispatcher(takeover=3)
        self.home.wait_for(lambda: self.done(one) and self.done(two), 120)
        self.stop(p)
        self.assertEqual(self.runs()[one]["status"], "succeeded")

    def test_a_worker_that_shows_up_too_late_touches_nothing(self):
        one, two = self.waiting_run()
        dead = self.dispatcher("resume-after", delay=10, takeover=2)
        self.assertEqual(dead.wait(60), 9)
        p = self.dispatcher(takeover=2)
        self.home.wait_for(lambda: self.done(one) and self.done(two), 120)
        self.home.wait_for(lambda: self.home.events("seat_lost"), 30)
        self.stop(p)
        self.assertEqual([e["attempt"] for e in self.home.events("seat_lost")], [self.runs()[one]["id"]])
        self.assertEqual(len(self.at("attempt_resumed", self.runs()[one]["id"])), 1)

    def test_a_worker_that_dies_before_taking_over_gives_the_seat_back(self):
        self.front({1: impl_writes({"app.txt": "一\n"}), 2: impl_writes({"app.txt": "二\n"})})
        one, two = self.file_for(title="首页"), self.file_for(title="列表页")
        code = DISPATCHER.replace("if how != \"none\":", "def spawn(k, attempt_id, action, token=None):\n"
                                  "    boot = parallel.WORKER_BOOT\n"
                                  "    if attempt_id == 'a-0001':\n        parallel.WORKER_BOOT = 'raise SystemExit(5)'\n"
                                  "    p = real(k, attempt_id, action, token)\n    parallel.WORKER_BOOT = boot\n"
                                  "    return p\nif True:")
        with mock.patch.object(sys.modules[__name__], "DISPATCHER", code):
            p = self.dispatcher()
        self.home.wait_for(lambda: self.done(two), 120)
        self.stop(p)
        self.assertEqual(self.runs()[one]["status"], "stopped")


class ShrinkingUnderARun(Case):
    def test_a_running_run_keeps_its_seat_until_it_ends(self):
        self.home.setup({1: slow({"sia/one.py": "X = 1\n"}, 6), 2: slow({"sia/two.py": "X = 2\n"}, 6),
                         3: impl_writes({"sia/three.py": "X = 3\n"})}, parallel=3)
        self.seats(FAKE, FAKE, FRONT)
        one, two = self.item("甲"), self.item("乙")
        p = self.home.background("serve")
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.communicate()))
        self.home.wait_for(lambda: {a.get("slot") for a in self.runs().values()} == {0, 1})
        self.seats(FAKE, FRONT)
        three = self.item("丙")
        self.home.wait_for(lambda: len(self.runs()) == 3 and all(
            a["status"] == "succeeded" and a.get("phase") == "done" for a in self.runs().values()), 180)
        self.home.sia("stop")
        runs = self.runs()
        self.assertEqual([runs[n]["resumes"] for n in (one, two, three)], [0, 0, 0], "没有打断")
        self.assertEqual(runs[three]["slot"], 0)
        self.assertFalse(self.overlap(one, three), "SIA 的席位只剩一个：等它空出来")
        self.assertTrue(self.home.events("config_reloaded"))


# ====================================================================== 挑位子的规矩（不起进程）

class Choosing(unittest.TestCase):
    def room(self, slots: list[dict], *attempts: dict, live=(), capacity: int | None = None):
        k = SimpleNamespace(_attempts=lambda: list(attempts))
        return seats.room(k, SimpleNamespace(parallel_attempts=capacity or len(slots)),
                          agents.from_config({"slots": slots}), set(live), set())

    def run_(self, n: int, status: str = "running", slot: int | None = None, project: str | None = None, **more) -> dict:
        a = {"id": f"a-{n:04d}", "status": status, "item": {"number": n, **({"project": project} if project else {})}}
        return {**a, **({} if slot is None else {"slot": slot}), **more}

    def test_a_resumed_run_takes_any_free_seat_of_its_agency(self):
        r = self.room([FAKE, CODEX, FRONT], self.run_(1, slot=0))
        mine = self.run_(2, "stopped", slot=0, programs=FAKE)
        self.assertEqual(r.resume_seat(mine), 1, "另一家程序的席位也行：席位只管并发")
        theirs = self.run_(3, "stopped", slot=0, project="front")
        self.assertEqual(r.resume_seat(theirs), 2)
        full = self.room([FAKE, FRONT], self.run_(1, slot=1, project="front"))
        self.assertIsNone(full.resume_seat(theirs), "自己的有人：等，不借 SIA 的")

    def test_a_run_whose_worker_is_still_coming_is_not_started_again(self):
        coming = self.run_(1, "waiting", slot=1, project="front", seat_holder={
            "token": "t", "dispatcher": {"pid": 1, "born": "别的派活进程"}, "at": time.time(), "worker": None})
        r = self.room([FAKE, FRONT, FRONT], coming)
        self.assertIsNone(r.resume_seat(coming), "还有一个空席位，也不能把同一次 Run 再起一遍")
        self.assertEqual(r.new_seat("front", {}), 2)

    def test_a_run_whose_agency_lost_all_its_seats_comes_back_on_the_common_pool(self):
        r = self.room([FAKE, {**FAKE, "agency": "other"}])
        self.assertEqual(r.resume_seat(self.run_(3, "stopped", slot=1, project="front")), 0)

    def test_more_running_than_seats_admits_nobody(self):
        r = self.room([FAKE, FRONT], self.run_(1, slot=0), self.run_(2, slot=0), self.run_(4))
        self.assertTrue(r.full)
        self.assertIsNone(r.new_seat("front", {}))

    def test_who_is_still_sitting(self):
        from kernel import keeper
        now, me = time.time(), {"pid": os.getpid(), "born": keeper._born(os.getpid())}

        def a(**h):
            return self.run_(1, "stopped", slot=0, seat_holder={
                "token": "t", "dispatcher": {"pid": 1, "born": "别的"}, "at": now, "worker": None, **h})
        self.assertTrue(seats.occupied(a(), set()), "别的派活进程刚起的，总控可能正在来")
        self.assertFalse(seats.occupied(a(at=now - 60), set()), "等过头了")
        self.assertFalse(seats.occupied(a(dispatcher=me), set()), "是我起的、已经退出了")
        self.assertTrue(seats.occupied(a(dispatcher=me), {"a-0001"}))
        self.assertTrue(seats.occupied(a(dispatcher={**me, "born": "别的时刻"}), set()),
                        "号码和我一样、不是我：前一个派活进程的进程号被系统给了我")
        self.assertTrue(seats.occupied(a(at=0, worker=me), set()))
        self.assertFalse(seats.occupied(a(worker={**me, "born": "别的时刻"}), set()), "进程号被系统重用了")

    def test_wrong_configurations(self):
        cfg = SimpleNamespace(parallel_attempts=2)
        seats.check(cfg, agents.from_config({"slots": [FAKE]}))
        seats.check(cfg, agents.from_config({"slots": [{**FAKE, "agency": "sia"}, FRONT]}))
        with self.assertRaises(ConfigError):
            seats.check(cfg, agents.from_config({"slots": [FAKE, FAKE, FRONT]}))


class SittingDown(unittest.TestCase):
    """这一圈开头看过之后、坐下之前，别人抢先了：拿着锁再看一遍，不盖掉人家写的。"""

    def setUp(self) -> None:
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        (Path(d.name) / "state").mkdir()
        self.saved: list[dict] = []
        self.runs = [{"id": "a-0001", "status": "stopped", "slot": 0, "programs": FAKE, "item": {"number": 1}},
                     {"id": "a-0002", "status": "stopped", "slot": 0, "programs": FAKE, "item": {"number": 2}}]
        self.k = SimpleNamespace(kernel_dir=Path(d.name), _attempts=lambda: json.loads(json.dumps(self.runs)),
                                 _attempt=lambda i: next(a for a in self.k._attempts() if a["id"] == i),
                                 _save=self.saved.append, record=SimpleNamespace(event=lambda *a, **b: None))
        self.room = seats.room(self.k, SimpleNamespace(parallel_attempts=2),
                               agents.from_config({"slots": [FAKE, FRONT]}), set(), set())

    def sits(self) -> bool:
        return self.room.sit("a-0001", 0)[0]

    def test_nobody_got_there_first(self):
        self.assertTrue(self.sits())
        self.assertEqual(self.saved[0]["seat_holder"]["dispatcher"]["pid"], os.getpid())

    def test_the_run_was_just_taken_over(self):
        from kernel import keeper
        self.runs[0]["seat_holder"] = {"token": "t", "dispatcher": {"pid": 1, "born": "x"}, "at": 0, "worker": {
            "pid": os.getpid(), "born": keeper._born(os.getpid())}}
        self.assertFalse(self.sits())
        self.assertEqual(self.saved, [])

    def test_the_run_just_started_running(self):
        self.runs[0].update(status="running", supervisor_pid=1)
        self.assertFalse(self.sits())

    def test_the_seat_was_just_taken_by_another_run(self):
        self.runs[1]["status"] = "running"
        self.assertFalse(self.sits())
        self.assertEqual(self.saved, [])


if __name__ == "__main__":
    unittest.main()
