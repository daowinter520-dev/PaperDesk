"""看护程序的判断（ADR-0023 第 6 条）。纯函数：不读文件、不动进程，那些在 __main__.py。

看护程序不属于任何一份 Kernel：只用 Python 标准库，不导入 kernel。它装在 <主目录>/kernel/guard/，
由系统的定时任务每分钟运行一次 `tick`，只由人或 SIA 之外的会话安装和更新。

它管四件事：
- 试用期：当前那份 Kernel 换了，新的那份进入试用期；
- “最近一份过了试用期的”（good）：自动回退只回它，不回“上一份”；
- 试用期里基础设施出事（换过去派活进程没起来、心跳断了）：回到 good、重启派活、告诉人。
  头几次 Run 全失败只告诉人、不退回：Run 做没做成实例说了算，不能让它借看护程序退掉新 Kernel；
- 没有记录时（第一次运行、状态文件丢了或坏了）不把正在运行的那份认作 good：它也要过试用期，这期间出事只告警；
- 不经任何 Kernel 代码的停机：按进程号直接结束这个主目录的派活、总控和智能体。
"""

from __future__ import annotations

import re
from datetime import datetime

DEFAULTS = {
    "grace_seconds": 180,            # 派活进程换成新 Kernel 之后，多久没起来算出事
    "heartbeat_stale_seconds": 600,  # 心跳多久没更新算出事（有心跳文件才看）
    "fail_runs": 3,                  # 试用期里头几次结束的 Run 全失败、一次没成：告警（不退回）
    "pass_runs": 5,                  # 成功这么多次 Run，过试用期
    "pass_seconds": 24 * 3600,       # 或者过了这么久、且至少成功过一次
    "max_tick_gap_seconds": 300,     # 看护自己两次检查隔了这么久（机器睡了、重启了）：这一次不判“出事”
}

ENDED_OK, ENDED_BAD = "succeeded", "failed"


def new_state() -> dict:
    return {"seen": None, "good": None, "probation": None, "tripped": None, "last_tick": None, "stopped_alerted": False}


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def well_formed(state) -> bool:
    """状态文件里读出来的东西像不像一份状态。不像的（手改坏了、写了一半、别的程序写的）薄壳按“读不懂”处理：
    挪开、告警、从头按试用期看——不能让它每分钟崩一次而没人知道。"""
    if not isinstance(state, dict):
        return False
    name = lambda v: v is None or isinstance(v, str)  # noqa: E731
    if not (name(state.get("seen")) and name(state.get("good"))):
        return False
    if not (state.get("last_tick") is None or _number(state["last_tick"])):
        return False
    if not (state.get("tripped") is None or isinstance(state["tripped"], dict)):
        return False
    p = state.get("probation")
    if p is None:
        return True
    return (isinstance(p, dict) and isinstance(p.get("kernel"), str) and name(p.get("fallback"))
            and _number(p.get("since")) and isinstance(p.get("after"), int) and not isinstance(p.get("after"), bool))


def _log(text: str) -> dict:
    return {"do": "log", "text": text}


