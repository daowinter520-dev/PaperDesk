"""同时进行几次尝试（受保护的内核，ADR-0016；任务单 #25）。

只在内核配置 parallel_attempts 大于 1 时用；不写或写 1，`sia serve`、`sia resume` 照旧一次一次做
（kernel/workflow_host.serve、kernel/supervisor.Kernel.resume），这里的代码一行都不走。

- 派活的进程（`sia serve` / `sia resume`）拿着运行锁，自己不跑尝试：它给每次尝试开一个单独的
  总控进程（下面的 worker_main），同时最多 parallel_attempts 个，然后等它们结束、再派新的。
- 每次尝试照旧是一对动手方加把关方做一个工作项；一个工作项有尝试在做（或停在半路）就不再派。
- 一次尝试等决定方时，别的照常做；决定方答完，派活的进程把那一次接着做（同一次、同一会话）。
- 叫停一次停下全部：每个总控都看同一个叫停开关；派活的进程等它们都停下了才清开关。
- 换版本排队、合并、累计上限的共用预留，在 kernel/version_flow.py 和 kernel/supervisor.py。
- 看护 Agent（ADR-0026，kernel/keeper.py）也由这里的循环叫起：到了间隔、有新的事可看才另开一个进程跑一轮，
  不占工位；内核配置里没写 keeper 时每一圈只问一句，什么都不做。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from kernel import (agents, desks, filelock, gates, keeper, kernel_flow, kernels, limits, login_check, picking, project_queues,
                    publish, seats, version_flow, workflow_host)
from kernel.records import attempt_text

REPO = Path(__file__).resolve().parent.parent
WORKER_BOOT = ("import sys; sys.path.insert(0, sys.argv[1]); from kernel import parallel; "
               "sys.exit(parallel.worker_main(*sys.argv[2:]))")
POLL_SECONDS = 0.2
# 工位空着时多久再去 GitHub 看一次有没有新工作（秒）。有工位刚空出来、决定方刚批准了新的工作项
# （批准记录变了）时马上看；其余时候不必每一轮都问 GitHub。
ITEM_POLL_SECONDS = 60
# GitHub 重试几次仍连不上时，隔多久再试（秒）。这期间正在做的工位照常做。
GITHUB_RETRY_SECONDS = 30


# ---------------------------------------------------------------- 一次尝试的总控进程

def worker_main(home: str, attempt_id: str, action: str) -> int:
    """推进一次尝试直到它有结局或停下；工作项的尝试有了结局就照 serve 的做法关掉或标失败。"""
    from kernel.supervisor import Kernel
    k = Kernel(Path(home))
    k.worker = True
    if not seats.claim(k, attempt_id):
        from kernel.supervisor import EXIT_PAUSED
        return EXIT_PAUSED  # 已经另起了一个总控：什么都不动
    k.follow_last_good = True
    cfg, adapter = k._config()
    a = k._attempt(attempt_id)
    k.record.event("worker_code", attempt_id, kernel=a.get("kernel"), code=str(REPO))
    from kernel.supervisor import EXIT_PAUSED, PENDING
    # 派活的进程读到的状态可能已经过时（例如这期间被放弃、被叫停）：以此刻的为准。
    if (action == "start" and a["status"] != "running") or (action == "resume" and a["status"] not in PENDING):
        return EXIT_PAUSED
    if action == "resume":
        a.pop("stop_kind", None)
        a.pop("plan_wait", None)
        a["resumes"] += 1
        k.record.event("attempt_resumed", a["id"], spent_so_far_usd=a["spent_usd"])
    code, text = version_flow.drive(k, a, cfg, adapter)
    if desks.where(a):
        workflow_host.settle_item(k, k._attempt(attempt_id), text)
    return code


def _spawn(k, attempt_id: str, action: str, token: str | None = None) -> subprocess.Popen:
    """token：按席位派时（ADR-0027）给总控的令牌。"""
    log_dir = k.runs_dir / attempt_id
    log_dir.mkdir(parents=True, exist_ok=True)
    seq = len(list(log_dir.glob("worker-*.log"))) + 1
    log = open(log_dir / f"worker-{seq}.log", "w")
    # 总控进程从这次 Run 开工时记下的那份内核启动（换内核不影响已开工的 Run，#88）。
    code = kernels.code_root(k, k._attempt(attempt_id))
    k.record.event("worker_started", attempt_id, action=action, code=str(code))
    with log:
        return subprocess.Popen([sys.executable, "-I", "-c", WORKER_BOOT, str(code), str(k.home), attempt_id,
                                 action], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                env={**os.environ, seats.TOKEN: token} if token else None)


# ---------------------------------------------------------------- 派活

def serve(k, until_idle: bool = False) -> tuple[int, str]:
    """派活。已批准的工作项就是队列：哪个工位空了就接走下一项。队列空了、工位也都空了时，
    常驻等新的批准（`sia stop` 或 Ctrl-C 让它停下）；until_idle 时照旧停下报告（#39）。"""
    from kernel import supervisor as S
    target = kernels.should_reexec(k)
    if target is not None:  # 决定方换过内核：派活进程直接从当前那一份启动（#88）
        kernels.reexec(k, target, "serve_start")
    try:
        cfg, _ = k._config()
        desk, dm = desks.sia(k), workflow_host.decision_maker(k)
        _ = desk.gh  # 配置写错了在这里就拒绝
        k._lock()
        k._preflight(cfg)
    except (limits.ConfigError, S.Refused) as e:
        k.record.event("start_refused", None, request="持续运行", reason=str(e))
        return S.EXIT_REFUSED, str(e)
    k.record.event("serve_started", None, parallel=cfg.parallel_attempts)
    out = _pool(k, cfg, desk, dm, resume=[], resident=not until_idle)
    InUse.over(k)
    _heartbeat(k).unlink(missing_ok=True)  # 正常停下：不留心跳。崩掉、被杀时走不到这里，文件留着给看护程序看
    return out


