"""版本库与版本替换流程（任务单 #13；规格 #1 验收条件 7、8、9，以及 4 的干净起点部分）。

只用假智能体，不调用真实的 Claude Code，不花钱。
测试缝与 tests/test_kernel_skeleton 相同：在临时 SIA 主目录里运行 `sia` 命令，看退出状态、
大白话报告、交付记录和版本库；只读查询接口直接以 Python 调用检查。

假智能体在这里用到的行为（kernel/fake_agent.py）：
- write_files / delete_files：在自己的写区域里改文件（动手方改实现区，把关方写变更说明）；
- follow_self_check：照着内核的标准小自改题做；
- snapshot：把开工时写区域里的全部文件（及内容摘要）记进 fake-calls.jsonl。

一条命令重跑：python3 -m unittest tests.test_version_store -v
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import time
import unittest
from pathlib import Path

from kernel import ownership, query
from tests.test_kernel_skeleton import ONE_PASS_ORCHESTRATOR, REPO, Home

NOTE = "# 加了一条打招呼的命令\n\n改了什么：新增 sia/greet.py。为什么：决定方要求。证据：测试通过。"
GOOD_IMPL = {"write_files": {"sia/greet.py": "print('你好')\n"}, "follow_self_check": True}
REVIEWER = {"write_files": {"change-note.md": NOTE}}


# 能通过夹具自带检查（decide 仍然先找动手方），但作为编排方案运行时只说一句废话。
BRICKED_ORCHESTRATE = (
    "def decide(request, history):\n"
    "    return {'next': {'role': 'implementer', 'prompt': request}}\n\n\n"
    "if __name__ == '__main__':\n"
    "    print('我不会安排工作了')\n")


def impl_digest(tree: Path) -> dict[str, str]:
    """一次尝试开工时实现区应有的内容：版本的文件树，加上内核放进去的只读文件（任务单 #26）。"""
    out = tree_digest(tree)
    for rel in ownership.KERNEL_VISIBLE:
        out[rel] = hashlib.sha256((REPO / rel).read_bytes()).hexdigest()
    return dict(sorted(out.items()))


def tree_digest(root: Path) -> dict[str, str]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts and p.name != "fake-calls.jsonl":
            out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


class VersionTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Home()
        self.addCleanup(self.home.cleanup)
        self.versions = self.home.path / "kernel" / "versions"

    def configure(self, implementer: dict, reviewer: dict | None = None) -> None:
        self.home.write_config(behaviors={"implementer": implementer,
                                          "reviewer": REVIEWER if reviewer is None else reviewer})

    def current(self) -> int:
        return int((self.versions / "current").read_text())

    def tree(self, n: int) -> Path:
        return self.versions / f"v-{n:04d}" / "tree"

    def snapshots(self, attempt: str) -> list[dict]:
        f = self.home.workspace(attempt) / "impl" / ".sia" / "fake-calls.jsonl"
        return [c["snapshot"] for c in map(json.loads, f.read_text().splitlines()) if "snapshot" in c]


# ====================================================================== 验收 1：坏候选被防砖化检查拦下

class BrickedCandidateTest(VersionTestCase):
    def test_candidate_without_self_modification_ability_is_stopped_and_running_version_kept(self):
        # 动手方把编排方案改得再也安排不了工作（SIA 改自己的能力没了），而它自带的检查照样通过：
        # 便宜的检查拦不住，只有防砖化检查拦得住。
        self.configure({"write_files": {"sia/orchestrate.py": BRICKED_ORCHESTRATE}, "follow_self_check": True})
        r = self.home.sia("run", "精简一下代码")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(self.current(), 1)
        self.assertEqual(sorted(p.name for p in self.versions.glob("v-*")), ["v-0001"])
        self.assertTrue((self.tree(1) / "sia" / "orchestrate.py").exists())
        # 大白话失败说明：说清是防砖化检查没过、为什么、运行版本没变；不甩出程序报错。
        for words in ("防砖化检查没通过", "标准小自改题", "编排方案", "运行版本保持不变", "第 1 版"):
            self.assertIn(words, r.stdout)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        events = [e["event"] for e in self.home.events()]
        self.assertIn("candidate_rejected", events)
        self.assertNotIn("version_installed", events)

    def test_candidate_that_runs_but_cannot_do_the_standard_task_is_stopped_too(self):
        # 编排方案还在，但新版本里的动手方不会做题：检查由内核判，不听编排方案自己说"做完了"。
        self.configure({"write_files": {"sia/greet.py": "print('你好')\n"}})
        r = self.home.sia("run", "加一条打招呼的命令")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("防砖化检查没通过", r.stdout)
        self.assertEqual(self.current(), 1)

    def test_running_version_files_are_untouched_by_a_rejected_candidate(self):
        before = tree_digest(ONE_PASS_ORCHESTRATOR)  # 第 1 版的种子（Home 默认用这份编排方案）
        self.configure({"delete_files": ["sia/orchestrate.py"], "write_files": {"sia/domain.py": "坏了"},
                        "follow_self_check": True})
        self.home.sia("run", "改坏它")
        self.assertEqual(tree_digest(self.tree(1) / "sia"), before)


