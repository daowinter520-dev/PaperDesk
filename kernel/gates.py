"""派活闸（ADR-0021）：无人值守时只在真出问题时暂停派新活，从不打断正在做的 Run。

按程序（一条 Line 一家程序：Claude Code、Codex）分开，一家停了不影响另一家。两道闸：

- 连续没做成（kind "failures"）：这一家最近结束的 N 次 Run（内核配置 pause_after_failures，默认 5）
  全都没做成（失败，含候选被拒绝）。决定方放弃的、做成但没有候选要换上的不算，也不打断计数。
  等决定方 `sia unpause` 恢复；恢复之后从头数。
- 套餐撞限（kind "quota"）：调用返回额度用尽 / 限速。那次 Run 按叫停处理（kernel.supervisor），
  这一家到重置时间（不知道就十五分钟后）自动恢复，因撞限停下的 Run 由派活进程接着做。

同一张单反复没做成不在这里：没做成一次内核就撤下批准、加 sia-failed，不会自动重派（workflow_host.settle）。
套餐读数只给人看，不参与这里的任何判断。

SIA 自己选活（ADR-0024）停下等人也是这里的一道闸，名字是 "picking" 而不是哪家程序：该不该停由
kernel/picking.py 判，怎么告诉决定方、怎么恢复（`sia unpause`）和上面两道一样。它不挡任何工位。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass

from kernel import agents, filelock
from kernel.records import now

DEFAULT_PAUSE_AFTER_FAILURES = 5


@dataclass(frozen=True)
class Gate:
    program: str          # 适配名（"claude-code"、"codex"，测试里是 "fake"、"fake-codex"）
    kind: str             # "failures" / "quota"
    why: str              # 大白话：哪道闸、依据的数字
    recover: str          # 大白话：怎样恢复
    until: float | None   # 到这个时间自动恢复；None 表示等决定方
    what: str = ""        # 暂停的是什么；空着就是"给这家程序派新活"


def _file(k):
    return k.kernel_dir / "state" / "gates.json"


def _load(k) -> dict:
    try:
        data = json.loads(_file(k).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _cleared(k) -> dict:
    return _load(k).get("cleared", {})


def _update(k, key: str, change) -> None:
    f = _file(k)
    f.parent.mkdir(parents=True, exist_ok=True)
    with filelock.hold(f.with_suffix(".lock")):
        data = _load(k)
        data[key] = change(dict(data.get(key, {})))
        filelock.replace_text(f, json.dumps(data, ensure_ascii=False))


def ended_before_clear(k, name: str) -> set[str]:
    """决定方上次恢复 name 这道闸之前就结束了的 Run：恢复之后不再算数。"""
    at = _cleared(k).get(name, "")
    return {e.get("attempt") for e in _ended(k)[0] if str(e.get("time", "")) <= at} if at else set()


def clear(k, programs: list[str]) -> None:
    """决定方恢复派活：这几家的连续失败从现在起重新数。"""
    _update(k, "cleared", lambda c: {**c, **{p: now() for p in programs}})


def announce(k, closed: dict) -> tuple[list[Gate], list[str]]:
    """和上次告诉决定方的比：（新关上的闸, 恢复了的程序）。记在状态里，派活进程重启（换内核）也不重复说。"""
    told = _load(k).get("told", {})
    new = [g for p, g in closed.items() if told.get(p) != g.kind]
    reopened = [p for p in told if p not in closed]
    if new or reopened:
        _update(k, "told", lambda _: {p: g.kind for p, g in closed.items()})
    return new, reopened


def _ended(k) -> tuple[list[dict], set[str]]:
    """交付记录里按先后的结束事件，和换上过版本的 Run。"""
    ended, installed = [], set()
    f = k.kernel_dir / "records" / "events.jsonl"
    if not f.is_file():
        return ended, installed
    for line in f.read_text(errors="replace").splitlines():
        if '"attempt_ended"' not in line and '"version_installed"' not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("event") == "attempt_ended":
            ended.append(e)
        elif e.get("event") == "version_installed":
            installed.add(e.get("attempt"))
    return ended, installed


def failure_streak(k, n: int, attempts: list[dict] | None = None) -> dict[str, list[int]]:
    """{程序: 连着没做成的那几次 Run 的序号}，只列最近 n 次算数的 Run 全都没做成的程序。"""
    attempts = k._attempts() if attempts is None else attempts
    by_id = {a["id"]: a for a in attempts}
    cleared = _cleared(k)
    ended, installed = _ended(k)
    runs: dict[str, list[tuple[bool, int]]] = {}
    for e in ended:
        a = by_id.get(e.get("attempt"))
        program = ((a or {}).get("programs") or {}).get("implementer")
        if not program or str(e.get("time", "")) <= cleared.get(program, ""):
            continue
        status = e.get("status")
        if status == "failed":
            runs.setdefault(program, []).append((False, a["number"]))
        elif status == "succeeded" and (a["id"] in installed or (a.get("project") or {}).get("merged")):
            # 换上了新版本，或者外部项目的 Run 合并进了项目仓库（ADR-0025）：都算做成
            runs.setdefault(program, []).append((True, a["number"]))
        # 放弃的、做成但没有候选的：不算数
    out = {}
    for program, seq in runs.items():
        last = seq[-n:]
        if len(last) >= n and not any(ok for ok, _ in last):
            out[program] = [num for _, num in last]
    return out


def paused(k, cfg) -> dict[str, Gate]:
    """现在暂停派活的程序和原因。"""
    out: dict[str, Gate] = {}
    for program, until in k._exhausted_until().items():
        out[program] = Gate(program, "quota", f"{agents.plain(program)} 报套餐额度用完了（或被限速）",
                            f"约 {_when(until)} 自动恢复，因此停下的工作到时自动接着做", until)
    n = getattr(cfg, "pause_after_failures", DEFAULT_PAUSE_AFTER_FAILURES)
    for program, numbers in failure_streak(k, n).items():
        out.setdefault(program, Gate(
            program, "failures",
            f"用 {agents.plain(program)} 的最近 {n} 次 Run（第 {'、'.join(map(str, numbers))} 次）全都没做成",
            "看过原因后用 `sia unpause` 恢复派活", None))
    from kernel import picking  # 这里才引：picking 要用上面的 Gate
    g = picking.gate(k)
    if g is not None:
        out[g.program] = g
    return out


def blocked_slots(team, busy: set[int], capacity: int, gates: dict[str, Gate]) -> tuple[list[int], list[int]]:
    """空着的工位里（能用的, 被闸挡住的）。"""
    usable, held = [], []
    for i in range(capacity):
        if i in busy:
            continue
        pair = team.slots[i % len(team.slots)]
        (held if any(pair[r] in gates for r in agents.ROLES) else usable).append(i)
    return usable, held


def text(g: Gate) -> str:
    what = g.what or f"给 {agents.plain(g.program)} 派新活"
    return f"SIA 暂停{what}：{g.why}。正在做的照常做完。{g.recover}。"


def resumed_text(program: str) -> str:
    from kernel import picking
    return "SIA 恢复自己选活了。" if program == picking.KIND else f"{agents.plain(program)} 恢复派活了。"


def status_lines(k, cfg) -> str:
    gates = paused(k, cfg)
    return "\n".join(text(g) for g in gates.values())


def _when(ts: float) -> str:
    from kernel import plan_usage
    return plan_usage.when(ts).strip() if ts > time.time() else "现在"
