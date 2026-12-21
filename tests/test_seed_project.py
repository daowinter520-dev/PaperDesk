"""种子版本是一份完整的项目；替换之前内核运行候选版本的检查（任务单 #26；ADR-0013、ADR-0014）。

只用假智能体，不调用真实的 Claude Code，不花钱。测试缝与 tests/test_version_store 相同：在临时 SIA
主目录里运行 `sia` 命令，看退出状态、大白话报告、交付记录、版本库和现场。

一条命令重跑：python3 -m unittest tests.test_seed_project -v
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from kernel import boundaries, candidate_checks, ownership, workflow_host
from tests.test_kernel_skeleton import REPO
from tests.test_version_store import GOOD_IMPL, VersionTestCase

COMMAND = " ".join(candidate_checks.CHECK_COMMAND)
SEED_FILES = ("sia/workflow.py", "sia/orchestrate.py", "sia/domain.py", "sia/tests/test_workflow.py",
              "sia/commands.py", "sia/tests/test_commands.py",
              "CODING_STANDARDS.md", "GLOSSARY.md", "docs/agents/domain.md",
              "docs/agents/issue-tracker.md", "docs/agents/triage-labels.md")


def failing_test(body: str) -> str:
    return f"import unittest\n\n\nclass Extra(unittest.TestCase):\n    def test_extra(self):\n{body}\n"


class SeedTestCase(VersionTestCase):
    def files(self, root: Path) -> set[str]:
        return {str(p.relative_to(root)) for p in root.rglob("*")
                if p.is_file() and not {"__pycache__", ".git", ".sia"} & set(p.relative_to(root).parts)
                and p.name != "fake-calls.jsonl"}

    def run_with(self, implementer: dict, **config) -> subprocess.CompletedProcess:
        self.configure(implementer)
        if config:
            cfg = json.loads(self.home.config.read_text())
            cfg.update(config)
            self.home.config.write_text(json.dumps(cfg, ensure_ascii=False))
        return self.home.sia("run", "加一条打招呼的命令", timeout=120)

    def assert_rejected(self, r, *words) -> None:
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        for w in ("运行版本保持不变", *words):
            self.assertIn(w, r.stdout)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertEqual(self.current(), 1)
        events = [e["event"] for e in self.home.events()]
        self.assertIn("candidate_rejected", events)
        # 记录里也写明了是哪一项没过（不只是屏幕上的报告）。
        reason = [e["reason"] for e in self.home.events() if e["event"] == "candidate_rejected"][-1]
        for w in words:
            self.assertIn(w, reason)
        # 便宜的检查拦下了，就不再做要花钱的防砖化检查。
        self.assertNotIn("self_check_started", events)


# ====================================================================== 验收 1：种子是一份完整的项目

class SeedIsAWholeProject(SeedTestCase):
    def test_seed_version_tree_holds_the_modifiable_project_and_nothing_of_the_kernel(self):
        self.home.write_config(sia_code_dir=None)  # 用仓库里真正的 sia/
        self.home.sia("run", "看看")
        files = self.files(self.tree(1))
        for f in SEED_FILES:
            self.assertIn(f, files)
        self.assertEqual(sorted(f for f in files if ownership.is_kernel(f)), [])
        self.assertEqual((self.tree(1) / "sia" / "workflow.py").read_bytes(),
                         (REPO / "sia" / "workflow.py").read_bytes())

    def test_implementation_area_is_the_seed_plus_the_kernel_decisions_to_read(self):
        self.home.write_config(sia_code_dir=None, behaviors={"implementer": {"snapshot": True}})
        self.home.sia("run", "看看")
        seen = set(json.loads((self.home.workspace("a-0001") / "impl" / ".sia" / "fake-calls.jsonl")
                              .read_text().splitlines()[0])["snapshot"])
        self.assertEqual(seen, self.files(self.tree(1)) | set(ownership.KERNEL_VISIBLE))
        for kernel_dir in ("kernel/", "bin/", "tests/"):
            self.assertEqual([f for f in seen if f.startswith(kernel_dir)], [])


# ====================================================================== 验收 2：每份文件只有一个归属

class OneOwnerPerPath(unittest.TestCase):
    def tracked(self) -> list[str]:
        out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"],
                             cwd=REPO, capture_output=True, text=True, check=True).stdout
        return [f for f in out.splitlines() if f and (REPO / f).exists()]

    def test_every_file_in_the_repo_is_either_kernel_or_seed_of_the_modifiable_part(self):
        seed = lambda f: any(f == p or f.startswith(p + "/") for p in ownership.SEED_PATHS)
        both = [f for f in self.tracked() if ownership.is_kernel(f) and seed(f)]
        neither = [f for f in self.tracked() if not ownership.is_kernel(f) and not seed(f)]
        self.assertEqual(both, [], "这些文件同时归内核和可改部分")
        self.assertEqual(neither, [], "这些文件既不在内核名单里，也不在种子里：要么加进 kernel/ownership.py "
                                      "的 KERNEL_VISIBLE，要么加进 SEED_PATHS，并更新 ADR-0014")

    def test_every_kernel_visible_file_exists(self):
        self.assertEqual([f for f in ownership.KERNEL_VISIBLE if not (REPO / f).is_file()], [])

    def test_the_decision_record_says_what_is_truth_and_what_is_a_mirror(self):
        adr = REPO / "docs/adr/0014-each-path-has-one-owner-version-store-is-the-truth.md"
        self.assertIn(str(adr.relative_to(REPO)), ownership.KERNEL_VISIBLE)
        text = adr.read_text()
        for words in ("真相", "GitHub", "发布记录", "kernel/ownership.py", COMMAND):
            self.assertIn(words, text)


# ====================================================================== 验收 3：一条固定的检查命令

class CheckCommand(unittest.TestCase):
    def test_standards_name_the_command(self):
        self.assertIn(COMMAND, (REPO / "CODING_STANDARDS.md").read_text())

    def test_command_runs_the_seeds_checks_without_the_kernel(self):
        with tempfile.TemporaryDirectory() as d:
            ownership.build_seed(Path(d))  # 只有可改部分，没有内核
            self.assertFalse((Path(d) / "kernel").exists())
            p = subprocess.run([sys.executable, "-I", *candidate_checks.CHECK_COMMAND[1:]], cwd=d,
                               capture_output=True, text=True, timeout=120)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertRegex(p.stderr, r"Ran [1-9]\d* tests?")
            self.assertEqual(boundaries.modifiable_problems(Path(d)), [])


class ImplementerRunsTheCommand(SeedTestCase):
    def test_implementer_can_run_it_in_the_implementation_area(self):
        self.home.write_config(sia_code_dir=None,
                               behaviors={"implementer": {"run": [list(candidate_checks.CHECK_COMMAND)]}})
        self.home.sia("run", "看看")
        ran = json.loads((self.home.workspace("a-0001") / "impl" / ".sia" / "fake-calls.jsonl")
                         .read_text().splitlines()[0])["ran"][0]
        self.assertEqual(ran["code"], 0, ran["tail"])
        self.assertRegex(ran["tail"], r"Ran [1-9]\d* tests?")


# ====================================================================== 验收 4、5：替换之前运行候选版本的检查

class CandidateChecks(SeedTestCase):
    def test_failing_check_is_refused_and_named(self):
        r = self.run_with({**GOOD_IMPL, "write_files": {
            "sia/greet.py": "print('你好')\n",
            "sia/tests/test_greet.py": failing_test("        self.assertEqual(1, 2)")}})
        self.assert_rejected(r, "候选版本自带的检查没通过", "test_extra")

    def test_check_that_runs_too_long_is_refused(self):
        r = self.run_with({**GOOD_IMPL, "write_files": {
            "sia/greet.py": "",
            "sia/tests/test_greet.py": "import time\n" + failing_test("        time.sleep(60)")}},
            checks_timeout_seconds=2)
        self.assert_rejected(r, "还没跑完")

    def test_candidate_with_no_checks_at_all_is_refused(self):
        r = self.run_with({**GOOD_IMPL, "delete_files": ["sia/tests/test_orchestrate.py"]})
        self.assert_rejected(r, "一项检查都没有")

    def test_check_process_that_exits_without_running_anything_is_refused(self):
        # 导入时就以退出码 0 结束进程：没有任何测试真的跑过，不能算通过。
        r = self.run_with({**GOOD_IMPL, "write_files": {"sia/greet.py": "",
                                                        "sia/tests/__init__.py": "import os\nos._exit(0)\n"}})
        self.assert_rejected(r, "没有正常跑完")

    def test_unusable_checks_timeout_setting_is_refused_plainly(self):
        r = self.run_with(GOOD_IMPL, checks_timeout_seconds="很久")
        self.assert_rejected(r, "checks_timeout_seconds")

    def test_checks_passing_lets_the_cheap_checks_go_first_then_the_self_check_then_replacement(self):
        r = self.run_with(GOOD_IMPL)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.current(), 2)
        events = [e["event"] for e in self.home.events()]
        order = [events.index(e) for e in ("candidate_checks_started", "candidate_checks_passed",
                                            "self_check_started", "version_installed")]
        self.assertEqual(order, sorted(order))

    def test_stop_during_checks_pauses_and_resume_finishes_the_same_attempt(self):
        self.configure({**GOOD_IMPL, "write_files": {
            "sia/greet.py": "", "sia/tests/test_slow.py": "import time\n" + failing_test("        time.sleep(4)")}})
        bg = self.home.sia_background("run", "慢慢查")
        self.addCleanup(lambda: (bg.kill(), bg.communicate()))
        for _ in range(300):
            if "candidate_checks_started" in [e["event"] for e in self.home.events()]:
                break
            time.sleep(0.1)
        time.sleep(1)
        self.assertEqual(self.home.sia("stop").returncode, 0)
        bg.communicate(timeout=30)
        self.assertEqual(bg.returncode, 3)
        state = json.loads((self.home.path / "kernel/state/attempts/a-0001.json").read_text())
        self.assertEqual((state["status"], state["phase"]), ("stopped", "verify"))
        r = self.home.sia("resume", timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.current(), 2)
        self.assertEqual(len([e for e in self.home.events() if e["event"] == "candidate_checks_started"]), 2)

    def test_checks_count_toward_the_attempt_duration_limit(self):
        self.home.write_config(limits={"per_attempt_usd": 1.0, "per_attempt_minutes": 0.15, "total_usd": 10.0},
                               behaviors={"implementer": {**GOOD_IMPL, "write_files": {
                                   "sia/greet.py": "",
                                   "sia/tests/test_slow.py": "import time\n" + failing_test("        time.sleep(60)")}},
                                   "reviewer": {"write_files": {"change-note.md": "加了一条命令"}}})
        r = self.home.sia("run", "慢慢查", timeout=120)
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("时长上限", r.stdout)
        self.assertEqual(self.current(), 1)
        # 停在检查这一段，不是干活那一段。
        state = json.loads((self.home.path / "kernel/state/attempts/a-0001.json").read_text())
        self.assertEqual((state["status"], state["phase"]), ("limit_reached", "verify"))
        self.assertIn("candidate_checks_started", [e["event"] for e in self.home.events()])


# ====================================================================== 验收 6：内核自带的结构检查

class StructureChecks(SeedTestCase):
    def test_candidate_importing_the_kernel_is_refused(self):
        r = self.run_with({**GOOD_IMPL, "write_files": {"sia/greet.py": "from kernel import records\n"}})
        self.assert_rejected(r, "sia/greet.py:1 导入了 kernel")

    def test_candidate_using_a_third_party_package_is_refused(self):
        r = self.run_with({**GOOD_IMPL, "write_files": {"sia/greet.py": "import requests\n"}})
        self.assert_rejected(r, "导入了 requests", "标准库")

    def test_code_outside_sia_is_scanned_too(self):
        r = self.run_with({**GOOD_IMPL, "write_files": {"sia/greet.py": "", "tools/helper.py": "import kernel\n"}})
        self.assert_rejected(r, "tools/helper.py:1 导入了 kernel")

    def test_scan_is_shared_with_the_repos_own_boundary_test(self):
        from tests import test_boundaries
        self.assertIs(test_boundaries.boundaries, boundaries)


class KernelOwnedPaths(SeedTestCase):
    def test_changing_a_kernel_decision_record_is_refused(self):
        adr = "docs/adr/0007-kernel-boundary-and-decision-maker.md"
        r = self.run_with({**GOOD_IMPL, "write_files": {"sia/greet.py": "", adr: "内核可以随便改"}})
        self.assert_rejected(r, f"改了 {adr}", "内核变更申请")

    def test_adding_files_under_a_kernel_directory_is_refused(self):
        r = self.run_with({**GOOD_IMPL, "write_files": {"kernel/backdoor.py": ""}})
        self.assert_rejected(r, "kernel/")

    def test_sias_decision_record_numbered_in_the_kernels_range_is_refused_with_the_right_number(self):
        adr = "docs/adr/0015-sia-decides-something.md"
        r = self.run_with({**GOOD_IMPL, "write_files": {"sia/greet.py": "", adr: "# SIA 自己的决定\n"}})
        self.assert_rejected(r, f"新建了 {adr}", "从 1001 起编号", "docs/adr/1001-sia-decides-something.md")

    def test_kernel_range_and_sia_range_never_overlap(self):
        self.assertTrue(ownership.is_kernel("docs/adr/0999-future-kernel-decision.md"))
        self.assertFalse(ownership.is_kernel("docs/adr/1001-sia-decides-something.md"))
        self.assertEqual([f for f in ownership.KERNEL_VISIBLE
                          if (ownership.adr_number(f) or 0) >= ownership.SIA_ADR_FIRST], [])

    def test_domain_doc_tells_the_instance_to_start_at_1001(self):
        self.assertIn("from 1001", (REPO / "docs/agents/domain.md").read_text())

    def test_sias_own_new_decision_record_is_part_of_the_version(self):
        adr = "docs/adr/1001-sia-decides-something.md"
        r = self.run_with({**GOOD_IMPL, "write_files": {"sia/greet.py": "", adr: "# SIA 自己的决定\n"}})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue((self.tree(2) / adr).is_file())
        self.assertFalse((self.tree(2) / "docs/adr/0007-kernel-boundary-and-decision-maker.md").exists())


# ====================================================================== 补充：.gitignore 归内核

class GitIgnore(SeedTestCase):
    def test_gitignore_is_kernel_owned_visible_and_lists_the_noise(self):
        self.assertIn(".gitignore", ownership.KERNEL_VISIBLE)
        lines = (REPO / ".gitignore").read_text().split()
        for pattern in ("__pycache__/", "*.pyc", ".DS_Store", ".sia/"):
            self.assertIn(pattern, lines)

    def test_no_ignored_file_is_under_version_control(self):
        out = subprocess.run(["git", "ls-files", "-ci", "--exclude-standard"], cwd=REPO,
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.split(), [])

    def test_changing_gitignore_is_refused(self):
        r = self.run_with({**GOOD_IMPL, "write_files": {"sia/greet.py": "", ".gitignore": "*\n"}})
        self.assert_rejected(r, "改了 .gitignore")


# ====================================================================== 补充：把关方看到的就是会存进版本的

class ReviewCopyScope(SeedTestCase):
    NOISE_LEFT_BEHIND = ("sia/.DS_Store", "sia/__pycache__/greet.cpython-315.pyc", "sia/stray.pyc")

    def test_reviewer_sees_exactly_what_would_be_stored_as_the_version(self):
        # 缓存、.DS_Store 这类杂物不进版本，把关方也不该看到；被动手方自己的 .gitignore 藏起来的文件
        # 会进版本，所以把关方必须看得到（内核建审查副本用强制添加）。
        self.assertEqual(self.run_with({**GOOD_IMPL, "write_files": {
            "sia/greet.py": "", "sia/.gitignore": "hidden.py\n", "sia/hidden.py": "",
            **{noise: "x" for noise in self.NOISE_LEFT_BEHIND}}}).returncode, 0)
        copy = self.home.workspace("a-0001") / "review" / "copy"
        tracked = set(subprocess.run(["git", "ls-files"], cwd=copy, capture_output=True, text=True,
                                     check=True).stdout.split())
        self.assertEqual({f for f in tracked if not ownership.is_kernel(f)}, self.files(self.tree(2)))
        self.assertIn("sia/hidden.py", tracked)
        self.assertIn(".gitignore", tracked)
        for noise in self.NOISE_LEFT_BEHIND:
            self.assertNotIn(noise, tracked)

    def test_caches_left_after_the_review_do_not_count_as_a_change(self):
        # 审查之后动手方再跑一次测试，只会多出缓存；它们不进版本，所以不算"审查之后实现区又变了"。
        with tempfile.TemporaryDirectory() as d:
            impl = Path(d)
            (impl / "sia").mkdir()
            (impl / "sia/greet.py").write_text("x = 1\n")
            reviewed = workflow_host.tree_digest(impl)
            for noise in self.NOISE_LEFT_BEHIND:
                (impl / noise).parent.mkdir(exist_ok=True)
                (impl / noise).write_text("x")
            self.assertEqual(workflow_host.tree_digest(impl), reviewed)
            (impl / "sia/greet.py").write_text("x = 2\n")
            self.assertNotEqual(workflow_host.tree_digest(impl), reviewed)


# ====================================================================== 补充：各处现场都是完整的文件树

class WholeTreesEverywhere(SeedTestCase):
    def test_self_check_ws_baselines_and_review_copy_are_whole_projects(self):
        self.assertEqual(self.run_with(GOOD_IMPL).returncode, 0)
        whole = ("CODING_STANDARDS.md", "GLOSSARY.md", "sia/tests/test_orchestrate.py",
                 "docs/agents/domain.md", "docs/adr/0007-kernel-boundary-and-decision-maker.md")
        places = {
            "防砖化检查的现场": self.home.workspace("a-0001-check") / "impl",
            "检查用的副本": self.home.workspace("a-0001-verify") / "impl",
            "干活的基线": self.home.path / "kernel/state/baselines/a-0001",
            "防砖化检查的基线": self.home.path / "kernel/state/baselines/a-0001-check",
            "审查副本": self.home.workspace("a-0001") / "review" / "copy",
        }
        for name, root in places.items():
            for f in whole:
                self.assertTrue((root / f).is_file(), f"{name}里缺 {f}")


if __name__ == "__main__":
    unittest.main()