def _heartbeat(k) -> Path:
    """派活循环的心跳文件：看护程序（guard/）看它的修改时间判断派活是不是卡住了（ADR-0023 第 6 条）。"""
    return k.kernel_dir / "state" / "dispatcher-heartbeat"


def _beat(k) -> None:
    try:
        f = _heartbeat(k)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.touch()
    except OSError:
        pass  # 心跳写不了不该拖垮派活


def resume(k, cfg, number: int | None) -> tuple[int, str]:
    """续做停在半路的尝试：写了第几次就只续那一次，没写就续所有能续的（同时最多 parallel_attempts 个）。
    调用方已经拿着运行锁。"""
    from kernel import supervisor as S
    try:
        dm = workflow_host.decision_maker(k)
        chosen = [k._pending(number)] if number is not None else \
            [a for a in k._attempts() if a["status"] in S.PENDING]
        if not chosen:
            raise S.Refused("现在没有停在半路的尝试，没有可以续做或放弃的。")
        ready = [a for a in chosen if a["status"] != "waiting" or not dm.open_items(a["id"])]
        if not ready:
            a = chosen[0]
            raise S.Refused(f"第 {a['number']} 次尝试还在等决定方回答 {len(dm.open_items(a['id']))} 项，"
                            "请先用 `sia inbox` 查看并回答，再续做。")
    except (limits.ConfigError, S.Refused) as e:
        return S.EXIT_REFUSED, str(e)
    for a in ready:  # 决定方敲的 `sia resume`（SIA 没在运行时）：和运行中敲的记同一种事件
        k.record.event("resume_requested", a["id"], by="decision_maker")
    out = _pool(k, cfg, None, dm, resume=[a["id"] for a in ready])
    InUse.over(k)
    _heartbeat(k).unlink(missing_ok=True)
    return out


