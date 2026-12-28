"""智能体适配（测试缝）：内核怎么启动一个智能体、怎么从它的输出里读出结果和花费。

本文件属于内核：单次预算由内核算好后传进来，适配只负责把它放进启动参数；读花费的
方法也在这里，SIA 改不了，所以 SIA 没法少报花费。规格 #1 把"怎么给任务、怎么读结果"
划给 SIA 可改部分，这里暂时只有"读结果和花费"这一条，等编排方案（任务单 #14）真正
需要读更多东西时再把那部分移出去。

适配：
- claude-code：真实的 Claude Code，参数由 kernel.launcher 写死，每次都带 --max-budget-usd；
- codex：真实的 Codex（#95，ADR-0017），参数同样由 kernel.launcher 写死；
- opencode：OpenCode（ADR-0030），用哪个程序、哪个模型写在内核配置的 "opencode" 里，现在只在 Linux 上能用；
- fake / fake-codex / fake-opencode：不花钱的假智能体（kernel/fake_agent.py），按内核配置里给每个角色写的行为运行，
  输出格式分别与 Claude Code、Codex、OpenCode 相同，所以读结果走的是同一段代码。

都由内核放进同一个沙箱里运行（kernel.launcher）。一次尝试的动手方和把关方可以来自不同的程序：
内核配置里按工位写每个角色用哪个程序（Team）。
"""

from __future__ import annotations

import dataclasses
import http.client
import json
import os
import re
import socket
import socketserver
import ssl
import stat
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler
from typing import Callable, Iterator, Protocol
from pathlib import Path
from urllib.parse import urlsplit

from kernel import filelock, launcher
from kernel.limits import ConfigError

FAKE_AGENT_SOURCE = Path(__file__).with_name("fake_agent.py")


@dataclass(frozen=True)
class CallOutcome:
    ok: bool
    # 结果行里的 total_cost_usd：整个会话到这次为止的累计花费（含子智能体），不是这一次的。
    # 续会话时 Claude Code 报的是累计数（tests/test_live_claude.py 第 4 项实测钉住）；这一次花了多少
    # 由 SessionLedger 算。None 表示没有结果行（例如被叫停、超时），花费不知道。
    session_total_usd: Decimal | None
    output: str
    session_id: str = ""  # 会话号，提问通道用它把回答交回同一会话（任务单 #14）
    model: str = ""       # 这次调用实际用到的模型（Claude Code 报告的 modelUsage，含子智能体的）
    usage: dict | None = None  # Codex 报的用量（输入、缓存、输出的词元数）；Claude Code 的不在这里
    # 套餐用量（#38，kernel/plan_usage.py）：这次调用的词元数（输入 / 缓存读入 / 缓存写入 / 输出 / 推理），
    # 以及调用前后的额度读数 {"before": ..., "after": ...}。由内核在调用后补上。
    tokens: dict | None = None
    quota: dict | None = None
    finish_reason: str = ""
    http_status: int | None = None
    upstream_error: bool = False


usd_arg = launcher.usd_arg


def parse_claude_json(stdout: str, exit_code: int) -> CallOutcome:
    """读 Claude Code `--output-format stream-json`（或 json）输出里最后一个 result 事件。
    没有 result 事件时，会话号取自开头的 init 事件（之后续这个会话时还能补记它的花费）。"""
    final, session = None, ""
    for line in stdout.splitlines():
        try:
            ev = json.loads(line, parse_float=Decimal)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "result":
            final = ev
        elif ev.get("type") == "system" and ev.get("subtype") == "init" and not session:
            session = str(ev.get("session_id") or "")
    if final is None:
        return CallOutcome(False, None, "智能体没有给出结果。", session)
    cost = final.get("total_cost_usd", 0)
    cost = cost if isinstance(cost, Decimal) else Decimal(str(cost or 0))
    ok = exit_code == 0 and not final.get("is_error", False)
    usage = final.get("modelUsage")
    model = ",".join(sorted(usage)) if isinstance(usage, dict) else ""
    return CallOutcome(ok, cost, str(final.get("result") or ""), str(final.get("session_id") or session), model)


@dataclass(frozen=True)
class Charge:
    cost_usd: Decimal  # 这一次调用记多少
    note: str = ""     # 拿不准时的大白话说明（按不会少记的方向处理了）；空串表示照算无疑


class SessionLedger:
    """一次尝试里每个会话最近一次报告的累计花费 {会话号: 美元字符串}（存在尝试状态里，只有内核写）。

    这一次调用的花费 = 这次结果行的累计数 − 同一会话上一次结果行的累计数；新会话就是结果行的数。
    拿不准时宁可多记：不知道这个会话之前记到多少、累计数反而变小，都按结果行的数整笔计入。
    没有结果行时花费不知道，只能先记 0；会话号知道的话，之后续这个会话时差额里会把它补上。"""

    def __init__(self, totals: dict[str, str]) -> None:
        self.totals = totals

    def charge(self, outcome: CallOutcome, resumed: str | None) -> Charge:
        total, sid = outcome.session_total_usd, outcome.session_id
        if total is None:
            return Charge(Decimal("0"), "这次调用没有给出结果行，花费不知道，暂记 0"
                          + ("；之后接着这个会话做时会在差额里补上。" if sid else "，可能少记。"))
        prev = self.totals.get(sid) if sid else None
        note = ""
        if resumed and sid != resumed:
            note = f"续接会话 {resumed[:8]} 时 Claude Code 开了新会话 {sid[:8] or '（无编号）'}，按新会话整笔计入。"
        elif resumed and prev is None:
            note = "不知道这个会话之前记到多少（旧记录，或上次没有结果行），按结果行的累计数整笔计入，可能多记。"
        if prev is None:
            cost = total
        elif total < Decimal(prev):
            cost = total
            note = f"会话累计数（{total}）比上一次（{prev}）还小，按这次报的数整笔计入，可能多记。"
        else:
            cost = total - Decimal(prev)
        if sid:
            self.totals[sid] = str(total)
        return Charge(cost, note)


