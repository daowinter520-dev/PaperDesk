"""没有新配置就和以前一样（ADR-0027 第 1 步）：同一段剧本，派活次序、交付记录、批准记录和改之前录下的一字不差。

三段剧本。第一段：两张同时做（一张做成、一张没做成）→ 一张到了上限、续做 → 一张中途提问、答完接着做 →
两张有先后的 → 自己选活、批准、做完。第二段：一次只做一张，被挡住的程序换成另一家。
第三段：常驻着，中途 `sia resume`、改配置、有一家程序被挡住。
对照 tests/fixtures/replay_*.json，都是在 master b3aa653（1b 动手之前）上录的；只有要改默认行为的内核变更才许重录：

    SIA_RECORD_REPLAY=1 python3 -m unittest tests.test_replay
"""

import json
import os
import time
import unittest
from pathlib import Path

from tests import test_picking
from tests.test_gates import FAILS
from tests.test_parallel import impl_writes, reviewer_note

FIXTURES = Path(__file__).resolve().parent / "fixtures"
setUpModule = test_picking.setUpModule  # 选活要用的那份带 order.py 的代码

# 逐条对照的字段。别的（时间、花费、说明文字、代码目录）每次都不一样，或不是这里要守的。
FIELDS = ("issue", "item", "slot", "programs", "action", "status", "phase", "op", "ok", "program", "gate", "label",
          "parallel", "done", "failed", "version", "by", "open_items")
TOGETHER = (1, 2)  # 这两次 Run 同时做：谁先占到哪个工位说不准，只比两个工位合起来


def one_per_line(seen: dict) -> str:
    """录的时候一条一行，改动看得清。"""
    def entry(v) -> str:
        return json.dumps(v, ensure_ascii=False)

    def part(v) -> str:
        rows = [f"{entry(x)}: {entry(y)}" for x, y in v.items()] if isinstance(v, dict) else [entry(x) for x in v]
        return ("{%s}" if isinstance(v, dict) else "[%s]") % ("\n  " + ",\n  ".join(rows) + "\n ")
    return "{\n" + ",\n".join(f" {entry(name)}: {part(v)}" for name, v in seen.items()) + "\n}\n"