def _pool(k, cfg, desk, dm, resume: list[str], resident: bool = False) -> tuple[int, str]:
    """派活直到没有可做的（resident 时不停，等新的批准）。desk 为 None 时只续做 resume 里的尝试，不拿新的工作项。"""
    from kernel import supervisor as S
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, k._on_signal)
    if not any(a["status"] == "running" for a in k._attempts()):
        k.stop_switch.unlink(missing_ok=True)  # 之前没人接的叫停不作用于这一次
    workers: dict[str, subprocess.Popen] = {}
    # 上一个派活进程意外退出时留下、仍在跑的总控进程：接管下来，照样占着工位，做完空出来再补（#39）。
    k._recover()
    adopted = {a["id"]: a["supervisor_pid"] for a in k._attempts() if a["status"] == "running"}
    if adopted:
        k.record.event("workers_adopted", None, attempts=sorted(adopted))
    touched: list[str] = list(adopted)
    stopping = False
    conf = InUse(k, cfg)
    queues = project_queues.Queues(k)  # 项目自己的队列（ADR-0027）
    next_look, seen_approvals, github_error = 0.0, None, ""
    github_fails = 0  # 取工作项时连着几次连不上 GitHub
    idle_since = 0  # 常驻时：上一次空闲报告之后，touched 从第几项算起；None 表示正空闲着（已报告过）
    drain_told = login_told = False
    told_waiting = ""  # 换 Kernel 在等配置改好：说过是哪一份了
    held = 0  # 按席位派时：上一圈有几次 Run 占着席位
    keeping = keeper.Watch(k)  # 看护 Agent（ADR-0026）：没开时每一圈只问一句，什么都不做
    while True:
        _beat(k)
        for attempt_id, proc in list(workers.items()):
            if proc.poll() is not None:
                del workers[attempt_id]
                next_look = 0.0  # 工位空出来了：马上看有没有下一项
                _never_taken_over(k, attempt_id)
        for attempt_id, pid in list(adopted.items()):
            # 等它的总控进程退出才算空出来：尝试记成"已完成"之后它还要收尾工作项（关 issue），
            # 早放手会让同一项被再派一次。
            _reap(pid)  # 换内核重新启动后，之前派出的总控还是这个进程的子进程：退出后要收掉，否则一直像活着
            if not S._pid_alive(pid):
                del adopted[attempt_id]
                next_look = 0.0
                _never_taken_over(k, attempt_id)
        k._recover()  # 总控进程意外退出的，按叫停收尾
        if k._stop_requested():
            if k._signalled and not k.stop_switch.exists():
                k.stop_switch.parent.mkdir(parents=True, exist_ok=True)
                k.stop_switch.write_text("all")  # Ctrl-C：让每个总控都停下
            stopping = True
        if stopping:
            kept = desk is not None and keeping.wind_down()  # 看护 Agent 正跑着的一轮也一起停
            if not workers and not adopted and not kept:
                k.stop_switch.unlink(missing_ok=True)
                break
            time.sleep(POLL_SECONDS)
            continue
        # 改了内核配置（工位、并行数、上限）：派新 Run 前重读，已在跑的 Run 不受影响（#88）。
        conf.refresh(dm)
        cfg, team = conf.cfg, conf.team
        # 换内核（#88）：排空时不派新的；排空到底就换上；当前那份和自己不同就换成它（正在跑的工位由新进程接管）。
        if desk is not None:  # 只在派新活的 serve 里换；`sia resume` 只续做点名的那几次
            if kernels.draining(k):
                if not workers and not adopted and kernels.apply_pending(k):
                    drain_told = False
                elif not drain_told:
                    drain_told = True
                    k.record.event("kernel_draining", None, running=sorted([*workers, *adopted]))
            target = kernels.should_reexec(k)
            if target is not None and conf.why_not():
                # 配置坏着时不换：换上的那一份（可能是更早的）要按真的那份配置启动，会起不来，SIA 就没人派活了。
                if told_waiting != target.name:
                    told_waiting = target.name
                    k.record.event("kernel_switch_waiting", None, kernel=target.name, why=conf.why_not()[:300])
                    dm.report(f"要换成 Kernel {target.name}，但现在换上去会起不来，SIA 先不换、照常派活；"
                              f"改好之后自动换上。原因：{conf.why_not()}")
            elif target is not None and all(_taken_over(k, i, p) for i, p in workers.items()):
                kernels.reexec(k, target, "rolling")
        if desk is not None and kernels.draining(k):
            time.sleep(POLL_SECONDS * 2)
            continue
        if team.assigned:
            for aid, pid in seats.strays(k, {*workers, *adopted}).items():
                adopted[aid] = pid
                touched.append(aid)
        attempts = k._attempts()
        room = seats.room(k, cfg, team, workers, adopted)
        if team.assigned:
            if len(room.runs) < held:
                next_look = 0.0  # 席位空出来了（也可能是等总控接手等过了时限）
            held = len(room.runs)

        def launch(attempt_id: str, action: str, seat: int) -> bool:
            sat, token = room.sit(attempt_id, seat)
            if sat:
                workers[attempt_id] = _spawn(k, attempt_id, action, token)
                touched.append(attempt_id)
            return sat

        # 先接着做停下的（决定方答完了的；以及 `sia resume` 点名的）。
        for a in attempts:
            if room.full:
                break
            if a["id"] in workers or a["id"] in adopted:
                continue
            answered = (a["status"] == "waiting" and not dm.open_items(a["id"])
                        and not kernel_flow.holding(k, a))  # 等批准的 Kernel 改动：有了结论才接着做（ADR-0023）
            if a["id"] in resume or (desk is not None and answered):
                seat = room.resume_seat(a)
                if seat is None:
                    continue  # 它那个 Agency 的席位都有人：等空出来
                if launch(a["id"], "resume", seat) and a["id"] in resume:
                    resume.remove(a["id"])
        started = False
        if desk is not None:
            queues.refresh()
            if queues.collect():
                next_look = 0.0  # 项目那边看到了可做的单
        stamp = [f.stat().st_mtime_ns if f.exists() else None
                 for f in (d.items.file for d in (desks.sia(k), *queues.desks.values()))]
        if stamp != seen_approvals:  # 决定方在运行期间批准了新的工作项（#39）
            seen_approvals, next_look = stamp, 0.0
        look = time.monotonic() >= next_look
        if look:
            publish.flush(k)  # 之前连不上 GitHub 没发出去的，常驻时定时补发
            workflow_host.catch_up(desks.sia(k))  # 收尾时没做成的 GitHub 写操作（关单、标签），补成为止（ADR-0021）
            if desk is not None:
                picking.catch_up(k, desk, dm)  # 选活留在决定方待办里的草稿：答复了的照办（ADR-0024）
                kernel_flow.catch_up(k, dm)  # 撤掉没人等的 Kernel 候选；看护程序的告警转给决定方（ADR-0023）
        login_ok = True
        if desk is not None and not room.full and look:
            # 派新 Run 前的登录自检（#22）：登录坏了就不派，告诉决定方一次；修好了把因登录停下的接着做。
            # 配置之外的毛病（Codex 登录没了、技能副本被改过）也在这里查：新起的总控一定起不来，一样不派。
            why, restored = conf.why_not_start(), False
            login_ok = not why
            if login_ok:
                login_ok, why, restored = login_check.gate(k, team)
            if not login_ok and not login_told:
                login_told = True
                dm.report(why)
            if login_ok:
                login_told = False
            if restored:
                dm.report("智能体的登录恢复了，SIA 接着派活；因登录停下的工作自动接着做。")
            if login_ok:  # 因登录停下的 Run：登录好了就接着做（同一次、同一会话）
                for a in k._attempts():
                    if a["status"] == "stopped" and a.get("stop_kind") == "login" \
                            and a["id"] not in workers and a["id"] not in adopted:
                        seat = room.resume_seat(a)
                        if seat is not None:
                            launch(a["id"], "resume", seat)
            if not login_ok:
                next_look = time.monotonic() + login_check.RECHECK_SECONDS
        # 决定方在 SIA 运行中敲的 `sia resume`：交给这里续做。
        for aid in _resumable(k, cfg, workers, adopted):
            seat = room.resume_seat(k._attempt(aid))
            if seat is None:
                continue
            if launch(aid, "resume", seat):
                _take_request(k, aid)
        can_start = False
        if desk is not None:
            # 因套餐撞限停下的 Run（#38）：到恢复时间就接着做（同一次、同一会话）。还在撞限会再停下等。
            # 开工时还没按席位派、没赶上分席位的 Run：有席位了就接着做（ADR-0027）。
            for a in k._attempts():
                wait = a.get("plan_wait") or {}
                if a["status"] == "stopped" and a.get("stop_kind") in ("plan", seats.STOP_KIND) \
                        and wait.get("until", 0) <= time.time() and a["id"] not in workers and a["id"] not in adopted:
                    seat = room.resume_seat(a)
                    if seat is not None:
                        launch(a["id"], "resume", seat)
            # 派活闸（ADR-0021）：被挡住的程序不派新活，别的照常；正在做的不打断。新挡住、恢复了各告诉决定方一次。
            closed = gates.paused(k, cfg)
            new, reopened = gates.announce(k, closed)
            for g in new:
                dm.report(gates.text(g))
                k.record.event("dispatch_paused", None, program=g.program, gate=g.kind, reason=g.why)
            for program in reopened:
                dm.report(gates.resumed_text(program))
                k.record.event("dispatch_resumed", None, program=program)
            can_start = room.can_start(closed)
        if desk is not None and look and login_ok and can_start:
            # 一张工作项同一时刻最多一个没结束的 Run：在做的、停着的、等决定方的、过了审还没换上的都占着它。
            doing = [a for a in k._attempts()
                     if workflow_host.unfinished(a) or a["id"] in workers or a["id"] in adopted]
            taken = desks.on(desk, doing)
            seated = (lambda p: room.new_seat(p or seats.SIA, closed) is not None) if team.assigned else None
            try:
                item = workflow_host.take_next(desk, taken, seated)
            except limits.ConfigError as e:
                # 重试几次仍连不上 GitHub（#39）：正在做的照常做完，过一会儿再试。常驻的一直试下去，
                # 连着两次都不行才告诉决定方一次（断一下就好的很常见）；--until-idle 的一个都没在做时停下。
                if not resident and not workers and not adopted:
                    github_error = workflow_host.github_down(k, e)
                    break
                if not github_error:
                    k.record.event("github_unavailable", None, error=str(e)[:300])
                github_error, github_fails = str(e), github_fails + 1
                if resident and github_fails == 2:
                    dm.report("GitHub 连不上，暂时看不到有没有新的工作可派。正在做的照常做，SIA 不停下，会一直自己再试，"
                              f"连上了再告诉你。原因：{github_error[:300]}")
                next_look = time.monotonic() + GITHUB_RETRY_SECONDS
                item = None
            else:
                if github_error:
                    k.record.event("github_back", None)
                if github_fails >= 2:
                    dm.report("GitHub 又连上了，SIA 接着派活。")
                github_error, github_fails = "", 0
                next_look = time.monotonic() + ITEM_POLL_SECONDS
            if item is None:
                item = queues.next(doing, seated)
            if item is None and not github_error and room.new_seat(seats.SIA, closed) is not None:
                # 队列空、又有空工位：该选活就起一次选活 Run，照样占一个工位（kernel/picking.py，ADR-0024）。
                a = picking.maybe_start(k, cfg, desk, dm, taken, room.has_own_seats)
                if a is not None:
                    kernels.stamp(k, a)
                    started = launch(a["id"], "start", room.new_seat(seats.SIA, closed)) \
                        or _wait_for_a_seat(k, a["id"])
                    next_look = 0.0
            if item is not None:
                picked = desks.of_run(k, {"order": item} if "desk" in item else {})
                k.record.event("work_picked", None, **picked.ref(item["number"]))
                a = k._new_attempt(f"{picked.show(item['number'])} {item['title']}", cfg, item)
                kernels.stamp(k, a)
                started = launch(a["id"], "start", room.new_seat(seats.agency_of(a), closed)) \
                    or _wait_for_a_seat(k, a["id"])
                next_look = 0.0  # 可能还有空工位：接着看下一项
        if look:
            queues.chores()
        # 看护 Agent：到了间隔、有新的事可看才另开一个进程跑一轮；不占工位，出什么错都不影响这里。
        kept = keeping.tick(cfg, {*workers, *adopted}) if desk is not None else ""
        if kept == "finished":
            next_look = 0.0  # 它可能恢复了派活、批了单：马上再看一遍
        if started or workers or adopted:
            if idle_since is None:
                idle_since = len(touched) - (1 if started else 0)
        if not workers and not adopted and not started and not resume and not kept and not queues.pending:
            if not resident:
                break
            if idle_since is not None and not github_error:  # 刚空下来（连不上 GitHub 时不知道队列空没空，不说）：报告一次，之后安静地等，不重复刷
                _idle_report(k, dm, touched[idle_since:])
                idle_since = None
        time.sleep(POLL_SECONDS if started else POLL_SECONDS * 2)
    if github_error and not workers and not adopted and not stopping:
        code, text = _report(k, dm, touched, serving=False, stopped=False)
        return S.EXIT_PAUSED, (github_error + "\n" + text).rstrip()
    return _report(k, dm, touched, serving=desk is not None, stopped=stopping)


