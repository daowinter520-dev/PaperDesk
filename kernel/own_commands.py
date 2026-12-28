"""把内核不认识的子命令交给运行版本里 SIA 自己的命令（受保护的内核，ADR-0015；任务单 #32）。

`sia <词> ...` 里的词不是内核自带的命令时，内核：
1. 把运行版本的 sia/ 复制到一块一次性的现场（<SIA 主目录>/commands/<编号>/，用完删掉）；
2. 经只读查询接口（kernel/query.py）取数据，和命令行参数一起写成一段 JSON 放进标准输入；
3. 用编排方案的沙箱身份（launcher.ORCHESTRATOR：能读这块现场，只能写自己的状态目录）
   运行固定入口 sia/commands.py；
4. 把它的标准输出原样给用户、退出码原样作为 `sia` 的退出码。

内核自带的命令先认，SIA 的命令盖不住它们。SIA 的命令出错、超时、输出太多，内核停下它、给一句
大白话说明、记一条事件；它是一个单独的进程，不影响内核自带的命令。
"""

from __future__ import annotations

import dataclasses
import json
import os
import resource
import secrets
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from kernel import launcher, limits, ownership, query, versions
from kernel.records import Record
from kernel.supervisor import EXIT_FAILED

PROTOCOL = 1
ENTRY = "sia/commands.py"
BOOT = ("import runpy, sys; sys.path.insert(0, sys.argv[1]); "
        "runpy.run_module('sia.commands', run_name='__main__')")
# 标准输出、标准错误各自最多多少字节；超过就停下它（也防止把 SIA 主目录所在的盘写满）。
OUTPUT_LIMIT_BYTES = 1024 * 1024
# 和用户的文件打交道（ADR-0015 补充）：命令行上点名的文件，内核读出内容放进 data.files；
# 命令写进 data.output_dir 的文件，内核搬到用户的当前目录（不覆盖已有的）。
INPUT_FILE_LIMIT_BYTES = 1024 * 1024
INPUT_TOTAL_LIMIT_BYTES = 4 * 1024 * 1024
OUTPUT_FILE_LIMIT_BYTES = 1024 * 1024
OUTPUT_FILES_LIMIT = 20
POLL_SECONDS = 0.05


def handoff(argv: list[str], kernel_commands) -> int | None:
    """命令行的第一个词不是内核自带的命令，就把它交给 SIA 运行并返回退出码；否则返回 None，
    由内核照常解析（包括 --help 和各种用法错误）。

    命令名之前只认 --home（与 kernel/cli.py 相同）；命令名之后的一切原样交给 SIA，内核不解析。"""
    home, i = os.environ.get("SIA_HOME"), 0
    while i < len(argv) and argv[i].startswith("-"):
        if argv[i] == "--home" and i + 1 < len(argv):
            home, i = argv[i + 1], i + 2
        elif argv[i].startswith("--home="):
            home, i = argv[i][len("--home="):], i + 1
        else:
            return None  # 别的选项（--help 等）归内核
    if not home or i >= len(argv) or argv[i] in kernel_commands:
        return None
    code, output = run(Path(home), argv[i:])
    sys.stdout.write(output)
    sys.stdout.flush()
    return code