# ====================================================================== 验收 2：好候选被换上

class GoodCandidateTest(VersionTestCase):
    def test_good_candidate_passes_the_check_and_becomes_the_running_version(self):
        self.configure(GOOD_IMPL)
        r = self.home.sia("run", "加一条打招呼的命令")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.current(), 2)
        self.assertEqual((self.tree(2) / "sia" / "greet.py").read_text(), "print('你好')\n")
        self.assertIn("已换上第 2 版", r.stdout)
        meta = json.loads((self.versions / "v-0002" / "meta.json").read_text())
        self.assertEqual(meta["change_note"], NOTE)
        self.assertEqual(meta["parent"], 1)
        # 花费包括防砖化检查里的调用（动手方、把关方各两次，每次 0.01）。
        self.assertEqual(meta["cost_usd"], "0.04")
        # 防砖化检查做题时动的是检查用的副本，不会混进换上的版本。
        self.assertEqual(sorted(p.name for p in (self.tree(2) / "sia").glob("selfcheck_*")), [])

    def test_next_attempt_runs_the_new_version(self):
        self.configure(GOOD_IMPL)
        self.home.sia("run", "加一条打招呼的命令")
        # 第 2 版的编排方案换成一个会把"版本标记"写进提示词的版本，看下一次尝试用的是谁。
        marker = "第二版编排方案在工作"
        orchestrate = (self.tree(2) / "sia" / "orchestrate.py").read_text()
        (self.tree(2) / "sia" / "orchestrate.py").write_text(
            orchestrate.replace("work = domain.brief(request)",
                                f"work = domain.brief(request) + {marker!r}"))
        self.configure({})
        self.home.sia("run", "再看看")
        f = self.home.workspace("a-0002") / "impl" / ".sia" / "fake-calls.jsonl"
        prompts = [json.loads(line)["prompt"] for line in f.read_text().splitlines()]
        self.assertTrue(prompts and all(marker in p for p in prompts), prompts)


# ====================================================================== 验收 3：没有变更说明就不换

class ChangeNoteTest(VersionTestCase):
    def test_candidate_without_change_note_is_refused(self):
        self.configure(GOOD_IMPL, reviewer={})
        r = self.home.sia("run", "加一条打招呼的命令")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("没有变更说明", r.stdout)
        self.assertIn("运行版本保持不变", r.stdout)
        self.assertEqual(self.current(), 1)
        # 拒绝发生在防砖化检查之前：不为它多花钱。
        self.assertFalse(self.home.workspace("a-0001-check").exists())

    def test_blank_change_note_counts_as_missing(self):
        self.configure(GOOD_IMPL, reviewer={"write_files": {"change-note.md": "  \n\n "}})
        r = self.home.sia("run", "加一条打招呼的命令")
        self.assertEqual(r.returncode, 1)
        self.assertIn("没有变更说明", r.stdout)
        self.assertEqual(self.current(), 1)

    def test_attempt_that_changed_nothing_has_no_candidate_and_keeps_the_version(self):
        self.configure({}, reviewer={})
        r = self.home.sia("run", "看看就好")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("没有任何改动", r.stdout)
        self.assertEqual(self.current(), 1)


# ====================================================================== 验收 4：退回之后还能接着改

