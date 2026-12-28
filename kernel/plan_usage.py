"""按订阅套餐统计用量、设上限（受保护的内核，任务单 #38）。

SIA 的实例跑在用户的订阅套餐上。Claude Code 报的美元数只是按公开价折算的，用户不按它付钱；
用户要看的是"套餐额度用了多少、什么时候重置、调用了几次、实际跑了多久"。所以：
- 每次调用记下两家各自报的额度读数（调用前最近的一次、调用后这一次）和词元数；
- 上限按套餐设：某个窗口用到百分之多少就停下等重置；一次尝试最多让额度涨多少个百分点；
- 给用户看的地方只说套餐用量，不说美元（美元数照旧记在内部记录里备查）。

两家的读数从哪来（实测，见 docs/research/plan-usage-measurements.md）：
- Claude Code：`--output-format stream-json` 里每次都有 `rate_limit_event`，`rate_limit_info.unifiedWindows`
  是各窗口的读数（utilization 0–1，resetsAt 秒）；`status` 不是 allowed 表示额度用完了。
  这次调用的词元数在结果行的 `model_usage_since_last_result`（按模型分开，含子智能体）。
- Codex：`codex exec --json` 的事件流里只有词元数（turn.completed 的 usage，其中 cached_input_tokens
  是 input_tokens 里从缓存读入的那部分）。额度读数在它自己的会话记录里
  （CODEX_HOME/sessions/…/rollout-*<会话号>.jsonl 的 token_count 事件，rate_limits.primary / secondary：
  used_percent 0–100、window_minutes、resets_at 秒）。

读数是整个账号的（SIA 之外的用量、几次尝试同时进行时别人的用量也算在里面）。所以"一次尝试让额度
涨了多少"是宁可多算的数：同时有几次在跑时，每一次都会把别人的那部分算进去。

内核存储：kernel/state/plan.json，{程序: 最近一次读数}，只有内核写。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from kernel import filelock
from kernel.limits import ConfigError

# 两家的程序名（假智能体按它模仿的那一家算）。
PROGRAM = {"claude-code": "claude-code", "fake": "claude-code", "codex": "codex", "fake-codex": "codex",
           "opencode": "opencode", "fake-opencode": "opencode"}
PLAIN = {"claude-code": "Claude", "codex": "Codex", "opencode": "OpenCode"}
WINDOW_PLAIN = {"five_hour": "五小时窗口", "seven_day": "七天窗口", "seven_day_opus": "七天窗口（Opus）",
                "seven_day_sonnet": "七天窗口（Sonnet）"}
CODEX_WINDOW = {300: "five_hour", 10080: "seven_day"}

# 每次尝试的上限（ADR-0021）：一次 Run 里每一家最多调用多少次。配置里没写用它，所以总有上限。
# 正式运行里单个 Run 最多调用过 36 次（2026-12-09）。套餐读数只给人看，不参与任何判断。
DEFAULT_PER_ATTEMPT_CALLS = 80
# 额度用完、又不知道什么时候重置时，多久以后再试一次（试的时候还是用完的，会再停下等）。
RETRY_SECONDS = 15 * 60


def program_of(name: str) -> str:
    return PROGRAM.get(name, name)


# ====================================================================== 读数


def _windows_claude(info: dict) -> dict[str, dict]:
    out = {}
    for name, w in (info.get("unifiedWindows") or {}).items():
        if isinstance(w, dict) and isinstance(w.get("utilization"), (int, float)):
            out[str(name)] = {"used_percent": round(float(w["utilization"]) * 100, 2),
                              "resets_at": int(w["resetsAt"]) if isinstance(w.get("resetsAt"), (int, float)) else None}
    if not out and isinstance(info.get("utilization"), (int, float)):  # 旧说法：只有一个窗口
        out[str(info.get("rateLimitType") or "window")] = {
            "used_percent": round(float(info["utilization"]) * 100, 2),
            "resets_at": int(info["resetsAt"]) if isinstance(info.get("resetsAt"), (int, float)) else None}
    return out


def claude_reading(stdout: str) -> dict | None:
    """Claude Code 这次调用最后一条 rate_limit_event 的读数：{"status", "windows": {名: {used_percent, resets_at}}}。"""
    last = None
    for line in stdout.splitlines():
        if "rate_limit" not in line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "rate_limit_event" and isinstance(ev.get("rate_limit_info"), dict):
            last = ev["rate_limit_info"]
    if last is None:
        return None
    resets = last.get("resetsAt")
    return {"status": str(last.get("status") or ""), "windows": _windows_claude(last),
            "resets_at": int(resets) if isinstance(resets, (int, float)) else None}


def codex_reading(codex_home: Path, session: str) -> dict | None:
    """Codex 会话记录里最后一条 token_count 事件的额度读数。"""
    sessions = Path(codex_home) / "sessions"
    if not session or not sessions.is_dir() or sessions.is_symlink():
        return None
    last = None
    for f in sorted(sessions.rglob(f"*{session}*.jsonl")):
        if f.is_symlink() or not f.is_file():
            continue
        for line in f.read_text(errors="replace").splitlines():
            if "rate_limits" not in line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            pl = ev.get("payload") if isinstance(ev, dict) else None
            if isinstance(pl, dict) and pl.get("type") == "token_count" and isinstance(pl.get("rate_limits"), dict):
                last = pl["rate_limits"]
    if last is None:
        return None
    windows, soonest = {}, None
    for key in ("primary", "secondary"):
        w = last.get(key)
        if not isinstance(w, dict) or not isinstance(w.get("used_percent"), (int, float)):
            continue
        minutes = w.get("window_minutes")
        name = CODEX_WINDOW.get(minutes, f"{minutes}_minutes" if minutes else key)
        resets = w.get("resets_at")
        if not isinstance(resets, (int, float)) and isinstance(w.get("resets_in_seconds"), (int, float)):
            resets = time.time() + w["resets_in_seconds"]  # 旧版本的说法
        windows[name] = {"used_percent": round(float(w["used_percent"]), 2),
                         "resets_at": int(resets) if isinstance(resets, (int, float)) else None}
        if windows[name]["resets_at"] and windows[name]["used_percent"] >= 100:
            soonest = min(soonest or windows[name]["resets_at"], windows[name]["resets_at"])
    reached = last.get("rate_limit_reached_type")
    return {"status": "rejected" if reached else "allowed", "windows": windows, "resets_at": soonest}


def claude_tokens(stdout: str) -> dict | None:
    """这次调用的词元数（含子智能体），按"输入 / 缓存读入 / 缓存写入 / 输出"分开。"""
    final = None
    for line in stdout.splitlines():
        if '"result"' not in line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "result":
            final = ev
    if final is None:
        return None
    by_model = final.get("model_usage_since_last_result")
    if isinstance(by_model, dict) and by_model:
        get = lambda key: sum(int(m.get(key) or 0) for m in by_model.values() if isinstance(m, dict))  # noqa: E731
        return {"input": get("inputTokens"), "cache_read": get("cacheReadInputTokens"),
                "cache_write": get("cacheCreationInputTokens"), "output": get("outputTokens")}
    u = final.get("usage")
    if isinstance(u, dict):
        return {"input": int(u.get("input_tokens") or 0), "cache_read": int(u.get("cache_read_input_tokens") or 0),
                "cache_write": int(u.get("cache_creation_input_tokens") or 0),
                "output": int(u.get("output_tokens") or 0)}
    return None


def codex_tokens(usage: dict | None) -> dict | None:
    """Codex 的 input_tokens 里含着从缓存读入的那部分（cached_input_tokens）：拆开记。"""
    if not usage:
        return None
    total_in, cached = int(usage.get("input_tokens") or 0), int(usage.get("cached_input_tokens") or 0)
    return {"input": max(total_in - cached, 0), "cache_read": cached,
            "cache_write": int(usage.get("cache_write_input_tokens") or 0),
            "output": int(usage.get("output_tokens") or 0),
            "reasoning": int(usage.get("reasoning_output_tokens") or 0)}


def exhausted(reading: dict | None) -> bool:
    """读数说额度用完了（这一家不再接活）。"""
    if not reading:
        return False
    if reading.get("status") not in GOOD_STATUS:
        return True
    return any(w["used_percent"] >= 100 for w in reading.get("windows", {}).values())


# ====================================================================== 内核存储


def _file(kernel_dir: Path) -> Path:
    return Path(kernel_dir) / "state" / "plan.json"


def latest(kernel_dir: Path) -> dict[str, dict]:
    """{程序: 最近一次读数（带 at：记下的时间，秒）}。"""
    try:
        data = json.loads(_file(kernel_dir).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(kernel_dir: Path, program: str, reading: dict) -> None:
    f = _file(kernel_dir)
    f.parent.mkdir(parents=True, exist_ok=True)
    with filelock.hold(f.with_suffix(".lock")):
        data = latest(kernel_dir)
        data[program] = {**reading, "at": int(time.time())}
        filelock.replace_text(f, json.dumps(data, ensure_ascii=False))


def now_windows(reading: dict | None, at: float | None = None) -> dict[str, dict]:
    """读数里各窗口现在的样子：已经过了重置时间的窗口按 0 算。"""
    at = time.time() if at is None else at
    out = {}
    for name, w in ((reading or {}).get("windows") or {}).items():
        reset = w.get("resets_at")
        out[name] = {**w, "used_percent": 0.0 if reset and reset <= at else w["used_percent"]}
    return out


# ====================================================================== 上限


@dataclass(frozen=True)
class PlanLimit:
    per_attempt_calls: int  # 一次尝试里这一家最多调用多少次


# 早先的写法（按窗口百分比停下）已经去掉（ADR-0021）：旧配置里有这些项不报错，忽略。
RETIRED_KEYS = ("stop_at_percent", "per_attempt_points")


def load_limits(raw: dict) -> dict[str, PlanLimit]:
    """内核配置里的 plan_limits：{"claude-code": {"per_attempt_calls": 60}, "codex": {...}}。没写的用默认值。"""
    spec = raw.get("plan_limits", {}) if isinstance(raw, dict) else {}
    if not isinstance(spec, dict):
        raise ConfigError("SIA 没有启动：内核配置里的 plan_limits 要写成"
                          "{\"claude-code\": {\"per_attempt_calls\": 60}, \"codex\": {...}}。")
    out = {}
    for program in ("claude-code", "codex", "opencode"):
        one = spec.get(program, {})
        if not isinstance(one, dict):
            raise ConfigError(f"SIA 没有启动：内核配置 plan_limits.{program} 要写成一组设置。")
        v = one.get("per_attempt_calls", DEFAULT_PER_ATTEMPT_CALLS)
        if isinstance(v, bool) or not isinstance(v, int) or v < 1:
            raise ConfigError(f"SIA 没有启动：内核配置 plan_limits.{program}.per_attempt_calls 写的是 {v!r}，"
                              "必须是 1 或更大的整数（一次尝试里这一家最多调用几次）。")
        out[program] = PlanLimit(v)
    return out


def attempt_rise(a: dict, program: str) -> float:
    """这次尝试让这一家的额度涨了多少个百分点：每次调用前后读数之差加起来，取涨得最多的窗口。
    调用前没有读数（第一次读到这一家）的不算；两次读数之间窗口重置过，按调用后的读数整个算（宁可多算）。"""
    rise: dict[str, float] = {}
    for c in a.get("calls", []):
        q = c.get("quota") or {}
        if program_of(c.get("program", "")) != program or not q.get("after"):
            continue
        before = (q.get("before") or {}).get("windows", {})
        for name, w in q["after"].get("windows", {}).items():
            b = before.get(name)
            if b is None:
                continue
            delta = w["used_percent"] - b["used_percent"] if b.get("resets_at") == w.get("resets_at") \
                else w["used_percent"]
            rise[name] = rise.get(name, 0.0) + max(delta, 0.0)
    return round(max(rise.values(), default=0.0), 2)


GOOD_STATUS = (None, "", "allowed", "allowed_warning")


def attempt_block(a: dict, program: str, limit: PlanLimit) -> str:
    """这次尝试里这一家已经调用到上限：返回大白话原因，没到返回空串。"""
    calls = sum(1 for c in a.get("calls", []) if program_of(c.get("program", "")) == program)
    if calls >= limit.per_attempt_calls:
        return (f"这次尝试已经调用 {PLAIN.get(program, program)} {calls} 次，到了每次尝试的上限"
                f"（内核配置 plan_limits.{program}.per_attempt_calls，现在是 {limit.per_attempt_calls}）。")
    return ""


# ====================================================================== 给人看的话


def when(ts: float | None) -> str:
    if not ts:
        return "额度"
    return datetime.fromtimestamp(ts).astimezone().strftime("%m月%d日 %H:%M ")


def window_text(reading: dict | None) -> str:
    windows = now_windows(reading)
    if not windows:
        return "还没有读数"
    return "、".join(f"{WINDOW_PLAIN.get(n, n)}用了 {w['used_percent']:.0f}%"
                     + (f"（{when(w['resets_at']).strip()} 重置）" if w.get("resets_at") else "")
                     for n, w in sorted(windows.items()))


def tokens_text(t: dict) -> str:
    parts = [f"输入 {t.get('input', 0)}"]
    if t.get("cache_read"):
        parts.append(f"缓存读入 {t['cache_read']}")
    if t.get("cache_write"):
        parts.append(f"缓存写入 {t['cache_write']}")
    parts.append(f"输出 {t.get('output', 0)}")
    if t.get("reasoning"):
        parts.append(f"其中推理 {t['reasoning']}")
    return "、".join(parts)


def add_tokens(total: dict, t: dict | None) -> dict:
    for k, v in (t or {}).items():
        total[k] = total.get(k, 0) + int(v)
    return total


def status_line(kernel_dir: Path) -> str:
    """sia status 里的一行：两家套餐现在各用了多少、什么时候重置。"""
    data = latest(kernel_dir)
    if not data:
        return ""
    return "套餐用量（整个账号）：" + "；".join(f"{PLAIN.get(p, p)} {window_text(r)}" for p, r in sorted(data.items())) + "。"
