"""内核的只读查询接口（受保护的内核，规格 #1"内核的只读查询接口"；任务单 #13）。

SIA 可改部分（包括 SIA 以后自己写的命令）不能直接打开内核存储，只能经这里取数据。
- 返回的字段由内核固定：版本号、换上时间、变更说明摘要、花费、是否为当前运行版本。
  以后要加字段，走内核变更申请。
- 只返回数据：不返回任何文件位置；结果是不可改的对象（元组 + 冻结的数据类），
  改它也碰不到版本库。
- 没有任何写操作；读的时候也不新建任何文件。
- 考题库、判分细节（包括防砖化检查的题目）、上限配置、放行清单都不在查询范围内。

SIA 的代码在沙箱里运行，碰不到内核的 Python 对象：SIA 自己的命令运行时，内核把这里的结果
写成 JSON 放进它的标准输入（kernel/own_commands.py，ADR-0015）。
"""

from __future__ import annotations

from dataclasses import dataclass as _dataclass
from pathlib import Path as _Path

from kernel import versions as _versions
from kernel.records import brief as _brief


@_dataclass(frozen=True)
class VersionInfo:
    version: int        # 版本号
    installed_at: str   # 换上时间（ISO 8601，带时区）
    summary: str        # 变更说明摘要（第一行有内容的话，最多 80 字）
    cost_usd: str       # 这一版花了多少美元（含防砖化检查），十进制字符串
    current: bool       # 是否为当前运行版本
    self_check: bool = True  # 换上前做没做防砖化检查（只动研究记录的版本不做，#90）


def _summary(note: str) -> str:
    for line in note.splitlines():
        line = line.strip().lstrip("#").strip()
        if line:
            return _brief(line, 80)
    return ""


def versions(home) -> tuple[VersionInfo, ...]:
    """按版本号从小到大，列出 SIA 的所有版本。home 是 SIA 主目录。"""
    store = _versions.VersionStore(_Path(home) / "kernel")
    current = store.current()
    out = []
    for n in store.numbers():
        m = store.meta(n)
        out.append(VersionInfo(n, str(m["installed_at"]), _summary(str(m.get("change_note", ""))),
                               str(m.get("cost_usd", "0")), n == current, bool(m.get("self_check", True))))
    return tuple(out)



# ====================================================================== 进度（给 sia board，ADR-0015 补充）
# 字段由内核固定；要加字段走内核变更申请。只读：读的时候不新建任何文件。


@_dataclass(frozen=True)
class RunInfo:
    number: int            # 第几次尝试（Run）
    id: str                # 尝试编号，例如 a-0012
    item: int | None       # 做的是哪个工作项（issue 编号）；不是工作项的为 None
    title: str             # 要做的改进（一句话）
    status: str            # running / stopped / limit_reached / waiting / succeeded / failed / abandoned
    status_plain: str      # 状态的大白话
    station: str           # 走到哪一站：干活 / 检查候选版本 / 防砖化检查 / 排队等换版本 / 收尾
    role: str              # 正在调用的是哪一方（动手方 / 把关方）；没在调用为空串
    slot: int | None       # 占着第几个工位（从 0 起）
    programs: tuple        # ((角色, 程序), ...)，例如 (("implementer", "claude-code"), ("reviewer", "claude-code"))
    started_at: str        # 开工时间（ISO 8601）；旧记录不知道的为空串
    ended_at: str          # 结束时间；还没结束的为空串
    ref: str = ""          # 做的是项目自己队列的单时，例如 "console#3"（这时 item 为 None）；否则空串


@_dataclass(frozen=True)
class QuestionInfo:
    number: int     # 决定方待办的编号（`sia answer <编号>` 用它）
    run: str        # 哪次尝试问的
    kind: str       # question（回答）或 approval（批准）
    text: str       # 问题或要批准的事（最多 300 字）
    asked_at: str


@_dataclass(frozen=True)
class SlotInfo:
    slot: int          # 第几个工位（从 0 起）
    implementer: str   # 动手方用哪个程序
    reviewer: str      # 把关方用哪个程序
    run: int | None    # 正在做的是第几次尝试；空着为 None


@_dataclass(frozen=True)
class LineInfo:
    name: str          # 现在只有一条默认 Line（"default"）；以后有多条时各占一项
    capacity: int      # 同时最多做几次（parallel_attempts）
    busy: int          # 正在做的有几次
    slots: tuple       # (SlotInfo, ...)


@_dataclass(frozen=True)
class WindowInfo:
    name: str             # five_hour / seven_day 等
    used_percent: float   # 用了百分之几（整个账号；过了重置时间的按 0 算）
    resets_at: int | None  # 什么时候重置（Unix 秒）


@_dataclass(frozen=True)
class QuotaInfo:
    program: str        # claude-code / codex
    windows: tuple      # (WindowInfo, ...)；还没读到过为空
    read_at: int | None  # 这份读数是什么时候的（Unix 秒）
    calls: int          # SIA 一共调用了这一家几次
    seconds: float      # 实际运行了多少秒
    tokens: tuple       # ((类别, 词元数), ...)：input / cache_read / cache_write / output / reasoning