def run(home: Path, argv: list[str]) -> tuple[int, str]:
    """在沙箱里运行 SIA 自己的命令 argv；返回 (退出码, 给用户看的输出)。"""
    home = Path(os.path.realpath(home))
    name = argv[0]
    store = versions.VersionStore(home / "kernel")
    number = store.current()
    if number is None:
        return EXIT_FAILED, (f"没有“{name}”这个命令。SIA 还没有运行版本（第一次 `sia run` 时内核才存下"
                             "种子版本），现在只有内核自带的命令，见 `sia --help`。\n")
    record = Record(home / "kernel")
    if not (store.tree(number) / ENTRY).is_file():
        record.event("own_command", None, command=name, version=number, outcome="no_entry")
        return EXIT_FAILED, (f"没有“{name}”这个命令：运行中的第 {number} 版没有命令入口 {ENTRY}，"
                             "所以 SIA 现在没有自己的命令。内核自带的命令见 `sia --help`。\n")

    cwd = Path(os.getcwd())
    message = {"protocol": PROTOCOL, "argv": list(argv),
               "data": {"versions": [dataclasses.asdict(v) for v in query.versions(home)],
                        "progress": dataclasses.asdict(query.progress(home)),
                        "cwd": str(cwd), "files": named_files(argv[1:], cwd, home)}}
    site = home / "commands" / f"{os.getpid()}-{secrets.token_hex(4)}"
    written: list[str] = []
    try:
        code_root = site / "code"
        shutil.copytree(store.tree(number) / "sia", code_root / "sia",
                        ignore=shutil.ignore_patterns(*ownership.NOISE))
        from kernel import claude_login
        inst = launcher.Instance(launcher.ORCHESTRATOR, code_root, site / "state",
                                 keychain=launcher.SYSTEM != "linux" and not claude_login.has_token(home / "kernel"))
        launcher.prepare_state(inst, (home / "kernel",))
        out_dir = inst.state_dir / "out"
        out_dir.mkdir()
        message["data"]["output_dir"] = str(out_dir)
        kind, code, out, err = _run_sandboxed(inst, site, json.dumps(message, ensure_ascii=False),
                                              limits.command_timeout_seconds(home / "kernel" / "config.json"))
        if kind == "finished" and code == 0:
            written = deliver(out_dir, cwd)
    except (OSError, ValueError) as e:
        record.event("own_command", None, command=name, version=number, outcome="not_started", error=str(e))
        return EXIT_FAILED, (f"SIA 的命令“{name}”没能启动（{e}）。内核自带的命令不受影响。\n")
    finally:
        shutil.rmtree(site, ignore_errors=True)
        try:
            site.parent.rmdir()  # 没有别的命令正在跑，就不留空目录
        except OSError:
            pass

    record.event("own_command", None, command=name, version=number, outcome=kind, exit_code=code,
                 stderr=_tail(err.decode("utf-8", "replace"), 1000), files=written)
    text = out.decode("utf-8", "replace")
    if written:  # 内核替命令写给用户的文件：照实说写了哪些、哪些没写
        text = text + ("" if not text or text.endswith("\n") else "\n") + "\n".join(written) + "\n"
    if kind == "timeout":
        return EXIT_FAILED, (f"SIA 的命令“{name}”没有在规定时间内做完，内核已经停下它。"
                             "内核自带的命令不受影响。\n")
    if kind == "too_much_output":
        return EXIT_FAILED, (f"SIA 的命令“{name}”输出太多（超过 {OUTPUT_LIMIT_BYTES // 1024} KB），"
                             "内核已经停下它，输出没有显示。内核自带的命令不受影响。\n")
    if code != 0 and not text.strip():
        return EXIT_FAILED, (
            f"SIA 的命令“{name}”出错退出了（退出码 {code}），没有给出说明。"
            "错误详情记在交付记录的事件里（own_command）。内核自带的命令不受影响。\n")
    return (code if code >= 0 else EXIT_FAILED), text


def named_files(args: list[str], cwd: Path, home: Path) -> dict:
    """命令行上点名的、确实存在的普通文件：{用户写的那个词: {"path": 绝对路径, "text": 内容}}；
    读不了的给 {"path", "error": 大白话}。只看用户自己敲的词（含 --选项=路径 的值），不扫目录。
    SIA 主目录里的内核存储不给（命令本来就碰不到它）。"""
    out: dict = {}
    total = 0
    kernel_dir = Path(os.path.realpath(home / "kernel"))
    for word in args:
        for candidate in {word, word.split("=", 1)[1] if word.startswith("-") and "=" in word else word}:
            if not candidate or candidate.startswith("-") or candidate in out:
                continue
            path = Path(os.path.realpath(cwd / os.path.expanduser(candidate)))
            if not path.is_file():
                continue
            entry: dict = {"path": str(path)}
            try:
                size = path.stat().st_size
                if path == kernel_dir or kernel_dir in path.parents:
                    entry["error"] = "这是 SIA 内核存储里的文件，不交给 SIA 的命令"
                elif size > INPUT_FILE_LIMIT_BYTES:
                    entry["error"] = f"文件太大（超过 {INPUT_FILE_LIMIT_BYTES // 1024} KB），没有读"
                elif total + size > INPUT_TOTAL_LIMIT_BYTES:
                    entry["error"] = f"点名的文件加起来超过 {INPUT_TOTAL_LIMIT_BYTES // 1024 // 1024} MB，这个没有读"
                else:
                    entry["text"] = path.read_text(encoding="utf-8")
                    total += size
            except UnicodeDecodeError:
                entry["error"] = "不是 UTF-8 文本文件，没有读"
            except OSError as e:
                entry["error"] = f"读不了（{e.strerror}）"
            out[candidate] = entry
    return out