class InUse:
    """派活进程正在用的那一份内核配置：最近一次读得通、查得过的。派活期间一直存在 k.last_good_config：
    运行中把配置改坏了，这个进程和它起的总控都读那一份，改好了马上又读真的（Kernel.config_file 每次现判）。"""

    def __init__(self, k, cfg) -> None:
        self.k, self.bad = k, ""  # bad：真的那份现在坏在哪
        self.cfg, self.team = cfg, agents.from_config(cfg.agent)
        k.last_good_config.unlink(missing_ok=True)  # 上一个派活进程意外退出时留下的
        k.follow_last_good = True
        self.stamp = None
        for _ in range(3):  # 开头查过的那份和存下的要是同一份：读的当口又被改了就重来
            try:
                stamp, text, cfg, team = self._read()
            except Exception:  # noqa: BLE001 —— 刚被改坏：先按启动时的派，下一圈 refresh 会说
                return
            if stamp == _stamp(k.real_config):
                self.stamp, self.cfg, self.team = stamp, cfg, team
                self._keep(text)
                return

    def _read(self):
        """真的那一份：（改动时刻, 原文, 读出来的配置, 工位）。坏的就抛。"""
        k = self.k
        k.follow_last_good = False
        try:
            return _stamp(k.real_config), k.real_config.read_text(), *k._config()
        finally:
            k.follow_last_good = True

    def _keep(self, text: str) -> None:
        try:
            self.k.last_good_config.parent.mkdir(parents=True, exist_ok=True)
            filelock.replace_text(self.k.last_good_config, text)
        except OSError as e:  # 存不下（盘满）不该拖垮派活
            self.k.record.event("config_not_kept", None, error=str(e)[:200])

    def refresh(self, dm) -> None:
        stamp = _stamp(self.k.real_config)
        if stamp == self.stamp:
            return
        k = self.k
        try:
            _, text, cfg, team = self._read()
        except Exception as e:  # noqa: BLE001 —— 配置改成什么样都不许拖垮派活
            self.stamp, self.bad = stamp, str(e) or type(e).__name__
            k.record.event("config_reload_failed", None, reason=self.bad[:300])
            dm.report(f"内核配置改坏了，派活进程继续按改之前的配置派活：{self.bad}")
        else:
            self.stamp, self.bad, self.cfg, self.team = stamp, "", cfg, team
            self._keep(text)
            k.record.event("config_reloaded", None, parallel=cfg.parallel_attempts)

    def why_not_start(self) -> str:
        """现在新起的总控起不起得来：起不来的原因（配置改坏不算，它们读最近一次好的那份）。"""
        try:
            self.k._config()
        except limits.ConfigError as e:
            return str(e)
        return ""

    def why_not(self) -> str:
        """现在从头启动一个派活进程起不起得来（它只读真的那份配置）。"""
        return self.bad or self.why_not_start()

    @staticmethod
    def over(k) -> None:
        k.follow_last_good = False
        k.last_good_config.unlink(missing_ok=True)