@_dataclass(frozen=True)
class Progress:
    runs: tuple        # (RunInfo, ...)，按编号从小到大
    questions: tuple   # (QuestionInfo, ...)：等决定方回答或批准的
    lines: tuple       # (LineInfo, ...)
    quota: tuple       # (QuotaInfo, ...)：两家分开


def progress(home) -> Progress:
    """SIA 现在做到哪了：每次 Run 走到哪一站、开工和结束时间、等决定方的事、Line 的容量和占用、两家套餐用量。"""
    import json as _json
    from kernel import agents as _agents, decision as _decision, limits as _limits, plan_usage as _plan
    from kernel.records import ROLE_PLAIN as _ROLE, STATUS_PLAIN as _STATUS, phase_plain as _phase

    kernel_dir = _Path(home) / "kernel"
    attempts = []
    state = kernel_dir / "state" / "attempts"
    if state.is_dir():
        for f in sorted(state.glob("a-*.json")):
            try:
                attempts.append(_json.loads(f.read_text()))
            except (OSError, ValueError):
                continue
    attempts.sort(key=lambda a: a["number"])

    started, ended, calling = {}, {}, {}
    events = kernel_dir / "records" / "events.jsonl"
    if events.is_file():
        for line in events.read_text(errors="replace").splitlines():
            try:
                e = _json.loads(line)
            except ValueError:
                continue
            aid, kind = e.get("attempt"), e.get("event")
            if kind == "attempt_started":
                started.setdefault(aid, e.get("time", ""))
            elif kind == "attempt_ended":
                ended[aid] = e.get("time", "")
            elif kind == "call_started":
                calling[aid] = e.get("role", "")
            elif kind in ("call_finished", "attempt_paused", "attempt_ended"):
                calling.pop(aid, None)

    runs = []
    for a in attempts:
        item = a.get("item") or {}
        running = a["status"] == "running"
        runs.append(RunInfo(
            a["number"], a["id"], item.get("number"), _brief(str(a.get("request", "")), 200), a["status"],
            _STATUS.get(a["status"], a["status"]), _phase(a) if a["status"] not in ("succeeded", "failed", "abandoned")
            else _STATUS.get(a["status"], a["status"]),
            _ROLE.get(calling.get(a["id"], ""), "") if running else "", a.get("slot"),
            tuple(sorted((a.get("programs") or {}).items())), started.get(a["id"], ""),
            "" if running or a["status"] in ("stopped", "limit_reached", "waiting") else ended.get(a["id"], ""),
            f"{a['order']['desk']}#{a['order']['number']}" if a.get("order") else ""))

    try:
        raw = _json.loads((kernel_dir / "config.json").read_text())
    except (OSError, ValueError):
        raw = {}
    raw = raw if isinstance(raw, dict) else {}
    try:
        open_items = _decision.from_config(raw, kernel_dir).open_items()
    except Exception:  # 没配决定方通道：没有待办
        open_items = []
    questions = tuple(QuestionInfo(int(i["number"]), str(i.get("attempt", "")), str(i.get("kind", "")),
                                   _brief(str(i.get("question") or f"{i.get('what', '')}：{i.get('content', '')}"), 300),
                                   str(i.get("asked_at", "")))
                      for i in open_items)

    capacity = raw.get("parallel_attempts", 1)
    capacity = capacity if isinstance(capacity, int) and not isinstance(capacity, bool) and capacity >= 1 else 1
    try:
        team_slots = _agents.from_config(_limits.agent_of(raw)).slots
    except Exception:
        team_slots = []
    busy = {a.get("slot"): a["number"] for a in attempts if a["status"] == "running" and "slot" in a}
    slots = tuple(SlotInfo(i, team_slots[i % len(team_slots)]["implementer"] if team_slots else "",
                           team_slots[i % len(team_slots)]["reviewer"] if team_slots else "", busy.get(i))
                  for i in range(capacity))
    lines = (LineInfo("default", capacity, sum(1 for a in attempts if a["status"] == "running"), slots),)

    readings = _plan.latest(kernel_dir)
    totals: dict = {}
    for a in attempts:
        for c in a.get("calls", []):
            fam = _plan.program_of(c.get("program") or "claude-code")
            n, secs, tok = totals.get(fam, (0, 0.0, {}))
            t = c.get("tokens") or (_plan.codex_tokens(c.get("usage")) if c.get("usage") else None)
            totals[fam] = (n + 1, secs + float(c.get("seconds") or 0), _plan.add_tokens(tok, t))
    quota = []
    for fam in sorted(set(readings) | set(totals)):
        r = readings.get(fam)
        n, secs, tok = totals.get(fam, (0, 0.0, {}))
        quota.append(QuotaInfo(fam, tuple(WindowInfo(name, float(w["used_percent"]), w.get("resets_at"))
                                          for name, w in sorted(_plan.now_windows(r).items())),
                               r.get("at") if r else None, n, round(secs, 2), tuple(sorted(tok.items()))))
    return Progress(tuple(runs), questions, lines, tuple(quota))
