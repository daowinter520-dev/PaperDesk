"""不停工换内核（任务单 #88；ADR-0019）。

用假智能体、假 GitHub。内核仓库是测试里新建的 git 仓库（从这份代码复制），打三个标签：
v1、v2（和 v1 状态格式相同）、v3（状态格式加一）。

一条命令重跑：python3 -m unittest tests.test_kernel_switch -v
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from tests.test_orchestration import REPO, Home, implementer_ok

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]


def make_kernel_repo(root: Path) -> Path:
    repo = root / "kernel-repo"
    shutil.copytree(REPO, repo, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"))
    subprocess.run([*GIT, "init", "-q", str(repo)], check=True)

    def commit(tag: str) -> None:
        subprocess.run([*GIT, "-C", str(repo), "add", "-A"], check=True)
        subprocess.run([*GIT, "-C", str(repo), "commit", "-q", "-m", tag], check=True)
        subprocess.run([*GIT, "-C", str(repo), "tag", tag], check=True)
    # 两份内核放给实例看的只读文件也不一样（正式运行里 seed-launch-6 → 7 就是这样）：
    # 第一份没有 ADR-0019，第二份加了它、还改了 ADR-0006。
    adr19 = repo / "docs" / "adr" / "0019-kernel-copies-travel-with-each-run.md"
    kept19 = adr19.read_text()
    adr19.unlink()
    commit("v1")
    with open(repo / "kernel" / "records.py", "a") as f:
        f.write("\n# 第二份内核（测试）\n")
    adr19.write_text(kept19)
    with open(repo / "docs" / "adr" / "0006-kernel-isolation-by-os-sandbox.md", "a") as f:
        f.write("\n第二份内核补的一段（测试）。\n")
    commit("v2")
    f = repo / "kernel" / "kernels.py"
    f.write_text(f.read_text().replace("\nSTATE_FORMAT = 1\n", "\nSTATE_FORMAT = 2\n"))
    commit("v3")
    return repo


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-kswitch-")))
        cls.repo = make_kernel_repo(cls.tmp)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self) -> None:
        self.home = Home()
        self.addCleanup(self.home.cleanup)
        self.procs: list[subprocess.Popen] = []
        self.addCleanup(self._stop_all)

    def _stop_all(self) -> None:
        for p in self.procs:
            if p.poll() is None:
                p.kill()
                p.wait()

    def configure(self, sleep: float = 0, parallel: int = 2) -> None:
        self.home.config(implementer={**implementer_ok(), "sleep": sleep})
        cfg = json.loads((self.home.kernel / "config.json").read_text())
        cfg["parallel_attempts"] = parallel
        (self.home.kernel / "config.json").write_text(json.dumps(cfg, ensure_ascii=False))

    def switch(self, *args: str) -> subprocess.CompletedProcess:
        return self.home.sia("switch-kernel", *args)

    def serve_in_background(self) -> subprocess.Popen:
        p = subprocess.Popen([str(REPO / "bin" / "sia"), "--home", str(self.home.path), "serve"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.procs.append(p)
        return p

    def wait_for(self, cond, what: str, timeout: float = 120) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return
            time.sleep(0.2)
        self.fail(f"等不到：{what}")

    def attempt(self, n: int) -> dict:
        a = [x for x in self.home.attempts() if x["number"] == n]
        return a[0] if a else {}

    def kernel_id(self, tag: str) -> str:
        return next(p.name for p in (self.home.kernel / "kernels").iterdir() if p.name.startswith(f"{tag}-"))

    def finish(self, p: subprocess.Popen) -> str:
        self.home.sia("stop")
        out, _ = p.communicate(timeout=120)
        self.assertNotIn("Traceback", out)
        return out


class RollingSwitch(Case):
    def test_old_run_finishes_on_its_kernel_new_runs_use_the_new_one(self):
        self.configure(sleep=4)
        r = self.switch("v1", "--repo", str(self.repo))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("已换内核", r.stdout)
        v1 = self.kernel_id("v1")
        self.home.file_and_approve(title="一")
        p = self.serve_in_background()
        self.wait_for(lambda: self.home.events("worker_code"), "第一次 Run 的总控进程开始")
        r = self.switch("v2")  # 第二次起记住了仓库
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("正在做的 1 个照旧用各自开工时的内核做完", r.stdout)
        self.assertIn("不用停工", r.stdout)
        v2 = self.kernel_id("v2")
        self.home.file_and_approve(title="二")
        # 做完审查时状态已经是 succeeded、还要排队换上（phase 不是 done），这时叫停会停在换上前面。
        self.wait_for(lambda: all(self.attempt(n).get("status") == "succeeded" and self.attempt(n).get("phase") == "done"
                                  for n in (1, 2)), "两次 Run 都完成")
        out = self.finish(p)
        a1, a2 = self.attempt(1), self.attempt(2)
        self.assertEqual((a1["kernel"], a2["kernel"]), (v1, v2))
        code = {e["attempt"]: e["code"] for e in self.home.events("worker_code")}
        self.assertTrue(code["a-0001"].endswith(f"/kernels/{v1}"))
        self.assertTrue(code["a-0002"].endswith(f"/kernels/{v2}"))
        reexec = [e["why"] for e in self.home.events("dispatcher_reexec")]
        # 没停工：同一个 serve 换了内核。开头那次由入口直接交给当前内核（kernels.hand_over，不记事件），
        # 所以只剩中途换的那次。
        self.assertEqual(reexec, ["rolling"])
        self.assertTrue(self.home.events("workers_adopted"))
        self.assertTrue(self.home.events("version_installed"))  # 两次做的是同一处改动：后完成的那次没有新东西要换上
        self.assertIn("已叫停", out)

    def stopped_on_v1_then_resumed_on_v2(self, keep_record: bool) -> dict:
        """在第一份内核下开工、停在半路；换成第二份内核后续做，而且续做走的是第二份内核的代码
        （去掉开工时记的内核，模拟早于 #88 开工的 Run——正式运行里 a-0073 就是这样）。"""
        self.configure(sleep=3)
        self.assertEqual(self.switch("v1", "--repo", str(self.repo)).returncode, 0)
        self.home.file_and_approve(title="一")
        p = self.serve_in_background()
        self.wait_for(lambda: self.home.events("call_started"), "动手方开工")
        self.finish(p)
        a = self.attempt(1)
        self.assertEqual(a["status"], "stopped")
        a.pop("kernel", None)
        if not keep_record:
            a.pop("kernel_visible", None)
        (self.home.kernel / "state" / "attempts" / f"{a['id']}.json").write_text(json.dumps(a, ensure_ascii=False))
        self.assertEqual(self.switch("v2").returncode, 0)
        v2 = self.home.kernel / "kernels" / self.kernel_id("v2")
        r = subprocess.run([str(v2 / "bin" / "sia"), "--home", str(self.home.path), "resume"],  # 正式运行就是这样：sia-run 换成新代码后续做
                           capture_output=True, text=True, timeout=300)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        code = [e["code"] for e in self.home.events("worker_code") if e["attempt"] == a["id"]]
        self.assertTrue(code[-1].endswith(f"/kernels/{self.kernel_id('v2')}"), code)
        return self.attempt(1)

    def test_kernel_files_changed_by_the_switch_are_not_counted_against_the_run(self):
        a = self.stopped_on_v1_then_resumed_on_v2(keep_record=True)
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertFalse(self.home.events("kernel_files_handed_back"))

    def test_run_started_before_the_record_uses_its_stored_starting_point(self):
        a = self.stopped_on_v1_then_resumed_on_v2(keep_record=False)
        self.assertEqual(a["status"], "succeeded", a["reason"])
        self.assertFalse(self.home.events("kernel_files_handed_back"))

    def test_back_returns_to_the_previous_kernel(self):
        self.configure()
        self.switch("v1", "--repo", str(self.repo))
        self.switch("v2")
        r = self.switch("--back")
        self.assertEqual(r.returncode, 0, r.stdout)
        st = json.loads((self.home.kernel / "kernels" / "current.json").read_text())
        self.assertEqual(st["current"], self.kernel_id("v1"))
        r = self.switch("v1")
        self.assertIn("已经是这一份", r.stdout)

    def test_unknown_version_is_refused_in_plain_words(self):
        self.configure()
        r = self.switch("no-such-tag", "--repo", str(self.repo))
        self.assertEqual(r.returncode, 2)
        self.assertIn("没有换内核", r.stdout)
        self.assertNotIn("Traceback", r.stdout + r.stderr)


