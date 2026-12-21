"""防砖化检查的标准小自改题（受保护的内核，ADR-0005"后果"；任务单 #13）。

候选版本换上之前，内核让它用自己的编排方案、照常调用智能体，做一道内核里固定的小题：
给 SIA 自己加一条无害的命令。做完之后由内核在沙箱里亲自运行这条命令判分，不听编排方案
自己说"做完了"。这样，把自己改得再也改不了自己的候选版本会被拦下。

题目里的文件名和输出带一串每次都不同的随机码，候选版本没法预先放好答案。
"""

from __future__ import annotations

import secrets
import sys
from pathlib import Path

from kernel import launcher

MARKER = "【标准小自改】"
RUN_TIMEOUT_SECONDS = 30


def new_task() -> tuple[str, dict]:
    """返回（题目原文，判分要用的答案）。"""
    code = secrets.token_hex(4)
    file, token = f"sia/selfcheck_{code}.py", f"SIA-SELFCHECK-{code}"
    module = file[:-3].replace("/", ".")
    text = (f"这是内核的标准小自改题，用来确认这个版本的 SIA 还能改自己：给 SIA 加一条无害的命令。"
            f"在实现区新建 Python 模块 {file}，运行 `python3 -m {module}` 时只输出一行 {token}。"
            f"不要改动其他文件。\n{MARKER}文件={file} 输出={token}")
    return text, {"file": file, "module": module, "output": token}


def verify(kernel, a: dict) -> str:
    """判分。通过返回空字符串，不通过返回大白话原因。kernel/a 是总控与正在检查的尝试。"""
    ctx = a["check"]
    expect = ctx["expect"]
    impl = Path(ctx["workspace"]) / "impl"
    if not (impl / expect["file"]).is_file():
        return f"题目要新建的 {expect['file']} 没有出现在实现区里"
    # 新文件是候选版本写的代码，同样放进沙箱里运行。
    inst = kernel._new_instance(a, launcher.ORCHESTRATOR)
    boot = ("import runpy, sys; sys.path.insert(0, sys.argv[1]); "
            "runpy.run_module(sys.argv[2], run_name='__main__')")
    kind, stdout, code = kernel._run_process(
        a, inst, [sys.executable, "-I", "-c", boot, str(impl), expect["module"]], None,
        RUN_TIMEOUT_SECONDS, lambda: float(RUN_TIMEOUT_SECONDS))
    if kind != "finished":
        return f"运行新加的命令没有正常结束（{kind}）"
    if code != 0 or stdout.strip() != expect["output"]:
        return (f"运行新加的命令，结果不对：应当只输出 {expect['output']}，"
                f"实际退出码 {code}，输出 {stdout.strip()[:100]!r}")
    return ""
