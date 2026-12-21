"""必跑的远程检查（ADR-0030）：没过不合并，没验证就停住或照配置放行。"""

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from kernel import candidate_checks as cc, kernel_approval, kernel_flow, supervisor
from tests.linux_pretend import pretend_linux
from tests.remote_pretend import Remote
from tests.test_parallel import impl_writes
from tests.test_projects import Case as ProjectCase

PASS = ["sh", "-c", "echo run >> {log}"]


class Projects(ProjectCase):
    def setUp(self):
        super().setUp()
        self.far = Remote(self)
        self.far.patch(pretend_linux(self) / "entry.py")
        self.log = self.far.dir / "log"

    def prepare(self, command, implementer=None, **extra):
        self.home.setup({1: implementer or impl_writes({"app.txt": "x\n"})}, parallel=1)
        self.seed({"README.md": "前台\n"})
        self.register()
        self.file_for()
        self.configure(command, **extra)

    def configure(self, command, **extra):
        f = self.home.kernel / "config.json"
        raw = json.loads(f.read_text())
        command = [x.replace("{log}", str(self.log)) for x in command]
        raw["remote_checks"] = {"linux": self.far.config(command, **{"required_for": ["front"], **extra})}
        f.write_text(json.dumps(raw))

    def go(self, *args):
        r = self.home.sia(*(args or ("serve", "--until-idle")), timeout=300)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        (a,) = self.home.attempts()
        return a

    def body(self, a):
        return self.project_gh().get_pr(a["project"]["pr"])["body"]

    def results(self):
        return [e["result"] for e in self.home.events("remote_check")]

    def test_passed_is_merged_and_said(self):
        self.prepare(PASS)
        a = self.go()
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertIn("app.txt", self.files_on_main())
        self.assertIn("- 远程检查 linux：过，树 ", self.body(a))
        self.assertIn("远程检查 linux：最近一次", self.home.sia("status").stdout)
        self.assertEqual(self.far.leftovers(), [])

    def test_not_passed_goes_back_is_fixed_reviewed_and_merged(self):
        self.prepare(["sh", "-c", "echo 缺了 fixed; test -f fixed"],
                     {**impl_writes({"app.txt": "x\n"}), "when_prompt": {"远程检查 linux": {"turns": [
                         {"write_files": {"fixed": "x\n"}, "commit": "补上", "result": {"handoff": "review"}},
                         {"result": {"done": "做完了"}}]}}})
        a = self.go()
        self.assertEqual((a["status"], a["merge_rounds"]), ("succeeded", 1), a["reason"])
        self.assertIn("内核跑远程检查 linux没过", a["merge_note"])
        self.assertIn("│ 缺了 fixed", a["merge_note"])
        self.assertGreaterEqual(sum(c["role"] == "reviewer" for c in a["calls"]), 2)
        self.assertEqual(self.results(), [cc.FAILED, cc.PASSED])

    def test_never_passing_fails_at_the_cap(self):
        self.prepare(["false"])
        a = self.go()
        self.assertEqual(a["status"], "failed")
        self.assertIn("远程检查 linux 没过", a["reason"])
        self.assertIn("已经交回动手方 2 次", a["reason"])
        self.assertNotIn("app.txt", self.files_on_main())

    def test_unreachable_waits_and_can_be_resumed(self):
        self.prepare(PASS)
        self.far.mode("say Connection refused")
        a = self.go()
        self.assertEqual(a["status"], "stopped", a["reason"])
        self.assertIn("没验证", a["reason"])
        self.assertIn("连不上", a["reason"])
        self.assertNotIn("app.txt", self.files_on_main())
        (self.far.dir / "mode").unlink()
        a = self.go("resume")
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertIn("app.txt", self.files_on_main())

    def test_unreachable_may_be_let_through(self):
        self.prepare(PASS, unreachable="allow")
        self.far.mode("say Connection refused")
        a = self.go()
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertIn("远程检查 linux：没验证", self.body(a))

    def test_a_required_check_written_wrong_does_not_become_no_check(self):
        self.prepare(PASS, root="/")
        a = self.go()
        self.assertEqual(a["status"], "stopped", a["reason"])
        self.assertIn("写错了", a["reason"])

    def test_a_moved_branch_is_checked_again(self):
        self.prepare(PASS)
        repo, flag = self.remote(), self.far.dir / "moved"
        self.configure(["sh", "-c", f"""echo run >> {self.log}; test -e {flag} && exit 0; touch {flag}
G="git --git-dir {repo} -c user.name=x -c user.email=x@y"
b=$(echo other | $G hash-object -w --stdin)
t=$( ($G ls-tree main; printf '100644 blob %s\\tOTHER\\n' $b) | $G mktree)
c=$($G commit-tree $t -p main -m other)
$G update-ref refs/heads/main $c"""])
        a = self.go()
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertLessEqual({"OTHER", "app.txt"}, set(self.files_on_main()))
        self.assertEqual(len(self.log.read_text().split()), 2)
        trees = [e["tree"] for e in self.home.events("remote_check")]
        self.assertEqual(len(set(trees)), 2, trees)

    def test_not_required_nothing_runs(self):
        self.prepare(PASS, required_for=["back"])
        a = self.go()
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertEqual(self.results(), [])
        self.assertNotIn("远程检查", self.body(a))
        self.assertIn("没登记过的项目 back", self.home.sia("status").stdout)