def parse_codex_json(stdout: str, exit_code: int) -> CallOutcome:
    """读 `codex exec --json` 的事件流：thread.started 给会话号，最后一条 agent_message 是回答，
    turn.completed 带用量，turn.failed / error 表示失败。Codex 不按美元计，会话累计花费记 0
    （没开成会话的记"不知道"）。"""
    sid, answer, errors, usage, completed, failed = "", "", [], {}, False, False
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("type")
        if kind == "thread.started":
            sid = str(ev.get("thread_id") or "")
        elif kind == "item.completed" and isinstance(ev.get("item"), dict):
            if ev["item"].get("type") == "agent_message":
                answer = str(ev["item"].get("text") or "")
        elif kind == "turn.completed":
            completed = True
            for key, n in (ev.get("usage") or {}).items():
                if isinstance(n, int):
                    usage[key] = usage.get(key, 0) + n
        elif kind == "turn.failed":
            failed = True
            errors.append(str((ev.get("error") or {}).get("message") or ""))
        elif kind == "error":
            errors.append(str(ev.get("message") or ""))
    ok = exit_code == 0 and completed and not failed
    if not sid:
        return CallOutcome(False, None, errors[-1] if errors else "Codex 没有给出结果。", "", "", None)
    output = answer if ok else (errors[-1] if errors else answer or "Codex 没有给出结果。")
    return CallOutcome(ok, Decimal("0"), output, sid, "", usage or None)


def parse_opencode_json(stdout: str, exit_code: int) -> CallOutcome:
    """读 `opencode run --format json` 的输出：每行一条 {"type", "sessionID", "part"}。

    做成了要三样齐：退出码 0、没有 error、最后一个 step_finish 的 reason 是 stop。回答是那一步里的文字。
    词元是各步相加（只含主会话）。OpenCode 不按美元计，花费记 0。"""
    status, upstream = None, False
    sid, texts, answer, reason, errors, tokens = "", [], "", "", [], {}
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(ev, dict):
            continue
        if not sid and isinstance(ev.get("sessionID"), str):
            sid = ev["sessionID"]
        kind, part = ev.get("type"), ev.get("part") if isinstance(ev.get("part"), dict) else {}
        if kind == "step_start":
            texts, reason = [], "unfinished"
        elif kind == "text":
            texts.append(str(part.get("text") or ""))
        elif kind == "step_finish":
            answer, texts, reason = "".join(texts), [], str(part.get("reason") or "")
            for key, n in _opencode_tokens(part.get("tokens")).items():
                tokens[key] = tokens.get(key, 0) + n
        elif kind == "error":
            errors.append(_opencode_error(ev.get("error")))
            err = ev.get("error")
            data = err.get("data") if isinstance(err, dict) else None
            status, upstream = None, False
            if isinstance(data, dict) and type(data.get("statusCode")) is int:
                status = data["statusCode"]
                # Retain only the classification, never provider headers or bodies.
                body = data.get("responseBody")
                if status == 400 and isinstance(body, str) and len(body) < 65536:
                    try:
                        inner = json.loads(body)["error"]
                        upstream = (inner["type"] == "upstream_error" and inner["code"] == "bad_response_status_code")
                    except (KeyError, TypeError, ValueError, RecursionError):
                        pass
    ok = exit_code == 0 and not errors and reason == "stop"
    if errors:
        problem = errors[-1]
    elif reason in ("", "unfinished"):
        problem = "OpenCode 没有做完就停了（" + ("没有给出任何一步的结果" if not reason else "最后一步没有收尾") + "）。"
    elif reason != "stop":
        problem = f"OpenCode 没有做完（最后一步的收尾是 {reason[:40]}，不是 stop）。"
    else:
        problem = f"OpenCode 退出码是 {exit_code}。"
    if not sid:
        return CallOutcome(False, None, problem, tokens=tokens or None, http_status=status, upstream_error=upstream)
    return CallOutcome(ok, Decimal("0"), answer if ok else problem, sid, tokens=tokens or None,
                       finish_reason=reason if not errors and exit_code == 0 else "",
                       http_status=status, upstream_error=upstream)


