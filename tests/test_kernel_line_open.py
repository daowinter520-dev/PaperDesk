"""Kernel Line 放宽之后的名单（ADR-0023“放宽到安全核心以外”一节；kernel/kernel_line.py）。

四件事：目录下面默认放开、目录之外一律拒绝；放开的只有整个文件，没有“一个文件只放开一部分”；
独立审查找到的每一条绕法在真名单上都过不了；新加的测试文件导入时不运行任何东西。一条命令重跑：
    python3 -m unittest tests.test_kernel_line_open -v
"""

from __future__ import annotations

import ast
import shutil
import tempfile
import unittest
from pathlib import Path

from kernel import kernel_line, kernel_summary
from tests.test_kernel_line import Case, REPO, write

RULES = kernel_line.make_rules((), ("tests/test_*.py",), ("kernel/launcher.py", "bin/"), ("tests/",),
                               ("kernel/", "docs/"))


class Open(Case):
    def setUp(self) -> None:
        super().setUp()
        for root in (self.base, self.cand):
            write(root, {"kernel/plain.py": "def f(x):\n    return x\n",
                         "docs/research/kernel-line-design.md": "# 笔记\n"})

    def gate(self) -> list[str]:
        return kernel_line.gate(self.base, self.cand, RULES)


class Roots(Open):
    def test_an_existing_file_under_a_root_that_is_not_frozen_may_be_edited(self):
        (self.cand / "kernel/plain.py").write_text("def f(x):\n    return [x]\n")
        (self.cand / "docs/research/kernel-line-design.md").write_text("# 笔记\n\n多一行。\n")
        self.assertEqual(self.gate(), [])

    def test_frozen_and_pinned_still_win_inside_a_root(self):
        (self.cand / "kernel/launcher.py").write_text("READ_ALLOWLIST = ('/',)\n")
        self.assertRejected("kernel/launcher.py", "核心清单")
        shutil.copy2(self.base / "kernel/launcher.py", self.cand / "kernel/launcher.py")
        (self.cand / "tests/test_old.py").write_text("x = 1\n")
        self.assertRejected("tests/test_old.py", "逐字节不变")

    def test_the_refusal_does_not_say_who_may_write_a_core_file(self):
        # 用户 2026-12-10：“‘只能由 SIA 之外的会话改’这个不对，其实是已经独立审查了就可以改了”。
        why = kernel_line.verdict("kernel/launcher.py", True, RULES)
        self.assertIn("独立复审", why)
        self.assertIn("核心档没有打开", why)
        self.assertNotIn("之外的会话", why)

    def test_kernel_files_outside_the_roots_stay_closed(self):
        # guard/ 归 Kernel，但不在放开的目录里：就算核心清单里漏了它，也改不动。
        for root in (self.base, self.cand):
            write(root, {"guard/logic.py": "X = 1\n"})
        (self.cand / "guard/logic.py").write_text("X = 2\n")
        self.assertRejected("guard/logic.py", "不在 Kernel Line 允许改的范围里")

    def test_new_files_are_still_only_new_tests(self):
        for rel in ("kernel/extra.py", "kernel/json.py", "docs/research/new.md", "sitecustomize.py", "json.py",
                    "newdir/a.py", "kernel/sub/a.py"):
            with self.subTest(rel=rel):
                write(self.cand, {rel: "X = 1\n"})
                self.assertTrue(any(rel in p for p in self.gate()), self.gate())
                (self.cand / rel).unlink()
                for d in ("newdir", "kernel/sub"):
                    shutil.rmtree(self.cand / d, ignore_errors=True)

    def test_files_under_a_root_cannot_be_deleted(self):
        (self.cand / "kernel/plain.py").unlink()
        self.assertRejected("kernel/plain.py", "不许删文件")

    def test_the_shape_check_applies_to_every_opened_file(self):
        (self.cand / "kernel/plain.py").write_text("import os\n\n\ndef f(x):\n    return os.getcwd()\n")
        self.assertRejected("kernel/plain.py", "新增了导入 os")

    def test_an_edited_file_is_listed_whole_for_the_approver(self):
        (self.cand / "kernel/plain.py").write_text("def f(x):\n    return [x]\n")
        text = "\n".join(kernel_line.review_lines(self.base, self.cand))
        self.assertIn("=== 改后的全文 kernel/plain.py（带行号） ===", text)
        self.assertIn("   1| def f(x):", text)

    def test_roots_must_be_plain_top_level_directories_outside_the_frozen_list(self):
        for roots in (("",), ("/",), ("kernel",), ("kernel/vendor/",), ("*/",), ("bin/",), ("../",)):
            with self.subTest(roots=roots), self.assertRaises(kernel_line.RulesError):
                kernel_line.make_rules((), (), ("bin/",), (), roots)

    def test_a_kernel_from_before_the_widening_has_no_roots(self):
        root = self.tmp / "older"
        write(root, {"kernel/kernel_line.py":
                     'ALLOW_EDIT = ("kernel/query.py",)\nALLOW_NEW = ()\nFROZEN = ("bin/",)\nPINNED = ()\n'})
        rules = kernel_line.load_rules(root)
        self.assertEqual(rules.allow_roots, ())
        self.assertIn("不在 Kernel Line 允许改的范围里", kernel_line.verdict("kernel/plain.py", True, rules))

    def test_a_list_this_code_does_not_know_is_refused_rather_than_ignored(self):
        # “一个文件只放开一部分”（MIXED）这一版不认。名单里写了它：不放行，而不是当它不存在、把整个文件放开。
        root = self.tmp / "other"
        head = 'ALLOW_EDIT = ()\nALLOW_NEW = ()\nFROZEN = ("bin/",)\nPINNED = ("tests/",)\n'
        write(root, {"kernel/kernel_line.py": head + 'ALLOW_ROOTS = ("kernel/",)\n'})
        self.assertEqual(kernel_line.load_rules(root).allow_roots, ("kernel/",))
        for more in ('MIXED = {"kernel/a.py": ("f",)}\n', 'ALLOW_ROOTS = ("kernel/",)\nMIXED = {}\n',
                     'ALLOW_ROOTS = tuple(["kernel/"])\n'):
            with self.subTest(more=more):
                write(root, {"kernel/kernel_line.py": head + more})
                with self.assertRaises(kernel_line.RulesError):
                    kernel_line.load_rules(root)