def _never_taken_over(k, attempt_id: str) -> None:
    """总控进程还没接手就退出了（例如配置在这期间被改坏）：按叫停收尾，现场保留。"""
    a = k._attempt(attempt_id)
    if a["status"] == "running" and a.get("supervisor_pid") == os.getpid():
        k._finish(a, "stopped", "这次尝试的总控进程没能开始，内核按叫停处理；详情见过程记录里的 worker 日志。")


def _wait_for_a_seat(k, attempt_id: str) -> bool:
    """新开工的 Run 没坐下（席位刚被占了）：停下等，有席位就自动接着做。"""
    a = k._attempt(attempt_id)
    if a["status"] == "running" and a.get("supervisor_pid") == os.getpid():
        a["stop_kind"] = seats.STOP_KIND
        k._finish(a, "stopped", seats.STOP_REASON)
    return False


def _requests_file(k) -> Path:
    return k.kernel_dir / "state" / "resume-requests.json"


def _requests(k) -> list[str]:
    try:
        data = json.loads(_requests_file(k).read_text())
    except (OSError, ValueError):
        return []
    return [x for x in data if isinstance(x, str)] if isinstance(data, list) else []


def _take_request(k, attempt_id: str) -> None:
    f = _requests_file(k)
    with filelock.hold(f.with_suffix(".lock")):
        left = [x for x in _requests(k) if x != attempt_id]
        filelock.replace_text(f, json.dumps(left))


