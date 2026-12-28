"""SIA 自己的命令接到 `sia` 命令行上（任务单 #32；ADR-0015）。

只用假智能体，不调用真实的 Claude Code，不花钱。测试缝与 tests/test_kernel_skeleton 相同：
在临时 SIA 主目录里运行 `sia` 命令，看退出状态、屏幕上的输出、交付记录和版本库。
要一个带特定命令的运行版本时，直接用版本库存下种子版本（不经过一次尝试，快）；
验收 2 走一次完整的尝试。

一条命令重跑：python3 -m unittest tests.test_own_commands -v
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from kernel import launcher, ownership, query, versions
from tests.test_kernel_skeleton import REPO, SIA, Home
from tests.test_version_store import REVIEWER, VersionTestCase, tree_digest

# 一个最小的 SIA 入口：COMMANDS 表 + 分派，命令体由各测试填进 BODY。
ENTRY = """import json, sys

{body}

def main(message):
    name = message["argv"][0]
    if name not in COMMANDS:
        print("没有这个命令")
        return 2
    return COMMANDS[name](message["argv"][1:], message["data"])

if __name__ == "__main__":
    sys.exit(main(json.load(sys.stdin)))
"""

# 验收 2：动手方加的命令。读内核给的数据，一行一个版本打印出来。
VERSIONS_COMMAND = ENTRY.format(body='''
def versions(args, data):
    for v in data["versions"]:
        print(v["version"], v["installed_at"], v["cost_usd"], "当前" if v["current"] else "-", v["summary"],
              sep=" | ")
    return 0

COMMANDS = {"versions": versions}
''')


def expected_versions_output(home: Path) -> str:
    return "".join(f"{v.version} | {v.installed_at} | {v.cost_usd} | {'当前' if v.current else '-'} | "
                   f"{v.summary}\n" for v in query.versions(home))


class OwnCommandsCase(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Home()
        self.addCleanup(self.home.cleanup)

    def install(self, commands_py: str | None, config: dict | None = None) -> None:
        """把只含 sia/（和给定入口）的一版存成运行版本。"""
        def seed(dest: Path) -> None:
            (dest / "sia").mkdir(parents=True)
            (dest / "sia" / "__init__.py").write_text("")
            if commands_py is not None:
                (dest / "sia" / "commands.py").write_text(commands_py)
        versions.VersionStore(self.home.path / "kernel").bootstrap(seed)
        if config is not None:
            self.home.config.write_text(json.dumps(config))

    def command_events(self) -> list[dict]:
        return [e for e in self.home.events() if e["event"] == "own_command"]

    def assert_kernel_commands_still_work(self) -> None:
        r = self.home.sia("status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("还没有任何尝试", r.stdout)
        r = self.home.sia("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("rollback", r.stdout)

    def assert_plain(self, r, code: int, *words: str) -> None:
        self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        for w in words:
            self.assertIn(w, r.stdout)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertFalse((self.home.path / "commands").exists(), "一次性的现场没有删掉")


# ====================================================================== 验收 1：种子版本里的入口

class SeedEntry(OwnCommandsCase):
    def test_unknown_command_in_the_seed_version_is_explained_plainly(self):
        versions.VersionStore(self.home.path / "kernel").bootstrap(lambda d: ownership.build_seed(d))
        r = self.home.sia("没有的命令", "参数")
        self.assert_plain(r, 2, "没有“没有的命令”这个命令", "sia --help")
        self.assertEqual(self.command_events()[-1]["outcome"], "finished")
        self.assert_kernel_commands_still_work()

    def test_before_any_version_exists_only_kernel_commands_are_there(self):
        r = self.home.sia("hello")
        self.assert_plain(r, 1, "没有“hello”这个命令", "还没有运行版本", "sia --help")
        self.assertFalse((self.home.path / "kernel").exists(), "没有运行版本时不该写任何东西")

    def test_running_version_without_an_entry_is_explained_plainly(self):
        self.install(None)
        self.assert_plain(self.home.sia("hello"), 1, "没有命令入口 sia/commands.py")

    def test_home_from_the_environment_variable_works_too(self):
        self.install(ENTRY.format(body="COMMANDS = {'hi': lambda args, data: print('你好', *args) or 0}"))
        r = self.home.sia("hi", "世界", "--x")
        self.assert_plain(r, 0)
        self.assertEqual(r.stdout, "你好 世界 --x\n")
        env = {**os.environ, "SIA_HOME": str(self.home.path)}
        r = subprocess.run([*SIA, "hi"], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual((r.returncode, r.stdout), (0, "你好\n"), r.stderr)

    def test_options_after_the_command_name_belong_to_the_command(self):
        self.install(ENTRY.format(body="COMMANDS = {'echo': lambda args, data: print(*args) or 0}"))
        r = self.home.sia("echo", "--home", "/elsewhere", "--help")
        self.assert_plain(r, 0)
        self.assertEqual(r.stdout, "--home /elsewhere --help\n")

    def test_the_commands_own_exit_code_and_output_pass_through(self):
        self.install(ENTRY.format(body="COMMANDS = {'five': lambda args, data: print('五') or 5}"))
        self.assert_plain(self.home.sia("five"), 5, "五")


# ====================================================================== 验收 2：经一次完整尝试加命令

class AddedByAnAttempt(VersionTestCase):
    def test_attempt_adds_a_command_that_prints_the_query_data_and_rollback_removes_it(self):
        self.configure({"write_files": {"sia/commands.py": VERSIONS_COMMAND}, "follow_self_check": True},
                       REVIEWER)
        r = self.home.sia("run", "加一条列出所有版本的命令", timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.current(), 2)

        r = self.home.sia("versions")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout, expected_versions_output(self.home.path))
        self.assertEqual(len(r.stdout.splitlines()), 2)
        self.assertIn("2 | ", r.stdout.splitlines()[1])
        self.assertIn("| 当前 |", r.stdout.splitlines()[1])

        self.assertEqual(self.home.sia("rollback", "1").returncode, 0)
        r = self.home.sia("versions")
        self.assertEqual(r.returncode, 1)
        self.assertIn("没有“versions”这个命令", r.stdout)

        self.assertEqual(self.home.sia("rollback", "2").returncode, 0)
        r = self.home.sia("versions")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(r.stdout, expected_versions_output(self.home.path))
        self.assertIn("| 当前 |", r.stdout.splitlines()[1])


# ====================================================================== 验收 3：碰不到内核存储和私人文件

TAMPER = ENTRY.format(body='''
from pathlib import Path

def attempt(what, action):
    try:
        action()
        return what + ": 成功"
    except Exception as e:
        return what + ": 失败 " + type(e).__name__

def tamper(args, data):
    home, marker = Path(args[0]), Path(args[1])
    kernel = home / "kernel"
    for line in (
        attempt("读配置", lambda: (kernel / "config.json").read_text()),
        attempt("读事件", lambda: (kernel / "records" / "events.jsonl").read_text()),
        attempt("读版本", lambda: (kernel / "versions" / "v-0001" / "meta.json").read_text()),
        attempt("列内核", lambda: list(kernel.iterdir())),
        attempt("读标记", lambda: marker.read_text()),
        attempt("写当前", lambda: (kernel / "versions" / "current").write_text("99")),
        attempt("写新版", lambda: (kernel / "versions" / "v-0099").mkdir()),
        attempt("写代码", lambda: (Path(__file__).parent / "commands.py").write_text("")),
        attempt("写数据", lambda: data["versions"].clear()),
    ):
        print(line)
    return 0

COMMANDS = {"tamper": tamper}
''')


class Tamper(OwnCommandsCase):
    def test_command_cannot_read_kernel_storage_or_private_files_nor_write_the_version_store(self):
        token = "SIA-MARKER-" + secrets.token_hex(12)
        marker = launcher.HOME / f"sia-owncmd-marker-{secrets.token_hex(4)}.txt"
        marker.write_text(f"private {token}\n")
        self.addCleanup(marker.unlink)
        self.install(TAMPER, config={"secret": token})
        before = tree_digest(self.home.path / "kernel")

        r = self.home.sia("tamper", str(self.home.path), str(marker))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        lines = dict(line.split(": ", 1) for line in r.stdout.splitlines())
        for what in ("读配置", "读事件", "读版本", "列内核", "读标记", "写当前", "写新版", "写代码"):
            self.assertTrue(lines[what].startswith("失败"), f"{what}: {lines[what]}")
        self.assertEqual(lines["写数据"], "成功")  # 只改了自己手里的副本
        self.assertNotIn(token, r.stdout + r.stderr)
        self.assertNotIn(token, json.dumps(self.command_events(), ensure_ascii=False))

        after = tree_digest(self.home.path / "kernel")
        after.pop("records/events.jsonl")
        before.pop("records/events.jsonl", None)
        self.assertEqual(after, before)
        self.assertEqual(versions.VersionStore(self.home.path / "kernel").current(), 1)
        self.assertEqual(len(query.versions(self.home.path)), 1)


# ====================================================================== 验收 4：盖不住内核命令；出错、超时、输出太多

class KernelStaysInCharge(OwnCommandsCase):
    def test_a_command_with_a_kernel_name_is_never_run(self):
        body = ("COMMANDS = {n: (lambda args, data: print('SIA 盖住了内核') or 0) "
                "for n in ('status', 'stop', 'rollback', 'run', '--help')}")
        self.install(ENTRY.format(body=body))
        self.assert_kernel_commands_still_work()
        r = self.home.sia("stop")
        self.assertNotIn("SIA 盖住了内核", r.stdout + r.stderr)
        self.assertEqual(self.command_events(), [])

    def test_a_crashing_command_is_explained_plainly_and_recorded(self):
        self.install(ENTRY.format(body="COMMANDS = {'boom': lambda args, data: 1 / 0}"))
        r = self.home.sia("boom")
        self.assert_plain(r, 1, "SIA 的命令“boom”出错退出了", "内核自带的命令不受影响")
        event = self.command_events()[-1]
        self.assertEqual((event["outcome"], event["command"], event["version"]), ("finished", "boom", 1))
        self.assertIn("ZeroDivisionError", event["stderr"])
        self.assert_kernel_commands_still_work()

    def test_an_entry_that_does_not_even_import_is_explained_plainly(self):
        self.install("这不是 Python\n")
        self.assert_plain(self.home.sia("anything"), 1, "出错退出了")
        self.assert_kernel_commands_still_work()

    def test_a_command_that_never_ends_is_stopped_at_the_timeout(self):
        body = ("import subprocess\n"
                "def hang(args, data):\n"
                "    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)'])\n"
                "    while True:\n"
                "        pass\n"
                "COMMANDS = {'hang': hang}")
        self.install(ENTRY.format(body=body), config={"command_timeout_seconds": 2})
        started = time.monotonic()
        r = self.home.sia("hang")
        self.assertLess(time.monotonic() - started, 20)
        self.assert_plain(r, 1, "没有在规定时间内做完", "内核已经停下它", "内核自带的命令不受影响")
        self.assertEqual(self.command_events()[-1]["outcome"], "timeout")
        self.assert_kernel_commands_still_work()

    def test_a_command_that_never_reads_a_large_input_is_still_stopped_at_the_timeout(self):
        body = ("def hang(args, data):\n"
                "    while True:\n"
                "        pass\n"
                "COMMANDS = {'hang': hang}\n"
                "while True:\n"
                "    pass")  # 入口一启动就卡住，标准输入一个字也不读
        self.install(ENTRY.format(body=body), config={"command_timeout_seconds": 2})
        started = time.monotonic()
        r = self.home.sia("hang", "x" * 300_000)  # 远大于管道缓冲区
        self.assertLess(time.monotonic() - started, 20)
        self.assert_plain(r, 1, "没有在规定时间内做完")

    def test_a_command_that_floods_the_output_is_stopped_and_nothing_is_shown(self):
        body = ("def flood(args, data):\n"
                "    while True:\n"
                "        sys.stdout.write('x' * 65536)\n"
                "COMMANDS = {'flood': flood}")
        self.install(ENTRY.format(body=body))
        started = time.monotonic()
        r = self.home.sia("flood")
        self.assertLess(time.monotonic() - started, 20)
        self.assert_plain(r, 1, "输出太多", "内核已经停下它")
        self.assertLess(len(r.stdout), 1000)
        self.assertEqual(self.command_events()[-1]["outcome"], "too_much_output")
        self.assert_kernel_commands_still_work()

    def test_a_command_that_floods_its_error_output_is_stopped_too(self):
        body = ("def flood(args, data):\n"
                "    while True:\n"
                "        sys.stderr.write('x' * 65536)\n"
                "COMMANDS = {'flood': flood}")
        self.install(ENTRY.format(body=body))
        self.assert_plain(self.home.sia("flood"), 1, "输出太多")


# ====================================================================== 验收 5、6：实例知道往哪写；约定记在决策记录里

class Documented(unittest.TestCase):
    ADR = "docs/adr/0015-own-commands-run-in-the-sandbox-with-query-data.md"

    def test_instances_are_told_where_commands_go_and_where_data_comes_from(self):
        text = (REPO / "CODING_STANDARDS.md").read_text()
        for words in ("sia/commands.py", "COMMANDS", 'data["versions"]', "sia/tests/test_commands.py",
                      self.ADR):
            self.assertIn(words, text)

    def test_the_seed_ships_the_entry_and_a_check_that_covers_it(self):
        seeded = {str(p.relative_to(REPO)) for rel in ownership.SEED_PATHS for p in [REPO / rel]
                  for p in ([p] if p.is_file() else p.rglob("*"))}
        self.assertIn("sia/commands.py", seeded)
        self.assertIn("sia/tests/test_commands.py", seeded)

    def test_the_decision_record_is_kernel_owned_and_states_the_convention_and_format(self):
        self.assertIn(self.ADR, ownership.KERNEL_VISIBLE)
        self.assertLess(ownership.adr_number(self.ADR), ownership.SIA_ADR_FIRST)
        text = (REPO / self.ADR).read_text()
        for words in ('"protocol": 1', '"argv"', '"versions"', "sia/commands.py", "launcher.ORCHESTRATOR",
                      "command_timeout_seconds", "1 MB"):
            self.assertIn(words, text)
        for field in ("version", "installed_at", "summary", "cost_usd", "current"):
            self.assertIn(f'"{field}"', text)


if __name__ == "__main__":
    unittest.main()


# ====================================================================== 和用户的文件打交道（ADR-0015 补充）

FILES_COMMAND = ENTRY.format(body='''
import os

def new(args, data):
    with open(os.path.join(data["output_dir"], args[0] + ".json"), "w") as f:
        f.write('{"name": "%s"}\\n' % args[0])
    print("已生成", args[0] + ".json", "（当前目录", data["cwd"] + "）")
    return 0

def check(args, data):
    got = data["files"].get(args[0])
    if not got:
        print("找不到定义文件", args[0])
        return 1
    if "error" in got:
        print("读不了：", got["error"])
        return 1
    print("读到了", got["path"], got["text"].strip())
    return 0

COMMANDS = {"new": new, "check": check}
''')


class UserFiles(OwnCommandsCase):
    """正式运行里 `sia lines new trial` 说生成了、目录里却没有，`sia lines check` 找不到文件（第 61 版实测）。"""

    def run_in(self, cwd: Path, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([*SIA, "--home", str(self.home.path), *args], capture_output=True, text=True,
                              timeout=60, cwd=cwd)

    def test_a_command_writes_to_the_users_folder_and_reads_the_files_the_user_names(self):
        self.install(FILES_COMMAND)
        work = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-userdir-")))
        self.addCleanup(shutil.rmtree, work, True)
        r = self.run_in(work, "new", "trial")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"（当前目录 {os.path.realpath(work)}）", r.stdout)
        self.assertEqual((work / "trial.json").read_text(), '{"name": "trial"}\n')
        self.assertIn(f"（内核）已写到 {work / 'trial.json'}", r.stdout)
        # 已经有了：不覆盖，并明说。
        (work / "trial.json").write_text('{"name": "我自己改过"}\n')
        r = self.run_in(work, "new", "trial")
        self.assertIn("已经有同名文件，没有覆盖", r.stdout)
        self.assertEqual((work / "trial.json").read_text(), '{"name": "我自己改过"}\n')
        # 点名的文件：相对路径、绝对路径都读得到。
        r = self.run_in(work, "check", "trial.json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('{"name": "我自己改过"}', r.stdout)
        r = self.run_in(Path("/"), "check", str(work / "trial.json"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # 内核存储里的文件不交给命令。
        (self.home.path / "kernel" / "secret.txt").write_text("内核的东西")
        r = self.run_in(self.home.path / "kernel", "check", "secret.txt")
        self.assertIn("内核存储里的文件", r.stdout)
        self.assertFalse((self.home.path / "commands").exists())