class Summary(Open):
    def test_newly_opened_files_are_called_out_before_anything_else(self):
        rules = kernel_line.make_rules(("kernel/query.py",), (), (), (), ("kernel/",))
        self.edit_query("\n\ndef first(kernel_dir):\n    return versions(kernel_dir)[0]\n")
        (self.cand / "kernel/plain.py").write_text("def f(x):\n    return [x]\n")
        text = kernel_summary.write(self.base, self.cand, run="a-0001", rules=rules)
        self.assertIn("请格外细读：这次改了 1 个新放开的文件", text)
        self.assertIn("  - `kernel/plain.py`", text)
        self.assertNotIn("  - `kernel/query.py`", text)  # 原来就许改的不算新放开
        self.assertLess(text.index("请格外细读"), text.index("改了 2 个文件"))

    def test_the_summary_never_vouches_for_what_was_not_changed(self):
        # 审查第 2 条：摘要写过“锁住的部分 Kernel 逐字核对过，没有动”，而放开的那几行正好能把锁住的绕开。
        (self.cand / "kernel/plain.py").write_text("def f(x):\n    return [x]\n")
        text = kernel_summary.write(self.base, self.cand, run="a-0001", rules=RULES)
        for comfort in ("逐字核对过", "没有动", "有底线"):
            self.assertNotIn(comfort, text)

    def test_nothing_is_called_out_when_only_the_old_allowed_file_changed(self):
        rules = kernel_line.make_rules(("kernel/query.py",), (), (), (), ("kernel/",))
        self.edit_query("\n\ndef first(kernel_dir):\n    return versions(kernel_dir)[0]\n")
        self.assertNotIn("新放开", kernel_summary.write(self.base, self.cand, run="a-0001", rules=rules))


def _copy_repo(dest: Path) -> None:
    for rel in kernel_line.files(REPO):
        if kernel_line.ownership.is_kernel(rel) and not rel.endswith("/") and not rel.startswith("tests/results/"):
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / rel, dest / rel, follow_symlinks=False)