class DrainWhenFormatsDiffer(Case):
    def test_incompatible_format_drains_then_switches_and_keeps_dispatching(self):
        self.configure(sleep=4)
        self.switch("v1", "--repo", str(self.repo))
        self.home.file_and_approve(title="一")
        p = self.serve_in_background()
        self.wait_for(lambda: self.home.events("worker_code"), "第一次 Run 开始")
        r = self.switch("v3")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("改走排空", r.stdout)
        self.assertIn("第 1 次", r.stdout)
        self.home.file_and_approve(title="二")
        self.wait_for(lambda: self.attempt(2).get("status") == "succeeded" and self.attempt(2).get("phase") == "done", "第二次 Run 完成", timeout=180)
        self.finish(p)
        a1, a2 = self.attempt(1), self.attempt(2)
        self.assertEqual((a1["kernel"], a2["kernel"]), (self.kernel_id("v1"), self.kernel_id("v3")))
        ev = self.home.events()
        ended = next(i for i, e in enumerate(ev) if e["event"] == "attempt_ended" and e["attempt"] == "a-0001")
        started = next(i for i, e in enumerate(ev) if e["event"] == "attempt_started" and e["attempt"] == "a-0002")
        self.assertLess(ended, started)  # 排空期间没有派新的
        self.assertEqual([e["mode"] for e in self.home.events("kernel_switched")][-1], "drained")


