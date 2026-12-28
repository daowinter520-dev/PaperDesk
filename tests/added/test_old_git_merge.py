"""git 太旧（没有 merge-tree --merge-base）时的三方合并：和新 git 合出来的一样。"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kernel import projects


class OldGit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "r.git"
        self.repo.mkdir()
        projects._git(self.repo, "init", "-q", "--bare")

    def tree(self, files: dict) -> str:
        """{路径: 内容 或 (模式, 内容)}"""
        index = self.repo / "idx"
        index.unlink(missing_ok=True)
        rows = ""
        for path, x in files.items():
            mode, data = x if isinstance(x, tuple) else ("100644", x)
            sha = projects._git(self.repo, "hash-object", "-w", "--stdin", stdin=data).strip()
            rows += f"{mode} {sha} 0\t{path}\0"
        projects._git(self.repo, "update-index", "-z", "--index-info", stdin=rows, index=index)
        return projects._git(self.repo, "write-tree", index=index).strip()

    def merge(self, base, ours, theirs):
        return projects._merge_trees_old_git(self.repo, *(self.tree(x) for x in (base, ours, theirs)))

    def show(self, tree):
        out = {}
        for row in projects._git(self.repo, "ls-tree", "-r", "-z", tree).split("\0"):
            if row:
                head, path = row.split("\t")
                out[path] = (head.split()[0], projects._git(self.repo, "cat-file", "blob", head.split()[2]))
        return out

    BASE = {"t": "".join(f"{i}\n" for i in range(12)), "gone": "x\n", "x.sh": "run\n", "奇 怪/名字": "1\n"}

    def test_the_same_as_a_new_git_when_it_merges(self):
        ours = {**self.BASE, "t": self.BASE["t"].replace("1\n", "one\n", 1), "x.sh": ("100755", "run\n"), "mine": "m\n",
                "l": ("120000", "t")}
        theirs = {**self.BASE, "t": self.BASE["t"].replace("10\n", "ten\n"), "x.sh": "run more\n", "奇 怪/名字": "2\n"}
        del theirs["gone"]
        got, conflicts = self.merge(self.BASE, ours, theirs)
        self.assertEqual(conflicts, [])
        self.assertEqual(self.show(got)["x.sh"], ("100755", "run more\n"))
        if projects._git_can_merge(self.repo):
            self.assertEqual((got, []), projects.merge_trees(self.repo, *map(self.tree, (self.BASE, ours, theirs))))

    def test_both_changed_the_same_line(self):
        got, conflicts = self.merge({"a": "1\n", "b": "1\n"}, {"a": "2\n", "b": "1\n"}, {"a": "3\n", "b": "1\n"})
        self.assertEqual(conflicts, ["a"])
        self.assertEqual(self.show(got)["a"][1], "<<<<<<< ours\n2\n=======\n3\n>>>>>>> theirs\n")

    def test_every_other_kind_of_clash_is_reported_and_something_is_kept(self):
        for name, base, ours, theirs in (
                ("删改", {"a": "1\n", "k": "k"}, {"k": "k"}, {"a": "2\n", "k": "k"}),
                ("改删", {"a": "1\n", "k": "k"}, {"a": "2\n", "k": "k"}, {"k": "k"}),
                ("都新加", {"k": "k"}, {"k": "k", "a": "1\n"}, {"k": "k", "a": "2\n"}),
                ("链接", {"a": ("120000", "x"), "k": "k"}, {"a": ("120000", "y"), "k": "k"}, {"a": ("120000", "z"), "k": "k"}),
                ("二进制", {"a": "\0\1", "k": "k"}, {"a": "\0\2", "k": "k"}, {"a": "\0\3", "k": "k"})):
            got, conflicts = self.merge(base, ours, theirs)
            self.assertEqual(conflicts, ["a"], name)
            self.assertIn("a", self.show(got), name)

    def test_a_file_that_became_a_directory(self):
        for ours, theirs in (({"a/b": "1\n"}, {"a": "2\n"}), ({"a": "2\n"}, {"a/b": "1\n"})):
            got, conflicts = self.merge({"a": "1\n"}, ours, theirs)
            self.assertTrue(conflicts)
            self.assertTrue(self.show(got))

    def test_it_is_used_only_when_git_is_old(self):
        a, b = self.tree({"a": "1\n"}), self.tree({"a": "2\n"})
        with mock.patch.object(projects, "_git_can_merge", return_value=False), \
                mock.patch.object(projects, "_merge_trees_old_git", return_value=("t", [])) as old:
            self.assertEqual(projects.merge_trees(self.repo, a, b, a), ("t", []))
        old.assert_called_once()
        real = projects._git
        for text, new in (("git version 2.34.1\n", False), ("git version 2.40.0\n", True), ("git version 3.0\n", True),
                          ("git version 2.50.1 (Apple Git-155)\n", True)):
            with mock.patch.object(projects, "_git", side_effect=lambda r, *x, **kw: text if x == ("version",) else real(r, *x, **kw)):
                self.assertEqual(projects._git_can_merge(self.repo), new)


if __name__ == "__main__":
    unittest.main()