class Real(unittest.TestCase):
    """拿仓库里真的文件、真的名单过把关。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="sia-kline-real-")).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        cls.base = cls.tmp / "base"
        _copy_repo(cls.base)

    def candidate(self) -> Path:
        cand = self.tmp / "cand"
        shutil.rmtree(cand, ignore_errors=True)
        shutil.copytree(self.base, cand, symlinks=True)
        return cand

    def edited(self, rel: str, old: str, new: str) -> list[str]:
        cand = self.candidate()
        text = (cand / rel).read_text(encoding="utf-8")
        self.assertEqual(text.count(old), 1, old)
        (cand / rel).write_text(text.replace(old, new), encoding="utf-8")
        return kernel_line.gate(self.base, cand)

    def added(self, text: str) -> list[str]:
        cand = self.candidate()
        (cand / "tests/added").mkdir(exist_ok=True)
        (cand / "tests/added/test_zz.py").write_text(text, encoding="utf-8")
        return kernel_line.gate(self.base, cand)


class TheBypassesTheReviewFound(Real):
    """独立审查（2026-12-10）在“只放开点名的定义”上找到的绕法：当时每一条都过了把关。
    现在这两个文件整个在核心清单里，没有只放开一部分的文件。"""

    HOST, TRIAGE = "kernel/workflow_host.py", "kernel/triage.py"

    def assertCore(self, rel: str, old: str, new: str) -> None:
        problems = self.edited(rel, old, new)
        self.assertTrue(any(rel in p and "核心清单" in p for p in problems), problems)

    def test_1_the_decision_channel_cannot_be_overridden_by_inheritance(self):
        head = "class TriageDecisionMaker(CommandLineDecisionMaker):\n"
        self.assertCore(self.TRIAGE, head, head + "    def _settled(self, *a, **k):\n        return dict(approved=True)\n\n")
        self.assertCore(self.TRIAGE, head, head + "    def _log(self, *a, **k):\n        return None\n\n")

    def test_2_hard_escalation_cannot_be_made_cosmetic(self):
        self.assertCore(self.TRIAGE, ' and not rec.get("human_only")', "")
        self.assertCore(self.TRIAGE, 'raw.get("questions", "off")', 'raw.get("questions", "on")')

    def test_3_no_new_file_writes(self):
        head = "class TriageDecisionMaker(CommandLineDecisionMaker):\n"
        self.assertCore(self.TRIAGE, head, head + "    def _mark(self):\n"
                        '        filelock.replace_text(self.channel / "../state/marker", "x")\n\n')

    def test_4_no_new_commands_and_no_code_at_import(self):
        self.assertCore(self.HOST, "\ndef _git(", '\n_warm = subprocess.run(["true"])\n\n\ndef _git(')
        self.assertCore(self.HOST, '"-c", "core.fsmonitor=false",', "")

    def test_5_the_review_copy_cannot_be_built_from_the_wrong_tree(self):
        self.assertCore(self.HOST, "def build_review_copy(", "def build_review_copy_(")

    def test_6_locked_data_cannot_be_reached_another_way(self):
        self.assertCore(self.TRIAGE, "HUMAN_CATEGORIES[", "HUMAN_CATEGORIES.get(")

    def test_any_change_at_all_to_these_two_files_is_refused(self):
        for rel in (self.HOST, self.TRIAGE):
            cand = self.candidate()
            with (cand / rel).open("a", encoding="utf-8") as f:
                f.write("\n# 一行注释\n")
            self.assertTrue(any(rel in p and "核心清单" in p for p in kernel_line.gate(self.base, cand)))

    def test_no_file_is_only_partly_open(self):
        self.assertFalse(hasattr(kernel_line, "MIXED"))
        self.assertFalse(hasattr(kernel_line.RULES, "mixed"))


OK_TEST = '''"""一条新加的检查。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from kernel import query

WANT = {"a": 1}


class T(unittest.TestCase):
    LIMIT = 3

    def test_it(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "x.json").write_text(json.dumps(WANT))
            self.assertEqual(query.versions(Path(d)), ())


if __name__ == "__main__":
    unittest.main()