class Remembered(unittest.TestCase):
    """同一棵树、同一条配置过过的不再跑；别的不记。"""

    def test_only_a_pass_of_the_same_tree_and_settings_counts(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "t").mkdir()
        k = SimpleNamespace(kernel_dir=tmp / "kernel", _stop_requested=lambda: False,
                            record=SimpleNamespace(event=lambda *a, **kw: None))

        def check(**extra):
            return cc.remote_checks({"remote_checks": {"x": {"host": "far", "root": "/a/b", "command": ["t"], "minutes": 1,
                                                             "tree_mb": 1, "disk_mb": 1, **extra}}})[0]["x"]
        with mock.patch.object(cc, "_over_ssh") as ssh:
            def ran(c, kind, reuse=True):
                before = ssh.call_count
                ssh.return_value = cc.RemoteResult(kind)
                cc.remote_run(k, {"id": "a"}, c, tmp / "t", reuse=reuse)
                return ssh.call_count - before
            self.assertEqual([ran(check(), x) for x in (cc.FAILED, cc.UNVERIFIED, cc.PASSED, cc.FAILED)], [1, 1, 1, 0])
            self.assertEqual(ran(check(), cc.PASSED, reuse=False), 1)
            self.assertEqual(ran(check(command=["u"]), cc.FAILED), 1)
            (tmp / "t" / "new").write_text("x")
            self.assertEqual(ran(check(), cc.FAILED), 1)


class KernelLine(unittest.TestCase):
    def gate(self, result):
        self.a = {"id": "a-1", "kernel_line": {}}
        k = mock.Mock()
        with mock.patch.object(cc, "run_required", return_value=result) as run, \
                mock.patch.object(kernel_flow, "_reject", return_value="rejected") as self.reject, \
                mock.patch.object(kernel_flow, "_pause", return_value="paused") as self.pause:
            out = kernel_flow._remote_gate(k, self.a, supervisor, Path("/x"))
        self.assertEqual(run.call_args.args[2], "kernel-line")
        return out

    def test_passed_goes_on(self):
        self.assertIsNone(self.gate(cc.Required(cc.PASSED, notes=("远程检查 x：过",))))
        self.assertEqual(self.a["kernel_line"], {"remote_notes": ["远程检查 x：过"]})

    def test_failed_is_rejected_with_the_log(self):
        self.assertEqual(self.gate(cc.Required(cc.FAILED, "x", "退出码 1", "坏了")), "rejected")
        self.assertIn("│ 坏了", self.reject.call_args.args[3])

    def test_unreachable_keeps_the_approval_and_tries_later(self):
        self.assertEqual(self.gate(cc.Required(cc.UNVERIFIED, "x", "连不上")), "paused")
        self.assertEqual(self.pause.call_args.args[3], "waiting")
        a = {**self.a, "kind": kernel_flow.KIND, "phase": "kernel_waiting", "status": "waiting"}
        st = mock.Mock(require_guard=False)
        with mock.patch.object(kernel_flow, "_settings", return_value=st), \
                mock.patch.object(kernel_flow, "gate_state", return_value={"closed": None}), \
                mock.patch.object(kernel_approval, "verdict_for", return_value={"verdict": "approve"}):
            k = mock.Mock(kernel_dir=Path("/nowhere"))
            self.assertTrue(kernel_flow.holding(k, a))
            a["kernel_line"]["remote_retry_at"] = time.time() - 1
            self.assertFalse(kernel_flow.holding(k, a))

    def test_let_through(self):
        self.assertIsNone(self.gate(cc.Required(cc.PASSED, notes=("远程检查 x：没验证",))))

    def test_never_before_the_approval(self):
        a = {"id": "a-1", "kernel_line": {"fingerprint": "f" * 64, "base": "b"}}
        for waiting, approved in ((True, False), (False, False)):
            with mock.patch.multiple(kernel_flow, _settings=mock.DEFAULT, state_dir=mock.DEFAULT, _candidate=mock.DEFAULT,
                                     _core_files=mock.DEFAULT, _evidence=mock.DEFAULT, _bound=mock.DEFAULT,
                                     kernels=mock.DEFAULT, _pause=mock.DEFAULT, _reject=mock.DEFAULT,
                                     gate_state=mock.Mock(return_value={"closed": None, "banned": {}})), \
                    mock.patch.object(kernel_approval, "fingerprint", return_value="f" * 64), \
                    mock.patch.object(kernel_approval, "decide",
                                      return_value=mock.Mock(waiting=waiting, approved=approved, note="")), \
                    mock.patch.object(cc, "run_required") as run:
                kernel_flow._settle(mock.Mock(), a, supervisor)
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