class RollbackTest(VersionTestCase):
    def test_rollback_then_a_new_improvement_goes_all_the_way_through(self):
        self.configure(GOOD_IMPL)
        self.assertEqual(self.home.sia("run", "加一条打招呼的命令").returncode, 0)
        self.assertEqual(self.current(), 2)

        r = self.home.sia("rollback", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("已退回到第 1 版", r.stdout)
        self.assertEqual(self.current(), 1)
        self.assertTrue(self.tree(2).exists())  # 旧版本不删，还能换回去
        self.assertIn("rolled_back", [e["event"] for e in self.home.events()])

        self.configure({"write_files": {"sia/farewell.py": "print('再见')\n"}, "follow_self_check": True})
        r = self.home.sia("run", "加一条道别的命令")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.current(), 3)
        self.assertTrue((self.tree(3) / "sia" / "farewell.py").exists())
        self.assertFalse((self.tree(3) / "sia" / "greet.py").exists())  # 是在第 1 版上改的
        self.assertEqual(json.loads((self.versions / "v-0003" / "meta.json").read_text())["parent"], 1)

    def test_rollback_to_any_older_version_and_forward_again(self):
        self.configure(GOOD_IMPL)
        self.home.sia("run", "一")
        self.configure({"write_files": {"sia/two.py": ""}, "follow_self_check": True})
        self.home.sia("run", "二")
        self.assertEqual(self.current(), 3)
        self.assertEqual(self.home.sia("rollback", "1").returncode, 0)
        self.assertEqual(self.home.sia("rollback", "3").returncode, 0)
        self.assertEqual(self.current(), 3)

    def test_rollback_to_unknown_or_current_version_is_refused_plainly(self):
        self.configure({})
        self.home.sia("run", "看看")
        r = self.home.sia("rollback", "7")
        self.assertEqual(r.returncode, 2)
        self.assertIn("没有第 7 版", r.stdout)
        r = self.home.sia("rollback", "1")
        self.assertEqual(r.returncode, 2)
        self.assertIn("已经在运行第 1 版", r.stdout)
        self.assertEqual(self.home.sia("rollback", "abc").returncode, 2)

    def test_rollback_is_refused_while_an_attempt_is_running(self):
        self.home.write_config(behaviors={"implementer": {"sleep": 3}})
        bg = self.home.sia_background("run", "慢慢做")
        self.addCleanup(lambda: (bg.kill(), bg.communicate()))
        for _ in range(100):
            if self.home.fake_calls():
                break
            time.sleep(0.1)
        r = self.home.sia("rollback", "1")
        self.assertEqual(r.returncode, 2)
        self.assertIn("正在进行", r.stdout)
        bg.communicate(timeout=30)


    def test_rollback_is_refused_while_an_attempt_is_paused(self):
        # 停在半路的尝试是在旧版本上做的，续做换上时会盖掉退回，所以先让决定方处理它。
        self.configure(GOOD_IMPL)
        self.home.sia("run", "一")
        self.home.write_config(limits={"per_attempt_usd": 0.01, "per_attempt_minutes": 5, "total_usd": 10},
                               behaviors={"implementer": {"cost": 0.01}})
        self.assertEqual(self.home.sia("run", "二").returncode, 3)
        r = self.home.sia("rollback", "1")
        self.assertEqual(r.returncode, 2)
        self.assertIn("停在半路", r.stdout)
        self.assertEqual(self.current(), 2)


class CrashRecoveryTest(VersionTestCase):
    def test_lost_current_pointer_is_recovered_from_the_newest_version(self):
        self.configure(GOOD_IMPL)
        self.home.sia("run", "一")
        (self.versions / "current").unlink()  # 写完第 2 版、还没记下 current 时内核意外退出
        self.configure({}, reviewer={})
        r = self.home.sia("run", "二")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.current(), 2)

    def test_attempt_interrupted_between_work_and_check_is_not_left_as_success(self):
        self.configure(GOOD_IMPL)
        self.home.sia("run", "一")
        # 模拟：干活一段写成了"已完成"，内核在处理候选版本之前意外退出。
        state = self.home.path / "kernel" / "state" / "attempts" / "a-0001.json"
        a = json.loads(state.read_text())
        a.update(status="succeeded", phase="work", base_version=1)
        state.write_text(json.dumps(a, ensure_ascii=False))
        self.configure({}, reviewer={})
        self.home.sia("run", "二")
        a = json.loads(state.read_text())
        self.assertEqual(a["status"], "failed")
        self.assertIn("意外退出", a["reason"])


# ====================================================================== 验收 5：每次尝试都从全新副本开始