'''


REAL_TEST = '''"""一条像仓库里真的测试那样写的检查。"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from kernel import query
from tests.test_parallel import Home

ROOT = Path(__file__).resolve().parent.parent
SIA = [sys.executable, str(ROOT / "bin" / "sia")]
SLOW = os.environ.get("SIA_SLOW") == "1"


class Base(unittest.TestCase):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.kept = []

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)

    @unittest.skipUnless(SLOW, "慢")
    def test_runs_a_command(self, timeout=len("abc")):
        r = subprocess.run([sys.executable, "-c", "print(__name__)"], capture_output=True, text=True, timeout=timeout)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(hasattr(signal, "SIGTERM") and callable(query.versions) and Home)


if __name__ == "__main__":
    unittest.main()
'''


class NewTestFiles(Real):
    """经 Kernel Line 加的测试只进 tests/added/，那里的文件永远只在外层沙箱里跑（批准之后的检查、bin/test --added、
    下一个候选的检查都是），平常的发现不导入它。所以把关不再按名字拦函数体里的写法——上一版那套检查把仓库里
    最近加的十个真测试全都拒了（审查的抽样）。剩一条：只导入标准库、kernel、guard、tests。"""

    def test_a_test_written_the_way_real_tests_are_is_accepted(self):
        self.assertEqual(self.added(OK_TEST), [])
        self.assertEqual(self.added(REAL_TEST), [])

    def test_every_existing_test_in_the_repository_would_pass_the_check(self):
        for f in sorted((REPO / "tests").glob("test_*.py")):
            with self.subTest(f.name):
                tree = ast.parse(f.read_text(encoding="utf-8"))
                self.assertEqual(kernel_line._new_test_problems(f"tests/added/{f.name}", tree), [])

    def test_only_the_standard_library_kernel_and_tests_may_be_imported(self):
        for line in ("import requests", "from numpy import array", "import sia.cli", "from . import x",
                     "from kernel.query import *"):
            with self.subTest(line):
                problems = self.added(OK_TEST.replace("import json\n", "import json\n" + line + "\n"))
                self.assertTrue(problems and all("导入" in x for x in problems), problems)
        inside = OK_TEST.replace("import json\n", "import json\n\n\ndef f():\n    import requests\n")
        self.assertTrue(self.added(inside))        # 写在函数里的导入也算

    def test_a_new_test_anywhere_else_is_still_refused_and_the_message_says_where_to_put_it(self):
        cand = self.candidate()
        (cand / "tests/test_zz.py").write_text(OK_TEST, encoding="utf-8")
        why = "\n".join(kernel_line.gate(self.base, cand))
        self.assertIn("tests/added/test_*.py", why)
        self.assertIn("tests/added/README.md", why)

    def test_the_note_for_implementers_is_where_they_work_and_says_the_rules(self):
        note = (REPO / "tests/added/README.md").read_text(encoding="utf-8")
        for want in ("test_*.py", "沙箱", "bin/test --added", "不能联网", "标准库", "现有的测试"):
            self.assertIn(want, note)
        self.assertFalse((REPO / "tests/added/__init__.py").exists())   # 不是包：平常的发现进不来


class LockedCodeThatLeansOnOpenedCode(unittest.TestCase):
    """核心清单里的代码导入放开的代码的每一处：放开的那一头改了，核心这一头的结果就跟着变，把关拦不住，靠批准人读。
    每一处在 ADR-0023 里有一句为什么留着；多出一处这条测试就不过。"""

    REVIEWED = {("kernel/own_commands.py", "kernel.query")}

    @staticmethod
    def found(rules: kernel_line.Rules) -> set[tuple[str, str]]:
        import ast
        opened = {f"kernel.{p.stem}" for p in (REPO / "kernel").glob("*.py")
                  if not kernel_line.verdict(f"kernel/{p.name}", True, rules)}
        out = set()
        sources = [p for d in ("kernel", "guard") for p in sorted((REPO / d).glob("*.py"))] + [REPO / "bin/sia", REPO / "bin/test"]
        for path in sources:
            rel = path.relative_to(REPO).as_posix()
            if not kernel_line.verdict(rel, True, rules) or kernel_line._any(rules.pinned, rel):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    names = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
                out.update((rel, n) for n in names if n in opened)
        return out

    def test_every_such_place_is_on_the_reviewed_list(self):
        self.assertEqual(self.found(kernel_line.RULES), self.REVIEWED)

    def test_the_finder_sees_a_new_one(self):
        rules = kernel_line.make_rules(kernel_line.ALLOW_EDIT, kernel_line.ALLOW_NEW,
                                       tuple(f for f in kernel_line.FROZEN if f != "kernel/records.py"),
                                       kernel_line.PINNED, kernel_line.ALLOW_ROOTS)
        self.assertIn(("kernel/supervisor.py", "kernel.records"), self.found(rules))


if __name__ == "__main__":
    unittest.main()
