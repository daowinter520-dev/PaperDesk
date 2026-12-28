"""资源上限与内核配置（受保护的内核，ADR-0007）。

内核配置放在 SIA 主目录的 kernel/config.json，由用户本人填写；SIA 的编排部分和
智能体都写不到这里（沙箱的写规则把整个内核存储列为受保护位置）。

两项资源上限必须显式配置。单一 OpenCode 实例可用 null 取消对应上限：
- per_attempt_usd：每次尝试的花费上限（美元，按公开价折算的兜底数）；
- per_attempt_minutes：每次尝试的时长上限（分钟，只算真正在跑的时间，叫停期间不算）。

累计花费上限 total_usd 已经去掉（ADR-0021）：正常干活不该撞闸，无人值守靠派活闸（kernel/gates.py）。
旧配置里有它不报错，忽略，并在 `sia status` 里提示。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

REQUIRED = {
    "per_attempt_usd": ("每次尝试的花费上限", "美元，例如 5"),
    "per_attempt_minutes": ("每次尝试的时长上限", "分钟，例如 60"),
}
RETIRED = {"total_usd": "累计花费上限 total_usd 已经去掉（ADR-0021），内核忽略它；可以从配置里删掉。"}

# 单次智能体调用的超时。它不是三项资源上限之一，所以给内核默认值；用户可以在配置里
# 用 call_timeout_seconds 改。每次调用的实际超时还会被"剩余时长"截短。
DEFAULT_CALL_TIMEOUT_SECONDS = 30 * 60

# SIA 自己的命令（ADR-0015）一次最多跑多久。用户可以在配置里用 command_timeout_seconds 改。
DEFAULT_COMMAND_TIMEOUT_SECONDS = 30


class ConfigError(Exception):
    """配置不能用；str() 是给人看的大白话说明。"""


@dataclass(frozen=True)
class Limits:
    per_attempt_usd: Decimal
    per_attempt_seconds: Decimal


@dataclass(frozen=True)
class KernelConfig:
    limits: Limits
    agent: dict
    call_timeout_seconds: float
    sia_code_dir: Path | None
    # 同时最多进行几次尝试（ADR-0016）。不写就是 1：一次只做一次尝试，和并行之前完全一样。
    parallel_attempts: int = 1
    # 按套餐设的上限（#38，kernel/plan_usage.py）：{程序: PlanLimit}。不写用默认值，所以总有上限。
    plan_limits: dict | None = None
    # 派活闸（ADR-0021）：一家程序最近连着几次 Run 没做成就暂停给它派新活。
    pause_after_failures: int = 5
    # 旧配置里还写着、内核已经不用的项：{键: 给人看的提示}。
    retired: tuple = ()


def _positive(value) -> Decimal | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        d = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return d if d.is_finite() and d > 0 else None


def agent_of(raw: dict):
    """内核配置里的智能体设置；OpenCode 的那一节（写在最外层）一起带上，kernel/agents.py 要用。"""
    agent = raw.get("agent")
    return {**agent, "opencode": raw["opencode"]} if isinstance(agent, dict) and "opencode" in raw else agent


def call_timeout(raw: dict, optional: bool) -> float:
    # Missing (legacy) and explicit null (unbounded single OpenCode invocation) differ.
    value = raw.get("call_timeout_seconds", DEFAULT_CALL_TIMEOUT_SECONDS)
    if optional and value is None:
        return float("inf")
    return float(_positive(value) or DEFAULT_CALL_TIMEOUT_SECONDS)


def load(path: Path) -> KernelConfig:
    try:
        raw = json.loads(path.read_text()) if path.exists() else {}
    except (OSError, json.JSONDecodeError) as e:
        raise ConfigError(f"SIA 没有启动：内核配置 {path} 读不出来（{e}）。") from e
    if not isinstance(raw, dict):
        raw = {}
    limits = raw.get("limits") if isinstance(raw.get("limits"), dict) else {}

    agent = agent_of(raw)
    # 只有单一 OpenCode 配置可取消尝试上限；其他适配器可能需要向命令行传递有限预算。
    optional = isinstance(agent, dict) and agent.get("adapter") == "opencode" and "slots" not in agent
    values, missing = {}, []
    for key in REQUIRED:
        if optional and key in limits and limits[key] is None:
            # 保持剩余时间、余额的减法和比较语义；配置文件始终使用标准 JSON null。
            values[key] = Decimal("Infinity")
            continue
        v = _positive(limits.get(key))
        if v is None:
            missing.append(key)
        values[key] = v
    if missing:
        lines = [f"SIA 没有启动：资源上限还没填完整。SIA 不替你定上限，请在 {path} 的 \"limits\" 里填上："]
        requirement = "大于 0 的数字或 null（不限）" if optional else "大于 0 的数字"
        for key in missing:
            plain, unit = REQUIRED[key]
            lines.append(f"  - {plain}（{key}）：{unit}；必须是{requirement}。")
        raise ConfigError("\n".join(lines))

    code_dir = raw.get("sia_code_dir")
    parallel = raw.get("parallel_attempts", 1)
    if isinstance(parallel, bool) or not isinstance(parallel, int) or parallel < 1:
        raise ConfigError(f"SIA 没有启动：内核配置 {path} 里的并行数 parallel_attempts 写的是 {parallel!r}，"
                          "必须是 1 或更大的整数（1 就是一次只做一次尝试）。")
    streak = raw.get("pause_after_failures", 5)
    if isinstance(streak, bool) or not isinstance(streak, int) or streak < 1:
        raise ConfigError(f"SIA 没有启动：内核配置 {path} 里的 pause_after_failures 写的是 {streak!r}，"
                          "必须是 1 或更大的整数（一家程序连着几次 Run 没做成就暂停给它派新活）。")
    return KernelConfig(
        limits=Limits(values["per_attempt_usd"], values["per_attempt_minutes"] * 60),
        agent=agent,
        call_timeout_seconds=call_timeout(raw, optional),
        sia_code_dir=Path(code_dir) if code_dir else None,
        parallel_attempts=parallel,
        plan_limits=_plan_limits(raw),
        pause_after_failures=streak,
        retired=tuple(RETIRED[key] for key in RETIRED if key in limits),
    )


def _plan_limits(raw: dict) -> dict:
    from kernel import plan_usage  # plan_usage 用到这里的 ConfigError
    return plan_usage.load_limits(raw)


def command_timeout_seconds(path: Path) -> float:
    """SIA 自己的命令的超时。只读这一项：跑 SIA 的命令不需要填好资源上限；读不出或不是大于 0 的数字时用默认值。"""
    try:
        raw = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        raw = {}
    value = _positive(raw.get("command_timeout_seconds")) if isinstance(raw, dict) else None
    return float(value) if value else float(DEFAULT_COMMAND_TIMEOUT_SECONDS)