class Replay(test_picking.Case):
    def one_round(self, *expect: int) -> None:
        r = self.home.sia("serve", "--until-idle", timeout=300)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertIn(r.returncode, expect, r.stdout + r.stderr)

    def do(self, *args: str) -> None:
        r = self.home.sia(*args, timeout=300)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def change(self, part: str, **values) -> None:
        f = self.home.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg[part].update(values)
        f.write_text(json.dumps(cfg, ensure_ascii=False))

    def test_the_same_script_gives_the_same_records_as_before(self):
        costly = impl_writes({"sia/three.py": "X = 3\n"})
        costly["turns"][0]["cost"] = 0.6
        self.home.setup_picking(
            test_picking.picker(test_picking.order("给 hello 命令加一个 --name 参数")),
            {"enabled": False, "max_open_items": 1, "max_empty_rounds": 1},
            implementers={1: impl_writes({"sia/one.py": "X = 1\n"}, sleep=1), 2: FAILS, 3: costly,
                          4: impl_writes({"sia/four.py": "X = 4\n"}, ask="用哪个名字？"),
                          5: impl_writes({"sia/five.py": "X = 5\n"}), 6: impl_writes({"sia/six.py": "X = 6\n"}),
                          7: impl_writes({"sia/seven.py": "X = 7\n"})},
            decision=test_picking.CLI)
        f = self.home.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg["agent"]["behaviors"]["reviewer"]["items"]["7"] = reviewer_note(7)
        f.write_text(json.dumps(cfg, ensure_ascii=False))

        for i in (1, 2):
            self.home.file_and_approve(title=f"第 {i} 项", body=f"验收条件：第 {i} 项。")
        self.one_round(0)

        self.change("limits", per_attempt_usd=0.5)
        self.home.file_and_approve(title="第 3 项", body="验收条件：第 3 项。")
        self.one_round(3)
        self.change("limits", per_attempt_usd=5.0)
        self.do("resume", "3")

        self.home.file_and_approve(title="第 4 项", body="验收条件：第 4 项。")
        self.one_round(3)
        self.do("answer", str(self.home.inbox()[0]["number"]), "随你")
        self.one_round(0)

        later = self.home.gh.create_issue("第 5 项", "验收条件：第 5 项。", blocked_by=(6,))
        first = self.home.gh.create_issue("第 6 项", "验收条件：第 6 项。")
        self.do("approve", str(later), str(first))
        self.one_round(0)

        self.home.set_picking(enabled=True)
        self.one_round(0)
        self.do("accept", str(self.home.inbox()[0]["number"]))
        self.one_round(0)

        self.compare("replay_golden.json", TOGETHER)

    def test_one_at_a_time_with_a_program_held_back_is_as_before(self):
        self.home.setup({1: impl_writes({"sia/one.py": "X = 1\n"}), 2: FAILS,
                         3: impl_writes({"sia/three.py": "X = 3\n"}, ask="用哪个名字？")},
                        parallel=None, decision=test_picking.CLI)
        self.change("agent", slots=[{"implementer": "fake", "reviewer": "fake-codex"}])
        self.hold_back("fake")
        for i in (1, 2, 3):
            self.home.file_and_approve(title=f"第 {i} 项", body=f"验收条件：第 {i} 项。")
        self.one_round(3)
        self.do("answer", "1", "随你")
        self.do("resume")
        self.compare("replay_one_at_a_time.json")

    def test_changes_while_it_is_serving_are_taken_up_as_before(self):
        costly = impl_writes({"sia/one.py": "X = 1\n"})
        costly["turns"][0]["cost"] = 0.6
        self.home.setup({1: costly, 2: impl_writes({"sia/two.py": "X = 2\n"})}, parallel=2,
                        limits_={"per_attempt_usd": 0.5, "per_attempt_minutes": 10}, decision=test_picking.CLI)
        self.change("agent", slots=[{"implementer": "fake-codex", "reviewer": "fake-codex"},
                                    {"implementer": "fake", "reviewer": "fake"}])
        self.hold_back("fake-codex")
        self.home.file_and_approve(title="第 1 项", body="验收条件：第 1 项。")
        p = self.home.background("serve")
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.communicate()))

        def until(kind: str, count: int) -> None:
            self.home.wait_for(lambda: len(self.home.events(kind)) >= count, 120)
        until("idle_waiting", 1)
        self.change("limits", per_attempt_usd=5.0)
        until("config_reloaded", 1)
        self.do("resume", "1")
        until("idle_waiting", 2)
        f = self.home.kernel / "config.json"
        f.write_text(json.dumps({**json.loads(f.read_text()), "parallel_attempts": 3}, ensure_ascii=False))
        until("config_reloaded", 2)
        self.home.file_and_approve(title="第 2 项", body="验收条件：第 2 项。")
        until("idle_waiting", 3)
        self.do("stop")
        out, err = p.communicate(timeout=60)
        self.assertNotIn("Traceback", out + err)
        self.compare("replay_while_serving.json")

    def hold_back(self, program: str) -> None:
        """这一家刚报过额度用完。"""
        f = self.home.kernel / "state" / "programs.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({program: {"until": time.time() + 3600, "attempt": "a-0000"}}))

    def compare(self, name: str, together: tuple = ()) -> None:
        seen, golden = self.seen(together), FIXTURES / name
        if os.environ.get("SIA_RECORD_REPLAY"):
            golden.write_text(one_per_line(seen))
        self.maxDiff = None
        self.assertEqual(seen, json.loads(golden.read_text()))

    def seen(self, together: tuple) -> dict:
        """要对照的东西。同时做的 Run 之间谁的记录先写说不准，所以派活的记录和每次 Run 的记录分开列。"""
        by_run: dict[str, list] = {}
        dispatch = []
        for e in self.home.events():
            line = [e["event"], {f: e[f] for f in FIELDS if f in e}]
            run = e.get("attempt")
            if run in {f"a-{n:04d}" for n in together}:
                line[1].pop("slot", None)
            if e["event"] in ("work_picked", "attempt_started", "worker_started"):
                dispatch.append([run, *line])
            by_run.setdefault(run or "", []).append(line)
        items = json.loads((self.home.kernel / "state" / "items.json").read_text())
        for rec in items.values():
            lock = rec.get("lock") or {}
            lock.pop("locked_at", None)
            for h in lock.get("history", []):
                h.pop("at")
        keep = ("id", "kind", "status", "phase", "programs", "resumes", "stop_kind")
        attempts = self.home.attempts()
        return {"dispatch": dispatch, "events": [[r, *x] for r in sorted(by_run) for x in by_run[r]], "items": items,
                "runs": [{**{f: a[f] for f in keep if f in a}, "item": (a["item"] or {}).get("number"),
                          "slot": None if a["number"] in together else a.get("slot")} for a in attempts],
                "together": sorted(a["slot"] for a in attempts if a["number"] in together),
                "state_keys": sorted({f for a in attempts for f in a}),
                "state_files": sorted(p.name for p in (self.home.kernel / "state").iterdir()
                                      if p.suffix == ".json")}


if __name__ == "__main__":
    unittest.main()