class FreshCopyTest(VersionTestCase):
    def test_every_attempt_starts_from_an_exact_fresh_copy_of_the_running_version(self):
        # 第 1 次尝试把实现区弄乱（加垃圾、改文件、删文件），候选因为没有变更说明被拒。
        self.configure({"snapshot": True, "write_files": {"junk.txt": "上次留下的", "sia/domain.py": "乱改"},
                        "delete_files": ["sia/__init__.py"]}, reviewer={})
        self.home.sia("run", "第一次")
        # 第 2 次尝试开工时，实现区和运行版本一模一样，没有第 1 次的任何痕迹。
        self.configure({"snapshot": True}, reviewer={})
        self.home.sia("run", "第二次")
        self.assertEqual(self.snapshots("a-0002")[0], impl_digest(self.tree(1)))
        self.assertNotEqual(self.home.workspace("a-0001"), self.home.workspace("a-0002"))

    def test_after_a_replacement_the_next_attempt_copies_the_new_version(self):
        self.configure(GOOD_IMPL)
        self.home.sia("run", "加一条打招呼的命令")
        self.configure({"snapshot": True}, reviewer={})
        self.home.sia("run", "下一条")
        snap = self.snapshots("a-0002")[0]
        self.assertEqual(snap, impl_digest(self.tree(2)))
        self.assertIn("sia/greet.py", snap)

    def test_self_check_also_starts_from_a_fresh_copy_of_the_candidate(self):
        self.configure({**GOOD_IMPL, "snapshot": True})
        self.home.sia("run", "加一条打招呼的命令")
        f = self.home.workspace("a-0001-check") / "impl" / ".sia" / "fake-calls.jsonl"
        first = json.loads(f.read_text().splitlines()[0])["snapshot"]
        self.assertEqual(first, impl_digest(self.tree(2)))


# ====================================================================== 验收 6：只读查询接口

FIELDS = {"version", "installed_at", "summary", "cost_usd", "current", "self_check"}  # self_check：#90


class QueryTest(VersionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.configure(GOOD_IMPL)
        self.home.sia("run", "加一条打招呼的命令")

    def test_returns_only_the_fixed_fields(self):
        rows = query.versions(self.home.path)
        self.assertEqual([r.version for r in rows], [1, 2])
        for r in rows:
            self.assertEqual({f.name for f in dataclasses.fields(r)}, FIELDS)
        self.assertEqual([r.current for r in rows], [False, True])
        self.assertEqual(rows[1].summary, "加了一条打招呼的命令")
        self.assertEqual(rows[1].cost_usd, "0.04")
        self.assertTrue(rows[1].installed_at)

    def test_follows_rollback(self):
        self.home.sia("rollback", "1")
        self.assertEqual([r.current for r in query.versions(self.home.path)], [True, False])

    def test_gives_no_file_locations(self):
        text = repr(query.versions(self.home.path))
        for leak in (str(self.home.path), "kernel/versions", "tree", "/"):
            self.assertNotIn(leak, text)

    def test_cannot_write_through_it(self):
        before = tree_digest(self.home.path / "kernel")
        rows = query.versions(self.home.path)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            rows[1].current = False
        with self.assertRaises(dataclasses.FrozenInstanceError):
            rows[0].summary = "改掉"
        with self.assertRaises((TypeError, AttributeError)):
            rows[0] = rows[1]  # 返回的是元组，换不掉其中一项
        self.assertEqual(tree_digest(self.home.path / "kernel"), before)
        self.assertEqual(query.versions(self.home.path), rows)
        # 接口上只有读，没有任何写操作。
        public = {n for n, v in vars(query).items()
                  if not n.startswith("_") and callable(v) and getattr(v, "__module__", "") == query.__name__}
        self.assertEqual(public, {"versions", "VersionInfo",  # 进度数据（ADR-0015 补充）也只读：
                                  "progress", "Progress", "RunInfo", "QuestionInfo", "SlotInfo", "LineInfo",
                                  "WindowInfo", "QuotaInfo"})

    def test_empty_home_gives_nothing_and_creates_nothing(self):
        empty = Home()
        self.addCleanup(empty.cleanup)
        self.assertEqual(query.versions(empty.path), ())
        self.assertEqual(list(empty.path.iterdir()), [])

    def test_does_not_expose_exam_limits_or_allowlists(self):
        text = repr(query.versions(self.home.path))
        for secret in ("per_attempt_usd", "total_usd", "limits", "allowlist", "behaviors", "selfcheck"):
            self.assertNotIn(secret, text)


if __name__ == "__main__":
    unittest.main()