def deliver(out_dir: Path, cwd: Path) -> list[str]:
    """把命令写进 out_dir 的文件搬到用户的当前目录。只搬第一层的普通文件；同名的已经存在就不覆盖。
    返回给用户看的一行一句说明。"""
    notes: list[str] = []
    entries = sorted(out_dir.iterdir(), key=lambda p: p.name)
    for i, p in enumerate(entries):
        name = p.name
        if i >= OUTPUT_FILES_LIMIT:
            notes.append(f"（内核）没有写 {name}：一次最多写 {OUTPUT_FILES_LIMIT} 个文件。")
            continue
        if p.is_symlink() or not p.is_file() or name.startswith("."):
            notes.append(f"（内核）没有写 {name}：只写普通文件（不写链接、目录、隐藏文件）。")
            continue
        if p.stat().st_size > OUTPUT_FILE_LIMIT_BYTES:
            notes.append(f"（内核）没有写 {name}：超过 {OUTPUT_FILE_LIMIT_BYTES // 1024} KB。")
            continue
        dest = cwd / name
        try:
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            notes.append(f"（内核）没有写 {dest}：已经有同名文件，没有覆盖。")
            continue
        except OSError as e:
            notes.append(f"（内核）没有写 {dest}：{e.strerror}。")
            continue
        with os.fdopen(fd, "wb") as f:
            f.write(p.read_bytes())
        notes.append(f"（内核）已写到 {dest}")
    return notes


def _limit_file_size() -> None:
    # 子进程里、换成沙箱之前执行：它写的任何文件（包括标准输出、标准错误）都不能超过上限。
    resource.setrlimit(resource.RLIMIT_FSIZE, (OUTPUT_LIMIT_BYTES, OUTPUT_LIMIT_BYTES))


def _run_sandboxed(inst: launcher.Instance, site: Path, stdin: str, timeout: float
                   ) -> tuple[str, int, bytes, bytes]:
    """返回 (结局, 退出码, 标准输出, 标准错误)；结局是 finished / timeout / too_much_output。"""
    # 输入输出都经文件（在沙箱写区域之外，命令改不了）：数据再多，内核也不会卡在写管道上、等不到超时。
    in_file, out_file, err_file = site / "stdin.json", site / "stdout", site / "stderr"
    in_file.write_text(stdin)
    with open(in_file, "rb") as inp, open(out_file, "wb") as out, open(err_file, "wb") as err:
        proc = subprocess.Popen(
            launcher.sandboxed_argv(inst, [sys.executable, "-I", "-c", BOOT, str(inst.attempt_dir)]),
            env=launcher.build_env(inst), cwd=str(inst.write_zone), stdin=inp,
            stdout=out, stderr=err, start_new_session=True, preexec_fn=_limit_file_size)
        kind = "finished"
        try:
            deadline = time.monotonic() + timeout
            while proc.poll() is None:
                if _too_big(out_file, err_file):
                    kind = "too_much_output"
                elif time.monotonic() >= deadline:
                    kind = "timeout"
                if kind != "finished":
                    break
                time.sleep(POLL_SECONDS)
        finally:
            # 命令结束了，它拉起的子进程也不许留下；没结束（超时、输出太多、内核被打断）就连它一起停下。
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            proc.wait()
    if kind == "finished" and _too_big(out_file, err_file):
        kind = "too_much_output"
    return kind, proc.returncode, out_file.read_bytes(), err_file.read_bytes()


def _tail(text: str, limit: int) -> str:
    # 出错时真正的原因在最后几行，所以留结尾。
    text = " ".join(text.split())
    return text if len(text) <= limit else "…" + text[-limit:]


def _too_big(*files: Path) -> bool:
    return any(f.stat().st_size >= OUTPUT_LIMIT_BYTES for f in files)
