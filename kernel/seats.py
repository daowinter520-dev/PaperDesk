"""席位：每个 Agency（SIA 自己、每个登记的项目）分到哪几个工位（受保护的内核，ADR-0027 第 1b 步）。

内核配置 agent.slots 里有任何一个工位写了 agency 才用；一个都没写时，这里只剩 Counted 一条路，
派活和以前一样只数空几个，工位号由每次 Run 自己在第一次调用智能体时定。

写了以后：
- 没写 agency（或写 "sia"）的工位是公用池，给 SIA；写了项目名的只给那个项目，空着也不借。
  一个席位都没分到的项目用公用池。
- 席位只管并发，不绑程序、会话、目录：新开工的 Run 用席位上写的程序，续做的 Run 拿自己 Agency 的任意一个空席位。
- 席位由派活进程定，起总控之前写进 Run 状态（slot、seat_holder）；总控起来先核对令牌、写上自己的进程号。
  派活进程死在哪一刻，新的派活进程都看得出哪个席位还有人，不会再给别人。
"""

from __future__ import annotations

import os
import time
import uuid

from kernel import agents, desks, filelock, gates
from kernel.limits import ConfigError

SIA = "sia"
TOKEN = "SIA_SEAT_TOKEN"  # 派活进程给总控的令牌，经环境变量
# 派活进程写了席位、起了总控就死了：总控最多这么久还没接手，就当它没起来（秒）。
TAKEOVER_SECONDS = 30
STOP_KIND = "seat"  # 停下等席位的 Run 的 stop_kind：派活进程有了席位就自动续做
STOP_REASON = "这次 Run 现在没有席位：内核停下等着，现场和批准都保留；有席位空出来，正在运行的 SIA 会自己接着做。"


def agency_of(a: dict) -> str:
    """这次 Run 是哪个 Agency 的：项目的 Run 是项目名，别的都是 SIA。"""
    return (desks.order_of(a) or {}).get("project") or (a.get("project") or {}).get("name") or SIA


def check(cfg, team: agents.Team) -> None:
    """席位写错了就拒绝（派活进程在运行中遇到，会沿用改之前的配置）。"""
    from kernel import projects
    for i, slot in enumerate(team.slots, 1):
        unknown = sorted(set(slot) - {*agents.ROLES, "agency"})
        if unknown:
            raise ConfigError(f"SIA 没有启动：内核配置 agent.slots 的第 {i} 个工位里写了不认识的 {'、'.join(unknown)}"
                              "（只认 implementer、reviewer、agency）。")
        if not projects.NAME_RE.fullmatch(slot.get("agency", SIA)):
            raise ConfigError(f"SIA 没有启动：内核配置 agent.slots 的第 {i} 个工位的 agency 写的是 {slot['agency']!r}，"
                              "要写项目名（小写字母、数字和连字符），或者 sia。")
    if not team.assigned:
        return
    if cfg.parallel_attempts <= 1 or len(team.slots) != cfg.parallel_attempts:
        raise ConfigError(f"SIA 没有启动：内核配置 agent.slots 里有工位写了 agency，这时工位要一个不多一个不少："
                          f"现在写了 {len(team.slots)} 个，parallel_attempts 是 {cfg.parallel_attempts}（要大于 1）。")
    if not team.slots_of(SIA):
        raise ConfigError("SIA 没有启动：内核配置 agent.slots 里每个工位都给了项目，至少要留一个给 SIA 自己（不写 agency）。")


def room(k, cfg, team: agents.Team, workers, adopted):
    """这一圈还有哪些位子。"""
    live = {*workers, *adopted}
    if not team.assigned:
        return Counted(k, cfg, team, live)
    return Assigned(k, cfg, team, live)


# ---------------------------------------------------------------- 总控接手

def claim(k, attempt_id: str) -> bool:
    """总控起来后的第一件事：席位还是给我的吗。是就写上自己的进程号；已经另起了一个总控、或派我的派活进程死了
    而我又来晚了（席位可能已经给了别人）就返回 False，自己退出。
    没有令牌（没按席位派）就什么都不查。"""
    token = os.environ.pop(TOKEN, None)
    if token is None:
        return True
    with filelock.hold(_lock(k)):
        a = k._attempt(attempt_id)
        holder = a.get("seat_holder") or {}
        late = not _alive(holder.get("dispatcher")) and time.time() - holder.get("at", 0) >= TAKEOVER_SECONDS
        if holder.get("token") != token or late:
            k.record.event("seat_lost", attempt_id, slot=a.get("slot"))
            return False
        holder["worker"] = _me()
        k._save(a)
    return True


def claimed_by(a: dict) -> int | None:
    """接手了这次 Run 的席位、还活着的那个总控的进程号。"""
    worker = (a.get("seat_holder") or {}).get("worker")
    return worker["pid"] if _alive(worker) else None


def occupied(a: dict, live: set[str]) -> bool:
    """这次 Run 现在占着席位。live：这个派活进程手里还没退出的总控。"""
    return a["status"] == "running" or a["id"] in live or _promised(a)


def _promised(a: dict) -> bool:
    """席位有总控坐着，或者别的派活进程刚起的总控可能正要来坐。"""
    if claimed_by(a) is not None:
        return True
    holder = a.get("seat_holder") or {}
    return bool(holder) and not holder.get("worker") \
        and 0 <= time.time() - holder.get("at", 0) < TAKEOVER_SECONDS and holder.get("dispatcher") != _me()


