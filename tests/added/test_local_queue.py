"""本地队列：不连 GitHub 也能开单、批准、派活、合并（ADR-0030）。"""

import json
import subprocess
import unittest
from pathlib import Path

from kernel import github_channel
from kernel.limits import ConfigError
from tests.linux_pretend import pretend_linux
from tests.test_parallel import impl_writes
from tests.test_projects import CHECK, Case, git


class Local(Case):
    def setUp(self):
        super().setUp()
        fakes = pretend_linux(self)
        self.gh_ran = fakes / "gh-ran"
        gh = fakes / "gh"
        gh.write_text(f"#!/bin/sh\ntouch {self.gh_ran}\nexit 1\n")
        gh.chmod(0o755)
        self.entry = fakes / "entry.py"
        text = self.entry.read_text()
        self.entry.write_text(text.replace("from kernel import cli", f"launcher.GH_BIN = {str(gh)!r}\nfrom kernel import cli"))

    def configure(self, implementers):
        self.home.setup(implementers, parallel=1)
        f = self.home.kernel / "config.json"
        raw = json.loads(f.read_text())
        raw["github"] = {"kind": "local"}
        f.write_text(json.dumps(raw, ensure_ascii=False))

    def order(self, *args) -> subprocess.CompletedProcess:
        body = self.home.path / "body.md"
        body.write_text("验收条件：有 app.txt。")
        return self.home.sia("order", "add", "--title", "做首页", "--body-file", str(body), *args)

    def test_from_opening_an_order_to_a_merged_project(self):
        self.configure({1: impl_writes({"app.txt": "首页\n"})})
        r = self.home.sia("project", "add", "front", "local/front", "--check", CHECK)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        repo = Path(self.home.sia("project", "list").stdout.strip().rsplit("仓库在本机 ", 1)[1])
        work = self.home.path / "w"
        git(self.home.path, "init", "-q", str(work))
        (work / "README.md").write_text("前台\n")
        git(work, "add", "-A")
        git(work, "commit", "-q", "-m", "原有的")
        git(work, "push", "-q", str(repo), "HEAD:refs/heads/main")
        r = self.order("--project", "front")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("开好了：#1。还没有批准", r.stdout)
        self.home.sia("serve", "--until-idle", timeout=60)
        self.assertEqual(self.home.attempts(), [], "没批准就不派")
        self.assertEqual(self.home.sia("approve", "1").returncode, 0)
        r = self.home.sia("serve", "--until-idle", timeout=300)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        (a,) = self.home.attempts()
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertEqual(git(repo, "--git-dir", str(repo), "show", "main:app.txt"), "首页\n")
        self.assertIn("#1　关了", self.listed_closed())
        self.assertFalse(self.gh_ran.exists(), "没有碰过 gh")

    def listed_closed(self) -> str:
        return self.home.sia("order", "list").stdout

    def test_sia_changes_itself_too(self):
        self.configure({1: impl_writes({"sia/x.py": "X = 1\n"})})
        self.assertEqual(self.order().returncode, 0)
        self.assertEqual(self.home.sia("approve", "1").returncode, 0)
        r = self.home.sia("serve", "--until-idle", timeout=300)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertEqual(self.home.store().current(), 2, self.home.attempts()[0]["reason"])
        self.assertFalse(self.gh_ran.exists())

    def test_bad_requests_say_why(self):
        self.configure({})
        for args, said in ((("--project", "nobody"), "没有登记"), (("--title", " "), "要写")):
            r = self.order(*args)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn(said, r.stdout)
        r = self.home.sia("order", "add", "--title", "x", "--body-file", "/nonexistent")
        self.assertEqual(r.returncode, 2)
        self.home.setup({}, parallel=1)
        self.assertIn("在 GitHub 上", self.order().stdout)


class Store(Case):
    def test_a_broken_store_is_not_taken_for_an_empty_one(self):
        f = self.home.path / "q.json"
        for text in ("", "{", "[]", "{}", '{"next": 1, "issues": [], "prs": {}}'):
            f.write_text(text)
            gh = github_channel.LocalGitHub(f)
            for use in (lambda: gh.list_issues(), lambda: gh.create_issue("a", "b")):
                with self.assertRaises(ConfigError):
                    use()
            self.assertEqual(f.read_text(), text, "没有动它")

    def test_it_never_pretends_to_fail(self):
        f = self.home.path / "q.json"
        gh = github_channel.LocalGitHub(f)
        n = gh.create_issue("a", "b")
        gh.fail_next("*", -1)
        gh.fail_next("comment", -1)
        gh.comment(n, "x")
        self.assertEqual(gh.get_issue(n)["comments"], ["x"])
        self.assertEqual(sorted(gh.visibility()), ["issues", "private"])


if __name__ == "__main__":
    unittest.main()