def tick(state: dict, obs: dict, now: float, cfg: dict = DEFAULTS) -> tuple[dict, list[dict]]:
    """看一眼。返回（新的状态, 要做的事）。要做的事按顺序做：
    log / rollback（from、to、why）/ restart_dispatcher（kernel）/ alert（text）。

    obs：current（当前那份 Kernel 的编号，没用 Kernel 存储时是 None）、stored（存储里有哪些）、
    dispatcher_alive、reexec_pending_age（派活进程换成当前这份之后还没报到，过了几秒；否则 None）、
    heartbeat_age（心跳文件多久没更新；没有心跳文件是 None）、runs（number、kernel、status、phase）。"""
    state = {**new_state(), **state}
    gap = now - state["last_tick"] if isinstance(state.get("last_tick"), (int, float)) else None
    state["last_tick"] = now
    slept = gap is not None and gap > cfg["max_tick_gap_seconds"]
    current = obs.get("current")
    if not current:
        return state, []
    if obs.get("stopped"):
        # 人用硬停机停了一切。有“已停”标记的时候什么都不判、什么都不启动。标记只有人的命令能撤
        # （guard resume），看护自己不撤；派活又跑起来了就提醒一次：现在没有人在看护。
        if state.get("probation"):
            state["probation"] = {**state["probation"], "stale_ticks": 0}
        if obs["dispatcher_alive"] and not state.get("stopped_alerted"):
            state["stopped_alerted"] = True
            return state, [{"do": "alert", "text": (
                "派活进程又在跑了，但紧急停止留下的“已停”标记还在：看护程序现在什么都不看、出事也不会退回。"
                "确认要恢复看护，请人运行 `python3 <主目录>/kernel/guard resume --home <主目录>`。")}]
        return state, []
    state["stopped_alerted"] = False
    actions: list[dict] = []
    last_number = max((r["number"] for r in obs["runs"]), default=0)
    if state["good"] is None and state["probation"] is None:
        # 没有记录（第一次运行，或状态文件丢了、坏了）：不默默把正在运行的认作好的。让它也过试用期；
        # 这期间没有可回去的那一份，出事只告警。
        state.update(seen=current, probation={"kernel": current, "fallback": None, "since": now, "after": last_number})
        return state, [{"do": "alert", "text": (
            f"看护程序没有记下过“最近一份好的”Kernel（第一次运行，或者它的状态文件丢了、坏了）。正在运行的 {current} "
            f"先按试用期看：成功 {cfg['pass_runs']} 次 Run 之后才记成好的。在那之前它出事只会告警，没有可以自动回去的那一份。")}]
    if current != state["seen"]:
        state["seen"] = current
        if current == state["good"]:
            state["probation"] = None
            return state, [_log(f"当前又是 {current}（最近一份好的），试用期结束")]
        state["probation"] = {"kernel": current, "fallback": state["good"], "since": now, "after": last_number}
        actions.append(_log(f"换上了 {current}，进入试用期；出事就回到 {state['good']}"))
    if not state["probation"] or state["probation"]["kernel"] != current:
        return state, actions
    p = state["probation"] = dict(state["probation"])  # 不改调用方手里的那份
    mine = [r for r in obs["runs"] if r.get("kernel") == current and r["number"] > p["after"]]
    ok = sum(1 for r in mine if r["status"] == ENDED_OK and r.get("phase") == "done")
    bad = sum(1 for r in mine if r["status"] == ENDED_BAD)
    if ok == 0 and bad >= cfg["fail_runs"] and not p.get("runs_alerted"):
        # Run 做没做成由实例说了算，不能当成“Kernel 坏了”的证据去自动退回：只告诉人一次。
        p["runs_alerted"] = True
        actions.append({"do": "alert", "text": (
            f"试用期里的 Kernel {current} 开工的头 {bad} 次 Run 全部失败，一次都没成。看护程序没有退回它"
            "（Run 失败不一定是 Kernel 的错，实例也能故意做砸）；请人看一下，要回去用 `sia switch-kernel --good`。")})
    if (not obs["dispatcher_alive"] and obs.get("reexec_pending_age") is None and obs.get("heartbeat_age") is None
            and now - p["since"] >= cfg["grace_seconds"] and not p.get("idle_alerted")):
        p["idle_alerted"] = True
        actions.append({"do": "alert", "text": (
            f"Kernel {current} 在试用期里，但派活进程没在跑，也没有心跳文件：看护程序看不出它好不好，也不会退回它。"
            "启动 `sia serve` 之后才看得出来。")})
    beat = obs.get("heartbeat_age")
    stale = beat is not None and beat >= cfg["heartbeat_stale_seconds"]
    p["stale_ticks"] = 0 if (slept or not stale) else int(p.get("stale_ticks") or 0) + 1
    # 机器睡过、重启过：心跳当然旧，“换过去没报到”的时间也当然长，这一次不算数，下一次重新看。
    why = "" if slept else _trouble(obs, cfg, p["stale_ticks"])
    judged = not slept and not stale  # 这一次看不看得出它好不好：睡过、心跳是旧的，都看不出
    if why:
        if p.get("alerted"):
            return state, actions
        fallback = p["fallback"]
        if not fallback or fallback not in obs["stored"]:
            p["alerted"] = True
            return state, actions + [{"do": "alert", "text": (
                f"试用期里的 Kernel {current} 出事了：{why}。但回不去：没有记下“最近一份好的”，"
                f"或者它（{fallback}）已经不在 Kernel 存储里。请人来处理（`sia switch-kernel --back` 或指定版本）。")}]
        restart = bool(obs["dispatcher_alive"] or obs.get("reexec_pending_age") is not None
                       or obs.get("heartbeat_age") is not None)
        actions.append({"do": "rollback", "from": current, "to": fallback, "why": why})
        if restart:
            actions.append({"do": "restart_dispatcher", "kernel": fallback})
        head = f"试用期里的 Kernel {current} 出事了：{why}。看护程序已经把当前那份指回 {fallback}"
        tail = f"。{current} 开工的 Run 没有动；请人看一下它为什么坏，再决定要不要撤掉那次合并。"
        # 话在动手之前拼好，所以两种结果各备一句：薄壳按实际有没有启动成来选（if_not_restarted）。
        actions.append({"do": "alert",
                        "text": head + ("，并从它重新启动了派活" if restart else "（派活本来就没在跑，没有启动）") + tail,
                        "if_not_restarted": head + "；派活**没有**重新启动：有人停了机（“已停”标记在），"
                                                   "恢复看护要运行 guard resume" + tail})
        state.update(seen=fallback, probation=None, tripped={"kernel": current, "at": now, "why": why})
        return state, actions
    elapsed = now - p["since"]
    # 看不出好坏的这一次不记成好的：不然睡了一天醒来，派活死着、心跳一天没动的 Kernel 也能“过试用期”，
    # 成了以后出事要回去的那一份。
    if judged and (ok >= cfg["pass_runs"] or (elapsed >= cfg["pass_seconds"] and ok >= 1)):
        state.update(good=current, probation=None)
        actions.append(_log(f"{current} 过了试用期（成功 {ok} 次 Run，{int(elapsed)} 秒），记成“最近一份好的”"))
    return state, actions