def request_resume(k, number: int | None, by: str = "decision_maker") -> tuple[int, str]:
    """SIA 正在运行时的 `sia resume [第几次]`：不另起一摊，把要续做的 Run 交给正在运行的派活进程（占一个工位）。"""
    from kernel import supervisor as S
    try:
        chosen = [k._pending(number)] if number is not None else \
            [a for a in k._attempts() if a["status"] in S.PENDING]
        if not chosen:
            raise S.Refused("现在没有停在半路的尝试，没有可以续做的。")
        dm = workflow_host.decision_maker(k)
        ready = [a for a in chosen if a["status"] != "waiting" or not dm.open_items(a["id"])]
        if not ready:
            a = chosen[0]
            raise S.Refused(f"第 {a['number']} 次尝试还在等决定方回答 {len(dm.open_items(a['id']))} 项，"
                            "请先用 `sia inbox` 查看并回答，再续做。")
    except (limits.ConfigError, S.Refused) as e:
        return S.EXIT_REFUSED, str(e)
    f = _requests_file(k)
    f.parent.mkdir(parents=True, exist_ok=True)
    with filelock.hold(f.with_suffix(".lock")):
        have = _requests(k)
        filelock.replace_text(f, json.dumps(have + [a["id"] for a in ready if a["id"] not in have]))
    for a in ready:
        k.record.event("resume_requested", a["id"], by=by)
    names = "、".join(f"第 {a['number']} 次" for a in ready)
    return S.EXIT_OK, (f"SIA 正在运行：{names}尝试已交给它续做（仍算同一次，占一个工位；工位都忙时排在前面，"
                       "空出来就接）。用 `sia status` 看进度。")