def _me() -> dict:
    """这个进程：进程号会被系统重用，号码加上起的时刻才认得出是不是同一个（换内核重新启动不改变起的时刻）。"""
    from kernel import keeper
    return {"pid": os.getpid(), "born": keeper._born(os.getpid())}


def _alive(who) -> bool:
    from kernel import keeper
    return isinstance(who, dict) and keeper._is(who.get("pid"), who.get("born"))


def _lock(k):
    return k.kernel_dir / "state" / "seats.lock"


# ---------------------------------------------------------------- 这一圈的位子

class Counted:
    """没有工位写 agency：只数空几个。"""

    def __init__(self, k, cfg, team, live) -> None:
        self.k, self.cfg, self.team, self.live = k, cfg, team, live
        self.free = cfg.parallel_attempts - len(live)

    @property
    def full(self) -> bool:
        return self.free <= 0

    def resume_seat(self, a: dict) -> int | None:
        return None if self.full else 0

    def new_seat(self, agency: str, closed: dict) -> int | None:
        return None if self.full else 0

    def can_start(self, closed: dict) -> bool:
        """有没有能派新活的位子（派活闸没挡着的）。"""
        if self.full:
            return False
        if not closed:
            return True
        busy = {a["slot"] for a in self.k._attempts() if "slot" in a
                and (a["status"] == "running" or a["id"] in self.live)}
        usable, _ = gates.blocked_slots(self.team, busy, self.cfg.parallel_attempts, closed)
        return bool(usable)

    def has_own_seats(self, agency: str) -> bool:
        return False

    def sit(self, attempt_id: str, seat: int) -> tuple[bool, str | None]:
        """坐下：返回（坐下了没有, 给总控的令牌——不按席位派就没有）。"""
        self.live.add(attempt_id)
        self.free -= 1
        return True, None


class Assigned:
    """按席位派：每个 Agency 用自己的席位。"""

    def __init__(self, k, cfg, team, live) -> None:
        self.k, self.team, self.live = k, team, set(live)
        holding = [a for a in k._attempts() if occupied(a, live)]
        self.runs = {a["id"] for a in holding}
        self.taken = {a["slot"] for a in holding if "slot" in a}
        self.left = cfg.parallel_attempts - len(holding)  # 刚换成按席位派、或刚改小时，在跑的可能比席位还多

    def _free(self, agency: str) -> list[int]:
        return [] if self.left <= 0 else [i for i in self.team.slots_of(agency) if i not in self.taken]

    @property
    def full(self) -> bool:
        return self.left <= 0 or all(i in self.taken for i in range(len(self.team.slots)))

    def resume_seat(self, a: dict) -> int | None:
        free = self._free(agency_of(a))
        if a["id"] in self.runs or not free:
            return None
        if a.get("slot") in free:
            return a["slot"]
        same = [i for i in free if self.team.programs_at(i) == a.get("programs")]
        return (same or free)[0]

    def new_seat(self, agency: str, closed: dict) -> int | None:
        return next((i for i in self._free(agency)
                     if not any(p in closed for p in self.team.programs_at(i).values())), None)

    def can_start(self, closed: dict) -> bool:
        return any(self.new_seat(x, closed) is not None for x in self.team.agencies)

    def has_own_seats(self, agency: str) -> bool:
        return agency != SIA and agency in self.team.agencies

    def sit(self, attempt_id: str, seat: int) -> tuple[bool, str | None]:
        """拿着锁再看一遍才坐：这一圈开头看过之后，前一个派活进程起的总控可能刚刚接手。"""
        token = uuid.uuid4().hex
        with filelock.hold(_lock(self.k)):
            everyone = self.k._attempts()
            a = next(x for x in everyone if x["id"] == attempt_id)
            running_elsewhere = a["status"] == "running" and a.get("supervisor_pid") != os.getpid()
            if running_elsewhere or a["id"] in self.live or _promised(a):
                return False, None  # 这次 Run 已经有总控在做（或正要来）
            if any(x.get("slot") == seat and occupied(x, self.live) for x in everyone if x["id"] != attempt_id):
                return False, None  # 席位刚被别的 Run 占了
            fresh = "programs" not in a
            if fresh:
                a["programs"] = self.team.programs_at(seat)
            a.update(slot=seat, seat_holder={"token": token, "dispatcher": _me(), "at": time.time(),
                                             "worker": None})
            self.k._save(a)
        if fresh:
            self.k.record.event("programs_assigned", attempt_id, slot=seat, programs=a["programs"], notes=[])
        self.runs.add(attempt_id)
        self.taken.add(seat)
        self.left -= 1
        self.live.add(attempt_id)
        return True, token


def strays(k, live: set[str]) -> dict[str, int]:
    """上一个派活进程起的、刚刚才接手的总控：{Run: 进程号}。新派活进程启动时还看不见它们，之后接管下来。"""
    out = {}
    for a in k._attempts():
        pid = claimed_by(a) if a["id"] not in live else None
        if pid is not None:
            out[a["id"]] = pid
    return out


def status_line(team: agents.Team, registered) -> str:
    """`sia status`：席位分给了谁。"""
    if not team.assigned:
        return ""
    parts = [f"{'SIA' if x == SIA else x} {len(team.slots_of(x))} 个"
             + ("（没写 agency 或写了 sia 的；没分到席位的项目也用它）" if x == SIA else
                "" if x in registered else "（这个项目没有登记，空着）") for x in team.agencies]
    return "席位：" + "、".join(parts) + "。"