class CrashDuringSwitch(Case):
    def test_half_stored_copy_is_cleaned_and_pending_drain_survives_a_restart(self):
        self.configure()
        self.switch("v1", "--repo", str(self.repo))
        store = self.home.kernel / "kernels"
        (store / ".tmp-99999-v2-deadbeef").mkdir()  # 上一次存到一半时崩溃留下的
        st = json.loads((store / "current.json").read_text())
        self.switch("v3")  # 没有在跑的 Run：直接换上
        self.assertFalse(any(p.name.startswith(".tmp-") for p in store.iterdir()))
        # 模拟"排空中崩溃"：记着要换回 v1，派活进程没了。重新 serve 时没有在跑的，先换上再派。
        st = json.loads((store / "current.json").read_text())
        st["pending"] = {"target": self.kernel_id("v1"), "from": st["current"], "since": 0}
        (store / "current.json").write_text(json.dumps(st))
        self.home.file_and_approve(title="一")
        r = self.home.sia("serve", "--until-idle", timeout=180)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.attempt(1)["kernel"], self.kernel_id("v1"))
        self.assertEqual(self.attempt(1)["status"], "succeeded")


class ConfigReloadWithoutRestart(Case):
    def test_new_runs_use_the_changed_config_running_ones_keep_theirs(self):
        self.configure(sleep=3, parallel=2)
        self.home.file_and_approve(title="一")
        p = self.serve_in_background()
        self.wait_for(lambda: self.attempt(1).get("programs"), "第一次 Run 定下程序")
        cfg = json.loads((self.home.kernel / "config.json").read_text())
        cfg["agent"] = {"slots": [{"implementer": "fake-codex", "reviewer": "fake-codex"}],
                        "behaviors": cfg["agent"]["behaviors"]}
        cfg["parallel_attempts"] = 3
        (self.home.kernel / "config.json").write_text(json.dumps(cfg, ensure_ascii=False))
        self.wait_for(lambda: self.home.events("config_reloaded"), "派活进程重读配置")
        self.home.file_and_approve(title="二")
        # 做完审查时状态已经是 succeeded、还要排队换上（phase 不是 done），这时叫停会停在换上前面。
        self.wait_for(lambda: all(self.attempt(n).get("status") == "succeeded" and self.attempt(n).get("phase") == "done"
                                  for n in (1, 2)), "两次 Run 都完成")
        self.finish(p)
        self.assertEqual(self.attempt(1)["programs"], {"implementer": "fake", "reviewer": "fake"})
        self.assertEqual(self.attempt(2)["programs"], {"implementer": "fake-codex", "reviewer": "fake-codex"})
        self.assertEqual(self.home.events("config_reloaded")[-1]["parallel"], 3)



class CommandsRunOnTheCurrentKernel(Case):
    """换内核之后，从入口 bin/sia 敲的一次性命令（status 等）也走当前内核的代码，不只 serve。
    正式运行里入口 sia-run 停在 seed-launch-7，换到 seed-launch-10 后 `sia status` 仍是旧代码，
    见不到"total_usd 已经去掉"的提示。"""

    def test_status_from_the_entry_uses_the_current_kernel(self):
        limits = self.repo / "kernel" / "limits.py"
        limits.write_text(limits.read_text().replace(
            '"累计花费上限 total_usd 已经去掉（ADR-0021）', '"（第四份内核）累计花费上限 total_usd 已经去掉（ADR-0021）'))
        subprocess.run([*GIT, "-C", str(self.repo), "commit", "-q", "-am", "v4"], check=True)
        subprocess.run([*GIT, "-C", str(self.repo), "tag", "v4"], check=True)
        self.configure()
        cfg = json.loads((self.home.kernel / "config.json").read_text())
        cfg["limits"]["total_usd"] = 1000000
        (self.home.kernel / "config.json").write_text(json.dumps(cfg, ensure_ascii=False))
        self.home.file_and_approve(title="一")
        self.home.sia("serve", "--until-idle", timeout=300)
        r = self.switch("v4", "--repo", str(self.repo))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.home.sia("status")  # 入口是这份代码（REPO/bin/sia），不是第四份内核
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("（第四份内核）累计花费上限 total_usd 已经去掉", r.stdout)
        # 换内核本身仍由入口执行：新内核坏了也能换回去。
        r = self.switch("--back")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("第四份内核", self.home.sia("status").stdout)


if __name__ == "__main__":
    unittest.main()