def _opencode_tokens(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    cache = raw.get("cache") if isinstance(raw.get("cache"), dict) else {}
    found = {"input": raw.get("input"), "cache_read": cache.get("read"), "cache_write": cache.get("write"),
             "output": raw.get("output"), "reasoning": raw.get("reasoning")}
    return {key: int(n) for key, n in found.items() if isinstance(n, (int, float)) and not isinstance(n, bool)}


def _opencode_error(raw) -> str:
    if isinstance(raw, dict):
        data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
        raw = next((v for v in (data.get("message"), raw.get("message"), raw.get("name"))
                    if isinstance(v, str) and v.strip()), None)
    return str(raw or "OpenCode 报错了，没说原因。")


# 额度用完时两家的说法（只在调用失败时才看）。用完的程序记下来，新的尝试暂时改用另一家（#95）。
QUOTA_EXHAUSTED = re.compile(r"usage limit|hit your limit|limit reached|out of credits|quota", re.I)


def quota_exhausted(outcome: CallOutcome) -> bool:
    return not outcome.ok and bool(QUOTA_EXHAUSTED.search(outcome.output or ""))


# 登录或凭据出问题时两家的说法（只在调用失败时才看，#22）。这类失败不是这次 Run 做错了什么：
# 内核按叫停处理（可续做、不撤批准），并停下派新活，等登录修好。
LOGIN_FAILED = re.compile(
    r"Failed to authenticate|Not logged in|Please run /login|OAuth (?:access )?token|can't save to the Keychain"
    r"|setup-token|refresh token|token_revoked|authentication_error|invalid_grant|401 Unauthorized"
    r"|Please log ?in|not logged in|access token could not be refreshed", re.I)


def login_failed(outcome: CallOutcome) -> bool:
    return not outcome.ok and bool(LOGIN_FAILED.search(outcome.output or ""))


# 编排协议里只对 Claude Code 成立的写法，Codex 实例的提示里转换掉（#95 第 4 条）。
SKILL_PREFIX = "/mattpocock-skills:"
CODEX_PREAMBLE = (
    "（内核说明：你是 Codex。下面的说明原本也写给 Claude Code，有两处要按你的情况理解："
    "提到 Agent 工具、子智能体时，你没有这个工具，就自己把那几件事依次做完；"
    "提到用斜杠命令 /mattpocock-skills:<技能名> 启动技能时，意思是去读那个技能的说明文件，照着做。"
    f"技能说明都在 {launcher.PLUGIN_COPY / 'skills'} 下的 <分类>/<技能名>/SKILL.md，只读。）\n\n")


OPENCODE_PREAMBLE = (
    "（内核说明：你是 OpenCode。下面的说明原本也写给 Claude Code，有两处要按你的情况理解："
    "提到 Agent 工具、子智能体时，用你自己的 task 工具；"
    "提到用斜杠命令 /mattpocock-skills:<技能名> 启动技能时，意思是去读那个技能的说明文件，照着做。"
    f"技能说明都在 {launcher.PLUGIN_COPY / 'skills'} 下的 <分类>/<技能名>/SKILL.md，只读。）\n\n")


def codex_prompt(prompt: str, resumed: bool, preamble: str = CODEX_PREAMBLE) -> str:
    """把 `/mattpocock-skills:<技能> 参数` 换成"读这个技能的说明文件照做"；新会话前面加上内核说明。"""
    if prompt.startswith(SKILL_PREFIX):
        rest = prompt[len(SKILL_PREFIX):].split(None, 1)
        skill, args = (rest[0], rest[1] if len(rest) > 1 else "") if rest else ("", "")
        found = sorted(launcher.PLUGIN_COPY.glob(f"skills/*/{skill}/SKILL.md")) if skill else []
        if found:
            prompt = (f"请使用技能 {skill}：先完整读一遍 {found[0]}，照它做（它提到的其他文件在同一目录 "
                      f"{found[0].parent} 下）。\n技能的参数：{args}").rstrip()
    return prompt if resumed else preamble + prompt


def call_tokens(program: str, stdout: str, result: CallOutcome, gateway: "Gateway | None" = None) -> dict | None:
    """一次调用记进账的词元数。program 是实例状态的名字（INSTANCE_PROGRAM）。
    经内核转发的，以转发数的为准：子智能体花的也在内。"""
    if gateway is not None:
        return dict(gateway.tokens)
    from kernel import plan_usage
    if program == "claude-code":
        return plan_usage.claude_tokens(stdout)
    return result.tokens


class Adapter(Protocol):
    name: str

    def argv(self, inst: launcher.Instance, prompt: str, max_budget_usd: Decimal,
             resume: str | None = None) -> list[str]: ...

    def parse(self, stdout: str, exit_code: int) -> CallOutcome: ...


class ClaudeCodeAdapter:
    name = "claude-code"

    def argv(self, inst: launcher.Instance, prompt: str, max_budget_usd: Decimal,
             resume: str | None = None) -> list[str]:
        return launcher.claude_argv(inst, prompt, max_budget_usd, resume)

    def parse(self, stdout: str, exit_code: int) -> CallOutcome:
        return parse_claude_json(stdout, exit_code)


class FakeAdapter:
    """输出格式与 Claude Code 相同，所以读结果用同一个 parse_claude_json。"""
    name = "fake"

    def __init__(self, behaviors: dict) -> None:
        self.behaviors = behaviors

    def argv(self, inst: launcher.Instance, prompt: str, max_budget_usd: Decimal,
             resume: str | None = None) -> list[str]:
        # 沙箱里读不到仓库目录，所以把假智能体的源码直接作为 -c 参数交给 Python。
        return [sys.executable, "-I", "-c", FAKE_AGENT_SOURCE.read_text(),
                json.dumps(self.behaviors.get(inst.role, {})),
                "--role", inst.role, "--max-budget-usd", usd_arg(max_budget_usd), "-p", prompt,
                *(("--resume", resume) if resume else ())]

    def parse(self, stdout: str, exit_code: int) -> CallOutcome:
        return parse_claude_json(stdout, exit_code)


class CodexAdapter:
    name = "codex"

    def argv(self, inst: launcher.Instance, prompt: str, max_budget_usd: Decimal,
             resume: str | None = None) -> list[str]:
        return launcher.codex_argv(inst, codex_prompt(prompt, bool(resume)), resume)

    def parse(self, stdout: str, exit_code: int) -> CallOutcome:
        return parse_codex_json(stdout, exit_code)


class FakeCodexAdapter(FakeAdapter):
    """假 Codex：同一个假智能体，按 Codex 的格式输出；提示照样经过 Codex 的转换。"""
    name = "fake-codex"

    def argv(self, inst: launcher.Instance, prompt: str, max_budget_usd: Decimal,
             resume: str | None = None) -> list[str]:
        return [*super().argv(inst, codex_prompt(prompt, bool(resume)), max_budget_usd, resume),
                "--format", "codex"]

    def parse(self, stdout: str, exit_code: int) -> CallOutcome:
        return parse_codex_json(stdout, exit_code)


@dataclass(frozen=True)
class OpenCode:
    """内核配置的 "opencode"。"""
    binary: Path
    provider: str
    model: str
    base_url: str
    key_file: Path
    limits: dict            # {"per_call", "per_run", "per_day"}：词元
    api: str = "responses"  # 网关的哪种接口：responses 或 chat


# 沙箱里 OpenCode 连的地址：它自己那个沙箱里的端口，外面够不着。密钥是假的，真的不进沙箱。
OPENCODE_PORT = 8765
OPENCODE_URL = f"http://127.0.0.1:{OPENCODE_PORT}"
OPENCODE_KEY = "not-a-key"
OPENCODE_NPM = {"responses": "@ai-sdk/openai", "chat": "@ai-sdk/openai-compatible"}
# 最后两个：现场里的 opencode.json、.opencode/ 一律不读。把关方的审查副本是动手方写的，
# 里面放一个插件，就等于让动手方的代码跑进把关方的程序。
OPENCODE_OFF = ("AUTOUPDATE", "MODELS_FETCH", "LSP_DOWNLOAD", "DEFAULT_PLUGINS", "CLAUDE_CODE", "PROJECT_CONFIG")
# Linux 上一个启动参数最多 128 KB（内核写死的），提示是一个参数。
LONGEST_PROMPT = 120_000


def opencode_settings(raw) -> OpenCode:
    """读内核配置的 "opencode"；写得不对抛 ConfigError。文件在不在、读不读得到由开工前的 opencode_problem 看。"""
    if not isinstance(raw, dict):
        raise ConfigError("SIA 没有启动：席位里用到了 OpenCode，但内核配置里没有 \"opencode\" 这一节。要写："
                          "{\"binary\": \"/绝对路径\", \"provider\": \"名字\", \"model\": \"模型名\"}。")
    binary, provider, model, api = (raw.get("binary"), raw.get("provider"), raw.get("model"), raw.get("api", "responses"))
    if not isinstance(binary, str) or not Path(binary).is_absolute():
        raise ConfigError("SIA 没有启动：内核配置 opencode.binary 要写 OpenCode 程序的绝对路径。")
    if not isinstance(provider, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", provider):
        raise ConfigError("SIA 没有启动：内核配置 opencode.provider 要写一个名字（小写字母、数字和连字符）。")
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][\w.:/@+-]{0,199}", model):
        raise ConfigError("SIA 没有启动：内核配置 opencode.model 要写模型名。")
    _base_url(raw.get("base_url"))
    if not isinstance(raw.get("key_file"), str) or not Path(raw["key_file"]).is_absolute():
        raise ConfigError("SIA 没有启动：内核配置 opencode.key_file 要写放模型密钥的文件的绝对路径。")
    caps = raw.get("limits") if isinstance(raw.get("limits"), dict) else {}
    for key in CAPS:
        n = caps.get(key)
        if key in caps and n is None:
            continue
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            raise ConfigError(f"SIA 没有启动：内核配置 opencode.limits 要写明{'、'.join(CAPS.values())}的词元上限"
                              f"（{'、'.join(CAPS)}，各项填写正整数或 null 表示不限）。")
    if api not in OPENCODE_NPM:
        raise ConfigError("SIA 没有启动：内核配置 opencode.api 只能是 \"responses\" 或 \"chat\"。")
    return OpenCode(Path(binary), provider, model, raw["base_url"], Path(raw["key_file"]),
                    {key: caps[key] for key in CAPS}, api)


def _base_url(value):
    """网关地址拆开；不是规整的 https 地址就抛 ConfigError。"""
    try:
        u = urlsplit(value) if isinstance(value, str) else None
        good = u and u.scheme == "https" and u.hostname and (u.port or 1) and not (u.username or u.password or u.query or u.fragment)
    except ValueError:
        good = False
    if not good:
        raise ConfigError("SIA 没有启动：内核配置 opencode.base_url 要写网关的地址，https:// 开头。")
    return u


def opencode_problem(settings: OpenCode, read: tuple[Path, ...], sia_home: Path) -> str:
    """开工前看：程序在不在、沙箱里看不看得见；密钥文件反过来，必须看不见。"""
    if launcher.SYSTEM != "linux":
        return "OpenCode 现在只能在 Linux 上用"
    if not settings.binary.is_file():
        return f"找不到 OpenCode 程序 {settings.binary}"
    real = Path(os.path.realpath(settings.binary))
    seen = [*(Path(x) for x in launcher.LINUX_SYSTEM), *read]
    if not all(any(x == p or x in p.parents for x in seen) for p in (settings.binary, real)):
        return f"OpenCode 程序 {settings.binary} 在沙箱里看不见：请把它所在的目录写进内核配置的 sandbox_read"
    key = settings.key_file
    visible = [*seen, *launcher.python_roots(), launcher.PLUGIN_COPY]
    in_home = sia_home in key.parents and sia_home / "kernel" not in key.parents
    if os.path.realpath(key) != str(key) or in_home or any(x == key or x in key.parents for x in visible):
        return (f"模型密钥文件 {key} 放的地方不对：不能经过符号链接，也不能在智能体读得到的目录里"
                "（SIA 主目录里只能放在 kernel/ 下面）")
    try:
        read_key(key)
    except ConfigError as e:
        return str(e).rstrip("。")
    return ""


def opencode_config(settings: OpenCode) -> str:
    """交给 OpenCode 的配置（环境变量 OPENCODE_CONFIG_CONTENT）。权限全许：边界是沙箱，不是它自己的询问。"""
    name = f"{settings.provider}/{settings.model}"
    return json.dumps({
        "model": name, "small_model": name, "share": "disabled", "autoupdate": False,
        "provider": {settings.provider: {
            "npm": OPENCODE_NPM[settings.api], "name": settings.provider,
            "options": {"baseURL": OPENCODE_URL, "apiKey": OPENCODE_KEY},
            "models": {settings.model: {"name": settings.model}}}},
        "permission": {"*": "allow", "webfetch": "deny", "websearch": "deny"},
    }, sort_keys=True)


class OpenCodeAdapter:
    name = "opencode"

    def __init__(self, settings: OpenCode) -> None:
        self.settings = settings

    def argv(self, inst: launcher.Instance, prompt: str, max_budget_usd: Decimal,
             resume: str | None = None) -> list[str]:
        prompt = codex_prompt(prompt, bool(resume), OPENCODE_PREAMBLE)
        if len(prompt.encode()) > LONGEST_PROMPT:
            raise ConfigError(f"给 OpenCode 的提示太长了（{len(prompt.encode())} 字节，最多 {LONGEST_PROMPT}），没有启动。")
        s = self.settings
        return [sys.executable, "-I", "-c", GATEWAY_BOOT, str(inst.state_dir / GATEWAY_SOCKET), str(OPENCODE_PORT),
                "/usr/bin/env", f"OPENCODE_CONFIG_CONTENT={opencode_config(s)}",
                *(f"OPENCODE_DISABLE_{x}=true" for x in OPENCODE_OFF),
                str(s.binary), "run", "--format", "json", "--model", f"{s.provider}/{s.model}",
                *(("--session", launcher.checked_session_id(resume)) if resume else ()), prompt]

    def parse(self, stdout: str, exit_code: int) -> CallOutcome:
        return dataclasses.replace(parse_opencode_json(stdout, exit_code), model=self.settings.model)


# ====================================================================== 模型转发（ADR-0030）
#
# 沙箱里没有网络，也没有模型密钥。每次调用前内核在这个实例的状态目录里放一个本地套接字；沙箱里的 OpenCode
# 连自己沙箱里的一个端口，GATEWAY_BOOT 把它接到套接字上；内核换上真密钥、转给网关，顺手数词元，到顶就不转了。

GATEWAY_SOCKET = "model.sock"
# 在沙箱里跑：监听端口、接到套接字，再起后面的命令；命令退出就退出，退出码原样带出。
GATEWAY_BOOT = """
import os, socket, subprocess, sys, threading
path, port, command = sys.argv[1], int(sys.argv[2]), sys.argv[3:]

def copy(a, b):
    try:
        while data := a.recv(65536):
            b.sendall(data)
    except OSError:
        pass
    try:
        b.shutdown(socket.SHUT_WR)
    except OSError:
        pass

def serve(client):
    with client, socket.socket(socket.AF_UNIX) as up:
        try:
            up.connect(path)
        except OSError:
            return
        back = threading.Thread(target=copy, args=(up, client), daemon=True)
        back.start()
        copy(client, up)
        back.join()

def listen(server):
    while True:
        threading.Thread(target=serve, args=(server.accept()[0],), daemon=True).start()

server = socket.create_server(("127.0.0.1", port))
threading.Thread(target=listen, args=(server,), daemon=True).start()
code = subprocess.Popen(command, stdin=subprocess.DEVNULL).wait()
sys.stdout.flush()
os._exit(code if code >= 0 else 128 - code)
"""
PATHS = ("/responses", "/chat/completions")
CAPS = {"per_call": "每次调用", "per_run": "每次 Run", "per_day": "每天"}
MAX_HEADERS = 32 * 1024
MAX_BODY = 64 * 1024 * 1024
UPSTREAM_TIMEOUT_SECONDS = 600
STOP_WAIT_SECONDS = 5
AFTER_CAP_SECONDS = 5  # 到顶以后留给程序自己收尾的时间；OpenCode 遇到 429 会一直重试，不能等它
KEEP_RUNS = 300


def read_key(path: Path) -> str:
    """读模型密钥。任何报错都不带内容。"""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        raise ConfigError(f"模型密钥文件 {path} 打不开（{e.strerror}）。") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
            raise ConfigError(f"模型密钥文件 {path} 要是你自己的普通文件，权限是 600。")
        raw = os.read(fd, 8192).strip()
    finally:
        os.close(fd)
    if not re.fullmatch(rb"[!-~]{8,4096}", raw):
        raise ConfigError(f"模型密钥文件 {path} 里的东西不像一个密钥（要一行、没有空格）。")
    return raw.decode("ascii")


class TokenLedger:
    """OpenCode 花的词元：今天一共、每次 Run 各多少。记在内核存储里，Kernel 重启不归零，换一天（本机日期）今天的归零。"""

    def __init__(self, kernel_dir: Path) -> None:
        self.file = Path(kernel_dir) / "state" / "tokens.json"

    def _load(self) -> dict:
        today = time.strftime("%Y-%m-%d")
        try:
            data = json.loads(self.file.read_text())
            kept = {"day": data["day"], "used": int(data["used"]), "runs": {str(k): int(v) for k, v in data["runs"].items()}}
        except FileNotFoundError:
            kept = {"day": today, "used": 0, "runs": {}}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise ConfigError(f"词元的记录 {self.file} 坏了：不知道今天用了多少，OpenCode 先不跑。"
                              "请把它修好，或删掉重新数。") from None
        return kept if kept["day"] == today else {**kept, "day": today, "used": 0}

    def used(self, run: str) -> tuple[int, int]:
        """（这次 Run 用了多少, 今天用了多少）。"""
        data = self._load()
        return data["runs"].get(run, 0), data["used"]

    def add(self, run: str, n: int) -> None:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        with filelock.hold(self.file.with_suffix(".lock")):
            data = self._load()
            data["used"] += n
            total = data["runs"].pop(run, 0) + n
            data["runs"] = dict([*data["runs"].items(), (run, total)][-KEEP_RUNS:])
            filelock.replace_text(self.file, json.dumps(data))


def token_gate(settings: OpenCode, kernel_dir: Path, run: str) -> tuple[str, str]:
    """到了每次 Run、每天的词元上限没有：返回（是哪个, 大白话），没到是空的。"""
    of_run, today = TokenLedger(kernel_dir).used(run)
    if settings.limits["per_day"] is not None and today >= settings.limits["per_day"]:
        return "per_day", _cap_text(settings, "per_day", today)
    if settings.limits["per_run"] is not None and of_run >= settings.limits["per_run"]:
        return "per_run", _cap_text(settings, "per_run", of_run)
    return "", ""


def _cap_text(settings: OpenCode, cap: str, used: int) -> str:
    return (f"OpenCode 用了 {used} 词元，到了{CAPS[cap]}的上限（内核配置 opencode.limits.{cap}，"
            f"现在是 {settings.limits[cap]}）。")


def token_status(kernel_dir: Path, raw: dict) -> str:
    """`sia status` 里的一行。内核配置里没有 opencode 就是空串。"""
    if not isinstance(raw, dict) or not isinstance(raw.get("opencode"), dict):
        return ""
    try:
        settings, (_, today) = opencode_settings(raw["opencode"]), TokenLedger(kernel_dir).used("")
    except ConfigError as e:
        return str(e)
    cap = settings.limits["per_day"]
    if cap is None:
        return f"OpenCode 今天用了 {today} 词元（每日词元不限）。"
    return f"OpenCode 今天用了 {today} 词元（每天的上限 {cap}）" + ("，到顶了，明天接着。" if today >= cap else "。")


def tomorrow() -> float:
    """本机的下一个零点。"""
    day = datetime.now().astimezone().date() + timedelta(days=1)
    return datetime(day.year, day.month, day.day).timestamp()


def usage_of(data) -> dict | None:
    """网关一条响应（或流里的一条）报的用量，换成内核的记法；没有就是 None。"""
    if not isinstance(data, dict):
        return None
    inner = data.get("response") if isinstance(data.get("response"), dict) else {}
    u = data.get("usage") or inner.get("usage")
    if not isinstance(u, dict):
        return None

    def num(where, *names) -> int:
        found = [where.get(x) for x in names] if isinstance(where, dict) else []
        return max([x for x in found if isinstance(x, int) and not isinstance(x, bool) and x > 0], default=0)
    total_in, out = num(u, "input_tokens", "prompt_tokens"), num(u, "output_tokens", "completion_tokens")
    out = max(out, num(u, "total_tokens") - total_in)
    if not total_in and not out:
        return None
    cached = min(total_in, max(num(u.get(x), "cached_tokens") for x in ("input_tokens_details", "prompt_tokens_details")))
    reasoning = max(num(u.get(x), "reasoning_tokens") for x in ("output_tokens_details", "completion_tokens_details"))
    return {"input": total_in - cached, "cache_read": cached, "cache_write": 0, "output": out, "reasoning": reasoning}


def spent(t: dict) -> int:
    """一份用量一共多少词元（推理的已经在输出里）。"""
    return t["input"] + t["cache_read"] + t["cache_write"] + t["output"]


class _UsageReader:
    """边过边找响应里的用量；流式的按行找，别的收齐了再看。找到几份取最大的。"""

    def __init__(self, stream: bool) -> None:
        self.stream, self.rest, self.best, self.size = stream, b"", None, 0

    def feed(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if self.rest is None:
            return
        self.rest += chunk
        if self.stream:
            *lines, self.rest = self.rest.split(b"\n")
            for line in lines:
                self._line(line)
        if len(self.rest) > MAX_BODY:
            self.rest = None  # 太大了，不再看，按大小估

    def end(self) -> dict | None:
        if self.rest:
            self._line(self.rest) if self.stream else self._take(self.rest)
        return self.best

    def _line(self, line: bytes) -> None:
        if line.startswith(b"data:") and b'"usage"' in line:
            self._take(line[5:])

    def _take(self, text: bytes) -> None:
        try:
            found = usage_of(json.loads(text))
        except (ValueError, RecursionError):
            return
        if found and (self.best is None or spent(found) > spent(self.best)):
            self.best = found


class _Scrub:
    """把流过的字节里的密钥换掉；密钥被切在两块中间也认得出。"""

    def __init__(self, key: str) -> None:
        self.key, self.rest = key.encode(), b""

    def feed(self, chunk: bytes) -> bytes:
        data = (self.rest + chunk).replace(self.key, b"[key]")
        n = next((n for n in range(min(len(data), len(self.key) - 1), 0, -1) if self.key.startswith(data[-n:])), 0)
        self.rest = data[len(data) - n:]
        return data[:len(data) - n]


@dataclass
class Reply:
    status: int
    kind: str                  # Content-Type
    chunks: Iterator[bytes]
    done: Callable[[], None]   # 不管有没有发完，最后都要叫一次：词元在这里记账


def _refusal(status: int, text: str) -> Reply:
    body = json.dumps({"error": {"message": text, "type": "sia"}}, ensure_ascii=False).encode()
    return Reply(status, "application/json", iter([body]), lambda: None)


# 往上游发：（路径, 请求头, 请求体）→（状态, 响应头, 一块块的响应体）
Send = Callable[[str, dict, bytes], "tuple[int, dict, Iterator[bytes]]"]


class Gateway:
    """一次调用的模型转发。handle 不碰套接字：给一条请求和一个往上游发的函数，返回响应。"""

    def __init__(self, settings: OpenCode, kernel_dir: Path, run: str, money=None) -> None:
        self.settings, self.kernel_dir, self.run = settings, kernel_dir, run
        self.key = read_key(settings.key_file)
        self.ledger = TokenLedger(kernel_dir)
        self.ledger.used(run)  # 记录坏了在起程序之前就说
        self.tokens = {"input": 0, "cache_read": 0, "cache_write": 0, "output": 0, "reasoning": 0}
        self.hit, self.hit_text, self.hit_at = "", "", 0.0
        self.closed, self.server = False, None
        self._lock, self._idle = threading.Lock(), threading.Condition()
        self._busy, self._conns = 0, set()
        self.money = money

    # ---- 一条请求

    def handle(self, method: str, target: str, body: bytes, send: Send) -> Reply:
        """实例发来的请求头一个也不往上带（包括 Authorization）。"""
        if method != "POST" or target not in PATHS:
            return _refusal(403, "SIA 只转发 POST /responses 和 POST /chat/completions")
        if self._over():
            return _refusal(429, self.hit_text)
        reservation = None
        if self.money is not None:
            try:
                if json.loads(body).get("model") != self.settings.model:
                    raise ConfigError("实验预算只适用于登记的模型，拒绝切换模型计费")
                reservation, body = self.money.reserve(body, self.settings.api)
            except (ConfigError, ValueError, AttributeError) as e:
                self._mark("money", str(e))
                return _refusal(429, str(e))
        headers = {"Authorization": f"Bearer {self.key}", "Content-Type": "application/json", "Accept": "*/*",
                   "Accept-Encoding": "identity", "User-Agent": "sia"}
        try:
            status, got, chunks = send(target, headers, body)
        except Exception as e:  # noqa: BLE001 —— 只说是哪一种，不带原话
            if reservation is not None:
                self.money.settle(reservation)
            if not isinstance(e, (ConnectionRefusedError, socket.gaierror, ssl.SSLCertVerificationError)):
                self._charge(_estimate(len(body), 0))  # 已经发出去了，可能算了钱：宁可多算
            return _refusal(502, f"连不上模型网关（{type(e).__name__}）")
        got = {k.lower(): v for k, v in got.items()}
        if 300 <= status < 400 or got.get("content-encoding", "identity").lower() != "identity":
            if reservation is not None:
                self.money.settle(reservation)
            return _refusal(502, "模型网关的答复 SIA 不转（转去了别处，或者压缩过）")
        kind = got.get("content-type", "application/json").replace(self.key, "[key]")
        reader, scrub = _UsageReader("event-stream" in kind), _Scrub(self.key)

        completed = []
        def relay() -> Iterator[bytes]:
            for chunk in chunks:
                reader.feed(chunk)
                yield scrub.feed(chunk)
            yield scrub.rest
            completed.append(True)

        charged: list[int] = []

        def done() -> None:
            if charged:
                return
            charged.append(1)
            if reservation is not None:
                self.money.settle(reservation, reader.end() if completed else None,
                                  rejected=status in (400, 401, 403, 404, 413, 422, 429))
            if status >= 300:  # 网关没答应的不算
                return
            self._charge(reader.end() or _estimate(len(body), reader.size))
        return Reply(status, re.sub(r"[^ -~]", "", kind)[:200], relay(), done)

    def _over(self) -> bool:
        with self._lock:
            if self.hit:
                return True
            limits = self.settings.limits
            try:
                of_run, today = self.ledger.used(self.run)
            except ConfigError as e:
                self._mark("per_day", str(e))
                return True
            for cap, used in (("per_day", today), ("per_run", of_run), ("per_call", spent(self.tokens))):
                if limits[cap] is not None and used >= limits[cap]:
                    self._mark(cap, _cap_text(self.settings, cap, used))
                    return True
        return False

    def _mark(self, cap: str, text: str) -> None:
        self.hit, self.hit_text, self.hit_at = cap, text, time.monotonic()

    def _charge(self, t: dict) -> None:
        with self._lock:
            for key, n in t.items():
                self.tokens[key] += n
            try:
                self.ledger.add(self.run, spent(t))
            except (ConfigError, OSError) as e:
                self._mark("per_day", f"记不下用了多少词元（{e}）")

    def cut(self) -> bool:
        """到顶有一会儿了，该结束这次调用了。"""
        return bool(self.hit) and time.monotonic() - self.hit_at >= AFTER_CAP_SECONDS

    # ---- 套接字这一头

    def start(self, path: Path) -> None:
        if len(str(path).encode()) > 100:
            raise ConfigError(f"模型转发起不来：{path} 这个路径太长（最多 100 字节），请把 SIA 主目录放浅一点。")
        self.server = _GatewayServer(str(path), _GatewayRequest)
        os.chmod(path, 0o600)
        self.server.gateway = self
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def stop(self) -> None:
        """停止转发，等正在转的记完账。"""
        self.closed = True
        if self.server is None:
            return
        self.server.shutdown()
        self.server.server_close()
        for conn in list(self._conns):
            try:
                conn.sock.shutdown(socket.SHUT_RDWR)
            except (OSError, AttributeError):
                pass
        with self._idle:
            self._idle.wait_for(lambda: self._busy == 0, STOP_WAIT_SECONDS)

    def upstream(self, path: str, headers: dict, body: bytes) -> tuple[int, dict, Iterator[bytes]]:
        """连真网关：HTTPS，校验证书，不跟重定向，不看代理设置。"""
        u = _base_url(self.settings.base_url)
        conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=UPSTREAM_TIMEOUT_SECONDS,
                                           context=ssl.create_default_context())
        self._conns.add(conn)
        try:
            if self.closed:
                raise OSError("closed")
            conn.request("POST", u.path.rstrip("/") + path, body, headers)
            r = conn.getresponse()
        except BaseException:
            self._conns.discard(conn)
            conn.close()
            raise

        def chunks() -> Iterator[bytes]:
            try:
                while data := r.read1(65536):
                    yield data
            finally:
                self._conns.discard(conn)
                conn.close()
        return r.status, dict(r.getheaders()), chunks()

    def serving(self, n: int) -> None:
        with self._idle:
            self._busy += n
            self._idle.notify_all()


def _estimate(asked: int, answered: int) -> dict:
    """没报用量的：按字节数除以 3 估，宁可多算。"""
    return {"input": -(-asked // 3), "cache_read": 0, "cache_write": 0, "output": -(-answered // 3), "reasoning": 0}


class _GatewayServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 64
    gateway: Gateway

    def handle_error(self, request, client_address) -> None:  # 不往内核的输出里写调用栈
        pass


class _GatewayRequest(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = UPSTREAM_TIMEOUT_SECONDS

    def log_message(self, *args) -> None:
        pass

    def _go(self) -> None:
        self.close_connection = True
        gw = self.server.gateway
        gw.serving(1)
        try:
            reply = self._answer(gw)
            try:
                self.send_response_only(reply.status)
                self.send_header("Content-Type", reply.kind)
                self.send_header("Connection", "close")
                self.end_headers()
                for chunk in reply.chunks:
                    self.wfile.write(chunk)
            finally:
                reply.done()
        except (OSError, http.client.HTTPException):
            pass
        finally:
            gw.serving(-1)

    def _answer(self, gw: Gateway) -> Reply:
        if sum(len(k) + len(v) for k, v in self.headers.items()) > MAX_HEADERS:
            return _refusal(431, "请求头太大")
        length = self.headers.get("Content-Length", "0" if self.command != "POST" else "")
        if "Transfer-Encoding" in self.headers or not re.fullmatch(r"[0-9]{1,9}", length):
            return _refusal(411, "请求要写明 Content-Length")
        if int(length) > MAX_BODY:
            return _refusal(413, "请求太大")
        body = self.rfile.read(int(length))
        if len(body) != int(length):
            raise OSError("short")
        return gw.handle(self.command, self.path, body, gw.upstream)

    do_POST = do_GET = do_HEAD = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _go


class FakeOpenCodeAdapter(FakeAdapter):
    """假 OpenCode：同一个假智能体，按 OpenCode 的格式输出。"""
    name = "fake-opencode"

    def argv(self, inst: launcher.Instance, prompt: str, max_budget_usd: Decimal,
             resume: str | None = None) -> list[str]:
        return [*super().argv(inst, codex_prompt(prompt, bool(resume), OPENCODE_PREAMBLE), max_budget_usd, resume),
                "--format", "opencode"]

    def parse(self, stdout: str, exit_code: int) -> CallOutcome:
        return parse_opencode_json(stdout, exit_code)


# 每种程序用哪个实例状态（沙箱规则、CODEX_HOME）：假 Codex 和真 Codex 一样。
INSTANCE_PROGRAM = {"claude-code": "claude-code", "fake": "claude-code", "codex": "codex", "fake-codex": "codex",
                    "opencode": "opencode", "fake-opencode": "opencode"}
# 额度用完时互相替补的另一家。OpenCode 没有替补。
OTHER = {"claude-code": "codex", "codex": "claude-code", "fake": "fake-codex", "fake-codex": "fake"}
ROLES = ("implementer", "reviewer")


class Team:
    """按工位给每个角色配智能体程序（#95）。

    内核配置 agent 的写法：
    - 旧写法 {"adapter": "claude-code"}（或 "codex"、测试用的 "fake"）：所有工位、所有角色都用这一个；
    - {"slots": [{"implementer": "claude-code", "reviewer": "codex"}, ...]}：第几个工位用哪一对，
      工位比并行数少时循环使用；某个工位再写 "agency": "<项目名>" 就只给那个项目用（kernel/seats.py，ADR-0027）；测试用的假程序在这里写 "fake" / "fake-codex"，行为写在 "behaviors"。
    一次尝试开始时定下它的工位和这一对程序（记在尝试状态的 slot、programs 里），续做时照旧。"""

    def __init__(self, slots: list[dict], adapters: dict[str, Adapter]) -> None:
        self.slots, self.adapters = slots, adapters

    @classmethod
    def single(cls, adapter: Adapter) -> "Team":
        """所有角色都用这一个适配（直接拿适配调用内核的地方，例如测试）。"""
        return cls([{r: adapter.name for r in ROLES}], {adapter.name: adapter})

    @property
    def name(self) -> str:
        return "+".join(sorted(self.adapters))

    @property
    def programs(self) -> set[str]:
        return set(self.adapters)

    # ---- 席位分给谁（kernel/seats.py）：一个工位都没写 agency 时用不到

    @property
    def assigned(self) -> bool:
        return any("agency" in s for s in self.slots)

    @property
    def agencies(self) -> list[str]:
        """分到了席位的 Agency，SIA 在前。"""
        from kernel import seats
        return sorted({s.get("agency", seats.SIA) for s in self.slots}, key=lambda x: (x != seats.SIA, x))

    def slots_of(self, agency: str) -> list[int]:
        """这个 Agency 用哪几个工位；一个都没分到就用公用池。"""
        from kernel import seats
        mine = [i for i, s in enumerate(self.slots) if s.get("agency", seats.SIA) == agency]
        return mine or [i for i, s in enumerate(self.slots) if s.get("agency", seats.SIA) == seats.SIA]

    def programs_at(self, i: int) -> dict[str, str]:
        return {r: self.slots[i % len(self.slots)][r] for r in ROLES}

    def assign(self, a: dict, busy: set[int], exhausted: set[str]) -> list[str]:
        """给新尝试定工位和程序：取第一个没被正在进行的尝试占着、程序也没被派活闸挡着（exhausted，ADR-0021）的工位。
        空工位全被挡着（只有一个工位、或派活进程之外开工的）：取第一个空工位，被挡的那一家换成另一家
        （另一家也被挡就照旧，调用时会停下）。返回替换说明（大白话），没有替换是空表。"""
        free = [i for i in range(len(busy) + len(self.slots) + 1) if i not in busy]
        if self.assigned:  # 派活进程没替它定席位的（例如 `sia run`）：也只坐自己 Agency 的；都有人就照旧
            from kernel import seats
            free = [i for i in self.slots_of(seats.agency_of(a)) if i not in busy] or free
        open_ = [i for i in free if not any(self.slots[i % len(self.slots)][r] in exhausted for r in ROLES)]
        index = (open_ or free)[0]
        pair = self.programs_at(index)
        notes = []
        for role in ROLES:
            program = pair[role]
            other = OTHER.get(program)
            if program in exhausted and other in self.adapters and other not in exhausted:
                pair[role] = other
                notes.append(f"{_plain_role(role)}本来用 {plain(program)}，它暂停派活了，这次改用 {plain(other)}")
        a.update(slot=index, programs=pair)
        return notes

    def adapter_for(self, a: dict, role: str) -> Adapter:
        program = (a.get("programs") or {}).get(role) or self.slots[0][role]  # 旧尝试没有 programs
        if program not in self.adapters:
            raise ConfigError(f"这次尝试的{_plain_role(role)}用的是 {plain(program)}，但内核配置里已经没有它了。"
                              "请把它加回 agent 配置，或放弃这次尝试。")
        return self.adapters[program]


PLAIN = {"claude-code": "Claude Code", "codex": "Codex", "fake": "假 Claude", "fake-codex": "假 Codex",
         "opencode": "OpenCode", "fake-opencode": "假 OpenCode"}


def plain(program: str) -> str:
    return PLAIN.get(program, program)


def _plain_role(role: str) -> str:
    return "动手方" if role == "implementer" else "把关方"


def _adapter(kind, behaviors: dict, opencode=None) -> Adapter:
    if kind == "claude-code":
        return ClaudeCodeAdapter()
    if kind == "codex":
        return CodexAdapter()
    if kind == "fake":
        return FakeAdapter(behaviors)
    if kind == "fake-codex":
        return FakeCodexAdapter(behaviors)
    if kind == "opencode":
        return OpenCodeAdapter(opencode_settings(opencode))
    if kind == "fake-opencode":
        return FakeOpenCodeAdapter(behaviors)
    raise ConfigError(f"SIA 没有启动：内核配置里的智能体适配（程序）{kind!r} 不认识"
                      "（只能是 \"claude-code\"、\"codex\"、\"opencode\"，测试用 \"fake\"、\"fake-codex\"、\"fake-opencode\"）。")


def from_config(agent) -> Team:
    if not isinstance(agent, dict):
        agent = {}
    behaviors = agent.get("behaviors") or {}
    if "slots" in agent:
        slots = agent["slots"]
        if not isinstance(slots, list) or not slots or not all(
                isinstance(x, dict) and all(isinstance(x.get(r), str) for r in ROLES)
                and ("agency" not in x or (isinstance(x["agency"], str) and x["agency"])) for x in slots):
            raise ConfigError("SIA 没有启动：内核配置 agent.slots 要写成一串工位，每个工位写明两个角色各用哪个程序，"
                              "例如 [{\"implementer\": \"claude-code\", \"reviewer\": \"codex\"}]。")
    else:
        kind = agent.get("adapter")
        slots = [{r: kind for r in ROLES}]
    adapters = {}
    for slot in slots:
        for role in ROLES:
            if slot[role] not in adapters:
                adapters[slot[role]] = _adapter(slot[role], behaviors, agent.get("opencode"))
    return Team(slots, adapters)
