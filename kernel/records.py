"""交付记录（受保护的内核，规格 #1 "交付记录"）。

只有内核写：记录放在内核存储（<SIA 主目录>/kernel/records）里，智能体和编排方案都在
沙箱里运行，这个位置对它们只读不可写（见 kernel.launcher 与 tests/test_kernel_skeleton）。

两层：
- events.jsonl：逐条事件，只追加，不改不删；
- summary.md：大白话摘要，每次有尝试状态变化时由内核按全部尝试重新生成。
所有尝试（成功、失败、叫停、到上限、放弃）都留在两层里。
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from kernel import filelock

STATUS_PLAIN = {
    "running": "正在进行",
    "stopped": "已叫停，等你决定续做还是放弃",
    "limit_reached": "到了资源上限，已停下，等你决定续做还是放弃",
    "succeeded": "已完成",
    "failed": "失败",
    "abandoned": "已放弃",
    "waiting": "在等决定方回答或批准（`sia inbox` 查看），等待期间不计时长、不花钱",
}

# 一次尝试进行到哪一段（kernel/version_flow.py）。
PHASE_PLAIN = {
    "work": "干活",
    "verify": "检查候选版本",
    "check": "防砖化检查",
    "done": "收尾",
}


def phase_plain(a: dict) -> str:
    if a.get("in_line"):  # 做完审查，排队等着走"合并 → 检查 → 换上"（#39 补充）
        return "排队等换版本"
    return PHASE_PLAIN.get(a.get("phase"), a.get("phase") or "干活")

def sentence_around(text: str, start: int, end: int, limit: int = 160) -> str:
    """text 里 [start, end) 那段所在的句子（按 。！？；; 和换行切），太长就截在命中处附近。"""
    import re as _re
    left = max((m.end() for m in _re.finditer(r"[。！？；;\n]", text[:start])), default=0)
    m = _re.search(r"[。！？；;\n]", text[end:])
    right = end + m.start() + 1 if m else len(text)
    s = text[left:right].strip()
    if len(s) > limit:
        a = max(0, start - left - limit // 2)
        s = ("…" if a else "") + s[a:a + limit] + "…"
    return s


ROLE_PLAIN = {"implementer": "动手方", "reviewer": "把关方", "triage": "分诊 Agent", "keeper": "看护 Agent"}

OUTCOME_PLAIN = {
    "ok": "完成",
    "error": "报错",
    "checkpoint": "输出到达单次上限，保存并自动续接",
    "timeout": "超时，被内核停下",
    "stopped": "被叫停",
    "time_limit": "到了时长上限，被内核停下",
    "quota": "这一家的套餐额度用完了，内核停下",
    "login": "登录出了问题，内核按叫停处理",
}

# 智能体程序的叫法（#95）。Codex 不按美元计：它的调用只报用时和用量（词元），两家分开记。
PROGRAM_PLAIN = {"claude-code": "Claude Code", "codex": "Codex", "fake": "假 Claude", "fake-codex": "假 Codex",
                 "opencode": "OpenCode", "fake-opencode": "假 OpenCode"}
NO_DOLLARS = ("codex", "fake-codex", "opencode", "fake-opencode")


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def usd(amount) -> str:
    return f"${Decimal(str(amount)):.2f}"


def duration(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 60} 分 {s % 60} 秒" if s >= 60 else f"{s} 秒"


def brief(text: str, limit: int = 200) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit] + "…"


class Record:
    def __init__(self, kernel_dir: Path) -> None:
        self.dir = kernel_dir / "records"
        self.events_file = self.dir / "events.jsonl"
        self.summary_file = self.dir / "summary.md"

    def event(self, kind: str, attempt: str | None = None, **details) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        line = {"time": now(), "event": kind, "attempt": attempt, **details}
        data = (json.dumps(line, ensure_ascii=False, default=str) + "\n").encode()
        fd = os.open(self.events_file, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)

    def write_summary(self, attempts: list[dict]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        filelock.replace_text(self.summary_file, summary_text(attempts))


def summary_text(attempts: list[dict]) -> str:
    calls = sum(len(a["calls"]) for a in attempts)
    seconds = sum(float(a.get("active_seconds") or 0) for a in attempts)
    parts = ["# SIA 交付记录：大白话摘要", "",
             f"一共 {len(attempts)} 次尝试，累计调用智能体 {calls} 次、实际运行 {duration(seconds)}。"
             "逐条事件见同目录的 events.jsonl。", ""]
    running = [a for a in attempts if a["status"] == "running"]
    if len(running) > 1:  # 几次尝试同时进行（ADR-0016）
        parts[-1:-1] = [f"现在同时在进行 {len(running)} 次尝试：" + "、".join(
            f"第 {a['number']} 次（{phase_plain(a)}）" for a in running) + "。"]
    for a in attempts:
        parts += [attempt_text(a), ""]
    return "\n".join(parts)


# 尝试状态里的记账口径。新内核写 "per_call"：每次调用记它自己的花费（续会话时取与上一次累计数的差额）。
# 没有这个字段的是旧内核写的：续会话的调用把整个会话之前的花费又记了一遍，数字偏多（#35）；原数保留不改。
COST_BASIS = "per_call"
OLD_COST_NOTE = "（旧算法记的：续会话的调用把整个会话之前的花费又记了一遍，偏多）"


def _tokens(c: dict) -> dict | None:
    """一次调用的词元数（#38 起内核按"输入 / 缓存读入 / 缓存写入 / 输出"记在 tokens；更早的 Codex 调用只有 usage）。"""
    if c.get("tokens"):
        return c["tokens"]
    u = c.get("usage")
    if u:
        from kernel import plan_usage
        return plan_usage.codex_tokens(u)
    return None