def _resumable(k, cfg, workers: dict, adopted: dict) -> list[str]:
    """决定方在 SIA 运行中要求续做的 Run（按要求的先后）。"""
    from kernel import supervisor as S
    attempts = {a["id"]: a for a in k._attempts()}
    out = [aid for aid in _requests(k) if aid in attempts and attempts[aid]["status"] in S.PENDING]
    for aid in _requests(k):  # 已经不用续做的（做完、放弃了）从请求里拿掉
        if aid not in out:
            _take_request(k, aid)
    return [aid for aid in out if aid not in workers and aid not in adopted]


def _stamp(path: Path):
    try:
        st = path.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None


def _reap(pid: int) -> None:
    try:
        os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass


def _taken_over(k, attempt_id: str, proc: subprocess.Popen) -> bool:
    """派出去的总控进程已经接手（或已经退出）：换内核重新启动前要等这一步，不然新进程认不出它。"""
    return proc.poll() is not None or k._attempt(attempt_id).get("supervisor_pid") == proc.pid


def _idle_report(k, dm, touched: list[str]) -> None:
    mine = [k._attempt(i) for i in dict.fromkeys(touched)]
    done = [desks.where(a) for a in mine if desks.where(a) and a["status"] == "succeeded"]
    failed = [desks.where(a) for a in mine if desks.where(a) and a["status"] == "failed"]
    lines = ["队列空了，工位也都空着。SIA 留着等新的工作：用 `sia approve <编号>` 批准，空工位马上接走。"]
    if done:
        lines.append("上次空闲以来完成：" + workflow_host.names(done))
    if failed:
        lines.append("上次空闲以来没做成：" + workflow_host.names(failed))
    dm.report("\n".join(lines))
    k.record.event("idle_waiting", None, **workflow_host.settled(done, failed))