def _trouble(obs: dict, cfg: dict, stale_ticks: int) -> str:
    """只认基础设施出事：派活进程换过去起不来、心跳停了（连着两次检查都过期才算）。这两样实例在沙箱里造不出来。"""
    pending = obs.get("reexec_pending_age")
    if pending is not None and pending >= cfg["grace_seconds"] and not obs["dispatcher_alive"]:
        return f"派活进程换成它之后 {int(pending)} 秒了还没有起来"
    beat = obs.get("heartbeat_age")
    if beat is not None and beat >= cfg["heartbeat_stale_seconds"] and stale_ticks >= 2:
        return f"派活进程的心跳 {int(beat)} 秒没有更新（" + ("进程还在，像是卡住了" if obs["dispatcher_alive"] else "进程没了") + "）"
    return ""


def _ts(text) -> float:
    try:
        return datetime.fromisoformat(str(text)).timestamp()
    except ValueError:
        return 0.0


def reexec_pending_age(events: list[dict], kernel: str, now: float) -> float | None:
    """派活进程换成 kernel（dispatcher_reexec）之后，还没有报到（serve_started）：过了几秒。否则 None。"""
    last = None
    for i, e in enumerate(events):
        if e.get("event") == "dispatcher_reexec":
            last = i if e.get("kernel") == kernel else None
    if last is None or any(e.get("event") == "serve_started" for e in events[last + 1:]):
        return None
    return now - _ts(events[last].get("time"))


