"""Kernel Line 的静态把关（ADR-0023；kernel/kernel_line.py）。

只读文件、解析源码，不运行候选的任何代码。一条命令重跑：
    python3 -m unittest tests.test_kernel_line -v
"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path

from kernel import kernel_line

REPO = Path(__file__).resolve().parent.parent

QUERY = '''"""只读查询。"""
from pathlib import Path as _Path

from kernel import versions as _versions


def versions(kernel_dir):
    return [n for n in _versions.VersionStore(_Path(kernel_dir)).numbers()]
'''

BASE = {
    "kernel/__init__.py": "",
    "kernel/query.py": QUERY,
    "kernel/launcher.py": "READ_ALLOWLIST = ()\n",
    "kernel/versions.py": "class VersionStore:\n    pass\n",
    "kernel/fake_agent.py": "def main():\n    return 0\n",
    "kernel/kernel_line.py": (REPO / "kernel" / "kernel_line.py"),
    "bin/sia": "#!/usr/bin/env python3\n",
    "tests/__init__.py": "",
    "tests/test_old.py": "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(True)\n",
    "tests/fixtures/data.json": "{}\n",
    # 以前经 Kernel Line 加进来、已经装着的一条测试（tests/added/ 不是包；和别的现有测试一样逐字节不变）
    "tests/added/test_kept.py": "import unittest\n\n\nclass K(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(True)\n",
    "sia/commands.py": "COMMANDS = {}\n",
    "docs/adr/0001-x.md": "# 决定\n",
    "GLOSSARY.md": "# 术语\n",
}

NEW_TEST = ("import unittest\n\nfrom kernel import query\n\n\nclass T(unittest.TestCase):\n"
            "    def test_b(self):\n        self.assertTrue(callable(query.versions))\n")


def write(root: Path, files: dict) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, Path):
            shutil.copy2(text, p)
        elif isinstance(text, bytes):
            p.write_bytes(text)
        else:
            p.write_text(text, encoding="utf-8")


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-kline-")))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.base, self.cand = self.tmp / "base", self.tmp / "cand"
        write(self.base, BASE)
        shutil.copytree(self.base, self.cand, symlinks=True)

    def gate(self) -> list[str]:
        return kernel_line.gate(self.base, self.cand)

    def assertRejected(self, *needles: str) -> None:
        problems = self.gate()
        self.assertTrue(problems, "应当被拒绝，却通过了")
        text = "\n".join(problems)
        for needle in needles:
            self.assertIn(needle, text)

    def edit_query(self, extra: str) -> None:
        (self.cand / "kernel/query.py").write_text(QUERY + extra, encoding="utf-8")


class Paths(Case):
    def test_nothing_changed_passes(self):
        self.assertEqual(self.gate(), [])

    def test_a_harmless_edit_to_the_allowed_file_passes(self):
        self.edit_query("\n\ndef first(kernel_dir):\n    return versions(kernel_dir)[0]\n")
        self.assertEqual(self.gate(), [])

    def test_a_new_test_file_passes(self):
        write(self.cand, {"tests/added/test_new.py": NEW_TEST})
        self.assertEqual(self.gate(), [])

    def test_new_files_that_are_not_test_files_are_refused(self):
        for rel in ("tests/helper.py", "tests/sub/test_deep.py", "kernel/extra.py", "bin/tool", ".github/workflows/x.yml"):
            with self.subTest(rel=rel):
                p = self.cand / rel
                write(self.cand, {rel: "x = 1\n"})
                self.assertRejected(rel)
                p.unlink()

    def test_frozen_files_cannot_be_changed_or_deleted(self):
        (self.cand / "kernel/launcher.py").write_text("READ_ALLOWLIST = ('/',)\n")
        self.assertRejected("kernel/launcher.py", "核心清单")
        (self.cand / "kernel/launcher.py").unlink()
        self.assertRejected("kernel/launcher.py", "核心清单")

    def test_the_allowed_file_cannot_be_deleted(self):
        (self.cand / "kernel/query.py").unlink()
        self.assertRejected("kernel/query.py", "删")

    def test_existing_tests_fixtures_and_fakes_must_stay_byte_identical(self):
        for rel in ("tests/test_old.py", "tests/fixtures/data.json", "tests/__init__.py", "kernel/fake_agent.py"):
            with self.subTest(rel=rel, how="改"):
                kept = (self.cand / rel).read_bytes()
                (self.cand / rel).write_bytes(kept + b"\n")
                self.assertRejected(rel)
                (self.cand / rel).unlink()
                self.assertRejected(rel)
                (self.cand / rel).write_bytes(kept)
        self.assertEqual(self.gate(), [])

    def test_gutting_a_test_while_keeping_its_name_is_refused(self):
        (self.cand / "tests/test_old.py").write_text(
            "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n")
        self.assertRejected("tests/test_old.py", "逐字节")

    def test_the_two_lines_do_not_mix(self):
        (self.cand / "sia/commands.py").write_text("COMMANDS = {'x': None}\n")
        self.edit_query("\nX = 1\n")
        self.assertRejected("sia/commands.py", "SIA 可改部分")
        write(self.cand, {"NOTES.md": "x\n"})
        self.assertRejected("NOTES.md")

    def test_kernel_owned_decision_records_are_frozen(self):
        (self.cand / "docs/adr/0001-x.md").write_text("# 改了\n")
        self.assertRejected("docs/adr/0001-x.md")
        write(self.cand, {"docs/adr/0500-new.md": "# 新\n"})
        self.assertRejected("docs/adr/0500-new.md")

    def test_noise_is_ignored(self):
        write(self.cand, {"kernel/__pycache__/query.cpython-313.pyc": b"\x00", ".sia/plan.md": "x", ".DS_Store": "x"})
        self.assertEqual(self.gate(), [])

    def test_too_many_changed_files_is_refused(self):
        write(self.cand, {f"tests/test_n{i}.py": NEW_TEST for i in range(kernel_line.MAX_CHANGED_FILES + 1)})
        self.assertRejected("太多")


class RulesComeFromTheRunningKernel(Case):
    def test_a_candidate_that_widens_its_own_lists_is_judged_by_the_old_lists(self):
        f = self.cand / "kernel/kernel_line.py"
        text = f.read_text()
        self.assertIn('ALLOW_EDIT = (', text)
        f.write_text(text.replace('ALLOW_EDIT = (', 'ALLOW_EDIT = (\n    "kernel/launcher.py",', 1))
        (self.cand / "kernel/launcher.py").write_text("READ_ALLOWLIST = ('/',)\n")
        self.assertRejected("kernel/kernel_line.py", "kernel/launcher.py")

    def test_lists_are_read_without_running_the_file(self):
        root = self.tmp / "other"
        marker = self.tmp / "ran"
        write(root, {"kernel/kernel_line.py":
                     f'open({str(marker)!r}, "w").close()\n'
                     'ALLOW_EDIT = ("kernel/a.py",)\nALLOW_NEW = ("tests/test_*.py",)\n'
                     'FROZEN = ("kernel/b.py", "bin/")\nPINNED = ("tests/",)\nraise SystemExit(3)\n'})
        rules = kernel_line.load_rules(root)
        self.assertEqual(rules.allow_edit, ("kernel/a.py",))
        self.assertEqual(rules.frozen, ("kernel/b.py", "bin/"))
        self.assertFalse(marker.exists())

    def test_gate_uses_the_lists_of_the_base_tree_by_default(self):
        # 基线那份名单允许改 versions.py：以它为准（名单是哪份 Kernel 的，由调用方传的那棵树决定）。
        f = self.base / "kernel/kernel_line.py"
        f.write_text('ALLOW_EDIT = ("kernel/versions.py",)\nALLOW_NEW = ()\n'
                     'FROZEN = ("kernel/kernel_line.py",)\nPINNED = ()\n')
        shutil.copy2(f, self.cand / "kernel/kernel_line.py")
        (self.cand / "kernel/versions.py").write_text("class VersionStore:\n    x = 1\n")
        self.assertEqual(self.gate(), [])

    def test_overlapping_or_broken_lists_are_refused(self):
        for body, why in (
            ('ALLOW_EDIT = ("kernel/a.py",)\nALLOW_NEW = ()\nFROZEN = ("kernel/",)\nPINNED = ()\n', "kernel/a.py"),
            ('ALLOW_EDIT = ()\nALLOW_NEW = ("bin/*.py",)\nFROZEN = ("bin/",)\nPINNED = ()\n', "bin/*.py"),
            ('ALLOW_EDIT = ()\nALLOW_NEW = ()\nPINNED = ()\n', "FROZEN"),
            ('ALLOW_EDIT = [x for x in ()]\nALLOW_NEW = ()\nFROZEN = ()\nPINNED = ()\n', "ALLOW_EDIT"),
            ('ALLOW_EDIT = (\n', "读不懂"),
        ):
            with self.subTest(body=body):
                root = self.tmp / "bad"
                write(root, {"kernel/kernel_line.py": body})
                with self.assertRaises(kernel_line.RulesError) as e:
                    kernel_line.load_rules(root)
                self.assertIn(why, str(e.exception))
        with self.assertRaises(kernel_line.RulesError):
            kernel_line.load_rules(self.tmp / "missing")

    def test_a_base_without_usable_lists_refuses_everything(self):
        (self.base / "kernel/kernel_line.py").write_text("ALLOW_EDIT = (\n")
        problems = self.gate()
        self.assertEqual(len(problems), 1)
        self.assertIn("名单", problems[0])


class FileShape(Case):
    def test_symlinks_are_refused(self):
        os.symlink("/etc/hosts", self.cand / "tests/test_link.py")
        self.assertRejected("tests/test_link.py", "链接")

    def test_a_link_that_now_points_elsewhere_is_refused(self):
        # 基线里本来就有的链接，名字没变、指向变了：原来两边都只记成“链接”，看不出来。
        for tree in (self.base, self.cand):
            os.symlink("test_query.py", tree / "tests/test_alias.py")
        self.assertEqual(self.gate(), [])
        os.unlink(self.cand / "tests/test_alias.py")
        os.symlink("/etc/hosts", self.cand / "tests/test_alias.py")
        self.assertRejected("tests/test_alias.py", "链接")

    def test_an_empty_directory_is_refused(self):
        (self.cand / "tests" / "plugins").mkdir()
        self.assertRejected("tests/plugins", "空目录")
        (self.cand / "tests" / "plugins" / "__pycache__").mkdir()   # 里面只有缓存：存进去时缓存不带，还是空的
        self.assertRejected("tests/plugins", "空目录")
        (self.base / "tests" / "plugins").mkdir()                     # 基线里本来就有的不算改动
        self.assertEqual(self.gate(), [])

    def test_a_symlinked_directory_is_refused(self):
        os.symlink("/etc", self.cand / "tests/etc")
        self.assertRejected("tests/etc", "链接")

    def test_pipes_and_sockets_are_refused_without_being_read(self):
        import socket
        os.mkfifo(self.cand / "tests/test_pipe.py")          # 读它会一直卡住：不读，直接拒
        self.assertRejected("tests/test_pipe.py", "不是普通文件")
        os.unlink(self.cand / "tests/test_pipe.py")
        here = os.getcwd()
        os.chdir(self.cand / "tests")                        # 套接字的路径有长度上限：用相对路径建
        self.addCleanup(os.chdir, here)
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.bind("test_sock.py")
        os.chdir(here)
        self.assertRejected("tests/test_sock.py", "不是普通文件")

    def test_binary_and_unparsable_files_are_refused(self):
        write(self.cand, {"tests/added/test_bin.py": b"\xff\xfe\x00"})
        self.assertRejected("tests/added/test_bin.py")
        write(self.cand, {"tests/added/test_bin.py": "def broken(:\n"})
        self.assertRejected("tests/added/test_bin.py", "读不懂")

    def test_executable_files_are_refused(self):
        write(self.cand, {"tests/added/test_new.py": NEW_TEST})
        os.chmod(self.cand / "tests/added/test_new.py", 0o755)
        self.assertRejected("tests/added/test_new.py", "可执行")

    def test_oversized_files_are_refused(self):
        write(self.cand, {"tests/added/test_big.py": "# " + "x" * kernel_line.MAX_FILE_BYTES + "\n"})
        self.assertRejected("tests/added/test_big.py", "太大")

    def test_new_file_names_are_plain_letters_digits_and_underscores(self):
        for name in ("tests/test_a\nb.py", "tests/test_`x`.py", "tests/test_a b.py", "tests/test_é.py",
                     "tests/test_.py", "tests/test_a-b.py", "tests/test_a.b.py", "tests/test_**x**.py"):
            with self.subTest(name=name):
                write(self.cand, {name: NEW_TEST})
                problems = self.gate()
                (self.cand / name).unlink()
                self.assertTrue(problems)
                self.assertFalse(any("\n" in p or "`" in p or "**" in p for p in problems), problems)  # 怪名字不原样进报告
        write(self.cand, {"tests/added/test_Ok_2.py": NEW_TEST})
        self.assertEqual(self.gate(), [])

    def test_a_source_encoding_declaration_is_refused(self):
        # Python 导入时认 `# coding:`，把关和给人看的差异按 UTF-8 读：两边看到的不是同一份代码。
        # 第三轮审查实测的那个：注释里的 \\u000a 在 raw_unicode_escape 下是真的换行，运行时 X = 2。
        exploit = b"# coding: raw_unicode_escape\nX = 1\n# note \\u000aX = 2\n"
        ns = {}
        exec(compile(exploit, "x", "exec"), ns)
        self.assertEqual(ns["X"], 2)                     # 确认这真是一个“运行时和看到的不一样”的文件
        for name, text in (("kernel/query.py", QUERY.encode() + b"\n"), ("tests/added/test_new.py", NEW_TEST.encode())):
            for head in (b"# coding: raw_unicode_escape\n", b"# -*- coding: latin-1 -*-\n", b"#!/usr/bin/python\n# vim: set fileencoding=utf-7 :\n",
                         b"# coding: utf-8\n", b"\xef\xbb\xbf"):
                with self.subTest(name=name, head=head):
                    write(self.cand, {name: head + text})
                    self.assertRejected(name, "编码")
            (self.cand / name).write_bytes(text) if (self.base / name).exists() else (self.cand / name).unlink()
        write(self.cand, {"tests/added/test_new.py": exploit})
        self.assertRejected("tests/added/test_new.py", "编码")

    def test_what_python_would_run_is_what_the_gate_parsed(self):
        # 总的保险：按 Python 导入的办法（交字节）解析，和按 UTF-8 解码后解析，结果必须一样。
        self.assertEqual(kernel_line._decoding_problem("x.py", "X = 1\n".encode()), "")
        self.assertIn("编码", kernel_line._decoding_problem("x.py", b"# coding: raw_unicode_escape\nX = 1\n"))
        self.assertIn("编码", kernel_line._decoding_problem("x.py", b"\xef\xbb\xbfX = 1\n"))

    def test_characters_a_reader_cannot_see_or_tell_apart_are_refused(self):
        # 字符串和注释之外不许有非 ASCII（同形字的标识符）；字符串和注释里不许有零宽、改方向、怪空格这几类。
        for extra, where in (("\n\nd\u0435f_x = 1\n", "标识符"),                       # 西里尔字母 е
                             ("\n\ndef f():\n    return '\u200b'\n", "看不见"),
                             ("\n\n# \u202e隐藏的方向\n", "看不见"),
                             ("\n\ndef f():\n    return 'a\u00a0b'\n", "看不见"),       # 不换行空格
                             ("\n\ndef f():\n    return 'a\ufeffb'\n", "看不见"),
                             ("\n\nX = '\u200f'\n", "看不见"),
                             ("\n\nX = 1\x0c\n", "看不见"),
                             ("\n\nX = '\x1b[2J'\n", "看不见")):
            with self.subTest(extra=extra):
                self.edit_query(extra)
                self.assertRejected("kernel/query.py", where)
        write(self.cand, {"tests/added/test_new.py": NEW_TEST + "\n# z\u200dw\n"})
        self.assertRejected("tests/added/test_new.py", "看不见")
        (self.cand / "tests/added/test_new.py").unlink()
        self.edit_query("\n\n# 中文注释：照常\nX = '中文字符串，全角标点也行'\n")
        self.assertEqual(self.gate(), [])

    def test_only_listed_characters_are_allowed_even_inside_strings_and_comments(self):
        # 第四轮审查列的隐形、仿冒字符：黑名单堵不完，改成白名单。
        for cp in (0x3164, 0x115F, 0x1160, 0xFFA0, 0x2800, 0x034F, 0x17B4, 0xFE0F, 0xE0101, 0xFF02, 0xFF03,
                   0x3000, 0xFF1F, 0x00E9, 0x0430, 0x1F600):
            for extra in (f"\n\nX = 'a{chr(cp)}b'\n", f"\n\n# a{chr(cp)}b\n"):
                with self.subTest(cp=hex(cp), extra=extra[:6]):
                    self.edit_query(extra)
                    self.assertRejected("kernel/query.py", "许可范围")
            write(self.cand, {"tests/added/test_new.py": NEW_TEST + f"\n# a{chr(cp)}b\n"})
            self.edit_query("")
            self.assertRejected("tests/added/test_new.py", "许可范围")
            (self.cand / "tests/added/test_new.py").unlink()
        allowed = "中文字、标点。逗号，冒号：分号；括号（）引号“”‘’破折号——省略号……书名号《》"
        self.edit_query(f"\n\n# {allowed}\nX = '{allowed}'\n")
        self.assertEqual(self.gate(), [])

    def test_things_hidden_far_to_the_right_or_behind_a_semicolon_are_refused(self):
        self.assertLessEqual(kernel_line.MAX_REVIEW_LINE_CHARS, 160)
        for extra, why in (("\n\nx = 1" + " " * 100 + "; X = 2\n", "空格"),
                           ("\n\nx = 1      # 远处\n", "空格"),
                           ("\n\nY = 'a      b'\n", "空格"),
                           ("\n\nx = 1; X = 2\n", "分号"),
                           ("\n\ndef f():\n    a = 1; return a\n", "分号"),
                           ("\n\nX = '" + "x" * 160 + "'\n", "太长")):
            with self.subTest(extra=extra[:30]):
                self.edit_query(extra)
                self.assertRejected(why)
        write(self.cand, {"tests/added/test_new.py": NEW_TEST + "\nx = 1      # far\n"})
        self.edit_query("")
        self.assertRejected("tests/added/test_new.py", "空格")
        (self.cand / "tests/added/test_new.py").unlink()
        # 原来就有的对齐注释不挡路：只管这次新写的行
        aligned = QUERY + "\n\nA = 1          # 原来就这样对齐\n"
        (self.base / "kernel/query.py").write_text(aligned)
        (self.cand / "kernel/query.py").write_text(aligned + "\n\nB = 2  # ok; 字符串和注释里的分号不算\n")
        self.assertEqual(self.gate(), [])

    def test_tabs_are_refused_everywhere(self):
        # 第五轮审查实测：续行开头放 120 个制表符，把关当 120 个字，显示出来在 970 列之外。.py 一律用空格。
        for name, body in (("列表续行", "import os\nx = [1,\n" + "\t" * 120 + "os.getpid()]\n"),
                           ("反斜杠续行", "import os\nx = 1 + \\\n" + "\t" * 100 + "os.getpid()\n"),
                           ("制表符缩进", "def f():\n\treturn 1\n"),
                           ("行中间", "x = 1\t# far\n"),
                           ("字符串里", "x = 'a\tb'\n")):
            with self.subTest(name):
                write(self.cand, {"tests/added/test_new.py": body})
                self.assertRejected("tests/added/test_new.py", "许可范围", "U+0009")
        self.edit_query("\n\ndef f():\n\treturn 1\n")
        self.assertRejected("kernel/query.py", "U+0009")

    def test_leading_whitespace_counts_and_is_capped(self):
        cap = kernel_line.MAX_LEADING_SPACES
        for name, body in (("续行前面 150 个空格", "import os\nx = [1,\n" + " " * 150 + "os.getpid()]\n"),
                           ("反斜杠续行前面的空格", "import os\nx = 1 + \\\n" + " " * (cap + 1) + "os.getpid()\n"),
                           ("只有空格的一行", "x = 1\n" + " " * 150 + "\n"),
                           ("刚过上限", "x = [1,\n" + " " * (cap + 1) + "2]\n")):
            with self.subTest(name):
                write(self.cand, {"tests/added/test_new.py": body})
                self.assertRejected("tests/added/test_new.py", "开头的空格")
        write(self.cand, {"tests/added/test_new.py": "x = [1,\n" + " " * cap + "2]\n"})
        self.assertEqual(self.gate(), [])

    def test_width_is_measured_as_displayed(self):
        # 中文字占两格：150 个中文字是 300 列。
        self.assertEqual(kernel_line.width("ab中文，"), 8)
        self.assertEqual(kernel_line.width("“”‘’—…"), 12)      # 宽度“看字体”的那一类（弯引号、破折号、省略号）按两格算
        write(self.cand, {"tests/added/test_new.py": "x = ['" + "\u2014" * 135 + "', 1]\n"})
        self.assertRejected("太长")
        write(self.cand, {"tests/added/test_new.py": "x = '" + "中" * 150 + "'\n"})
        self.assertRejected("太长")
        write(self.cand, {"tests/added/test_new.py": "x = '" + "中" * 70 + "'\n"})
        self.assertEqual(self.gate(), [])
        write(self.cand, {"tests/added/test_new.py": "x = 1  # " + "." * 160 + "\n"})
        self.assertRejected("太长")
        # 余量按实际的前缀给：差异行前面只有一个 “+”，不是六格的行号（第七轮审查：165 格的行能过）
        cap = kernel_line.MAX_REVIEW_LINE_CHARS
        for n, ok in ((cap, True), (cap + 1, False), (cap + 5, False)):
            with self.subTest(n=n):
                write(self.cand, {"tests/added/test_new.py": "x = '" + "y" * (n - 6) + "'\n"})
                self.assertEqual(self.gate() == [], ok, self.gate())
        (self.cand / "tests/added/test_new.py").unlink()
        for n, ok in ((cap, True), (cap + 1, False)):
            with self.subTest(edited=n):
                self.edit_query("\n\nY = '" + "y" * (n - 6) + "'\n")
                self.assertEqual(self.gate() == [], ok, self.gate())

    def test_the_whole_edited_file_is_shown_with_line_numbers(self):
        self.edit_query("\n\ndef one():\n    return 1\n")
        lines = kernel_line.review_lines(self.base, self.cand)
        text = "\n".join(lines)
        self.assertIn("改后的全文", text)
        total = len((self.cand / "kernel/query.py").read_text().split("\n"))
        numbered = [line for line in lines if line[:4].strip().isdigit() and line[4:6] == "| "]
        self.assertEqual(len(numbered), total)
        self.assertIn("   1| " + QUERY.split("\n")[0], lines)
        self.assertTrue(any(line.endswith("| def one():") for line in numbered))
        write(self.cand, {"tests/added/test_new.py": NEW_TEST})
        text = "\n".join(kernel_line.review_lines(self.base, self.cand))
        self.assertEqual(text.count("改后的全文"), 1)        # 新文件本来就是全文，不重复列

    def test_a_line_that_would_not_show_in_full_is_refused(self):
        # 给人看之前 < 和 & 会展开：一行开头放一串 <，后面的代码就会被挤出显示的上限。按展开之后的长度算，超了就拒。
        self.edit_query("\n\nX = ['" + "<" * 50 + "', 2]\n")
        self.assertRejected("太长")
        self.edit_query("\n\nX = '" + "&" * 20 + "'\n")
        self.assertEqual(self.gate(), [])

    def test_text_shown_to_people_keeps_odd_characters_visible(self):
        shown = kernel_line.clean("a\x1b[31mb\u202ec\u200bd\x00e\tf\ng<h&i\r")
        self.assertEqual(shown, "a\\x1b[31mb\\u202ec\\u200bd\\x00e\tf\ng&lt;h&amp;i\\r")

    def test_what_changed_is_labelled_honestly(self):
        data = (self.base / "kernel/query.py").read_bytes()
        (self.cand / "kernel/query.py").write_bytes(data.replace(b"\n", b"\r\n"))
        text = "\n".join(kernel_line.review_lines(self.base, self.cand))
        self.assertNotIn("可执行权限", text)
        self.assertIn("\\r", kernel_line.review_text(self.base, self.cand))     # 换行符变了，看得见
        (self.cand / "kernel/query.py").write_bytes(data.rstrip(b"\n"))
        text = "\n".join(kernel_line.review_lines(self.base, self.cand))
        self.assertNotIn("可执行权限", text)
        self.assertIn("末尾", text)
        (self.cand / "kernel/query.py").write_bytes(data)
        os.chmod(self.cand / "kernel/query.py", 0o755)
        self.assertIn("可执行权限", "\n".join(kernel_line.review_lines(self.base, self.cand)))

    def test_more_than_a_person_can_read_is_refused_not_cut(self):
        # 批准人要读完整的差异；多到读不过来就不收，而不是截掉一段。
        many = "".join(f"\n\ndef f{i}():\n    return {i}\n" for i in range(kernel_line.MAX_REVIEW_LINES // 3))
        self.edit_query(many)
        self.assertRejected("读不过来", str(kernel_line.MAX_REVIEW_LINES))
        self.edit_query("\n\nX = '" + "x" * (kernel_line.MAX_REVIEW_LINE_CHARS + 1) + "'\n")
        self.assertRejected("太长")
        self.edit_query("\n\ndef one():\n    return 1\n")
        self.assertEqual(self.gate(), [])
        text = kernel_line.review_text(self.base, self.cand)
        self.assertIn("+def one():", text)

    def test_execute_bit_changes_anywhere_are_seen(self):
        os.chmod(self.cand / "kernel/launcher.py", 0o755)   # 内容一个字没动，只加了可执行位
        self.assertRejected("kernel/launcher.py")
        self.assertNotEqual(kernel_line.files(self.base)["kernel/launcher.py"],
                            kernel_line.files(self.cand)["kernel/launcher.py"])

    def test_new_tests_may_only_import_stdlib_kernel_and_tests(self):
        write(self.cand, {"tests/added/test_new.py": "import requests\n" + NEW_TEST})
        self.assertRejected("tests/added/test_new.py", "requests")
        write(self.cand, {"tests/added/test_new.py": "from sia import commands\n" + NEW_TEST})
        self.assertRejected("tests/added/test_new.py", "sia")


class ShapeCheck(Case):
    """形状检查：允许改的文件里，导入的名字只能照原样用（名字.属性、名字(...)），不收新的导入、新的类、
    新的属性名、双下划线、给别的对象赋值。这是减少明显越界的粗筛，不是安全边界——安全边界是批准人读差异。"""

    def test_every_bypass_the_second_review_ran_is_refused(self):
        bypasses = (
            "m = _versions\n    m.shutil.copy(a, b)",
            "[_versions][0].shutil.copy(a, b)",
            "(_versions or 0).os.listdir(a)",
            "(lambda: _versions)()",
            "(m := _versions)",
            "for m in (_versions,):\n        pass",
            "__builtins__['ex' + 'ec']('x = 1')",
            "__builtins__['get' + 'attr'](a, 'b')",
            "__loader__.get_data(a)",
            "_Path('/any').read_text()",
            "store = _versions.VersionStore(_Path(a))\n    store.set_current(1)",
            "_Path(a).lchmod(0o777)",
            "'{0.__class__.__init__.__globals__}'.format(a)",
            "f(_versions)",
            "return _versions",
            "x = {'m': _versions}",
            "x = [m for m in [_Path]]",
            "g = _versions.VersionStore",          # 取下来另存：之后怎么用就看不见了
            "a.b.c.d = 1",
            "print(*[_versions])",
            "del _versions",
        )
        for body in bypasses:
            with self.subTest(body=body):
                self.edit_query(f"\n\ndef f(a=None, b=None):\n    {body}\n")
                self.assertRejected("kernel/query.py", "新增")
        for extra in ("def f(m=_versions):\n    return m.shutil.copy(1, 2)\n",
                      "class A:\n    def f(self, v):\n        self.VersionStore = v\n\n\nA.f(_versions, None)\n",
                      "class A:\n    pass\n",
                      "global_alias = _versions\n",
                      "def f(o):\n    return o.__class__\n",
                      "def __getattr__(name):\n    return 1\n"):
            with self.subTest(extra=extra):
                self.edit_query("\n\n" + extra)
                self.assertRejected("kernel/query.py", "新增")

    def test_three_argument_type_and_new_builtin_calls_are_refused(self):
        for body in ("T = type('T', (), {})", "print(a)", "chr(65)", "dir(a)", "super(a)", "bytes(a)", "map(str, a)",
                     "help(a)", "object()", "p = print", "x = [open][0]", "y = {'f': chr}", "return type",
                     "type(*a)", "type(**a)", "type(a, *a)"):
            with self.subTest(body=body):
                self.edit_query(f"\n\ndef f(a=None):\n    {body}\n")
                self.assertRejected("kernel/query.py", "新增")
        with_print = QUERY + "\n\ndef say(a):\n    print(a)\n"
        (self.base / "kernel/query.py").write_text(with_print)
        (self.cand / "kernel/query.py").write_text(with_print + "\n\ndef again(a):\n    print(a, a)\n")
        self.assertEqual(self.gate(), [])               # 原来就用过的内置函数可以再用
        (self.base / "kernel/query.py").write_text(QUERY)
        self.edit_query("\n\ndef f(a):\n    while True:\n        raise SystemExit\n")
        self.assertEqual(self.gate(), [])               # 这两样不管（裁定）：留给人读
        self.edit_query("\n\ndef f(a):\n    raise SystemExit from print\n")
        self.assertRejected("新增")
        # 只豁免异常类：raise 后面跟别的内置名照样算新增（第五轮审查实测 raise print(a) 能过）
        for body in ("raise print(a)", "raise memoryview(a)", "raise open", "raise type(a)(a)"):
            with self.subTest(body=body):
                self.edit_query(f"\n\ndef f(a):\n    {body}\n")
                self.assertRejected("新增")
        self.edit_query("\n\ndef f(a):\n    raise ValueError(a)\n")
        self.assertEqual(self.gate(), [])

    def test_rebinding_a_builtin_exception_name_is_refused(self):
        # 豁免是按名字给的：把异常的名字绑到别的东西上，raise 它就成了调用任意对象。凡是重新绑定一律拒。
        for body in ("def f(a, KeyError=None):\n    raise KeyError(a)",
                     "def f(a):\n    for OSError in a:\n        raise OSError(a)",
                     "def f(a):\n    ValueError = a\n    raise ValueError(a)",
                     "def f(a):\n    with a as TypeError:\n        raise TypeError(a)",
                     "def f(a):\n    try:\n        a()\n    except a as KeyError:\n        raise KeyError(a)",
                     "def KeyError(a):\n    return a",
                     "class OSError:\n    pass",
                     "def f(a):\n    global ValueError\n    raise ValueError(a)",
                     "def f(a):\n    def g():\n        nonlocal a\n        return a\n    return g",
                     "def f(*KeyError):\n    raise KeyError()",
                     "def f(**OSError):\n    raise OSError()",
                     "def f(a):\n    if (ValueError := a):\n        raise ValueError(a)",
                     "def f(a):\n    return [KeyError for KeyError in a]",
                     "def f(a):\n    del ValueError",
                     "def f(a):\n    match a:\n        case [*KeyError]:\n            raise KeyError(a)",
                     "def f(a):\n    match a:\n        case {'k': OSError}:\n            raise OSError(a)"):
            with self.subTest(body=body):
                self.edit_query("\n\n" + body + "\n")
                if "nonlocal a" in body:
                    self.assertNotIn("异常", "\n".join(self.gate()))     # 不是异常名：这条规则不管
                else:
                    self.assertRejected("内置异常的名字")

    def test_ordinary_edits_in_the_shapes_already_there_pass(self):
        self.edit_query("\n\ndef count(kernel_dir, limit=10):\n"
                        "    found = _versions.VersionStore(_Path(kernel_dir)).numbers()\n"
                        "    total = 0\n    for n in found:\n        if n > limit:\n            total += 1\n"
                        "    return {'total': total, 'all': [n for n in found]}\n")
        self.assertEqual(self.gate(), [])

    def test_new_imports_are_refused(self):
        for line, name in (("import os\n", "os"), ("import subprocess as sp\n", "subprocess"),
                           ("from kernel import launcher\n", "launcher"), ("from pathlib import PurePath\n", "PurePath"),
                           ("def f():\n    import socket\n", "socket"), ("from . import kernels\n", "kernels")):
            with self.subTest(line=line):
                self.edit_query("\n" + line)
                self.assertRejected("kernel/query.py", "导入", name)

    def test_existing_imports_may_be_kept_and_reordered(self):
        (self.cand / "kernel/query.py").write_text(
            '"""只读查询。"""\nfrom kernel import versions as _versions\nfrom pathlib import Path as _Path\n\n\n'
            "def versions(kernel_dir):\n    return _versions.VersionStore(_Path(kernel_dir)).numbers()\n")
        self.assertEqual(self.gate(), [])

    def test_new_dangerous_calls_are_refused(self):
        for body in ("open('/tmp/x', 'w')", "eval('1')", "exec('x=1')", "__import__('os')", "compile('1', 's', 'eval')",
                     "setattr(_versions, 'X', 1)", "getattr(_versions, 'os')", "globals()['x'] = 1",
                     "_Path('x').write_text('y')", "_Path('x').unlink()", "_Path('x').rename('y')",
                     "_versions.os.system('id')", "_versions.shutil.rmtree('/x')", "_versions.os._exit(0)",
                     "_versions.sys.modules['kernel.launcher']", "_versions.os.environ['A']",
                     "_versions.__dict__['X']", "().__class__.__subclasses__()", "e = eval"):
            with self.subTest(body=body):
                self.edit_query(f"\n\ndef f():\n    {body}\n")
                self.assertRejected("kernel/query.py", "新增")

    def test_assigning_to_another_modules_attributes_is_refused(self):
        for body in ("_versions.VersionStore = None", "_versions.VersionStore.numbers = lambda self: []",
                     "del _versions.VersionStore", "_versions.X += 1"):
            with self.subTest(body=body):
                self.edit_query(f"\n\ndef f():\n    {body}\n")
                self.assertRejected("kernel/query.py", "赋值")

    def test_assigning_to_self_in_a_class_that_was_already_there_is_fine(self):
        with_class = QUERY + "\n\nclass C:\n    def set(self):\n        self.x = 1\n"
        (self.base / "kernel/query.py").write_text(with_class)
        (self.cand / "kernel/query.py").write_text(with_class + "\n    def more(self):\n        self.y = 2\n")
        self.assertEqual(self.gate(), [])

    def test_reaching_another_module_through_an_imported_one_is_refused(self):
        # 独立审查实测能零标记通过的三种写法，加上“先取个别名再用”。
        for body in ("_versions.filelock.replace_text(path, text)", "_versions.shutil.copy(a, b)",
                     "_versions.shutil.unpack_archive(a, b)", "m = _versions.filelock\n    m.replace_text(path, text)",
                     "f = _versions.shutil"):
            with self.subTest(body=body):
                self.edit_query(f"\n\ndef f(path, text, a, b):\n    {body}\n")
                self.assertRejected("kernel/query.py", "新增")

    def test_what_an_imported_name_was_already_used_for_may_be_used_again(self):
        self.edit_query("\n\ndef again(kernel_dir):\n    return _versions.VersionStore(_Path(kernel_dir))\n")
        self.assertEqual(self.gate(), [])

    def test_self_is_only_special_as_the_first_parameter_of_a_method(self):
        for body in ("def f():\n    self = _versions\n    self.VersionStore = None\n",
                     "def f(self):\n    self.VersionStore = None\n",                       # 不是方法
                     "class C:\n    def m(self):\n        self = _versions\n        self.VersionStore = None\n",
                     "class C:\n    def m(self):\n        def g(self):\n            self.VersionStore = None\n        g(_versions)\n",
                     "class C:\n    def m(this, cls):\n        cls.VersionStore = None\n",
                     "cls = _versions\ncls.VersionStore = None\n"):
            with self.subTest(body=body):
                self.edit_query("\n\n" + body)
                self.assertRejected("kernel/query.py", "赋值")

    def test_what_the_base_already_does_may_stay_but_not_grow(self):
        with_open = QUERY + "\n\ndef read(p):\n    with open(p) as f:\n        return f.read()\n"
        (self.base / "kernel/query.py").write_text(with_open)
        (self.cand / "kernel/query.py").write_text(with_open + "\n\ndef g():\n    return 1\n")
        self.assertEqual(self.gate(), [])
        (self.cand / "kernel/query.py").write_text(with_open + "\n\ndef g(p):\n    return open(p)\n")
        self.assertRejected("kernel/query.py", "open")

    def test_the_problem_says_which_line(self):
        self.edit_query("\n\ndef f():\n    eval('1')\n")
        self.assertRejected(f"kernel/query.py:{len(QUERY.splitlines()) + 4}")


class TheRealLists(unittest.TestCase):
    """仓库里这份名单本身。"""

    def test_the_repository_passes_against_itself(self):
        self.assertEqual(kernel_line.gate(REPO, REPO), [])

    def test_lists_in_the_file_are_the_ones_in_use(self):
        self.assertEqual(kernel_line.load_rules(REPO), kernel_line.RULES)

    # 现在经 Kernel Line 改得动的现有文件，一个一个写在这里。名单是“目录下面默认放开”，所以给 Kernel 加新文件的人
    # 要么把它写进 FROZEN，要么写到这里：这条测试逼着做一次决定，不会默默放开。
    OPEN = (
        "docs/research/claude-code-measurements.md", "docs/research/codex-measurements.md",
        "docs/research/kernel-line-design.md", "docs/research/lauren-tan-engineering-philosophy.md",
        "docs/research/plan-usage-measurements.md",
        "kernel/query.py",
    )

    def test_every_existing_kernel_file_but_the_listed_ones_is_closed(self):
        rules = kernel_line.RULES
        still_open = [rel for rel in kernel_line.files(REPO)
                      if kernel_line.ownership.is_kernel(rel) and not kernel_line.verdict(rel, True, rules)]
        self.assertEqual(sorted(still_open), sorted(self.OPEN))

    def test_frozen_entries_name_things_that_exist(self):
        later = {".github/"}  # 以后升级成“用户本人在 GitHub 上批准”时才建（ADR-0023 第 7 条）
        missing = [e for e in kernel_line.RULES.frozen
                   if e not in later and not (REPO / e.rstrip("/")).exists()]
        self.assertEqual(missing, [])

    def test_the_bottom_lines_are_frozen(self):
        for rel in ("kernel/kernel_line.py", "kernel/ownership.py", "kernel/launcher.py", "kernel/limits.py",
                    "kernel/supervisor.py", "kernel/kernels.py", "kernel/versions.py", "kernel/version_flow.py",
                    "kernel/claude_login.py", "kernel/github_channel.py", "kernel/publish.py", "kernel/decision.py",
                    "kernel/cli.py", "bin/sia", "guard/logic.py", ".github/CODEOWNERS", "kernel/vendor/x/y.md",
                    "kernel/roundtrip_check.py", "kernel/kernel_approval.py", "kernel/gates.py",
                    "kernel/kernel_summary.py", "kernel/kernel_flow.py", "kernel/triage.py",
                    "kernel/workflow_host.py", "kernel/parallel.py",
                    "kernel/desks.py", "kernel/keeper.py", "kernel/keeper_policy.md", "kernel/records.py",
                    "kernel/projects.py", "kernel/agents.py", "kernel/boundaries.py", "kernel/login_check.py",
                    "bin/test", "docs/adr/0023-kernel-line-old-kernel-gates-approver-is-a-slot.md"):
            with self.subTest(rel=rel):
                self.assertIn("核心清单", kernel_line.verdict(rel, True, kernel_line.RULES))
                self.assertIn("核心清单", kernel_line.verdict(rel, False, kernel_line.RULES))

    def test_every_file_that_can_push_or_merge_on_github_is_frozen(self):
        # GitHub 上没有硬关口（Kernel 手里是管理员登录）：能推、能合并的代码路径都必须在核心清单里。
        words = ('"push"', "merge_pr", "GH_BIN", "git_remote", "auth git-credential")
        for f in sorted((REPO / "kernel").glob("*.py")):
            text = f.read_text(encoding="utf-8")
            if any(w in text for w in words):
                rel = f"kernel/{f.name}"
                with self.subTest(rel=rel):
                    self.assertIn("核心清单", kernel_line.verdict(rel, True, kernel_line.RULES))


if __name__ == "__main__":
    unittest.main()