def _report(k, dm, touched: list[str], serving: bool, stopped: bool) -> tuple[int, str]:
    from kernel import supervisor as S
    k.record.write_summary(k._attempts())
    mine = [k._attempt(i) for i in dict.fromkeys(touched)]
    pending = [a for a in k._attempts() if a["status"] in S.PENDING]
    done = [desks.where(a) for a in mine if desks.where(a) and a["status"] == "succeeded"]
    failed = [desks.where(a) for a in mine if desks.where(a) and a["status"] == "failed"]
    lines = []
    if stopped and pending:
        lines.append("已叫停：所有正在进行的尝试都已停下，现场保留。用 `sia resume` 全部接着做。")
    elif stopped:
        lines.append("已叫停：SIA 停下了，没有停在半路的尝试。")
    elif serving:
        lines.append("没有可做的已批准工作了。SIA 停下，等待决定方批准新的工作（`sia approve <编号>`）。")
    if done:
        lines.append("这一轮完成：" + workflow_host.names(done))
    if failed:
        lines.append("这一轮没做成：" + workflow_host.names(failed))
    if pending:
        lines.append("停在半路的尝试：" + "、".join(f"第 {a['number']} 次" for a in pending)
                     + "。等决定方的用 `sia inbox` 查看并回答；之后用 `sia resume`（或 `sia resume <第几次>`）接着做，"
                       "也可以用 `sia abandon <第几次>` 放弃。")
    report = "\n".join(lines + [""] + [attempt_text(a) for a in mine]).rstrip()
    if serving and not stopped and not pending:
        dm.report(report)
        k.record.event("idle", None, **workflow_host.settled(done, failed))
    if pending:
        return S.EXIT_PAUSED, report
    return (S.EXIT_FAILED if any(a["status"] == "failed" for a in mine) and not serving else S.EXIT_OK), report
