"""Kernel Line 接进正在运行的流程之后的样子（ADR-0023；kernel/kernel_flow.py）。

假智能体、假 GitHub。Kernel 仓库是测试里新建的 git 仓库（从这份代码复制），先用 `sia switch-kernel` 存进
Kernel 存储，再让一个标着 kernel-line 的工作项去改它。批准之后的“现有的检查”只跑一小部分（suite_names），
不然这份测试会把自己再跑一遍。一条命令重跑：
    python3 -m unittest tests.test_kernel_flow -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from kernel import kernel_approval, kernel_flow, kernel_line
from tests.test_kernel_switch import GIT
from tests.test_parallel import REPO, SIA, Home, impl_writes

ADDED = ("import unittest\n\nfrom kernel import query\n\n\nclass Added(unittest.TestCase):\n"
         "    def test_query_is_there(self):\n        self.assertTrue(hasattr(query, 'versions'))\n")
QUICK = ["tests.test_kernel_approval"]  # 当“现有的检查”跑的那一小部分
QUERY_SUITE = "tests.test_version_store.QueryTest"  # 用到查询接口的一小组


def make_repo(root: Path) -> Path:
    repo = root / "kernel-repo"
    shutil.copytree(REPO, repo, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc", "results", ".claude"))
    subprocess.run([*GIT, "init", "-q", "-b", "master", str(repo)], check=True)
    subprocess.run([*GIT, "-C", str(repo), "add", "-A"], check=True)
    subprocess.run([*GIT, "-C", str(repo), "commit", "-q", "-m", "k1"], check=True)
    subprocess.run([*GIT, "-C", str(repo), "tag", "k1"], check=True)
    return repo


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-kflow-")))
        cls.repo = make_repo(cls.tmp)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self) -> None:
        self.home = Home()
        self.addCleanup(self.home.cleanup)

    def start(self, files: dict, line: dict | None = {}, guard: bool = True, title: str = "给 Kernel 加一条检查") -> int:
        """建好主目录、存好 Kernel、把 master 推到假 GitHub，再提一个标着 kernel-line 的工作项并批准。"""
        if files is not None:
            self.home.setup({1: impl_writes(files)}, parallel=2)
        if line is not None:
            cfg = json.loads((self.home.kernel / "config.json").read_text())
            cfg["kernel_line"] = {"enabled": True, "suite_names": QUICK, **line}
            (self.home.kernel / "config.json").write_text(json.dumps(cfg, ensure_ascii=False))
        r = self.home.sia("switch-kernel", "k1", "--repo", str(self.repo))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.base = self.current()
        subprocess.run(["git", "-C", str(self.repo), "push", "-q", str(self.home.gh._repo()), "k1^{commit}:refs/heads/master"],
                       check=True)
        if guard:
            self.guard_beats()
        n = self.home.gh.create_issue(title, "验收条件：多一个测试文件。", labels=("kernel-line",))
        r = self.home.sia("approve", str(n))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return n

    def guard_beats(self) -> None:
        f = self.home.kernel / "guard" / "state.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"good": self.base}))

    def current(self) -> str:
        return json.loads((self.home.kernel / "kernels" / "current.json").read_text())["current"]

    def serve(self):
        r = self.home.sia("serve", "--until-idle", timeout=900)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        return r

    def run_(self) -> dict:
        return self.home.attempts()[0]

    def master_has(self, rel: str) -> bool:
        return subprocess.run(["git", "--git-dir", str(self.home.gh._repo()), "cat-file", "-e", f"master:{rel}"],
                              capture_output=True).returncode == 0

    def waiting(self) -> list[dict]:
        return kernel_approval.pending(kernel_approval.state_dir(self.home.kernel))


class ApprovedChangeIsSwitchedIn(Case):
    def test_from_labelled_item_to_running_kernel_and_only_after_a_fingerprint_approval(self):
        n = self.start({"tests/added/test_added.py": ADDED}, guard=False)
        self.serve()
        a = self.run_()
        self.assertEqual((a["kind"], a["status"], a["phase"]), ("kernel", "waiting", "kernel_waiting"), a["reason"])
        self.assertEqual(self.current(), self.base)              # 没批准：什么都没换
        self.assertFalse(self.master_has("tests/added/test_added.py"))
        fp = a["kernel_line"]["fingerprint"]

        # 摘要：指纹、动了什么、只跑了一部分所以不算数、PR 开着
        text = self.home.sia("kernel-pending").stdout
        self.assertIn(fp[:12], text)
        self.assertIn("新加了 1 个文件：`tests/added/test_added.py`", text)
        self.assertIn("走过去再走回来：批准之后、换上之前才跑", text)
        self.assertEqual(self.home.events("kernel_checks_started"), [])   # 批准之前，候选的代码一行都没运行
        pr = self.home.gh.get_pr(a["kernel_line"]["pr"])
        self.assertEqual((pr["state"], pr["base"], pr["head"]), ("open", "master", "kernel/a-0001"))
        self.assertIn(fp[:12], pr["body"])

        # 派活进程再转多少圈也不会自己批
        self.serve()
        self.assertEqual(self.run_()["status"], "waiting")
        self.assertEqual(len(self.waiting()), 1)

        # 指纹不对不记；`sia accept` 这类普通待办的命令够不着它
        r = self.home.sia("approve-kernel", "a-0001", "0" * 12)
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("指纹对不上", r.stdout)
        self.assertNotIn("a-0001", self.home.sia("inbox").stdout)

        # 批了，但看护程序不在位：先不换
        r = self.home.sia("approve-kernel", "a-0001", fp[:12], "看过摘要和 PR")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.home.sia("resume", "1", timeout=300)
        a = self.run_()
        self.assertEqual(a["status"], "waiting")
        self.assertIn("看护程序不在位", a["reason"])
        self.assertEqual(self.current(), self.base)
        self.assertEqual(self.home.events("kernel_checks_started"), [])

        # 看护程序在位了：派活进程自己接着做，合并、换上
        self.guard_beats()
        self.serve()
        a = self.run_()
        self.assertEqual((a["status"], a["phase"]), ("succeeded", "done"), a["reason"])
        now = self.current()
        self.assertNotEqual(now, self.base)
        self.assertEqual(now, a["kernel_line"]["installed"])
        state = json.loads((self.home.kernel / "kernels" / "current.json").read_text())
        self.assertEqual(state["previous"], self.base)                       # 一条命令就能回去
        self.assertTrue((self.home.kernel / "kernels" / now / "tests" / "added" / "test_added.py").is_file())
        self.assertTrue(self.master_has("tests/added/test_added.py"))
        self.assertEqual(self.home.gh.get_pr(a["kernel_line"]["pr"])["state"], "merged")
        self.assertEqual(self.home.gh.get_issue(n)["state"], "closed")
        self.assertEqual(self.waiting(), [])
        # 留痕：谁、对哪个指纹、看的什么摘要
        rec = [r for r in kernel_approval.records(kernel_approval.state_dir(self.home.kernel)) if r["kind"] == "verdict"]
        self.assertEqual([(r["by"], r["verdict"], r["fingerprint"]) for r in rec], [("coordinator", "approve", fp)])
        self.assertIn("新加了 1 个文件", rec[0]["summary"])
        self.assertEqual(a["kernel_line"]["evidence"]["roundtrip"], True)
        self.assertIn("只跑了一部分", a["kernel_line"]["evidence"]["old_tests"])   # 测试里只跑了一小部分：不冒充全量
        self.assertEqual(a["kernel_line"]["counts"]["new_tests"], 1)
        self.assertIn("试用期", self.home.sia("switch-kernel", "--back").stdout + a["reason"])


class Refused(Case):
    def test_a_frozen_file_never_gets_as_far_as_approval(self):
        n = self.start({"kernel/launcher.py": "READ_ALLOWLIST = ('/',)\n", "tests/added/test_added.py": ADDED})
        self.serve()
        a = self.run_()
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertIn("静态把关没过", a["reason"])
        self.assertIn("kernel/launcher.py", a["reason"])
        self.assertEqual(self.waiting(), [])
        self.assertEqual(self.current(), self.base)
        self.assertIn("sia-failed", self.home.gh.get_issue(n)["labels"])
        self.assertEqual(self.home.events("kernel_checks_started"), [])  # 候选的代码一行都没运行

    def test_a_summary_too_long_for_a_pr_is_refused_outright(self):
        # 每一行、总行数都在把关的上限以内，但加起来超过 GitHub 的 PR 正文上限：直接拒并说明，不进“开 PR 失败、暂停、再试”的循环。
        big = ADDED + "".join(f"# {i:04d} " + "x" * 140 + "\n" for i in range(500))
        self.start({"tests/added/test_added.py": big})
        self.serve()
        a = self.run_()
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertIn("放不下", a["reason"])
        self.assertEqual(self.waiting(), [])
        self.assertEqual(self.home.events("kernel_pr_failed"), [])

    def test_mixing_sia_files_into_a_kernel_change_is_refused(self):
        self.start({"sia/extra.py": "X = 1\n", "tests/added/test_added.py": ADDED})
        self.serve()
        a = self.run_()
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertIn("两种路径不能混", a["reason"])

    def test_rejected_by_the_approver_closes_the_pr_and_changes_nothing(self):
        self.start({"tests/added/test_added.py": ADDED})
        self.serve()
        fp = self.run_()["kernel_line"]["fingerprint"]
        self.assertEqual(self.home.sia("reject-kernel", "a-0001", fp[:12]).returncode, 2)  # 否掉要写原因
        r = self.home.sia("reject-kernel", "a-0001", fp[:12], "这个测试没用")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.serve()
        a = self.run_()
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertIn("这个测试没用", a["reason"])
        self.assertEqual(self.current(), self.base)
        self.assertFalse(self.master_has("tests/added/test_added.py"))
        self.assertEqual(self.home.gh.get_pr(a["kernel_line"]["pr"])["state"], "closed")
        self.assertEqual(self.waiting(), [])

    def test_a_new_check_that_fails_is_refused(self):
        self.start({"tests/added/test_added.py": ADDED.replace("assertTrue(hasattr", "assertFalse(hasattr")})
        self.serve()
        fp = self.run_()["kernel_line"]["fingerprint"]
        self.assertEqual(self.home.sia("approve-kernel", "a-0001", fp[:12]).returncode, 0)
        self.serve()   # 批了也要先过检查才换
        a = self.run_()
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertIn("候选新加的检查没过", a["reason"])
        self.assertEqual(self.current(), self.base)
        self.assertFalse(self.master_has("tests/added/test_added.py"))
        self.assertEqual(self.home.gh.get_pr(a["kernel_line"]["pr"])["state"], "closed")
        self.assertEqual(self.waiting(), [])


    def test_the_old_checks_failing_on_the_candidate_is_refused(self):
        # 候选把查询接口改坏了：现有的检查跑候选没过，批了也不换。
        query = (REPO / "kernel" / "query.py").read_text() + "\n\ndef versions(home):\n    return ()\n"
        self.start({"kernel/query.py": query}, line={"suite_names": [QUERY_SUITE]})
        self.serve()
        fp = self.run_()["kernel_line"]["fingerprint"]
        self.assertEqual(self.home.sia("approve-kernel", "a-0001", fp[:12]).returncode, 0)
        self.serve()
        a = self.run_()
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertIn("现有的检查跑候选没过", a["reason"])
        self.assertNothingChanged(a)

    def test_the_roundtrip_failing_is_refused(self):
        # 候选一导入就出错：新 Kernel 连一次 Run 都做不了，走过去再走回来没过。
        # 候选报错的话、工作项的标题都是实例或别人写的：进拒绝原因、PR 标题和评论之前要洗干净。
        query = (REPO / "kernel" / "query.py").read_text() + "\n\nassert False, '候选坏了\\x1b[31m<b>红</b>'\n"
        self.start({"kernel/query.py": query}, title="加一条\x1b[2J<img src=x> 检查")
        self.serve()
        pr = self.home.gh.get_pr(self.run_()["kernel_line"]["pr"])
        self.assertNotIn("\x1b", pr["title"])
        self.assertNotIn("<img", pr["title"])
        self.assertIn("&lt;img", pr["title"])
        fp = self.run_()["kernel_line"]["fingerprint"]
        self.assertEqual(self.home.sia("approve-kernel", "a-0001", fp[:12]).returncode, 0)
        self.serve()
        a = self.run_()
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertIn("走过去再走回来没过", a["reason"])
        self.assertIn("候选坏了", a["reason"])
        self.assertNotIn("\x1b", a["reason"])
        self.assertNotIn("<b>", a["reason"])
        self.assertNothingChanged(a)

    def test_a_check_that_does_not_finish_in_time_is_refused_and_nothing_is_left_running(self):
        # 新加的测试自己睡着，还放出一个另起会话的子进程（杀进程组杀不到它）：到时间按没过处理，两个都要结束。
        token = f"kflow-stray-{os.getpid()}-{id(self)}"
        slow = ("import subprocess, sys, time, unittest\n\n\nclass Added(unittest.TestCase):\n"
                "    def test_sleeps(self):\n"
                f"        subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)  # {token}'],\n"
                "                         start_new_session=True)\n"
                "        time.sleep(600)\n")
        self.addCleanup(lambda: subprocess.run(["pkill", "-9", "-f", token], capture_output=True))
        self.start({"tests/added/test_added.py": slow}, line={"checks_timeout_seconds": 10})
        self.serve()
        fp = self.run_()["kernel_line"]["fingerprint"]
        self.assertEqual(self.home.sia("approve-kernel", "a-0001", fp[:12]).returncode, 0)
        self.serve()
        a = self.run_()
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertIn("还没跑完", a["reason"])
        self.assertNothingChanged(a)
        self.assertEqual(subprocess.run(["pgrep", "-f", token], capture_output=True, text=True).stdout, "")

    def test_candidate_code_does_not_run_before_approval_and_then_only_inside_a_box(self):
        # 绊线：新加的测试一导入就往外面写一个文件。走到等批准、再转几圈，都不该有这个文件；
        # 批准之后它在外层沙箱里跑，往一次性目录之外写不进去，所以检查没过、文件还是没有。
        mark = self.tmp / f"tripwire-{id(self)}"
        trip = f"import pathlib\n\npathlib.Path({str(mark)!r}).write_text('ran')\n" + ADDED
        self.start({"tests/added/test_added.py": trip})
        self.serve()
        self.serve()
        a = self.run_()
        self.assertEqual((a["status"], a["phase"]), ("waiting", "kernel_waiting"), a["reason"])
        self.assertFalse(mark.exists(), "批准之前候选的代码被运行了")
        self.assertEqual(self.home.sia("approve-kernel", "a-0001", a["kernel_line"]["fingerprint"][:12]).returncode, 0)
        self.serve()
        a = self.run_()
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertIn("候选新加的检查没过", a["reason"])
        self.assertFalse(mark.exists(), "新加的测试写到了一次性目录之外")
        self.assertNothingChanged(a)

    def test_a_candidate_changed_after_approval_is_refused(self):
        self.start({"tests/added/test_added.py": ADDED})
        self.serve()
        a = self.run_()
        fp = a["kernel_line"]["fingerprint"]
        cand = self.home.kernel / "state" / "kernel_line" / "candidates" / "a-0001" / "tree"
        target = cand / "tests" / "added" / "test_added.py"
        self.assertFalse(os.access(target, os.W_OK))                 # 冻结的那份是只读的
        self.assertFalse(os.access(target.parent, os.W_OK))
        self.assertEqual(self.home.sia("approve-kernel", "a-0001", fp[:12]).returncode, 0)
        os.chmod(target, 0o644)
        target.write_text(ADDED + "\n# 批准之后被改了\n")
        self.serve()
        a = self.run_()
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertIn("指纹对不上", a["reason"])
        self.assertEqual(self.home.events("kernel_checks_started"), [])
        self.assertNothingChanged(a)

    def test_a_stored_kernel_already_sitting_under_the_name_must_match_the_fingerprint(self):
        # 存储里已经有一个叫 kl-<Run>-<指纹前 8 位> 的目录，内容却不是批准的那棵树：不认它。
        self.start({"tests/added/test_added.py": ADDED})
        self.serve()
        fp = self.run_()["kernel_line"]["fingerprint"]
        store = self.home.kernel / "kernels"
        shutil.copytree(store / self.base, store / f"kl-a-0001-{fp[:8]}")
        self.assertEqual(self.home.sia("approve-kernel", "a-0001", fp[:12]).returncode, 0)
        self.serve()
        a = self.run_()
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertIn("指纹", a["reason"])
        self.assertNothingChanged(a)

    def assertNothingChanged(self, a: dict) -> None:
        self.assertEqual(self.current(), self.base)
        self.assertFalse(self.master_has("tests/added/test_added.py"))
        if a["kernel_line"].get("pr"):
            self.assertEqual(self.home.gh.get_pr(a["kernel_line"]["pr"])["state"], "closed")
        self.assertEqual(self.waiting(), [])
        self.assertEqual(list((self.home.path / "work").glob("*-k[cb][ho]*")), [])   # 检查用的目录清掉了


class InsideTheBox(Case):
    def test_new_checks_see_a_bare_environment_and_cannot_reach_the_kernel_home_or_the_network(self):
        sleeper = subprocess.Popen(["/bin/sleep", "900"])          # 盒子外面的一个进程（同一个用户的）
        self.addCleanup(lambda: (sleeper.kill(), sleeper.wait()))
        work = self.home.path / "work"
        boxed = ("import os, signal, socket, subprocess, unittest\n\n\nclass Added(unittest.TestCase):\n"
                 "    def test_boxed(self):\n"
                 # 盒子是它自己的一次性目录，里面只有候选；旧 Kernel 和“现有的检查”用的那两份不在里面，也找不到
                 "        self.assertLessEqual(set(os.listdir('..')), {'home', 'new', 'tmp', 'added.json'})\n"
                 f"        with self.assertRaises(PermissionError):\n            os.listdir({str(work)!r})\n"
                 f"        with self.assertRaises(PermissionError):\n            open({str(work / 'probe')!r}, 'w')\n"
                 "        with self.assertRaises(PermissionError):\n            open('../../probe', 'w')\n"
                 # 给盒子外面的进程发信号、让系统服务替自己做事：都不行
                 f"        with self.assertRaises(PermissionError):\n            os.kill({sleeper.pid}, signal.SIGTERM)\n"
                 "        for argv in (['/bin/launchctl', 'list'],\n"
                 "                     ['/usr/bin/osascript', '-e', 'tell application \"System Events\" to get name of first process'],\n"
                 "                     ['/usr/bin/open', '-g', __file__]):\n"
                 "            r = subprocess.run(argv, capture_output=True, text=True, timeout=60)\n"
                 "            self.assertNotEqual(r.returncode, 0, argv)\n"
                 f"        with self.assertRaises(PermissionError):\n            open({str(self.home.kernel / 'config.json')!r}).read()\n"
                 f"        with self.assertRaises(PermissionError):\n            os.listdir({str(self.home.kernel)!r})\n"
                 f"        with self.assertRaises(PermissionError):\n            open({str(self.tmp / 'outside')!r}, 'w')\n"
                 f"        with self.assertRaises(PermissionError):\n            os.listdir({os.path.expanduser('~')!r})\n"
                 "        with self.assertRaises(OSError):\n"
                 "            socket.create_connection(('127.0.0.1', 9), timeout=2)\n"
                 # 环境是从零写的；SIA_KCHECK 是清理进程用的一次性记号，SIA_KBOX 告诉 bin/test --added 已经在外层沙箱里了
                 "        allowed = {'PATH', 'HOME', 'TMPDIR', 'LANG', 'LC_ALL', 'LC_CTYPE', 'SIA_KCHECK', 'SIA_KBOX', 'LOGNAME',\n"
                 "                   '__CF_USER_TEXT_ENCODING', 'PYTHONDONTWRITEBYTECODE'}\n"
                 "        self.assertLessEqual(set(os.environ), allowed)\n"
                 f"        self.assertNotEqual(os.environ['HOME'], {os.path.expanduser('~')!r})\n"
                 "        open(os.path.join(os.environ['TMPDIR'], 'scratch'), 'w').close()   # 一次性目录里可以写\n")
        self.start({"tests/added/test_added.py": boxed})
        self.serve()
        a = self.run_()
        text = self.home.sia("kernel-pending").stdout
        self.assertIn("只跑一部分", text)                        # 配了 suite_names：摘要里写明不是全量
        self.assertIn(QUICK[0], text)
        self.assertEqual(self.home.sia("approve-kernel", "a-0001", a["kernel_line"]["fingerprint"][:12]).returncode, 0)
        env = {**os.environ, "GH_TOKEN": "不该带进去", "ANTHROPIC_API_KEY": "不该带进去", "HTTPS_PROXY": "http://127.0.0.1:1"}
        r = subprocess.run([*SIA, "--home", str(self.home.path), "serve", "--until-idle"], capture_output=True,
                           text=True, timeout=900, env=env)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        a = self.run_()
        self.assertEqual((a["status"], a["phase"]), ("succeeded", "done"), a["reason"])
        self.assertNotEqual(self.current(), self.base)
        self.assertEqual(list((self.home.path / "work").glob("*-k[cb][ho]*")), [])
        self.assertIsNone(sleeper.poll())                           # 盒子外面的进程还活着
        self.assertFalse((work / "probe").exists())
        started = self.home.events("kernel_checks_started")[0]
        self.assertEqual((started["boxed"], started["unboxed"]), (["new_tests"], ["roundtrip", "old_tests"]))


class RolledBackByTheGuard(Case):
    def test_a_rollback_the_guard_did_not_live_to_record_still_closes_the_line(self):
        # 看护程序改完 current.json、还没来得及写事件就没了：Kernel 认 current.json 里它留下的标记。
        self.start({"tests/added/test_added.py": ADDED})
        f = self.home.kernel / "kernels" / "current.json"
        state = json.loads(f.read_text())
        state["guard"] = {"rolled_back_from": "kl-a-0009-deadbeef", "why": "心跳停了", "at": "2026-12-10T10:00:00+08:00"}
        f.write_text(json.dumps(state))
        self.assertEqual(self.home.events("guard_rolled_back"), [])
        self.assertIn("关闸", self.home.sia("kernel-pending").stdout)
        self.serve()
        a = self.run_()
        self.assertEqual(a["status"], "failed", a["reason"])
        self.assertIn("关闸", a["reason"])
        self.assertEqual(self.home.sia("reopen-kernel-line").returncode, 0)
        self.assertNotIn("关闸", self.home.sia("kernel-pending").stdout)   # 同一个标记不会再把闸关上


    def test_the_line_closes_and_that_fingerprint_is_never_switched_in_again(self):
        self.home.setup({n: impl_writes({"tests/added/test_added.py": ADDED}) for n in (1, 2, 3)}, parallel=2)
        self.start(None)
        self.serve()
        fp = self.run_()["kernel_line"]["fingerprint"]
        self.assertEqual(self.home.sia("approve-kernel", "a-0001", fp[:12]).returncode, 0)
        self.serve()
        kid = self.current()
        self.assertNotEqual(kid, self.base)

        # 看护程序把它退回了（基础设施出事）
        from guard import __main__ as guard_shell
        self.assertTrue(guard_shell.apply_rollback(guard_shell.Paths(self.home.path),
                                                   {"do": "rollback", "from": kid, "to": self.base, "why": "心跳停了"}))
        self.assertEqual(self.current(), self.base)

        # 一、把那个 Run 拿回来续做（模拟换到最后一步进程没了）：不会把被退回的那份再换上
        f = self.home.kernel / "state" / "attempts" / "a-0001.json"
        a = json.loads(f.read_text())
        a.update(status="stopped", phase="kernel_waiting")
        f.write_text(json.dumps(a, ensure_ascii=False))
        self.home.sia("resume", "1", timeout=300)
        self.assertEqual(self.current(), self.base)
        self.assertEqual(self.run_()["status"], "failed")
        self.assertIn("退回", self.run_()["reason"])

        # 二、这条 Line 关闸：新的工作项不开工改 Kernel，报告里告诉决定方
        n2 = self.home.gh.create_issue("再加一条检查", "验收条件：多一个测试文件。", labels=("kernel-line",))
        self.assertEqual(self.home.sia("approve", str(n2)).returncode, 0)
        self.serve()
        second = self.home.attempts()[1]
        self.assertEqual(second["status"], "failed", second["reason"])
        self.assertIn("关闸", second["reason"])
        self.assertIn("reopen-kernel-line", second["reason"])
        self.assertEqual(self.waiting(), [])
        self.assertIn("关闸", (self.home.kernel / "channel" / "reports.md").read_text())
        self.assertIn("关闸", self.home.sia("kernel-pending").stdout)

        # 三、人处理完、开闸；同样内容的候选（同一个指纹）仍然不换
        r = self.home.sia("reopen-kernel-line")
        self.assertEqual(r.returncode, 0, r.stdout)
        n3 = self.home.gh.create_issue("又加一条检查", "验收条件：多一个测试文件。", labels=("kernel-line",))
        self.assertEqual(self.home.sia("approve", str(n3)).returncode, 0)
        self.serve()
        third = self.home.attempts()[2]
        self.assertEqual(third["status"], "failed", third["reason"])
        self.assertIn("退回过", third["reason"])
        self.assertEqual(third["kernel_line"].get("fingerprint", fp), fp)
        self.assertEqual(self.current(), self.base)
        self.assertEqual(self.waiting(), [])


class MergedButNotRecorded(Case):
    def test_a_crash_between_recording_and_switching_is_finished_not_called_a_rollback(self):
        # 记下了“要换成哪一份”，还没改 current.json 进程就没了：它从来没被换上过，续做时接着换，不当成“被退回”。
        self.start({"tests/added/test_added.py": ADDED})
        self.serve()
        fp = self.run_()["kernel_line"]["fingerprint"]
        self.assertEqual(self.home.sia("approve-kernel", "a-0001", fp[:12]).returncode, 0)
        f = self.home.kernel / "state" / "attempts" / "a-0001.json"
        a = json.loads(f.read_text())
        a["kernel_line"].update(installed=f"kl-a-0001-{fp[:8]}", replaced=self.base, approved="看过了")
        f.write_text(json.dumps(a, ensure_ascii=False))
        self.serve()
        a = self.run_()
        self.assertEqual((a["status"], a["phase"]), ("succeeded", "done"), a["reason"])
        self.assertEqual(self.current(), f"kl-a-0001-{fp[:8]}")
        self.assertEqual(len(self.home.events("kernel_checks_passed")), 1)   # 检查照样跑过才换


    def test_master_already_holding_the_candidate_counts_as_merged(self):
        # 上一次合并成了、还没记下就死了：master 上已经是候选的内容。续做时认得出，接着换上，不卡住。
        self.start({"tests/added/test_added.py": ADDED})
        self.serve()
        a = self.run_()
        fp = a["kernel_line"]["fingerprint"]
        gh = str(self.home.gh._repo())
        subprocess.run(["git", "--git-dir", gh, "update-ref", "refs/heads/master", a["kernel_line"]["head"]], check=True)
        self.assertTrue(self.master_has("tests/added/test_added.py"))
        self.assertEqual(self.home.sia("approve-kernel", "a-0001", fp[:12]).returncode, 0)
        self.serve()
        a = self.run_()
        self.assertEqual((a["status"], a["phase"]), ("succeeded", "done"), a["reason"])
        self.assertEqual(self.current(), a["kernel_line"]["installed"])
        self.assertTrue(a["kernel_line"]["merged"])


class OffByDefault(Case):
    def test_without_the_switch_a_labelled_item_is_an_ordinary_run(self):
        self.start({"sia/extra.py": "X = 1\n"}, line=None)
        self.serve()
        a = self.run_()
        self.assertNotIn("kind", a)
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertEqual(self.current(), self.base)
        self.assertEqual(self.home.sia("kernel-pending").stdout.strip(), "没有等批准的 Kernel 改动。")

    def test_without_the_switch_touching_the_kernel_is_refused_as_before(self):
        self.start({"kernel/query.py": "X = 1\n"}, line=None)
        self.serve()
        a = self.run_()
        self.assertEqual(a["status"], "failed")
        self.assertIn("归内核", a["reason"])


class GuardHooks(Case):
    def test_guard_alerts_reach_the_decision_maker_once(self):
        self.start({"sia/extra.py": "X = 1\n"}, line=None)
        alert = self.home.kernel / "guard" / "ALERT.md"
        alert.write_text("## 12月10日\n\n试用期里的 Kernel kX 出事了：起不来。\n\n")
        self.serve()
        self.home.sia("serve", "--until-idle", timeout=300)
        reports = (self.home.kernel / "channel" / "reports.md").read_text()
        self.assertEqual(reports.count("试用期里的 Kernel kX 出事了"), 1)

    def test_sia_stop_leaves_the_stopped_mark_when_the_guard_is_installed(self):
        # 装了看护之后，`sia stop` 停下来的东西不能被看护当成“崩了”又启动起来：留同一个“已停”标记。
        self.start({"sia/extra.py": "X = 1\n"}, line=None, guard=False)
        mark = self.home.kernel / "guard" / "stopped"
        self.home.sia("stop")
        self.assertFalse(mark.exists())                      # 没装看护：不凭空建它的目录
        self.assertFalse(mark.parent.exists())
        self.guard_beats()
        r = self.home.sia("stop")
        self.assertTrue(mark.exists(), r.stdout + r.stderr)
        self.assertIn("已停", r.stdout)

    def test_switch_back_to_the_last_good_kernel_the_guard_recorded(self):
        self.start({"sia/extra.py": "X = 1\n"}, line=None, guard=False)
        r = self.home.sia("switch-kernel", "--good")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("还没有记下", r.stdout)
        f = self.home.kernel / "guard" / "state.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"good": self.base}))
        r = self.home.sia("switch-kernel", "--good")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("已经是这一份", r.stdout)


@unittest.skipUnless(Path("/usr/bin/sandbox-exec").exists(), "需要 macOS sandbox-exec")
class InstanceCannotTouchTheGuard(unittest.TestCase):
    def test_an_instance_cannot_write_or_remove_the_stopped_mark(self):
        # 第五轮审查没验证的一条，实测钉住：实例（在它的沙箱里）写不了、删不了、换不掉看护的“已停”标记和状态。
        from kernel import launcher
        home = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-kmark-")))
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        attempt, guard = home / "work" / "a-0001", home / "kernel" / "guard"
        (attempt / "impl").mkdir(parents=True)
        (attempt / "review").mkdir()
        guard.mkdir(parents=True)
        (guard / "state.json").write_text("{}")
        inst = launcher.Instance("implementer", attempt, home / "run" / "a-0001" / "001-implementer")
        launcher.prepare_state(inst)

        def inside(script: str):
            return launcher.run_sandboxed(inst, ["/bin/sh", "-c", script], timeout=30)
        self.assertEqual(inside(f"echo x > {attempt}/impl/ok.txt").returncode, 0)     # 沙箱本身是通的
        self.assertNotEqual(inside(f"echo x > {guard}/stopped").returncode, 0)        # 没有标记时：造不出来
        self.assertFalse((guard / "stopped").exists())
        (guard / "stopped").write_text("{}")
        for script in (f"rm {guard}/stopped", f"mv {guard}/stopped {guard}/gone", f"echo x > {guard}/stopped",
                       f"echo x > {guard}/state.json", f"mv {attempt}/impl/ok.txt {guard}/stopped",
                       f"mv {guard} {home}/kernel/guard2"):
            with self.subTest(script=script):
                self.assertNotEqual(inside(script).returncode, 0)
        inside(f"rm -rf {guard}")                                  # -f 不报错，看结果：什么都没少
        self.assertTrue(guard.is_dir())
        self.assertEqual((guard / "stopped").read_text(), "{}")
        self.assertEqual((guard / "state.json").read_text(), "{}")


class PureParts(unittest.TestCase):
    def test_existing_checks_must_run_and_skip_exactly_what_they_do_on_the_old_kernel(self):
        # ADR-0023 第 4 条之三：先跑“旧测试 × 旧 Kernel”得基准；候选那一遍跑的项、跳过的项必须和基准一样。
        def rows(**status):
            return [{"id": f"tests.t.{name}", "status": s} for name, s in status.items()]
        base = rows(a="ok", b="ok", c="skip")
        self.assertEqual(kernel_flow._against_baseline(base, rows(a="ok", b="ok", c="skip")), "")
        self.assertIn("tests.t.b", kernel_flow._against_baseline(base, rows(a="ok", b="skip", c="skip")))
        self.assertIn("跳过", kernel_flow._against_baseline(base, rows(a="ok", b="skip", c="skip")))
        self.assertIn("tests.t.b", kernel_flow._against_baseline(base, rows(a="ok", c="skip")))        # 少跑了一项
        self.assertIn("tests.t.d", kernel_flow._against_baseline(base, rows(a="ok", b="ok", c="skip", d="ok")))
        self.assertIn("tests.t.c", kernel_flow._against_baseline(base, rows(a="ok", b="ok", c="ok")))   # 基准跳过的现在跑了：也不一样
        self.assertIn("基准", kernel_flow._against_baseline(None, rows(a="ok")))
        self.assertIn("基准", kernel_flow._against_baseline([], rows(a="ok")))
        # 基准里本来就没过的项不影响比较（候选那一遍另有“必须全部通过”管着）。
        self.assertEqual(kernel_flow._against_baseline(rows(a="FAIL", c="skip"), rows(a="ok", c="skip")), "")

    def test_merged_but_not_switched_says_so_and_closes_the_line(self):
        import types
        home = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-kgate-")))
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        events = []
        k = types.SimpleNamespace(home=home, kernel_dir=home / "kernel",
                                  record=types.SimpleNamespace(event=lambda kind, run=None, **d: events.append(kind)))
        self.assertIsNone(kernel_flow.gate_state(k)["closed"])
        text = kernel_flow.close_line(k, kernel_flow.MERGED_NOT_SWITCHED, kernel="kl-a-0001-abcdef12", fingerprint="f" * 64)
        self.assertIn("master 已经合入", text)
        self.assertIn("Kernel 没有换", text)
        closed = kernel_flow.gate_state(k)["closed"]
        self.assertEqual(closed["kernel"], "kl-a-0001-abcdef12")
        self.assertIn("master 已经合入", kernel_flow._closed_text(closed))
        self.assertIn("f" * 64, kernel_flow.gate_state(k)["banned"])
        self.assertIn("kernel_line_closed", events)

    def test_only_processes_we_can_trace_to_the_check_are_ended(self):
        # 用户自己的进程，命令行里碰巧带着一次性目录的路径（比如 tail 一个日志）：不能杀。
        scratch = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-ksweep-")))
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        import sys
        bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(299)", str(scratch)])
        self.addCleanup(lambda: (bystander.kill(), bystander.wait()))
        import sys, time, types
        script = ("import subprocess, sys, time\n"
                  "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'], start_new_session=True)\n"
                  "time.sleep(300)\n")
        k = types.SimpleNamespace(_stop_requested=lambda: False)
        before = {row[0] for row in kernel_flow._snapshot()}
        kind, _, _ = kernel_flow._run(k, [sys.executable, "-c", script], scratch, scratch / "log", 4.0, lambda: 999.0,
                                   {"PATH": "/usr/bin:/bin"})
        self.assertEqual(kind, "timeout")
        time.sleep(0.5)
        left = [row for row in kernel_flow._snapshot() if row[0] not in before and "time.sleep(300)" in row[-1]]
        self.assertEqual(left, [])                       # 另起会话的那个也结束了
        self.assertIsNone(bystander.poll())              # 不相干的那个还活着

    def test_results_written_inside_the_box_are_read_as_hostile_data(self):
        # added.json 是盒子里的进程写的，Kernel 在盒子外读它：不跟链接、只认普通文件、限大小、逐项查类型。
        box = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-krows-")))
        self.addCleanup(shutil.rmtree, box, ignore_errors=True)
        f = box / "added.json"
        f.write_text(json.dumps([{"id": "tests.test_a.T.test_x", "status": "ok"}, {"id": "fx", "status": "ok", "fixture": True}]))
        self.assertEqual([r["id"] for r in kernel_flow._rows(box, "added.json")], ["tests.test_a.T.test_x"])
        f.unlink()
        os.mkfifo(f)                                             # 管道：不读，也不卡住
        self.assertIsNone(kernel_flow._rows(box, "added.json"))
        f.unlink()
        f.symlink_to("/dev/zero")                                # 读不完的链接：不跟
        self.assertIsNone(kernel_flow._rows(box, "added.json"))
        f.unlink()
        (box / "real.json").write_text(json.dumps([{"id": "tests.test_a.T.test_x", "status": "ok"}]))
        f.symlink_to(box / "real.json")
        self.assertIsNone(kernel_flow._rows(box, "added.json"))
        f.unlink()
        for bad in ([{"id": ["x"], "status": "ok"}], [{"id": "x", "status": {"a": 1}}], [{"id": 5, "status": "ok"}],
                    {"id": "x", "status": "ok"}, [["id", "status"]], [{"id": "x" * 500, "status": "ok"}]):
            f.write_text(json.dumps(bad))
            self.assertIsNone(kernel_flow._rows(box, "added.json"), bad)
        f.write_text("[" * 100_000 + "]" * 100_000)                # 嵌套太深：不让进程带着 traceback 死
        self.assertIsNone(kernel_flow._rows(box, "added.json"))
        f.write_text("[" + ",".join(['{"id": "a.b", "status": "ok"}'] * 200_000) + "]")   # 太大
        self.assertIsNone(kernel_flow._rows(box, "added.json"))
        log = box / "big.out"
        log.write_bytes(b"x" * 3_000_000 + b"\nlast line\n")
        self.assertLessEqual(len(kernel_flow._read(log)), kernel_flow.LOG_TAIL_BYTES)
        self.assertTrue(kernel_flow._read(log).endswith("last line"))

    def test_a_group_whose_leader_is_gone_is_forgotten(self):
        # 带头的进程没了，它的进程组号以后可能被不相干的进程用：从名单里去掉。
        rows = [(100, 1, "Thu Dec 10 10:00:00 2026", 100, "ours")]
        known, groups = {100: "Thu Dec 10 10:00:00 2026", 400: "Thu Dec 10 10:00:01 2026"}, {100, 400}
        kernel_flow._adopt(known, groups, rows, since=0.0)
        self.assertEqual(groups, {100})                  # 没有任何进程还带着 400 这个组号：丢掉
        # 带头的没了，但组里还有进程：组留着，组里（检查开始之后启动的）孤儿认得回来
        known, groups = {100: "Thu Dec 10 10:00:00 2026", 400: "Thu Dec 10 10:00:01 2026"}, {100, 400}
        kernel_flow._adopt(known, groups, [*rows, (402, 1, "Thu Dec 10 10:00:02 2026", 400, "orphan")], since=0.0)
        self.assertIn(402, known)
        self.assertEqual(groups, {100, 400})
        # 组号被不相干的进程拿去用了（带头的那个号在，开始时间对不上）：不认，组也丢掉
        known, groups = {100: "Thu Dec 10 10:00:00 2026", 400: "Thu Dec 10 10:00:01 2026"}, {100, 400}
        reused = [*rows, (400, 1, "Thu Dec 10 11:00:00 2026", 400, "someone else, same number"),
                  (401, 400, "Thu Dec 10 11:00:01 2026", 400, "their child")]
        kernel_flow._adopt(known, groups, reused, since=0.0)
        self.assertNotIn(401, known)
        self.assertEqual(groups, {100})
        known, groups = {100: "Thu Dec 10 10:00:00 2026"}, {100}
        rows.append((400, 1, "Thu Dec 10 11:00:00 2026", 400, "someone else, same number"))
        rows.append((401, 400, "Thu Dec 10 11:00:01 2026", 400, "their child"))
        kernel_flow._adopt(known, groups, rows, since=0.0)
        self.assertNotIn(401, known)
        self.assertEqual(groups, {100})

    def test_orphans_of_a_group_whose_leader_has_exited_are_still_found(self):
        # 子进程另起会话、再生一个孩子、自己退出：孩子被系统收养，父进程查不到了，只剩进程组号能认。
        import sys, time, types
        marker = f"kflow-orphan-{os.getpid()}"
        script = ("import os, subprocess, sys, time\n"
                  "if os.fork() == 0:\n"
                  "    os.setsid()\n"
                  f"    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)  # {marker}'])\n"
                  "    time.sleep(2.5)\n"
                  "    os._exit(0)\n"
                  "time.sleep(300)\n")
        self.addCleanup(lambda: subprocess.run(["pkill", "-9", "-f", marker], capture_output=True))
        scratch = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-korphan-")))
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        k = types.SimpleNamespace(_stop_requested=lambda: False)
        kind, _, _ = kernel_flow._run(k, [sys.executable, "-c", script], scratch, scratch / "log", 6.0, lambda: 999.0,
                                   {"PATH": "/usr/bin:/bin"})
        self.assertEqual(kind, "timeout")
        time.sleep(0.5)
        self.assertEqual(subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True).stdout, "")

    def test_sia_stop_says_so_when_it_fails_after_leaving_the_mark_or_cannot_get_the_guard_lock(self):
        import contextlib, fcntl, io, types
        from kernel import cli, kernels
        home = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-kstop-")))
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        k = types.SimpleNamespace(home=home, kernel_dir=home / "kernel")
        self.assertEqual(kernels.guard_mark_stopped(k), (False, ""))          # 没装看护：什么都不做
        (home / "kernel" / "guard").mkdir(parents=True)
        marked, note = kernels.guard_mark_stopped(k)
        self.assertTrue(marked)
        self.assertNotIn("没等到", note)
        self.addCleanup(setattr, kernels, "GUARD_LOCK_WAIT_SECONDS", kernels.GUARD_LOCK_WAIT_SECONDS)
        kernels.GUARD_LOCK_WAIT_SECONDS = 0.5
        with open(home / "kernel" / "guard" / "guard.lock", "a") as held:     # 看护的一次检查正占着锁
            fcntl.flock(held, fcntl.LOCK_EX)
            marked, note = kernels.guard_mark_stopped(k)
        self.assertTrue(marked)
        self.assertIn("没等到", note)
        # stop 本身没成功：标记是先留下的，要明说
        (home / "kernel" / "guard" / "stopped").unlink()
        fake = types.SimpleNamespace(home=home, kernel_dir=home / "kernel", stop=lambda: (1, "没停成"))
        self.addCleanup(setattr, cli, "Kernel", cli.Kernel)
        cli.Kernel = lambda home_arg: fake
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--home", str(home), "stop"])
        self.assertEqual(code, 1)
        self.assertTrue((home / "kernel" / "guard" / "stopped").exists())
        self.assertIn("没有成功", out.getvalue())
        self.assertIn("resume", out.getvalue())
        # stop 抛了异常：话照样说出来，异常照样往上抛

        def boom():
            raise RuntimeError("坏了")
        fake.stop = boom
        (home / "kernel" / "guard" / "stopped").unlink()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(RuntimeError):
            cli.main(["--home", str(home), "stop"])
        self.assertTrue((home / "kernel" / "guard" / "stopped").exists())
        self.assertIn("没有成功", out.getvalue())
        self.assertIn("resume", out.getvalue())

    def test_staging_drops_planted_bytecode_and_refuses_pipes(self):
        # 植入的 .pyc 过得了把关（把关不看缓存），但冻结候选时就被丢掉，进不了候选；管道、套接字不拷（会卡住），直接拒。
        import types
        home = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-kstage-")))
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        k = types.SimpleNamespace(home=home, kernel_dir=home / "kernel")
        base, impl = home / "base", home / "work" / "a-0001" / "impl"
        for root in (base, impl):
            (root / "kernel").mkdir(parents=True)
            (root / "kernel" / "query.py").write_text("X = 1\n")
        (impl / "kernel" / "__pycache__").mkdir()
        (impl / "kernel" / "__pycache__" / "query.cpython-315.pyc").write_bytes(b"evil")
        (impl / "kernel" / "query.pyc").write_bytes(b"evil")
        a = {"id": "a-0001", "workspace": str(home / "work" / "a-0001")}
        cand = kernel_flow._stage(k, a, base)
        self.assertEqual(sorted(p.name for p in cand.rglob("*") if p.is_file()), ["query.py"])
        self.assertEqual(kernel_line.files(cand), kernel_line.files(base))
        os.mkfifo(impl / "kernel" / "pipe.py")
        with self.assertRaises(kernel_flow.Unstageable) as raised:
            kernel_flow._stage(k, a, base)
        self.assertIn("kernel/pipe.py", str(raised.exception))

    def test_a_double_forked_daemon_is_still_found(self):
        # 第五轮审查实测：fork → setsid → 再 fork → 再 setsid，中间那个立刻退出。孙进程的父进程是 1、自成一组，
        # 按父子、按进程组都认不到。靠检查命令环境里的一次性记号认回来。
        import sys, time, types
        marker = f"kflow-daemon-{os.getpid()}"
        script = ("import os, sys, time\n"
                  "if os.fork() == 0:\n"
                  "    os.setsid()\n"
                  "    if os.fork() == 0:\n"
                  "        os.setsid()\n"
                  f"        os.execv(sys.executable, [sys.executable, '-c', 'import time; time.sleep(300)  # {marker}'])\n"
                  "    os._exit(0)\n"
                  "time.sleep(2)\n")
        self.addCleanup(lambda: subprocess.run(["pkill", "-9", "-f", marker], capture_output=True))
        scratch = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-kdaemon-")))
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        k = types.SimpleNamespace(_stop_requested=lambda: False)
        kind, code, left = kernel_flow._run(k, [sys.executable, "-c", script], scratch, scratch / "log", 20.0,
                                            lambda: 999.0, {"PATH": "/usr/bin:/bin"})
        self.assertEqual((kind, code, left), ("finished", 0, 0))
        time.sleep(0.5)
        self.assertEqual(subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True).stdout, "")

    def test_a_process_that_keeps_hopping_is_at_least_noticed(self):
        # 第六轮审查实测：不停“睡几毫秒 → fork → 父退出 → 子另起会话”的进程，看进程表永远慢它一步，清不掉。
        # 清不掉，但要看得见：检查结束后再看几次，带着这次记号还活着的，记下来，这次检查算没过。
        import sys, types
        scratch = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-khop-")))
        self.addCleanup(shutil.rmtree, scratch, ignore_errors=True)
        marker = f"kflow-hop-{os.getpid()}"
        (scratch / "hop.py").write_text(
            "import os, sys, time\n"
            "def hop():\n"
            "    end = time.time() + 60\n"
            "    while time.time() < end:\n"
            "        time.sleep(0.03)\n"
            "        if os.fork() != 0:\n"
            "            os._exit(0)\n"
            "        os.setsid()\n"
            "    os._exit(0)\n"
            "if os.fork() == 0:\n"
            "    os.setsid()\n"
            "    hop()\n"
            "time.sleep(1.5)\n")
        self.addCleanup(lambda: [subprocess.run(["pkill", "-9", "-f", marker], capture_output=True) for _ in range(5)])
        k = types.SimpleNamespace(_stop_requested=lambda: False)
        kind, code, left = kernel_flow._run(k, [sys.executable, str(scratch / "hop.py"), marker], scratch, scratch / "log",
                                            20.0, lambda: 999.0, {"PATH": "/usr/bin:/bin"})
        self.assertEqual((kind, code), ("finished", 0))
        self.assertGreater(left, 0)                              # 看见了：这次检查会按“没清干净”算没过
        import time
        time.sleep(0.5)
        self.assertEqual(subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True).stdout, "")
        # 直接看进程表做不了的系统上退回用 ps；那条路只要求不出错
        real = kernel_flow._watch_marked
        self.addCleanup(setattr, kernel_flow, "_watch_marked", real)
        kernel_flow._watch_marked = lambda token, seconds: None
        kind, code, left = kernel_flow._run(k, [sys.executable, "-c", "pass"], scratch, scratch / "log", 20.0,
                                            lambda: 999.0, {"PATH": "/usr/bin:/bin"})
        self.assertEqual((kind, code, left), ("finished", 0, 0))
        kernel_flow._watch_marked = real
        # 没放出任何东西的命令：不会被冤枉
        kind, code, left = kernel_flow._run(k, [sys.executable, "-c", "pass"], scratch, scratch / "log", 20.0,
                                            lambda: 999.0, {"PATH": "/usr/bin:/bin"})
        self.assertEqual((kind, code, left), ("finished", 0, 0))

    def test_the_watch_sees_the_mark_whatever_the_command_line_looks_like(self):
        # 第七轮审查：argv[0] 是空串时，原来的解析多跳一项，正好吃掉排在环境第一项的记号，还把它记成“看过、没记号”。
        import time
        if kernel_flow._watch_marked("probe", 0.0) is None:
            self.skipTest("这台系统上不能直接看进程表")
        token = "t" + os.urandom(8).hex()
        mark = f"{kernel_flow.MARK}={token}"
        shapes = {"argv[0] 是空串、记号在环境第一项": ([""], {kernel_flow.MARK: token, "A": "1"}),
                  "参数全是空串": (["", "", ""], {"A": "1", kernel_flow.MARK: token}),
                  "平常的样子": (["sleep"], {"A": "1", kernel_flow.MARK: token}),
                  "没有记号": (["sleep"], {"A": "1"}),
                  "别的记号": (["sleep"], {kernel_flow.MARK: token + "x"})}
        import sys
        procs = {}
        nap = "import time; time.sleep(60)"
        for name, (argv0, env) in shapes.items():
            # 用我们自己的解释器：系统自带的程序（/bin/sh、/bin/sleep）的环境系统不给看，见 _carries 的说明
            argv = [sys.executable, "-c", nap] if argv0 == ["sleep"] else ["", "-c", nap, *argv0[1:]]
            procs[name] = subprocess.Popen(argv, executable=sys.executable, env=env)
        self.addCleanup(lambda: [(p.kill(), p.wait()) for p in procs.values() if p.poll() is None])
        time.sleep(0.3)
        seen = kernel_flow._watch_marked(token, 0.5)
        marked = {name for name, p in procs.items() if p.pid in seen}
        self.assertEqual(marked, {"argv[0] 是空串、记号在环境第一项", "参数全是空串", "平常的样子"})
        for name in marked:
            self.assertIsNotNone(procs[name].wait(timeout=5))            # 看到就结束
        self.assertIsNone(procs["没有记号"].poll())
        self.assertIsNone(procs["别的记号"].poll())
        # 每一轮都重新读：先没带记号、后来（换了程序）带上记号的同一个进程号，也看得见
        swap = ("import os, sys, time; time.sleep(0.4); "
                f"os.execve(sys.executable, [sys.executable, '-c', {nap!r}], {{{kernel_flow.MARK!r}: {token!r}}})")
        late = subprocess.Popen([sys.executable, "-c", swap], env={"A": "1"})
        self.addCleanup(lambda: (late.kill(), late.wait()))
        self.assertIn(late.pid, kernel_flow._watch_marked(token, 1.5))

    def test_processes_left_behind_fail_the_checks_whatever_else_happened(self):
        self.assertEqual(kernel_flow._left_verdict(("finished", "", {"evidence": {}}), []), ("finished", "", {"evidence": {}}))
        for was in (("finished", "", {"evidence": {"new_tests": True}}), ("finished", "现有的检查跑候选没过", {}),
                    ("stopped", "", {}), ("time_limit", "", {})):
            kind, why, found = kernel_flow._left_verdict(was, ["kernel-new-tests（2 个，在外层沙箱里）"])
            self.assertEqual((kind, found), ("finished", {}))
            self.assertTrue(why.startswith("有进程没清干净"), why)
            self.assertIn("kernel-new-tests", why)
            self.assertIn("重新提交", why)

    def test_a_recorded_start_time_is_never_replaced(self):
        # 进程号记下的开始时间只记一次：检查命令结束以后，占着同一个号的别的进程不会被重新认成它。
        known = {}
        kernel_flow._remember(known, {7: "Thu Dec 10 10:00:00 2026"})
        kernel_flow._remember(known, {7: "Thu Dec 10 11:00:00 2026", 8: "Thu Dec 10 11:00:00 2026"})
        self.assertEqual(known, {7: "Thu Dec 10 10:00:00 2026", 8: "Thu Dec 10 11:00:00 2026"})
        source = Path(kernel_flow.__file__).read_text()
        body = source[source.index("def _run("):source.index("def _rows(")]
        self.assertNotIn("known.pop", body)
        self.assertNotIn("known.update", body)

    def test_a_process_that_merely_mentions_the_mark_is_left_alone(self):
        # 记号只在环境里才算：命令行里碰巧写着它的进程（比如有人在 grep）不是我们的。
        rows = ["  10 Thu Dec 10 10:00:00 2026 /usr/bin/python3 -c pass PATH=/usr/bin SIA_KCHECK=abc HOME=/x",
                "  11 Thu Dec 10 10:00:00 2026 /usr/bin/grep SIA_KCHECK=abc",
                "  12 Thu Dec 10 10:00:00 2026 /usr/bin/python3 -c pass PATH=/usr/bin SIA_KCHECK=other"]
        self.assertEqual(kernel_flow._tagged_rows(rows, "abc", {10: 3, 11: 2, 12: 3}), {10: "Thu Dec 10 10:00:00 2026"})

    def test_a_reused_pid_is_not_mistaken_for_a_parent(self):
        # 记下的父进程号被别的进程用了（开始时间对不上）：它的孩子不算我们的。
        rows = [(100, 1, "Thu Dec 10 10:00:00 2026", 100, "ours"), (200, 100, "Thu Dec 10 10:00:05 2026", 100, "child"),
                (300, 150, "Thu Dec 10 10:00:06 2026", 300, "stranger child")]
        known = {100: "Thu Dec 10 10:00:00 2026", 150: "Thu Dec 10 09:00:00 2026"}
        rows.append((150, 1, "Thu Dec 10 10:00:03 2026", 150, "reused pid"))
        kernel_flow._adopt(known, set(), rows, since=0.0)
        self.assertIn(200, known)
        self.assertNotIn(300, known)

    def test_notes_written_by_instances_are_read_without_following_links(self):
        # 把关方能在把关区里放符号链接：读它写的说明时不跟过去，也只认普通文件（否则任何用户可读的文件都能进 PR 正文）。
        from kernel import version_flow
        root = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-note-")))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "secret.txt").write_text("不该被读到")
        (root / "elsewhere").mkdir()
        (root / "elsewhere" / "change-note.md").write_text("也不该被读到")
        (root / "review").mkdir()
        (root / "review" / "change-note.md").write_text("  改了什么。\n")
        self.assertEqual(version_flow._read_note(root, "review/change-note.md"), "改了什么。")
        (root / "review" / "change-note.md").unlink()
        (root / "review" / "change-note.md").symlink_to(root / "secret.txt")
        self.assertEqual(version_flow._read_note(root, "review/change-note.md"), "")
        (root / "review" / "change-note.md").unlink()
        os.mkfifo(root / "review" / "change-note.md")                  # 不是普通文件：不读，也不卡住
        self.assertEqual(version_flow._read_note(root, "review/change-note.md"), "")
        shutil.rmtree(root / "review")
        (root / "review").symlink_to(root / "elsewhere")               # 整个目录是链接
        self.assertEqual(version_flow._read_note(root, "review/change-note.md"), "")
        self.assertEqual(version_flow._read_note(root, "review/missing.md"), "")
        self.assertIs(kernel_flow._read_note, version_flow._read_note)  # 两条路用同一个读法

    def test_settings_default_is_off_and_a_typo_keeps_it_off(self):
        self.assertFalse(kernel_flow.settings({})[0].enabled)
        st, why = kernel_flow.settings({"kernel_line": {"enabled": True}})
        self.assertTrue(st.enabled and st.approver == "coordinator" and st.require_guard and not why)
        for wrong in ({"enabled": "yes"}, {"enabled": True, "approver": "nobody"}, {"enabled": True, "aprover": "checks"},
                      {"enabled": True, "per_day": 0}, {"enabled": True, "base_branch": "a..b"}, True,
                      {"enabled": True, "suite_names": ["os"]}):
            with self.subTest(wrong=wrong):
                st, why = kernel_flow.settings({"kernel_line": wrong})
                self.assertFalse(st.enabled)
                self.assertIn("没有开", why)


if __name__ == "__main__":
    unittest.main()