def parse_ps(lines: list[str]) -> list[tuple[int, str]]:
    """`ps -axo pid=,command=` 的输出：[(进程号, 命令行)]。"""
    out = []
    for line in lines:
        m = re.match(r"\s*(\d+)\s+(.*)", line)
        if m:
            out.append((int(m.group(1)), m.group(2)))
    return out


def _of_home(command: str, home: str) -> bool:
    """命令行里有没有这个主目录（它自己，或它下面的路径）。/h 不算 /h2。"""
    return re.search(re.escape(home) + r"(?![\w.-])", command) is not None


GUARD_COMMANDS = ("tick", "stop", "resume", "status", "install", "launchd")


def _is_guard(command: str) -> bool:
    """这是不是看护程序自己的一个进程（另一次检查、另一条命令）。只看命令行的开头：解释器、它的开关，
    然后就是看护程序的目录和一条看护命令。命令行别处出现 “/guard ” 不算——提示词在智能体的命令行里，
    实例能让它出现任何字。"""
    return re.match(r"\S+(\s+-[A-Za-z]+)*\s+(-m\s+guard|\S*/guard(/__main__\.py)?)\s+(%s)(\s|$)"
                    % "|".join(GUARD_COMMANDS), command) is not None


def dispatcher_pids(rows: list[tuple[int, str]], home: str, self_pid: int) -> list[int]:
    return sorted(pid for pid, cmd in rows if pid != self_pid and not _is_guard(cmd) and _of_home(cmd, home)
                  and "bin/sia" in cmd and re.search(r"\sserve(\s|$)", cmd))


def parse_pgids(lines: list[str]) -> dict[int, int]:
    """`ps -axo pid=,pgid=` 的输出：{进程号: 进程组号}。"""
    out = {}
    for line in lines:
        m = re.match(r"\s*(\d+)\s+(\d+)\s*$", line)
        if m:
            out[int(m.group(1))] = int(m.group(2))
    return out


def stop_targets(attempts: list[dict], rows: list[tuple[int, str]], home: str, self_pid: int,
                 pgid_of: dict[int, int] | None = None) -> dict:
    """硬停机要结束谁：{"pids": […], "pgids": […]}。

    只认命令行里带这个主目录的进程（派活、总控的命令行都带；智能体的沙箱规则里有它的工作目录）：
    状态文件里记的进程号可能已经被别的程序占用，命令行对不上的不动。看护程序自己不动。

    智能体的进程组（pgid_of：进程号 → 进程组号）：带头的进程在、命令行对得上，整组结束。带头的已经退了：
    组里还有进程、而且至少一个的命令行带着这个主目录，整组结束；一个都对不上的不动，放进 unsure 让人去查
    （组号是状态文件里读来的，可能已经是别人的）。带头的那个号在、命令行却对不上的，是别人的，不动。"""
    mine = {pid for pid, cmd in rows if pid != self_pid and not _is_guard(cmd) and _of_home(cmd, home)}
    pids = {pid for pid, cmd in rows if pid in mine and "bin/sia" in cmd}
    everyone = {pid for pid, _ in rows}
    pgids, unsure = set(), set()
    members: dict[int, set[int]] = {}
    for pid, g in (pgid_of or {}).items():
        members.setdefault(g, set()).add(pid)
    for a in attempts:
        if a.get("status") != "running":
            continue
        for key in ("supervisor_pid", "starter_pid"):
            if a.get(key) in mine:
                pids.add(a[key])
        g = a.get("agent_pgid")
        if g in mine:
            pgids.add(g)
        elif isinstance(g, int) and not isinstance(g, bool) and g not in everyone and members.get(g):
            (pgids if members[g] & mine else unsure).add(g)
    return {"pids": sorted(pids), "pgids": sorted(pgids - pids), "unsure": sorted(unsure - pgids)}
