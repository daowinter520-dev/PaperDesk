"""“走过去再走回来”：新旧两份 Kernel 的状态互相读得懂（受保护的内核，ADR-0023 第 6 条）。

换上新 Kernel 之后还回不回得去，取决于旧 Kernel 读不读得懂新 Kernel 写下的状态。这个检查在一个一次性的
主目录里，用假智能体、假 GitHub（不联网、不花钱），让两份 Kernel 轮流各做完一次完整的 Run：

    旧 Kernel 做一次 → 新 Kernel 接着做一次 → 回到旧 Kernel 再做一次

每一步都要：批准一个工作项、做完、换上新版本、`sia status` 正常。任何一步不成，就是回不去（或过不来）。
两份 Kernel 的状态格式（STATE_FORMAT）不同也算不通过：那种换法只能排空，回退没有保证。

独立运行：
    python3 -m kernel.roundtrip_check --old <旧 Kernel 的仓库根> --new <新 Kernel 的仓库根>
退出状态 0 通过，1 不通过（问题逐条打印）。

它会运行两份 Kernel 的代码，而且放不进沙箱（Kernel 做 Run 要起沙箱，沙箱里起不了沙箱）：候选 Kernel 没被批准之前不要调用它。
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from kernel import kernels
from kernel.github_channel import FakeGitHub

STEP_TIMEOUT_SECONDS = 300
LIMITS = {"per_attempt_usd": 5.0, "per_attempt_minutes": 10, "total_usd": 50.0}
STEPS = (("old", "旧 Kernel 先做一次 Run"), ("new", "新 Kernel 接着做一次 Run"), ("old", "回到旧 Kernel 再做一次 Run"))

_NOTE = {"change-note.md": "改了什么：加了一个文件。为什么：走过去再走回来的检查。证据：检查通过。"}
_REVIEWER = {"turns": [{"result": {"verdict": "pass", "report": "没找到不该通过的理由"}, "write_files": _NOTE},
                       {"result": {"done": True}}]}
# 防砖化检查那一段，假智能体用的剧本（提示词里没有工作项编号）。
_SELF_CHECK = {
    "implementer": {"turns": [{"result": {"skill": "implement"}},
                              {"follow_self_check": True, "commit": "做自改题", "result": {"handoff": "review"}},
                              {"result": {"done": "做完了"}}]},
    "reviewer": {"turns": [{"result": {"verdict": "pass", "report": "好"}}, {"result": {"done": True}}]},
}


def _implementer(n: int) -> dict:
    # 每个工作项写一个不同的文件：每一步都真的换上一个新版本。
    return {"turns": [{"result": {"skill": "implement", "args": "照工作项做"}},
                      {"write_files": {f"sia/roundtrip_{n}.py": f"VALUE = {n}\n", ".sia/plan.md": "计划：加一个文件。"},
                       "commit": f"加 roundtrip_{n}", "result": {"handoff": "review"}},
                      {"result": {"done": "做完了"}}]}


def _config() -> dict:
    numbers = range(1, len(STEPS) + 1)
    return {"limits": LIMITS,
            "agent": {"adapter": "fake", "behaviors": {
                "implementer": {**_SELF_CHECK["implementer"], "items": {str(n): _implementer(n) for n in numbers}},
                "reviewer": {**_SELF_CHECK["reviewer"], "items": {str(n): _REVIEWER for n in numbers}}}},
            "github": {"kind": "fake"}, "decision_maker": {"kind": "fake"}}


def _sia(python: str, root: Path, home: Path, *args: str) -> tuple[int, str]:
    proc = subprocess.Popen([python, str(root / "bin" / "sia"), "--home", str(home), *args], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=STEP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # 整个进程组，不只是直接起的那一个
        except (ProcessLookupError, PermissionError):
            pass
        proc.communicate()
        return -1, f"{STEP_TIMEOUT_SECONDS} 秒没有结束"
    return proc.returncode, out


def _tail(text: str) -> str:
    return " / ".join(text.strip().splitlines()[-4:])[:500]


def check(old: Path, new: Path, python: str = sys.executable) -> list[str]:
    """通过返回空列表，否则返回大白话的问题。old、new 是两份 Kernel 的仓库根（各有 bin/sia）。"""
    roots = {"old": Path(os.path.realpath(old)), "new": Path(os.path.realpath(new))}
    for which, root in roots.items():
        if not (root / "bin" / "sia").is_file():
            return [f"{root} 不像一份 Kernel（没有 bin/sia）"]
    problems = []
    formats = {which: kernels.format_of(root) for which, root in roots.items()}
    if formats["old"] != formats["new"]:
        problems.append(f"两份 Kernel 的状态格式不同（旧 {formats['old']}，新 {formats['new']}）：只能排空着换，"
                        "换上之后回退没有保证")
    home = Path(os.path.realpath(tempfile.mkdtemp(prefix="sia-roundtrip-")))
    try:
        (home / "kernel").mkdir()
        (home / "kernel" / "config.json").write_text(json.dumps(_config(), ensure_ascii=False))
        gh = FakeGitHub(home / "kernel" / "state" / "fake-github.json")
        for i, (which, name) in enumerate(STEPS, start=1):
            why = _step(python, roots[which], home, gh, i)
            if why:
                problems.append(f"第 {i} 步（{name}）没成：{why}")
                break
    finally:
        shutil.rmtree(home, ignore_errors=True)
    return problems


def _step(python: str, root: Path, home: Path, gh: FakeGitHub, i: int) -> str:
    number = gh.create_issue(f"走过去再走回来 {i}", f"验收条件：有 sia/roundtrip_{i}.py。")
    for args in (("approve", str(number)), ("serve", "--until-idle"), ("status",)):
        code, out = _sia(python, root, home, *args)
        if code != 0 or "Traceback" in out:
            return f"`sia {' '.join(args)}` 退出码 {code}，最后的输出：{_tail(out)}"
    # 做没做成只看 Kernel 自己的退出码和换没换上新版本：尝试状态怎么写是各份 Kernel 自己的事，这里不替它读。
    try:
        current = int((home / "kernel" / "versions" / "current").read_text().strip())
    except (OSError, ValueError):
        return "读不出当前运行版本的编号"
    if current != i + 1:
        said = " / ".join(x for x in out.strip().splitlines() if x.strip())[:1500]
        return f"运行版本应当是第 {i + 1} 版，实际是第 {current} 版。`sia status` 说：{said}"
    return ""


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m kernel.roundtrip_check", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--old", required=True, help="旧 Kernel 的仓库根")
    ap.add_argument("--new", required=True, help="新 Kernel 的仓库根")
    args = ap.parse_args(argv)
    problems = check(Path(args.old), Path(args.new))
    for p in problems:
        print(p)
    if not problems:
        print(f"通过：两份 Kernel 轮流做完了 {len(STEPS)} 次 Run，状态互相读得懂。")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
