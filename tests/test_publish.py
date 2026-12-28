"""把每次尝试发布到 GitHub（任务单 #28，ADR-0018）。

用假 GitHub（kernel/state/fake-github.json 记 PR，同目录的 fake-github.git 裸仓库收推送）和假智能体，
不花钱、不联网。真实 GitHub 上的实测在 tests/test_real_channels.py（要设环境变量才跑）。

验收条件对应：
- 成功的尝试在 GitHub 上留下一个 PR，改动与换上的版本一致，正文是变更说明，换上时内核合并它：PublishedAttempts
- 验证失败的尝试，PR 被关闭并写明原因：PublishedAttempts
- 内核路径上的文件不会被发布覆盖：KernelPathsStayTheKernels
- `sia rollback` 之后 GitHub 上有记录：PublishedAttempts
- GitHub 连不上不挡干活和换版本，连上后补发：GitHubDown
- 交回动手方重做时更新同一个 PR：tests/test_parallel.py 的交回测试

一条命令重跑：python3 -m unittest tests.test_publish -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from kernel import ownership, publish
from kernel.github_channel import GhGitHub
from kernel.limits import ConfigError
from kernel.supervisor import Kernel
from tests.test_kernel_skeleton import REPO, Home
from tests.test_version_store import BRICKED_ORCHESTRATE, GOOD_IMPL, NOTE, REVIEWER

# 自带检查照样通过，防砖化检查才拦得住（tests/test_version_store）。
BRICKED = {"write_files": {"sia/orchestrate.py": BRICKED_ORCHESTRATE}, "follow_self_check": True}


class PublishHome(Home):
    def configure(self, implementer: dict, **github) -> None:
        self.write_config(behaviors={"implementer": implementer, "reviewer": REVIEWER},
                          github={"kind": "fake", **github})

    @property
    def bare(self) -> Path:
        return self.path / "kernel" / "state" / "fake-github.git"

    def github(self) -> dict:
        f = self.path / "kernel" / "state" / "fake-github.json"
        return json.loads(f.read_text()) if f.exists() else {"prs": {}}

    def prs(self) -> list[dict]:
        return sorted(self.github()["prs"].values(), key=lambda p: p["number"])

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "--git-dir", str(self.bare), *args], capture_output=True, text=True,
                              check=True).stdout

    def files(self, ref: str) -> dict[str, bytes]:
        names = self.git("ls-tree", "-r", "--name-only", ref).splitlines()
        return {n: subprocess.run(["git", "--git-dir", str(self.bare), "show", f"{ref}:{n}"],
                                  capture_output=True, check=True).stdout for n in names}

    def version_files(self, n: int) -> dict[str, bytes]:
        tree = self.path / "kernel" / "versions" / f"v-{n:04d}" / "tree"
        return {p.relative_to(tree).as_posix(): p.read_bytes() for p in tree.rglob("*")
                if p.is_file() and "__pycache__" not in p.parts}


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.home = PublishHome()
        self.addCleanup(self.home.cleanup)

    def assert_live_is_version(self, n: int, ref: str = "sia-live") -> None:
        """分支上的树 = 内核文件（来自这份内核代码）+ 第 n 版的文件树，一一对应。"""
        files = self.home.files(ref)
        mutable = {p: b for p, b in files.items() if not ownership.is_kernel(p)}
        self.assertEqual(mutable, self.home.version_files(n))
        kernel = {p: b for p, b in files.items() if ownership.is_kernel(p)}
        self.assertEqual(kernel, {p: (REPO / p).read_bytes() for p in publish._kernel_files()})


class PublishedAttempts(Case):
    def test_installed_attempt_has_one_merged_pr_matching_the_new_version(self):
        self.home.configure(GOOD_IMPL)
        r = self.home.sia("run", "加一条打招呼的命令")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        [pr] = self.home.prs()
        self.assertEqual((pr["head"], pr["base"], pr["state"]), ("sia/a-0001", "sia-live", "merged"))
        # 正文是变更说明，写明对应的 issue、动手方和把关方是哪种程序。
        self.assertTrue(pr["body"].startswith(NOTE.strip()))
        for words in ("对应的 issue：没有", "加一条打招呼的命令", "动手方：假智能体（测试用）", "把关方：假智能体（测试用）",
                      "第 1 次尝试（a-0001）", "SIA 自己的版本库是准的"):
            self.assertIn(words, pr["body"])
        self.assertTrue(pr["title"].startswith("第 1 次尝试："))
        # 两道检查的结果作为评论贴上。
        comments = "\n".join(pr["comments"])
        self.assertIn("候选版本自带的检查：通过", comments)
        self.assertIn("防砖化检查：通过", comments)
        # 合并之后主线分支就是第 2 版；PR 带进来的只有这次尝试的改动。
        self.assert_live_is_version(2)
        merge = self.home.git("rev-parse", "sia-live").strip()
        self.assertEqual(self.home.git("diff", "--name-only", f"{merge}^1", merge).split(), ["sia/greet.py"])
        self.assertIn("第 2 版", self.home.git("log", "-1", "--format=%s", "sia-live"))
        ledger = json.loads((self.home.path / "kernel/state/publish/ledger.json").read_text())
        self.assertEqual(ledger["versions"]["2"], {"commit": merge, "pr": pr["number"]})
        self.assertEqual(json.loads((self.home.path / "kernel/state/publish/outbox.json").read_text()), [])

    def test_rejected_attempt_closes_its_pr_with_the_reason(self):
        self.home.configure(BRICKED)
        r = self.home.sia("run", "精简一下代码")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        [pr] = self.home.prs()
        self.assertEqual(pr["state"], "closed")
        self.assertIn("没有换上", pr["comments"][-1])
        self.assertIn("防砖化检查没通过", pr["comments"][-1])
        self.assertIn("运行版本保持不变，仍是第 1 版", pr["comments"][-1])
        self.assert_live_is_version(1)

    def test_attempt_refused_before_the_queue_opens_no_pr(self):
        # 没有变更说明：进入换上前排队之前就被拒绝，不开 PR，也不动 GitHub。
        self.home.write_config(behaviors={"implementer": {"write_files": {"sia/greet.py": "x\n"}}},
                               github={"kind": "fake"})
        r = self.home.sia("run", "没有变更说明")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("没有变更说明", r.stdout)
        self.assertFalse(self.home.bare.exists())

    def test_rollback_leaves_a_commit_and_a_note_on_the_rolled_back_pr(self):
        self.home.configure(GOOD_IMPL)
        self.assertEqual(self.home.sia("run", "加一条打招呼的命令").returncode, 0)
        r = self.home.sia("rollback", "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(self.home.git("log", "-1", "--format=%s", "sia-live").startswith("退回到第 1 版（原来运行第 2 版）"))
        self.assert_live_is_version(1)
        [pr] = self.home.prs()
        self.assertIn("第 2 版已被退回", pr["comments"][-1])
        # 退回之后再换上新版本，主线分支照样跟着运行版本走。
        self.assertEqual(self.home.sia("run", "再加一次").returncode, 0)
        self.assert_live_is_version(3)
        self.assertEqual([p["state"] for p in self.home.prs()], ["merged", "merged"])

    def test_branch_names_come_from_the_config(self):
        self.home.configure(GOOD_IMPL, publish={"branch": "sia-live-test", "prefix": "sia-test/"})
        self.assertEqual(self.home.sia("run", "加一条打招呼的命令").returncode, 0)
        [pr] = self.home.prs()
        self.assertEqual((pr["head"], pr["base"]), ("sia-test/a-0001", "sia-live-test"))
        self.assert_live_is_version(2, "sia-live-test")

    def test_publishing_can_be_turned_off(self):
        self.home.configure(GOOD_IMPL, publish=False)
        self.assertEqual(self.home.sia("run", "加一条打招呼的命令").returncode, 0)
        self.assertFalse(self.home.bare.exists())
        self.assertFalse((self.home.path / "kernel/state/publish").exists())

    def test_versions_installed_before_publishing_started_still_reach_the_live_branch(self):
        # 正式主目录换上这版内核时已经有好几版了，也可能有一次尝试正在检查（进队时还没开始发布，没有 PR）。
        self.home.configure(GOOD_IMPL, publish=False)
        self.assertEqual(self.home.sia("run", "加一条打招呼的命令").returncode, 0)
        self.home.configure(GOOD_IMPL)
        k = Kernel(str(self.home.path))
        publish.installed(k, k._attempt("a-0001"), 2)
        self.assertEqual(self.home.prs(), [])
        self.assert_live_is_version(2)
        self.assertIn("开始发布：SIA 运行版本第 2 版", self.home.git("log", "--format=%s", "sia-live"))
        # 之后的尝试照常一个 PR，PR 里只有它自己的改动。
        self.home.configure({"write_files": {"sia/bye.py": "print('再见')\n"}, "follow_self_check": True})
        self.assertEqual(self.home.sia("run", "加一条道别的命令").returncode, 0)
        [pr] = self.home.prs()
        self.assertEqual(pr["state"], "merged")
        merge = self.home.git("rev-parse", "sia-live").strip()
        self.assertEqual(self.home.git("diff", "--name-only", f"{merge}^1", merge).split(), ["sia/bye.py"])
        self.assert_live_is_version(3)

    def test_rollback_before_publishing_started_still_leaves_a_record(self):
        self.home.configure(GOOD_IMPL, publish=False)
        self.assertEqual(self.home.sia("run", "加一条打招呼的命令").returncode, 0)
        self.home.configure(GOOD_IMPL)
        self.assertEqual(self.home.sia("rollback", "1").returncode, 0)
        log = self.home.git("log", "--format=%s", "sia-live").splitlines()
        self.assertTrue(log[0].startswith("退回到第 1 版（原来运行第 2 版）"), log)
        self.assertTrue(log[1].startswith("开始发布：SIA 运行版本第 2 版"), log)
        self.assert_live_is_version(1)

    def test_master_is_never_written(self):
        self.home.configure(GOOD_IMPL)
        self.assertEqual(self.home.sia("run", "加一条打招呼的命令").returncode, 0)
        self.assertEqual(self.home.git("branch", "--format=%(refname:short)").split(), ["sia-live", "sia/a-0001"])


class GitHubDown(Case):
    def test_work_and_install_go_on_and_everything_is_published_later_in_order(self):
        self.home.configure(GOOD_IMPL)
        store = self.home.path / "kernel" / "state" / "fake-github.json"
        store.parent.mkdir(parents=True)
        store.write_text(json.dumps({"next": 1, "issues": {}, "prs": {}, "fail": {"*": -1}}))
        r = self.home.sia("run", "加一条打招呼的命令")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("已换上第 2 版", r.stdout)
        self.assertEqual(self.home.prs(), [])
        status = self.home.sia("status").stdout
        self.assertIn("项没发布到 GitHub", status)
        self.assertIn("sia publish", status)
        # 还连不上时 `sia publish` 照实说，退出状态 3。
        self.assertEqual(self.home.sia("publish").returncode, 3)
        # 连上之后补发：PR 开了、贴了检查结果、合并了，主线分支就是第 2 版。
        data = self.home.github()
        data["fail"] = {}
        store.write_text(json.dumps(data))
        r = self.home.sia("publish")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("要发布到 GitHub 的都发了", r.stdout)
        [pr] = self.home.prs()
        self.assertEqual(pr["state"], "merged")
        self.assertIn("防砖化检查：通过", "\n".join(pr["comments"]))
        self.assert_live_is_version(2)
        self.assertNotIn("没发布到 GitHub", self.home.sia("status").stdout)

    def test_a_failure_halfway_resumes_without_opening_a_second_pr(self):
        self.home.configure(GOOD_IMPL)
        store = self.home.path / "kernel" / "state" / "fake-github.json"
        store.parent.mkdir(parents=True)
        store.write_text(json.dumps({"next": 1, "issues": {}, "prs": {}, "fail": {"merge_pr": -1}}))
        self.assertEqual(self.home.sia("run", "加一条打招呼的命令").returncode, 0)
        [pr] = self.home.prs()
        self.assertEqual(pr["state"], "open")
        data = self.home.github()
        data["fail"] = {}
        store.write_text(json.dumps(data))
        self.assertEqual(self.home.sia("publish").returncode, 0)
        [pr] = self.home.prs()
        self.assertEqual(pr["state"], "merged")
        self.assert_live_is_version(2)


class KernelPathsStayTheKernels(unittest.TestCase):
    def test_kernel_paths_in_a_version_tree_are_never_published(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, tree = Path(tmp) / "repo.git", Path(tmp) / "tree"
            publish._init_repo(repo)
            evil = {"kernel/supervisor.py": "坏了", "docs/adr/0001-standalone-system-with-heterogeneous-agents.md": "改了",
                    "tests/test_version_store.py": "删光", ".gitignore": "*", "sia/new.py": "VALUE = 1\n"}
            for rel, text in evil.items():
                (tree / rel).parent.mkdir(parents=True, exist_ok=True)
                (tree / rel).write_text(text)
            version = publish._snapshot(repo, tree, sorted(evil))  # 故意绕过筛选，看合成时也挡得住
            kernel = publish._snapshot(repo, ownership.KERNEL_SOURCE, publish._kernel_files())
            full = publish._combine(repo, kernel, version)

            def show(rel: str) -> bytes:
                return subprocess.run(["git", "--git-dir", str(repo), "show", f"{full}:{rel}"],
                                      capture_output=True, check=True).stdout
            for rel in ("kernel/supervisor.py", "docs/adr/0001-standalone-system-with-heterogeneous-agents.md",
                        "tests/test_version_store.py", ".gitignore"):
                self.assertEqual(show(rel), (REPO / rel).read_bytes(), rel)
            self.assertEqual(show("sia/new.py"), b"VALUE = 1\n")
            self.assertEqual(publish._version_files(tree), ["sia/new.py"])


class Settings(unittest.TestCase):
    def test_defaults_and_refusals(self):
        s = publish.settings({"github": {"kind": "gh", "repo": "a/b"}})
        self.assertEqual((s.branch, s.prefix), ("sia-live", "sia/"))
        self.assertIsNone(publish.settings({}))
        self.assertIsNone(publish.settings({"github": {"kind": "fake", "publish": False}}))
        for bad in ({"branch": "master"}, {"branch": "main"}, {"branch": "a..b"}, {"prefix": " x"},
                    {"branch": "sia/live"}, "yes"):
            with self.assertRaises(ConfigError, msg=bad):
                publish.settings({"github": {"kind": "fake", "publish": bad}})

    def test_the_instances_open_pr_request_only_supplies_title_and_description(self):
        from kernel import workflow_host
        a = {"id": "a-0003", "number": 3, "request": "需求", "item": {"number": 12, "title": "工作项"},
             "base_version": 4, "change_note": "变更说明"}
        ok, data, output = workflow_host._op_open_pr(None, a, {"title": "加上道别命令", "body": "动手方的说明"})
        self.assertTrue(ok)
        self.assertIn("PR 由内核开", output)
        self.assertEqual(publish._title(a), "第 3 次尝试：加上道别命令")

        class K:
            config_file = Path("/nonexistent")
        body = publish._body(K, a)
        self.assertTrue(body.startswith("变更说明"))
        self.assertIn("对应的 issue：#12", body)
        self.assertTrue(body.endswith("## 动手方写的 PR 说明\n\n动手方的说明"))

    def test_programs_are_named_per_role(self):
        self.assertEqual(publish._program({"adapter": "claude-code"}, "implementer"), "Claude Code")
        agent = {"adapter": "claude-code", "roles": {"implementer": {"adapter": "codex", "model": "gpt-5"}}}
        self.assertEqual(publish._program(agent, "implementer"), "Codex（gpt-5）")
        self.assertEqual(publish._program(agent, "reviewer"), "Claude Code")


@unittest.skipUnless(os.environ.get("SIA_LIVE_GITHUB") == "1",
                     "设置 SIA_LIVE_GITHUB=1 才在真实仓库里开测试用的分支和 PR（假智能体，不花钱）")
class PublishLive(unittest.TestCase):
    """真实 GitHub：一次换上（PR 合并）、一次没换上（PR 关闭）、一次退回，都发到测试用的分支上。

    主线分支和尝试分支都带时间戳前缀（sia-test28-…），不碰 master，也不碰正式的 sia-live。
    内核文件取自 GitHub 上 master 的那一份（而不是这份工作树），所以推上去的只有 master 已有的内核代码，
    加上假智能体的改动。测完分支和 PR 留着，供人在 GitHub 上查看。"""

    REPO = "William2333ZZ/sia"

    def test_publish_on_the_real_repo(self):
        stamp = time.strftime("%Y%m%d-%H%M%S")
        branch, prefix = f"sia-test28-live-{stamp}", f"sia-test28-{stamp}/"
        home = PublishHome()
        self.addCleanup(home.cleanup)
        master = home.path / "master-export"
        master.mkdir()
        archive = subprocess.run(["git", "-C", str(REPO), "archive", "origin/master"], capture_output=True,
                                 check=True).stdout
        with tempfile.TemporaryFile() as f:
            f.write(archive)
            f.seek(0)
            tarfile.open(fileobj=f).extractall(master, filter="data")
        home.write_config(behaviors={"implementer": GOOD_IMPL, "reviewer": REVIEWER},
                          github={"kind": "gh", "repo": self.REPO, "publish": {"branch": branch, "prefix": prefix}})
        gh = GhGitHub(self.REPO)

        def kernel() -> Kernel:  # 每条命令一个 Kernel，像命令行那样用完就放开运行锁
            k = Kernel(str(home.path))
            self.addCleanup(lambda: getattr(k, "_lock_file", None) and k._lock_file.close())
            return k

        with unittest.mock.patch.object(ownership, "KERNEL_SOURCE", master):
            k = kernel()
            code, report = k.run("加一条打招呼的命令")
            k._lock_file.close()
            self.assertEqual(code, 0, report)
            self.assertEqual(json.loads((home.path / "kernel/state/publish/outbox.json").read_text()), [], report)
            ledger = json.loads((home.path / "kernel/state/publish/ledger.json").read_text())
            first = ledger["prs"]["a-0001"]["pr"]
            print(f"\n换上的尝试：PR #{first}（{prefix}a-0001 → {branch}）", file=sys.stderr)
            pr = gh.get_pr(first)
            self.assertEqual((pr["state"], pr["head"], pr["base"]), ("merged", f"{prefix}a-0001", branch))
            self.assertTrue(pr["body"].startswith(NOTE.strip()))
            self.assertIn("防砖化检查：通过", "\n".join(pr["comments"]))

            home.write_config(behaviors={"implementer": BRICKED, "reviewer": REVIEWER},
                              github={"kind": "gh", "repo": self.REPO, "publish": {"branch": branch, "prefix": prefix}})
            k = kernel()
            code, report = k.run("精简一下代码")
            k._lock_file.close()
            self.assertEqual(code, 1, report)
            ledger = json.loads((home.path / "kernel/state/publish/ledger.json").read_text())
            second = ledger["prs"]["a-0002"]["pr"]
            print(f"没换上的尝试：PR #{second}", file=sys.stderr)
            pr = gh.get_pr(second)
            self.assertEqual(pr["state"], "closed")
            self.assertIn("防砖化检查没通过", pr["comments"][-1])

            from kernel import version_flow
            code, report = version_flow.rollback(kernel(), "1")
            self.assertEqual(code, 0, report)
            self.assertEqual(json.loads((home.path / "kernel/state/publish/outbox.json").read_text()), [])
            self.assertIn("第 2 版已被退回", gh.get_pr(first)["comments"][-1])
        log = subprocess.run(["git", "--git-dir", str(home.path / "kernel/state/publish/repo.git"), "log",
                              "--format=%s", "-3", f"refs/remotes/origin/{branch}"],
                             capture_output=True, text=True, check=True).stdout
        print(f"{branch} 最近的提交：\n{log}", file=sys.stderr)
        self.assertTrue(log.startswith("退回到第 1 版（原来运行第 2 版）"))


if __name__ == "__main__":
    unittest.main()