def program_usage(a: dict) -> dict[str, tuple[int, float, dict]]:
    """{程序: (调用次数, 用时秒数, 词元数)}；早于 #95 的调用没有记程序，按 Claude Code 算。"""
    from kernel import plan_usage
    out: dict[str, tuple[int, float, dict]] = {}
    for c in a["calls"]:
        p = c.get("program") or "claude-code"
        n, secs, tokens = out.get(p, (0, 0.0, {}))
        out[p] = (n + 1, secs + float(c.get("seconds") or 0), plan_usage.add_tokens(tokens, _tokens(c)))
    return out


def _quota_span(a: dict, program: str) -> str:
    """这次尝试里这一家的套餐额度从多少到多少（第一次调用前 → 最后一次调用后，各窗口）。"""
    from kernel import plan_usage
    calls = [c for c in a["calls"] if plan_usage.program_of(c.get("program") or "claude-code") == program
             and (c.get("quota") or {}).get("after")]
    if not calls:
        return ""
    first = calls[0]["quota"].get("before") or calls[0]["quota"]["after"]
    last = calls[-1]["quota"]["after"]
    parts = []
    for name, w in sorted(last.get("windows", {}).items()):
        b = (first.get("windows") or {}).get(name)
        start = f"{b['used_percent']:.0f}% → " if b else ""
        parts.append(f"{plan_usage.WINDOW_PLAIN.get(name, name)} {start}{w['used_percent']:.0f}%"
                     + (f"（{plan_usage.when(w['resets_at']).strip()} 重置）" if w.get("resets_at") else ""))
    rise = plan_usage.attempt_rise(a, program)
    return "套餐额度（整个账号）" + "，".join(parts) + (f"，这次尝试约涨 {rise:.0f} 个百分点" if rise else "")


def usage_lines(a: dict) -> list[str]:
    """给人看的用量（#38）：按套餐说——调用了几次、用时、词元、额度用了多少。不说美元。"""
    from kernel import plan_usage
    lines = []
    for p, (n, secs, tokens) in usage_by_family(a).items():
        text = f"{plan_usage.PLAIN.get(p, p)}：调用 {n} 次、用时 {duration(secs)}"
        if tokens:
            text += f"、词元 {plan_usage.tokens_text(tokens)}"
        span = _quota_span(a, p)
        lines.append(f"  - {text}" + (f"；{span}" if span else ""))
    return lines


def usage_by_family(a: dict) -> dict[str, tuple[int, float, dict]]:
    """按两家（Claude / Codex）合起来：假智能体算它模仿的那一家。"""
    from kernel import plan_usage
    out: dict[str, tuple[int, float, dict]] = {}
    for p, (n, secs, tokens) in program_usage(a).items():
        fam = plan_usage.program_of(p)
        n0, s0, t0 = out.get(fam, (0, 0.0, {}))
        out[fam] = (n0 + n, s0 + secs, plan_usage.add_tokens(dict(t0), tokens))
    return out


def attempt_text(a: dict) -> str:
    from kernel import plan_usage
    lines = [f"## 第 {a['number']} 次尝试（{a['id']}）",
             f"- 要做的改进：{a['request']}",
             *([f"- 属于外部项目：{a['project']['name']}" + (f"（{a['project']['repo']}）" if a['project'].get('repo') else "")]
               if a.get("project") else []),
             f"- 结果：{STATUS_PLAIN[a['status']]}"]
    if a["status"] == "running" and a.get("phase"):
        lines.append(f"- 进行到：{phase_plain(a)}")
    if a.get("reason"):
        lines.append(f"- 说明：{a['reason']}")
    lines.append(f"- 实际运行 {duration(a['active_seconds'])}"
                 + (f"；中途叫停后续做过 {a['resumes']} 次（用量已合并计算）" if a.get("resumes") else ""))
    if a["calls"]:
        lines.append("- 用量（按套餐算，两家分开）：")
        lines += usage_lines(a)
        lines.append(f"- 智能体一共被调用 {len(a['calls'])} 次：")
        by_program = program_usage(a)
        for i, c in enumerate(a["calls"], 1):
            program = c.get("program", "")
            named = program and (len(by_program) > 1 or program in NO_DOLLARS)  # 只用一家 Claude 时照旧不写
            who = ROLE_PLAIN.get(c["role"], c["role"]) + (f"（{PROGRAM_PLAIN.get(program, program)}）" if named else "")
            spent = f"用时 {duration(c['seconds'])}"
            tokens = _tokens(c)
            if tokens:
                spent += f"，词元 {plan_usage.tokens_text(tokens)}"
            lines.append(f"  {i}. {who}：{OUTCOME_PLAIN[c['outcome']]}，{spent}"
                         + (f"，模型 {c['model']}" if c.get("model") else ""))
    else:
        lines.append("- 智能体还没有被调用过。")
    lines.append(f"- 现场（工作区）保留在：{a['workspace']}")
    if a.get("log_dir"):
        lines.append(f"- 过程记录（每次运行的完整输出，含工具调用）在：{a['log_dir']}")
    return "\n".join(lines)
