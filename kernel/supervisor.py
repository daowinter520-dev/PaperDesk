"""总控（受保护的内核）：带着资源上限、叫停开关和单次超时跑完一次尝试。

一次尝试的循环：
1. 问编排方案（SIA 可改部分，在沙箱里单独运行）"下一步让谁做什么"；
2. 内核算出剩余额度 = min(本次尝试剩余, 累计剩余)，作为单次预算交给智能体适配；
3. 在沙箱里启动智能体，边等边看：叫停开关、时长上限、单次超时，任一触发就结束它的
   整个进程组；
4. 读出花费，记账，写交付记录；超支、报错、超时、叫停都在这里收尾。

内核与 SIA 可改部分之间的边界就是第 1 步的这道进程边界：编排方案只能经标准输入/输出
收发一段 JSON，拿不到内核的任何对象，也写不到内核存储。
协议（任务单 #14 扩充，详见 kernel/workflow_host.py）：
  输入  {"mode": "work", "request": 改进需求, "item": 工作项, "history": [{"role", "ok", "output", ...}, ...]}
  输出  {"next": {"role": "implementer"|"reviewer", "prompt": "...", "step": "..."}}
     或 {"kernel": {"op": ..., ...}}（内核操作：审查副本、提交批准、GitHub 通道）
     或 {"done": {"ok": true|false, "summary": "..."}}
提问通道、锁定核对、审查副本、持续运行（`sia serve`）都在 kernel/workflow_host.py。

主目录布局（<home>）：
  kernel/config.json         用户本人填写的内核配置（含三项资源上限）
  kernel/records/            交付记录（只有内核写）
  kernel/state/attempts/     每次尝试的状态
  kernel/state/stop          叫停开关
  kernel/runs/<尝试>/         过程记录：这次尝试里每次运行（智能体和编排方案）的完整原始输出，
                             按先后编号（stream-json，含工具调用；Claude Code 输出思考时也在内），长期保留
  kernel/channel/            与决定方的往来（kernel/decision.py）
  work/<尝试>/impl|review     现场：本次尝试的实现区与把关区
  run/<尝试>/<序号>-<角色>    每次启动时内核新建的实例状态目录
"""

from __future__ import annotations

import fcntl
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import threading
import dataclasses
import time
from decimal import Decimal
from pathlib import Path

from kernel import agents, claude_login, login_check, decision, desks, filelock, launcher, limits, publish, seats, version_flow, workflow_host, plan_usage
from kernel import keeper, picking, survivors
from kernel.records import now as records_now
from kernel.records import (COST_BASIS, OUTCOME_PLAIN, ROLE_PLAIN, Record, attempt_text, brief, duration,
                            summary_text)

REPO = Path(__file__).resolve().parent.parent
# 种子的 SIA 可改部分。版本库还是空的时候，内核把它存成第 1 版（kernel/version_flow.py）；
# 之后编排方案一律从版本库里的当前运行版本（防砖化检查时是候选版本）运行。
DEFAULT_SIA_CODE_DIR = REPO / "sia"

ORCHESTRATOR_TIMEOUT_SECONDS = 60
POLL_SECONDS = 0.1
KILL_GRACE_SECONDS = 2
PUMP_POLL_SECONDS = 0.2
PUMP_JOIN_SECONDS = 1.5  # 进程组杀掉以后，等输出抄完最多几秒（两路合计；要远小于叫停的时限）
STOP_ACK_SECONDS = 8  # 叫停命令等总控确认的时间；加上结束进程的宽限，总共不超过 10 秒

EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_PAUSED = 0, 1, 2, 3
# 停在半路、等决定方的状态：叫停或到上限的，等决定方选"续做"还是"放弃"；waiting 是等决定方回答
# 问题或批准（kernel/decision.py），答完后续做。停着的时候没有进程在跑，不计时长、不花钱。
PENDING = ("stopped", "limit_reached", "waiting")
STOPPED_REASON = "决定方叫停。所有智能体已结束，现场保留。"


class Refused(Exception):
    """命令被拒绝；str() 是给人看的大白话说明。"""


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _pump(src, dst, quit: threading.Event) -> None:
    """把进程的一路输出抄进记录文件，边来边写。quit 置位后不再等：有后代逃出进程组、还攥着管道时，
    读永远到不了头，不能让抄写线程（和内核的收尾）陪它等。"""
    fd = src.fileno()
    try:
        while True:
            ready, _, _ = select.select([fd], [], [], PUMP_POLL_SECONDS)
            if not ready:
                if quit.is_set():
                    return
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                return
            dst.write(chunk)
            dst.flush()
    except (OSError, ValueError):  # 记录文件已关、或管道已关：不影响这次运行的结局
        pass


def _kill_group(pgid: int | None, sig: int) -> None:
    if not pgid:
        return
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _with_answers(a: dict, prompt: str) -> str:
    """决定方在这次 Run 里的答复，附在之后给动手方和把关方的每一份材料后面（原文），两方看到的是同一份。
    防砖化检查做题时不附（那是另一道题）。把答复交回提问的那一方的那一次本身就是答复，不重复附。"""
    answers = a.get("answers") or []
    if not answers or a.get("phase", "work") != "work" or prompt.startswith("决定方的回答："):
        return prompt
    lines = ["", "", "【内核附上：决定方在这次 Run 里的答复（原文，动手方和把关方看到的是同一份；以此为准）】"]
    for i, x in enumerate(answers, 1):
        who = "动手方" if x.get("role") == "implementer" else "把关方"
        lines.append(f"{i}. {who}问：{x['question']}")
        lines.append(f"   决定方答：{x['answer']}")
    return prompt + "\n".join(lines)


def check_config(f: Path) -> tuple[limits.KernelConfig, agents.Adapter]:
    """读一份内核配置、查它写得对不对；不对就抛 ConfigError。"""
    cfg = limits.load(f)
    team = agents.from_config(cfg.agent)
    seats.check(cfg, team)
    return cfg, team


class Kernel:
    def __init__(self, home: Path) -> None:
        self.home = Path(os.path.realpath(home))
        self.kernel_dir = self.home / "kernel"
        self.real_config = self.kernel_dir / "config.json"
        # 派活进程正在用的那一份配置（最近一次查得过的），派活期间一直放在这里（kernel/parallel.py 的 InUse）。
        # follow_last_good：派活进程和它起的进程读配置时，真的那份这会儿是坏的就读这一份（config_file）。
        self.follow_last_good, self._real_seen = False, (None, True)
        self.last_good_config = self.kernel_dir / "state" / "config-in-use.json"
        self.state_dir = self.kernel_dir / "state" / "attempts"
        self.stop_switch = self.kernel_dir / "state" / "stop"
        self.runs_dir = self.kernel_dir / "runs"
        self.record = Record(self.kernel_dir)
        self._signalled = False
        # 并行时每次尝试由一个单独的总控进程推进（kernel/parallel.py，ADR-0016）。这样的进程不清叫停开关：
        # 叫停一次要停下全部，开关由派活的进程在所有尝试都停下之后再清。
        self.worker = False

    def _clear_stop(self) -> None:
        if not self.worker:
            self.stop_switch.unlink(missing_ok=True)

    # ------------------------------------------------------------ 尝试的状态

    def _attempts(self) -> list[dict]:
        if not self.state_dir.exists():
            return []
        out = [json.loads(p.read_text()) for p in self.state_dir.glob("*.json")]
        return sorted(out, key=lambda a: a["number"])

    def _save(self, a: dict) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        f = self.state_dir / f"{a['id']}.json"
        filelock.replace_text(f, json.dumps(a, ensure_ascii=False, indent=1))

    def _finish(self, a: dict, status: str, reason: str, final: bool = True) -> None:
        """记下这一段的结局。每次尝试只有一条 attempt_ended：停在半路记 attempt_paused；
        后面还有段落（换版本流程接着做，见 kernel/version_flow.py）记 segment_ended。"""
        # 后面还有段落时，这个进程还要接着处理（换版本流程）：记着它，别的进程才认得出它还活着。
        owner = os.getpid() if (not final and status not in PENDING) else None
        a.update(status=status, reason=reason, supervisor_pid=owner, agent_pgid=None)
        self._save(a)
        kind = "attempt_paused" if status in PENDING else ("attempt_ended" if final else "segment_ended")
        self.record.event(kind, a["id"], status=status, reason=reason, phase=a.get("phase"),
                          spent_usd=a["spent_usd"], active_seconds=round(a["active_seconds"], 2))
        self.record.write_summary(self._attempts())

    def _recover(self) -> None:
        """总控进程意外退出时，它留下的"运行中"尝试按叫停处理：结束残留进程，保留现场。"""
        from kernel import projects
        for a in self._attempts():
            if projects.interrupted(a) and not _pid_alive(a.get("supervisor_pid")):
                self._finish(a, "stopped", "SIA 的内核进程在交付到项目仓库的途中意外退出，内核按叫停处理；现场保留。")
            elif a["status"] == "running" and not _pid_alive(a.get("supervisor_pid")):
                self._kill_run(a)
                self._finish(a, "stopped", "SIA 的内核进程意外退出，内核已结束残留的智能体并按叫停处理。")

    def _kill_run(self, a: dict) -> None:
        _kill_group(a.get("agent_pgid"), signal.SIGKILL)
        if a.get("workspace"):
            self._clear(a, Path(a["workspace"]))

    def _clear(self, a: dict, attempt_dir: Path) -> None:
        """结束这个现场的实例留下的进程（另起了会话、进程组管不到的）。清不掉的，这次 Run 就不能成：现场还有谁在写说不准。"""
        killed, left = survivors.clear(attempt_dir)
        if killed:
            self.record.event("survivors_killed", a["id"], killed=killed, left=left)
        if left:
            a["survivors_left"] = f"有 {left} 个智能体留下的进程结束不掉，它们还可能在改实现区，这次 Run 按失败收尾。"

    def _config(self) -> tuple[limits.KernelConfig, agents.Adapter]:
        cfg, team = check_config(self.config_file)
        if why := survivors.blind(self.home):
            raise limits.ConfigError(why)
        if launcher.SYSTEM == "linux":
            launcher.require_bwrap()
            self.sandbox_read  # 写得不对在开工前就说
            other = sorted(p for p in team.programs if p not in launcher.LINUX_PROGRAMS)
            if other:
                raise limits.ConfigError("SIA 没有启动：在 Linux 上还不能用 "
                                         + "、".join(agents.plain(p) for p in other) + " 这样的程序。")
        if "opencode" in team.programs:
            if why := agents.opencode_problem(team.adapters["opencode"].settings, self.sandbox_read, self.home):
                raise limits.ConfigError(f"SIA 没有启动：{why}。")
        if team.programs & {"claude-code", "codex", "opencode"}:
            launcher.verify_plugin_copy()  # 技能副本被改过就在开始前用大白话拒绝（PluginCopyChanged 是 ConfigError）
        if "codex" in team.programs and not launcher.codex_logged_in(self.codex_login_dir):
            raise limits.ConfigError(
                "SIA 没有开始：内核配置里用到了 Codex，但 SIA 专用的 Codex 登录还没有做。请在终端运行一次：\n"
                f"  {launcher.codex_login_command(self.codex_login_dir)}\n"
                "它会打开浏览器，用 ChatGPT 账号登录；登录完再运行 SIA。")
        return cfg, team

    @property
    def config_file(self) -> Path:
        """现在读哪一份配置：每次读都现判，坏了读最近一次好的，改好了马上又读真的。只是命令行的一条命令总读真的。"""
        if not self.follow_last_good or self._real_ok() or not self.last_good_config.is_file():
            return self.real_config
        return self.last_good_config

    def _real_ok(self) -> bool:
        try:
            st = self.real_config.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            return False
        if self._real_seen[0] != stamp:
            try:
                check_config(self.real_config)
                self._real_seen = (stamp, True)
            except Exception:  # noqa: BLE001 —— 写成什么样都只算坏的
                self._real_seen = (stamp, False)
        return self._real_seen[1]

    @property
    def keychain(self) -> bool:
        """实例要不要读钥匙串：内核存着 Claude Code 的专用长期登录时不要（#22）。Linux 上没有钥匙串。"""
        if launcher.SYSTEM == "linux":
            return False
        return not claude_login.has_token(self.kernel_dir)

    @property
    def sandbox_read(self) -> tuple[Path, ...]:
        """内核配置 sandbox_read：Linux 的实例另外读得到的目录（launcher.checked_read）。macOS 上不用。"""
        if launcher.SYSTEM != "linux":
            return ()
        return launcher.checked_read(workflow_host._raw_config(self).get("sandbox_read"), self.home)

    @property
    def codex_login_dir(self) -> Path:
        """SIA 专用的 Codex 登录（ADR-0017）：在主目录下、内核存储之外，Codex 实例能读写其中的登录文件。"""
        return Path(os.path.realpath(self.home / "codex-login"))

    # ---------------------------------------------------------------- 两种智能体程序（#95）

    EXHAUSTED_HOURS = 1  # 一家的套餐额度用完后，多久内新的尝试改用另一家（到点再试，还不行就再记一次）

    def _exhausted(self) -> set[str]:
        return set(self._exhausted_until())

    def _exhausted_until(self) -> dict[str, float]:
        """套餐撞限、还没到恢复时间的程序：{适配名: 什么时候恢复}（ADR-0021 的第二道闸）。"""
        f = self.state_dir.parent / "programs.json"
        try:
            data = json.loads(f.read_text())
        except (OSError, ValueError):
            return {}
        now_ = time.time()
        return {name: v["until"] for name, v in data.items()
                if isinstance(v, dict) and isinstance(v.get("until"), (int, float)) and v["until"] > now_}

    def _paused_programs(self) -> set[str]:
        """派活闸挡着的程序（撞限的、连续没做成的）：新 Run 不排给它们的工位。"""
        from kernel import gates
        try:
            n = limits.load(self.config_file).pause_after_failures
        except limits.ConfigError:
            n = gates.DEFAULT_PAUSE_AFTER_FAILURES
        return self._exhausted() | set(gates.failure_streak(self, n))

    def _mark_exhausted(self, program: str, a: dict, text: str, until: float | None = None) -> None:
        f = self.state_dir.parent / "programs.json"
        with filelock.hold(f.with_suffix(".lock")):
            try:
                data = json.loads(f.read_text())
            except (OSError, ValueError):
                data = {}
            data[program] = {"until": until or time.time() + self.EXHAUSTED_HOURS * 3600, "attempt": a["id"]}
            filelock.replace_text(f, json.dumps(data))
        self.record.event("program_exhausted", a["id"], program=program, output=brief(text, 300))

    def _plan_gate(self, a: dict, team, role: str, cfg: limits.KernelConfig):
        """调用前的核对（#38、ADR-0021）：返回 None 表示可以调用；否则（"wait" 或 "limit", 原因, 什么时候能接着, 程序）。
        wait：这一家刚报过额度用完、还没到恢复时间，调用也只会马上失败，等它恢复；
        limit：这次尝试调用这一家的次数到了每次尝试的上限，要决定方调高。套餐读数不参与判断。"""
        if not isinstance(team, agents.Team):
            team = agents.Team.single(team)
        self._programs(a, team)
        try:
            name = team.adapter_for(a, role).name
        except limits.ConfigError:
            return None
        program = plan_usage.program_of(name)
        until = self._exhausted_until().get(name)
        if until:
            return ("wait", f"{agents.plain(name)} 刚报过套餐额度用完（或被限速），约 {plan_usage.when(until).strip()}恢复。",
                    until, program)
        if name == "opencode":
            cap, why = agents.token_gate(team.adapters[name].settings, self.kernel_dir, a["id"])
            if cap:
                return ("wait", why, agents.tomorrow(), program) if cap == "per_day" else ("limit", why, None, program)
        limit = self._live(cfg).plan_limits or plan_usage.load_limits({})
        why = plan_usage.attempt_block(a, program, limit[program]) if program in limit else ""
        return ("limit", why, None, program) if why else None

    def _live(self, cfg: limits.KernelConfig) -> limits.KernelConfig:
        """当前的内核配置：决定方运行中改了上限，正在做的 Run 下一次核对就按新的算（读不了就用开工时的）。"""
        try:
            stamp = self.config_file.stat().st_mtime_ns
        except OSError:
            return cfg
        cached = getattr(self, "_live_cache", None)
        if cached and cached[0] == stamp:
            return cached[1]
        try:
            fresh = limits.load(self.config_file)
        except limits.ConfigError:
            fresh = cfg
        self._live_cache = (stamp, fresh)
        return fresh

    def _needs_a_seat(self, a: dict, cfg: limits.KernelConfig) -> bool:
        """派活进程起的 Run，开工时还没按席位派，现在改成按席位派了（ADR-0027）：不自己抢，停下来等派活进程给。"""
        if not self.worker or "programs" in a:
            return False
        try:
            return agents.from_config(self._live(cfg).agent).assigned
        except limits.ConfigError:
            return False

    def _programs(self, a: dict, team) -> None:
        """新尝试第一次调用智能体前，定下它的工位和每个角色用的程序。"""
        if "programs" in a:
            return
        busy = {o["slot"] for o in self._attempts() if o["id"] != a["id"] and o["status"] == "running"
                and "slot" in o}
        notes = team.assign(a, busy, self._paused_programs())
        self._save(a)
        self.record.event("programs_assigned", a["id"], slot=a["slot"], programs=a["programs"], notes=notes)

    def _reserve(self, a: dict, money_left) -> Decimal:
        """算出这次调用的预算（每次尝试的兜底美元上限还剩多少）并记下。"""
        budget = money_left()
        a["reserved_usd"] = str(max(budget, Decimal("0")))
        self._save(a)
        return budget

    def _total_spent(self) -> Decimal:
        return sum((Decimal(a["spent_usd"]) for a in self._attempts()), Decimal("0"))

    # ------------------------------------------------------------ 命令

    def _lock(self, busy: str = "SIA 没有开始：已经有一次尝试在进行。") -> None:
        """同一时刻只能有一个命令改 SIA 的状态（跑尝试、批准、回答）；锁随进程退出自动释放。"""
        self.kernel_dir.mkdir(parents=True, exist_ok=True)
        self._lock_file = open(self.kernel_dir / "supervisor.lock", "w")
        try:
            fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused(busy) from None

    def run(self, request: str) -> tuple[int, str]:
        try:
            cfg, adapter = self._config()
            self._lock()
            self._preflight(cfg)
        except (limits.ConfigError, Refused) as e:
            self.record.event("start_refused", None, request=request, reason=str(e))
            return EXIT_REFUSED, str(e)
        return self._start(request, cfg, adapter)

    def serve(self, until_idle: bool = False) -> tuple[int, str]:
        """持续运行：按依赖关系一项接一项做决定方批准的工作，没有可做的就停下报告（任务单 #14）。"""
        try:
            parallel = limits.load(self.config_file).parallel_attempts
        except limits.ConfigError:
            parallel = 1  # 配置有问题时照旧走下面，由它用大白话拒绝
        if parallel > 1:
            from kernel import parallel as pool
            return pool.serve(self, until_idle)
        return workflow_host.serve(self)

    def approve(self, numbers: list) -> tuple[int, str]:
        """决定方批准并锁定工作项。SIA 运行期间也可以批准（任务单 #39）：锁定记录的读改写自带文件锁，
        不会和正在运行的 serve 互相覆盖；serve 下一次取工作项时就能拿到，空出来的工位随即补上。"""
        try:
            ok, text = workflow_host.approve(self, numbers)
        except (limits.ConfigError, Refused) as e:
            return EXIT_REFUSED, str(e)
        return (EXIT_OK if ok else EXIT_REFUSED), text

    def inbox(self) -> tuple[int, str]:
        """决定方的待办：所有等着回答或批准的事项。"""
        try:
            text = workflow_host.decision_maker(self).inbox_text()
        except limits.ConfigError as e:
            return EXIT_REFUSED, str(e)
        held = keeper.inbox_text(self)  # 看护 Agent 上交、还没看的事（ADR-0026）
        return EXIT_OK, text + ("\n\n" + held if held else "")

    def triage(self) -> tuple[int, str]:
        """决定方的 `sia triage`：分诊 Agent 和你的累计一致率、分歧清单（ADR-0022）。"""
        try:
            dm = workflow_host.decision_maker(self)
        except limits.ConfigError as e:
            return EXIT_REFUSED, str(e)
        if not hasattr(dm, "stats_text"):
            return EXIT_OK, ("分诊 Agent 现在没开（内核配置 decision_maker.triage 是 \"off\"）。"
                             "开 \"shadow\" 让它只给建议，开 \"on\" 让它的决定直接生效。")
        return EXIT_OK, dm.stats_text()

    def project(self, action: str, name: str | None, repo: str | None, check: str, branch: str) -> tuple[int, str]:
        """决定方的 `sia project add <名字> <所有者/仓库> --check "<命令>"` / `sia project list`（ADR-0025）。"""
        from kernel import projects
        if action == "list":
            return EXIT_OK, projects.list_text(self)
        if action == "queue":
            if not name or repo not in ("own", desks.SIA):
                return EXIT_REFUSED, "没有改：要写 `sia project queue <名字> own`（单提在项目自己的仓库）或 `… sia`（提在 SIA 的仓库）。"
            ok, text = projects.set_queue(self, name, repo)
            return (EXIT_OK if ok else EXIT_REFUSED), text
        if action == "goal":
            if not (name and (repo or "").strip()):
                return EXIT_REFUSED, "没有改：要写 `sia project goal <名字> \"这个项目要做成什么样\"`。"
            ok, text = projects.set_goal(self, name, repo)
            return (EXIT_OK if ok else EXIT_REFUSED), text
        if not (name and repo and check.strip()):
            return EXIT_REFUSED, "没有登记：要写 `sia project add <名字> <所有者/仓库> --check \"<命令>\"`。"
        ok, text = projects.add(self, name, repo, check, branch)
        return (EXIT_OK if ok else EXIT_REFUSED), text

    def line(self, action: str, name: str | None) -> tuple[int, str]:
        """决定方的 `sia line install <目录> / list / back <名字>`（ADR-0030）。"""
        from kernel import projects
        if action == "list":
            return EXIT_OK, projects.lines_text(self)
        if not name:
            return EXIT_REFUSED, "没有改：要写 `sia line install <目录>` 或 `sia line back <名字>`。"
        ok, text = projects.install_line(self, name) if action == "install" else projects.line_back(self, name)
        return (EXIT_OK if ok else EXIT_REFUSED), text

    def order(self, action: str, project: str | None, title: str, body_file: str | None) -> tuple[int, str]:
        """决定方的 `sia order add / list`：本地队列（github.kind 是 local）开单、看单。开出来的没有批准（ADR-0030）。"""
        from kernel import projects
        raw = workflow_host._raw_config(self)
        if (raw.get("github") or {}).get("kind") != "local":
            return EXIT_REFUSED, "这个 SIA 的单在 GitHub 上，请去那里开、去那里看；`sia order` 只给本地队列用。"
        try:
            if action == "list":
                lines = [f"{d.show(i['number'])}　{'开着' if i['state'] == 'open' else '关了'}　"
                         f"{'已批准　' if (d.items.load().get(str(i['number'])) or {}).get('approved') else ''}{i['title']}"
                         for d in desks.every(self) for i in d.gh.list_issues()]
                return EXIT_OK, "\n".join(lines) or "还没有单。"
            p = projects.registered(self).get(project) if project else None
            if project and p is None:
                raise Refused(f"没有开单：项目 {project} 没有登记（先 `sia project add`）。")
            if not (title or "").strip() or not body_file:
                raise Refused("没有开单：要写 `sia order add --title \"标题\" --body-file 文件`。")
            try:
                body = Path(body_file).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as e:
                raise Refused(f"没有开单：正文文件读不了（{e}）。") from None
            desk = desks.named(self, project) if p and p.own_queue else desks.sia(self)
            labels = (f"{projects.LABEL_PREFIX}{project}",) if p and not p.own_queue else ()
            n = desk.gh.create_issue(title.strip(), body, labels=labels)
        except (limits.ConfigError, Refused) as e:
            return EXIT_REFUSED, str(e)
        self.record.event("order_opened", None, **desk.ref(n))
        return EXIT_OK, f"开好了：{desk.show(n)}。还没有批准，批准写 `sia approve {desk.show(n).lstrip('#')}`。"

    def triage_note(self, number: int, agree: bool, text: str) -> tuple[int, str]:
        """决定方的 `sia triage-note <编号> agree|disagree "原因"`：更正某一件的对照结果，统计以更正为准。"""
        text = (text or "").strip()
        try:
            dm = workflow_host.decision_maker(self)
            if not hasattr(dm, "correct"):
                raise Refused("分诊 Agent 现在没开，没有对照结果可更正。")
            if not text:
                raise Refused("没有更正：请写上原因。")
            dm.correct(number, agree, text)
        except (limits.ConfigError, Refused) as e:
            return EXIT_REFUSED, str(e)
        self.record.event("triage_corrected", None, number=number, agree=agree, note=text)
        return EXIT_OK, f"已把分诊第 {number} 件改记为{'一致' if agree else '不一致'}（`sia triage` 里标着更正过）。"

    def overrule(self, number: int | str, text: str) -> tuple[int, str]:
        """决定方的 `sia overrule <编号> "原因"`：改判分诊 Agent 直接定了的一件（ADR-0022）。
        编号是分诊记录的；项目自己队列的单也可以写 console#3，指它最近直接定了、还没改判的那一件。
        它批准的：撤下批准、去掉 ready-for-agent；它不批的：批准并锁定。都在单上留言。"""
        from kernel import triage
        text = (text or "").strip()
        try:
            dm = workflow_host.decision_maker(self)
            if not hasattr(dm, "record_for"):
                raise Refused("分诊 Agent 现在没开，没有可以改判的。")
            if not text:
                raise Refused("没有改判：请写上原因（会写成工作项上的评论）。")
            if isinstance(number, str):
                mine = [r for r in dm.records() if r.get("ref") == number
                        and (r.get("final") or {}).get("by") == "triage" and not r.get("overruled")]
                if not mine:
                    raise Refused(f"{number} 没有分诊 Agent 直接定了、还没改判的决定（`sia inbox` 末尾有一览）。")
                number = mine[-1]["number"]
            rec = next((r for r in dm.records() if r["number"] == number), None)
            if rec is None or (rec.get("final") or {}).get("by") != "triage":
                raise Refused(f"没有分诊 Agent 直接定了的第 {number} 件（`sia inbox` 末尾有一览）。")
            if rec.get("overruled"):
                raise Refused(f"第 {number} 件已经改判过了。")
            if rec["kind"] != "approval" or not triage.issue_text(rec):
                raise Refused(f"第 {number} 件是对提问的回答，已经交给实例用了，改判不了；"
                              "要改方向请在那张工作项上另提要求。")
            # 项目的单：认分诊定它的那时候的仓库（和 desks.of_run 一样），登记之后改指到别处也不会动错单。
            desk = desks.Desk(self, name=rec["project"], repo=rec["repo"]) if rec.get("ref") else desks.sia(self)
            n, gh = desk.number(rec), desk.gh
            issue = gh.get_issue(n)
            if rec["final"]["decision"] == "approve":
                desk.items.set_approved(n, False)
                done = f"{desk.show(n)} 的批准已撤下。"
                try:
                    gh.remove_label(n, workflow_host.READY)
                    gh.comment(n, f"决定方改判：撤下分诊 Agent 的批准。原因：{text}")
                except desks.NotPrivate as e:  # 项目仓库这会儿不许写：批准已经撤了，不会派
                    done += f"标签和留言没写上：{e}"
            else:
                if not desk.is_sia and desks.named(self, desk.name).repo.lower() != desk.repo.lower():
                    raise Refused(f"{desk.show(n)} 在 {desk.repo}，项目 {desk.name} 现在的队列不在那里，没有改判。")
                if issue is None or issue["state"] != "open":
                    again = n if desk.is_sia else desk.show(n)
                    raise Refused(f"{desk.show(n)} 已经关掉了：请先在 GitHub 上重开它，再用 `sia approve {again}` 批准。")
                workflow_host.approve_and_lock(desk, n, "决定方改判分诊 Agent 的不批", rec["attempt"], note=text)
                gh.comment(n, f"决定方改判：批准（分诊 Agent 原来不批）。原因：{text}")
                done = f"{desk.show(n)} 已批准并锁定。"
        except (limits.ConfigError, Refused) as e:
            return EXIT_REFUSED, str(e)
        dm.update(number, overruled={"note": text, "at": records_now()})
        self.record.event("triage_overruled", rec["attempt"], number=number, **desk.ref(n), note=text)
        return EXIT_OK, f"已改判第 {number} 件：{done}"

    def reply(self, number: int, kind: str, text: str) -> tuple[int, str]:
        """决定方回答一个问题（kind="answer"），或批准 / 不批准一个请求（"accept" / "reject"）。"""
        try:
            if limits.load(self.config_file).parallel_attempts == 1:
                # 并行时不拿运行锁：别的尝试照常在跑，答复只改决定方的待办（自带互斥）。
                self._lock(busy="没有记下：SIA 正在运行。请等它停下再回答。")
            dm = workflow_host.decision_maker(self)
            reply = dm.reply(number, kind, text)
        except (limits.ConfigError, Refused) as e:
            return EXIT_REFUSED, str(e)
        waiting = [a for a in self._attempts() if a["status"] == "waiting"]
        if len(waiting) > 1:  # 并行时：说的是这一项来自的那一次尝试
            mine = [a for a in waiting if not dm.open_items(a["id"])]
            for a in mine:
                reply += (f"\n第 {a['number']} 次尝试要等的事都答完了。`sia serve` 正在运行的话它会自动接着做；"
                          f"否则用 `sia resume {a['number']}`。")
            return EXIT_OK, reply
        left = dm.open_items(waiting[0]["id"]) if waiting else []
        if waiting and not left:
            reply += f"\n第 {waiting[0]['number']} 次尝试要等的事都答完了。用 `sia resume` 让它接着做。"
        elif left:
            reply += f"\n第 {waiting[0]['number']} 次尝试还在等 {len(left)} 项（`sia inbox` 查看）。"
        return EXIT_OK, reply

    def _preflight(self, cfg: limits.KernelConfig) -> None:
        self._recover()
        for a in self._attempts():
            if cfg.parallel_attempts > 1:
                # 并行时别的尝试不挡新的（ADR-0016）：等决定方的、停在半路的各占着自己的工作项；
                # 还在跑的（上一个派活进程意外退出留下的）由新的派活进程接管（#39）。
                continue
            if a["status"] == "running":
                raise Refused(f"SIA 没有开始新的尝试：第 {a['number']} 次尝试还在进行。")
            if a["status"] in PENDING:
                raise Refused(f"SIA 没有开始新的尝试：第 {a['number']} 次尝试停在半路，"
                              "请先用 `sia resume` 续做，或用 `sia abandon` 放弃。")
        ok, why, _ = login_check.gate(self, self._config()[1])  # 开工前的登录自检（#22）
        if not ok:
            raise Refused(why)

    def _start(self, request: str, cfg: limits.KernelConfig, adapter, item: dict | None = None) -> tuple[int, str]:
        return version_flow.drive(self, self._new_attempt(request, cfg, item), cfg, adapter)

    def _new_attempt(self, request: str, cfg: limits.KernelConfig, item: dict | None = None,
                     paper: dict | None = None, experiment: dict | None = None) -> dict:
        """编号、记下开始、把当前运行版本复制成实现区。只由一个进程调用（编号不会重）。"""
        number = len(self._attempts()) + 1
        attempt_id = f"a-{number:04d}"
        a = {"id": attempt_id, "number": number, "request": request, "status": "running",
             "reason": "", "spent_usd": "0", "cost_basis": COST_BASIS, "active_seconds": 0.0, "resumes": 0,
             "calls": [], "session_totals": {},
             "history": [], "supervisor_pid": os.getpid(), "starter_pid": os.getpid(), "agent_pgid": None, "item": item,
             **({"item": None, "order": item} if item and "desk" in item else {}),  # 项目自己队列的单（ADR-0027）
             "workspace": str(self.home / "work" / attempt_id), "log_dir": str(self.runs_dir / attempt_id)}
        if paper is not None:
            a.update(kind="paper", paper=paper)
        if experiment is not None:
            a.update(kind="experiment", experiment=experiment)
        self.record.event("attempt_started", a["id"], request=request, workspace=a["workspace"],
                          item=item["number"] if a["item"] else None,
                          **({"ref": desks.show(a)} if a.get("order") else {}))
        version_flow.prepare(self, a, cfg)  # 实现区 = 当前运行版本的全新副本
        self._save(a)
        return a

    def resume(self, number: int | None = None) -> tuple[int, str]:
        try:
            cfg, adapter = self._config()
            try:
                self._lock()
            except Refused:
                if cfg.parallel_attempts > 1:  # SIA 正在运行（常驻 serve）：交给它的派活进程续做
                    from kernel import parallel as pool
                    return pool.request_resume(self, number)
                raise
            self._recover()
            if cfg.parallel_attempts > 1:
                from kernel import parallel as pool
                return pool.resume(self, cfg, number)
            a = self._pending(number)
            if a["status"] == "waiting":
                left = workflow_host.decision_maker(self).open_items(a["id"])
                if left:
                    raise Refused(f"第 {a['number']} 次尝试还在等决定方回答 {len(left)} 项，"
                                  "请先用 `sia inbox` 查看并回答，再续做。")
        except (limits.ConfigError, Refused) as e:
            return EXIT_REFUSED, str(e)
        a["resumes"] += 1
        a.pop("stop_kind", None)
        a.pop("plan_wait", None)
        self.record.event("resume_requested", a["id"], by="decision_maker")  # 决定方敲的 `sia resume`
        self.record.event("attempt_resumed", a["id"], spent_so_far_usd=a["spent_usd"])
        code, text = version_flow.drive(self, a, cfg, adapter)
        if desks.where(a):  # serve 开始的工作项：做完了就像 serve 一样关掉或标失败
            text += workflow_host.settle_item(self, self._attempt(a["id"]), text)
        return code, text

    def _attempt(self, attempt_id: str) -> dict:
        return json.loads((self.state_dir / f"{attempt_id}.json").read_text())

    def abandon(self, number: int | None = None) -> tuple[int, str]:
        self._recover()
        try:
            a = self._pending(number, one=True)
        except Refused as e:
            return EXIT_REFUSED, str(e)
        self.record.event("abandon_requested", a["id"])
        was_waiting = a["status"] == "waiting"
        # 先记成放弃，再撤待办：并行时派活的进程看到"待办都答完了"会把它接着做（ADR-0016）。
        publish.closed(self, a, "决定方放弃了这次尝试（`sia abandon`）。")
        self._finish(a, "abandoned", "决定方选择放弃这次尝试；现场原样保留，没有删除。")
        if was_waiting:
            try:
                workflow_host.decision_maker(self).withdraw(a["id"])
            except limits.ConfigError:
                pass  # 决定方通道配置坏了也照样放弃；没有通道就没有待办
        return EXIT_OK, attempt_text(a)

    def stop(self) -> tuple[int, str]:
        """叫停正在进行的全部尝试（并行时不止一次，ADR-0016）。"""
        self._recover()
        running = [a for a in self._attempts() if a["status"] == "running"]
        if not running:
            return self._stop_idle_serve()
        for a in running:
            self.record.event("stop_requested", a["id"])
        self.stop_switch.parent.mkdir(parents=True, exist_ok=True)
        self.stop_switch.write_text(" ".join(a["id"] for a in running))
        deadline = time.monotonic() + STOP_ACK_SECONDS
        while time.monotonic() < deadline:
            running = [self._attempt(a["id"]) for a in running]
            if all(a["status"] != "running" for a in running):
                return EXIT_OK, "\n\n".join(attempt_text(a) for a in running)
            time.sleep(POLL_SECONDS)
        # 总控没有按时回应：内核直接结束智能体进程组，并按叫停收尾。
        for a in running:
            if a["status"] != "running":
                continue
            self._kill_run(a)
            if _pid_alive(a.get("supervisor_pid")) and a.get("supervisor_pid") != a.get("starter_pid"):
                # starter_pid：派活的进程刚建好这次尝试、总控还没接手；它拿着运行锁，不能杀。
                try:
                    os.kill(a["supervisor_pid"], signal.SIGKILL)  # 总控不是进程组组长，只能按进程结束
                except ProcessLookupError:
                    pass
            self._finish(a, "stopped", "决定方叫停；内核进程没有按时回应，内核直接结束了所有智能体。")
        self.stop_switch.unlink(missing_ok=True)
        return EXIT_OK, "\n\n".join(attempt_text(self._attempt(a["id"])) for a in running)

    def _stop_idle_serve(self) -> tuple[int, str]:
        """没有正在进行的尝试时，叫停的是常驻等新工作的派活进程（并行时，#39）。"""
        nothing = "现在没有正在进行的尝试，不需要叫停。"
        try:
            parallel = limits.load(self.config_file).parallel_attempts
        except limits.ConfigError:
            return EXIT_REFUSED, nothing
        if parallel <= 1 or not self._run_lock_held():
            return EXIT_REFUSED, nothing
        self.record.event("stop_requested", None)
        self.stop_switch.parent.mkdir(parents=True, exist_ok=True)
        self.stop_switch.write_text("all")
        deadline = time.monotonic() + STOP_ACK_SECONDS
        while time.monotonic() < deadline:
            if not self._run_lock_held():
                return EXIT_OK, "SIA 已停下：等新工作的 `sia serve` 已经退出。"
            time.sleep(POLL_SECONDS)
        return EXIT_REFUSED, "已经叫停，但等新工作的 `sia serve` 没有按时退出；请在它的终端里按 Ctrl-C。"

    def _run_lock_held(self) -> bool:
        """有别的进程拿着运行锁（例如正在等新工作的 serve）。只看不拿。"""
        f = self.kernel_dir / "supervisor.lock"
        if not f.exists():
            return False
        with open(f, "a") as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(probe, fcntl.LOCK_UN)
            return False

    def status(self) -> tuple[int, str]:
        self._recover()
        attempts = self._attempts()
        from kernel import candidate_checks, projects, triage
        queue = "\n".join(x for x in (self._config_text(), self._queue_text(attempts), picking.status_line(self), projects.status_line(self),
                                      triage.status_line(self),
                                      keeper.status_line(self)) if x)
        if not attempts:
            return EXIT_OK, "\n\n".join(x for x in (
                "还没有任何尝试。", queue, self._gates_text(), candidate_checks.remote_status(self)) if x).strip()
        # 按尝试状态现场写出（不读 summary.md）：旧内核写的摘要里没有"旧算法，偏多"的说明（#35）。
        text = summary_text(attempts)
        plan = plan_usage.status_line(self.kernel_dir)  # 两家套餐现在各用了多少（#38，只给人看）
        head = "\n".join(x for x in (queue, self._gates_text(), *(workflow_host.todo_text(d) for d in desks.every(self)), plan,
                                     candidate_checks.remote_status(self),
                                     agents.token_status(self.kernel_dir, workflow_host._raw_config(self))) if x)
        if head:
            text = text.replace("\n\n", "\n\n" + head + "\n\n", 1)  # 放在开头的总数后面
        unpublished = publish.pending_text(self)
        return EXIT_OK, (text + ("\n\n" + unpublished if unpublished else "")).rstrip()

    def _config_text(self) -> str:
        """内核配置现在是坏的就说一句。"""
        try:
            check_config(self.config_file)
        except limits.ConfigError as e:
            why = str(e).removeprefix("SIA 没有启动：")
            return (f"内核配置现在有错：{why}正在运行的 SIA 沿用改之前的配置；停下之后，改好才能再启动。"
                    "换 Kernel 也在等它改好：改好之前，正在运行的 SIA 不会换成新的 Kernel。")
        return ""

    def _gates_text(self) -> str:
        """派活闸（ADR-0021）现在挡着谁，以及旧配置里已经不用的项。"""
        from kernel import gates
        try:
            cfg = limits.load(self.config_file)
        except limits.ConfigError:
            return ""
        return "\n".join(x for x in (gates.status_lines(self, cfg), *cfg.retired) if x)

    def unpause(self) -> tuple[int, str]:
        """决定方的 `sia unpause`：连续没做成而暂停的程序恢复派活（从现在起重新数）。撞限的到时自动恢复，不用它。"""
        from kernel import gates
        try:
            cfg = limits.load(self.config_file)
        except limits.ConfigError as e:
            return EXIT_REFUSED, str(e)
        held = sorted(gates.failure_streak(self, cfg.pause_after_failures))
        picking_held = picking.waiting_for_a_person(self)  # 选活停下等人也是一道闸（ADR-0024）
        if not held and not picking_held:
            return EXIT_OK, "没有因为连续没做成而暂停的程序，不用恢复。"
        gates.clear(self, held + ([picking.KIND] if picking_held else []))
        for program in held + ([picking.KIND] if picking_held else []):
            self.record.event("dispatch_unpaused", None, program=program)
        said = []
        if held:
            names = "、".join(agents.plain(p) for p in held)
            said.append(f"{names} 恢复派活了（连续没做成的次数从现在起重新数）。正在运行的 SIA 下一轮就会派。")
        if picking_held:
            said.append("SIA 恢复自己选活了（之前的几轮不再算）。队列空、又有空工位时会再起选活 Run。")
        return EXIT_OK, "\n".join(said)

    def _queue_text(self, attempts: list[dict]) -> str:
        """并行时（#39）：几个工位在忙，已批准、还没有工位接走的工作项排着几项。并行数为 1 时不写。"""
        try:
            cfg = limits.load(self.config_file)
        except limits.ConfigError:
            return ""
        parallel = cfg.parallel_attempts
        if parallel <= 1:
            return ""
        busy = sum(1 for a in attempts if a["status"] == "running")
        # 有尝试在做、停着或已经做成的，不算排队（做成的 issue 已关掉，但批准记录还在）。
        desk = desks.sia(self)
        taken = desks.on(desk, [a for a in attempts if workflow_host.unfinished(a) or a["status"] == "succeeded"])
        items = desk.items.load()
        queued, held = [], []
        filed = workflow_host.filed_by(self)
        for n, item in sorted(items.items(), key=lambda kv: int(kv[0])):
            if not item.get("approved") or int(n) in taken:
                continue
            state, src = workflow_host.source_state(self, int(n), item, filed)
            (held if state == "waiting" else queued).append((int(n), src))
        line = f"工位：{busy} 个在忙，共 {parallel} 个。"
        from kernel import projects
        try:
            line += seats.status_line(agents.from_config(cfg.agent), projects.registry(workflow_host._raw_config(self))[0])
        except limits.ConfigError:
            pass
        if queued:
            line += f"排队等工位的已批准工作项 {len(queued)} 项：" + "、".join(f"#{n}" for n, _ in queued) + "。"
        elif not held:
            line += "队列里没有排着的工作项。"
        if held:  # 后续工作项：等提出它的那次 Run 换上再派（#100）
            line += "等来源 Run 换上的：" + "、".join(f"#{n}（等第 {src['number']} 次尝试换上）" for n, src in held) + "。"
        for desk in desks.own_queues(self):  # 项目自己的队列（ADR-0027）
            doing = desks.on(desk, [a for a in attempts if workflow_host.unfinished(a)])
            mine = [desk.show(n) for n, rec in sorted((int(x), r) for x, r in desk.items.load().items())
                    if rec.get("approved") and n not in doing]
            line += f"\n{desk.name} 的队列（{desk.repo}）：" + (f"已批准、排着 {len(mine)} 项：" + "、".join(mine) if mine
                                                             else "没有排着的") + "。"
        return line

    def _pending(self, number: int | None = None, one: bool = False) -> dict:
        """停在半路的尝试。number：指定第几次；one：不指定时只许有一次（并行时可能停着好几次）。"""
        pending = [a for a in self._attempts() if a["status"] in PENDING]
        if number is not None:
            pending = [a for a in pending if a["number"] == number]
            if not pending:
                raise Refused(f"第 {number} 次尝试没有停在半路，没有可以续做或放弃的。")
        if not pending:
            raise Refused("现在没有停在半路的尝试，没有可以续做或放弃的。")
        if one and len(pending) > 1:
            listed = "、".join(f"第 {a['number']} 次" for a in pending)
            raise Refused(f"现在有 {len(pending)} 次尝试停在半路（{listed}）。请写明放弃哪一次，例如 "
                          f"`sia abandon {pending[0]['number']}`。")
        return pending[0]

    # ------------------------------------------------------------ 跑一次尝试

    def _on_signal(self, *_):
        self._signalled = True  # Ctrl-C / SIGTERM 与叫停开关效果相同

    def _stop_requested(self) -> bool:
        return self._signalled or self.stop_switch.exists()

    def _drive(self, a: dict, cfg: limits.KernelConfig, adapter) -> tuple[int, str]:
        self._clear_stop()  # 之前没人接的叫停不作用于这一次
        workflow_host.ensure_workspace(self, a)  # 记下实现区的基线（审查副本与"完成"核对都以它为起点）
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, self._on_signal)
        a.update(status="running", reason="", supervisor_pid=os.getpid())
        a.pop("starter_pid", None)  # 从这里起由这个进程推进
        self._save(a)
        self.record.write_summary(self._attempts())
        lim = cfg.limits
        segment_start = time.monotonic()
        base_active = a["active_seconds"]

        def active() -> float:
            return base_active + (time.monotonic() - segment_start)

        def time_left() -> float:
            return float(self._live(cfg).limits.per_attempt_seconds) - active()

        def money_left() -> Decimal:
            # 每次核对都读当前配置：决定方运行中调高了，正在做的也立刻按新的算（ADR-0021）。
            return self._live(cfg).limits.per_attempt_usd - Decimal(a["spent_usd"])

        status, reason = "failed", ""
        while True:
            if a.get("kind") == "paper" and a.get("paper_retry"):
                from kernel import paper_recovery
                paper_recovery.wait_for_retry(self, a, time_left)
            if self._stop_requested():
                status, reason = "stopped", STOPPED_REASON
                break
            if a.get("survivors_left"):
                status, reason = "failed", a["survivors_left"]
                break
            dup = workflow_host.duplicate_of(self, a)
            if dup:  # 重复派的（例如换内核接管时漏看了）：发现就收掉，不碰这张工作项的批准
                self.record.event("duplicate_closed", a["id"], other=dup["id"],
                                  **desks.of_run(self, a).ref(desks.where(a)[1]))
                status, reason = "abandoned", (f"{desks.show(a)} 已经有第 {dup['number']} 次 Run 在做，"
                                               "这次是重复派的，内核已收掉；那一次照常做。")
                break
            if time_left() <= 0:
                status, reason = "limit_reached", self._time_reason(self._live(cfg).limits)
                break
            try:
                # 提问通道：回答交回同一会话，不问编排方案；等决定方批准的内核操作原样重做。
                resumed = workflow_host.pending_resume(self, a)
            except decision.Waiting as e:
                status, reason = "waiting", str(e)
                break
            if resumed and "kernel" in resumed:
                step, err = resumed, ""
            else:
                step, err = ({"next": resumed}, "") if resumed else self._ask_orchestrator(a, cfg, time_left)
            if err == "stopped":
                status, reason = "stopped", STOPPED_REASON
                break
            if err == "time_limit":
                status, reason = "limit_reached", self._time_reason(self._live(cfg).limits)
                break
            if err:
                status, reason = "failed", f"SIA 的编排方案出了问题：{err}"
                break
            if "waiting" in step:
                status, reason = "waiting", step["waiting"]
                break
            if "done" in step:
                ok = bool(step["done"].get("ok"))
                status = "succeeded" if ok else "failed"
                reason = brief(step["done"].get("summary", ""), 500)
                gate = (a.get("survivors_left") or workflow_host.done_gate(self, a)) if ok else ""  # 底线：有改动就必须审查通过
                if gate:
                    status, reason = "failed", gate
                    self.record.event("done_refused", a["id"], reason=gate)
                break
            if "kernel" in step:
                try:
                    _ctx(a)["history"].append(workflow_host.kernel_op(self, a, step["kernel"]))
                except decision.Waiting as e:  # 要等决定方批准：这一步记下，答完续做时原样重做
                    status, reason = "waiting", str(e)
                    break
                finally:
                    self._save(a)
                continue
            budget = self._reserve(a, money_left)
            if budget <= 0 and self._stop_requested():
                status, reason = "stopped", STOPPED_REASON
                break
            if budget <= 0:
                status, reason = "limit_reached", self._money_reason(a, lim)
                break
            role, prompt = step["next"]["role"], step["next"]["prompt"]
            try:
                refusal = workflow_host.check_before_call(self, a, step["next"])
            except limits.ConfigError as e:  # GitHub 重试几次仍连不上：停在这里，续做时重来这一步（#39）
                self.record.event("github_unavailable", a["id"], error=brief(str(e), 300))
                status, reason = "stopped", (f"GitHub 暂时连不上，内核核对工作项时重试了几次都没成功（{brief(str(e), 200)}）。"
                                             "现场保留，网络好了用 `sia resume` 接着做。")
                break
            if refusal:
                status, reason = "failed", refusal
                break
            if self._needs_a_seat(a, cfg):
                a["stop_kind"] = seats.STOP_KIND
                status, reason = "stopped", seats.STOP_REASON
                break
            gate = self._plan_gate(a, adapter, role, cfg)  # 按套餐设的上限（#38）：到了就不调用
            if gate:
                kind_, why, until, pprog = gate
                self.record.event("plan_limit_reached", a["id"], program=pprog, limit=kind_, reason=why)
                if kind_ == "wait":  # 窗口到了上限：停下等重置，到点接着做（不算失败、批准保留）
                    a["stop_kind"], a["plan_wait"] = "plan", {"program": pprog, "until": until}
                    status, reason = "stopped", (f"{why}这不是这次工作做错了：内核停下等额度重置，现场和批准都保留；"
                                                 "正在运行的 SIA 到点会自己接着做，没有在运行的话用 `sia resume`。")
                else:
                    status, reason = "limit_reached", (f"{why}内核已停下，现场保留。要接着做，先调高内核配置里的"
                                                       f"{'这个上限' if 'opencode.limits' in why else ' plan_limits'}，再用 `sia resume`。")
                break
            resume = step["next"].get("_resume")
            station = {"station": step["next"]["station"]} if "station" in step["next"] else {}
            ending, result, seconds, inst_dir = self._call_agent(a, adapter, role, prompt, budget, cfg,
                                                                 time_left, resume, station)
            # 结果行报的是整个会话的累计数，这一次的花费是与同一会话上一次的差额（#35）。
            # 单次上限 budget 传的是这次尝试剩下的额度：续会话时 Claude Code 也只拿这一次的花费和它比（#35 实测）。
            charge = agents.SessionLedger(a.setdefault("session_totals", {})).charge(
                result, resume["session"] if resume else None)
            cost = charge.cost_usd
            a["spent_usd"] = str(Decimal(a["spent_usd"]) + cost)
            a["reserved_usd"] = "0"
            program = (a.get("programs") or {}).get(role, "")
            a["calls"].append({"role": role, "program": program, "outcome": ending, "cost_usd": str(cost),
                               **({"usage": result.usage} if result.usage else {}),
                               **({"tokens": result.tokens} if result.tokens else {}),
                               **({"quota": result.quota} if result.quota else {}),
                               "seconds": round(seconds, 2), "max_budget_usd": str(budget),
                               "model": result.model or (launcher.CODEX_MODELS.get(role, "")
                                                         if program == "codex" else ""),
                               "session": result.session_id, "state_dir": str(inst_dir),
                               "step": step["next"].get("step", ""),
                               "session_total_usd": None if result.session_total_usd is None
                               else str(result.session_total_usd),
                               **({"cost_note": charge.note} if charge.note else {})})
            if charge.note:
                self.record.event("call_cost_uncertain", a["id"], role=role, session=result.session_id,
                                  cost_usd=str(cost), note=charge.note)
            if cost > budget:
                # Claude Code 只在一轮结束时核对单次预算，子智能体在一轮之内花的钱可以超过它
                # （#15 实测，ADR-0012）。内核照实记账，超出部分也算进上限，并单独记一条。
                self.record.event("call_over_budget", a["id"], role=role, max_budget_usd=str(budget),
                                  cost_usd=str(cost))
            if ending not in ("stopped", "time_limit", "quota", "login", "checkpoint"):
                # 被叫停或被时长上限打断的调用只记账，不交给编排方案；续做时重做这一步。
                entry = {"step": step["next"].get("step", ""), "role": role, "ok": ending == "ok",
                         "output": result.output, "skill": workflow_host.skill_of(prompt) or step["next"].get("_skill", ""), **station}
                entry.update(workflow_host.after_call(self, a, role, ending, result.session_id, inst_dir))
                _ctx(a)["history"].append(entry)
                if a.get("kind") == "paper":
                    from kernel import paper_recovery
                    paper_recovery.record_call(a, entry, ending, result)
                    a["active_seconds"] = active()
            self._save(a)
            self.record.event("call_finished", a["id"], role=role, outcome=ending,
                              cost_usd=str(cost), seconds=round(seconds, 2),
                              output=brief(result.output))
            if ending == "stopped":
                status, reason = "stopped", STOPPED_REASON
                break
            if ending == "time_limit":
                status, reason = "limit_reached", self._time_reason(self._live(cfg).limits)
                break
            if ending == "checkpoint":
                self.record.event("experiment_output_checkpoint", a["id"], role=role)
                continue
            if ending == "quota" and self.gateway and self.gateway.hit == "per_call" and a.get("kind") == "experiment":
                self.record.event("experiment_call_checkpoint", a["id"], reason=self.gateway.hit_text)
                continue  # 单次调用切段；本次实验的人民币预算和总时长仍累计。
            if ending == "quota" and self.gateway and self.gateway.hit == "money":
                status, reason = "limit_reached", self.gateway.hit_text + "人民币预算已停，现场保留。"
                break
            if ending == "quota" and self.gateway and self.gateway.hit in ("per_call", "per_run"):
                # 这一次、这个 Run 的词元上限（ADR-0030）：等多久都一样，也不该连累别的 Run，所以不算套餐用完。
                status, reason = "limit_reached", (f"{self.gateway.hit_text}内核已停下，现场保留。要接着做，"
                                                   "先调高这个上限，再用 `sia resume`。")
                break
            if ending == "quota":
                # 这一家的套餐额度用完了（#95、#38）：不算失败。停下等重置（读数里有重置时间就用它，没有就一小时后再试），
                # 到点接着做；这期间新的工作先改用另一家。
                after = (result.quota or {}).get("after") or {}
                until = agents.tomorrow() if self.gateway and self.gateway.hit else \
                    after.get("resets_at") or time.time() + plan_usage.RETRY_SECONDS
                self._mark_exhausted(program, a, result.output, until)
                a["stop_kind"] = "plan"
                a["plan_wait"] = {"program": plan_usage.program_of(program), "until": until}
                status, reason = "stopped", (
                    f"{_role(role)}用的 {agents.plain(program)} 套餐额度用完了（它说：{brief(result.output, 120)}）。"
                    f"这不是这次工作做错了：内核停下等额度重置（约 {plan_usage.when(until).strip()}），现场和批准都保留；"
                    "正在运行的 SIA 到点会自己接着做，没有在运行的话用 `sia resume`。这期间不给它派新活，另一家照常。")
                break
            if ending == "login":  # 登录或凭据出问题（#22）：按叫停处理，可续做，不撤批准；停下派新活
                login_check.mark_broken(self, program, a, result.output)
                a["stop_kind"] = "login"
                status, reason = "stopped", (
                    f"{_role(role)}用的 {agents.plain(program)} 登录出了问题（它说：{brief(result.output, 160)}）。"
                    "这不是这次工作做错了：内核按叫停处理，现场保留，批准也保留。"
                    f"{login_check.what_to_do(self, program)}登录修好后，正在运行的 SIA 会自己接着做；"
                    "没有在运行的话用 `sia resume`。")
                break
            if money_left() < 0:
                status, reason = "limit_reached", self._money_reason(a, lim)
                break
            if ending == "timeout":
                status = "failed"
                reason = (f"{OUTCOME_PLAIN['timeout']}：{_role(role)}一次调用超过了单次超时"
                          f"（{duration(cfg.call_timeout_seconds)}）还没有结束，按失败处理。")
                if a.get("kind") == "paper":
                    reason += " 可在「模型与 API → 高级设置」调整单次调用超时后续做。"
                break
            if ending == "error":
                if a.get("kind") == "paper" and a.get("paper_retry", {}).get("auto"):
                    self.record.event("paper_model_retry", a["id"], **a["paper_retry"])
                    continue
                if a.get("kind") == "paper" and a.get("paper_retry", {}).get("reason"):
                    retry = a["paper_retry"]
                    status = "failed"
                    reason = (f"{retry['reason']}；已自动重试 {retry['count']} 次。"
                              f"保留{paper_recovery.STAGES[retry['step']]}现场，可从此步骤续做。")
                    break
                if a.get("kind") == "experiment":
                    task = a["experiment"]
                    task["agent_errors"] = task.get("agent_errors", 0) + 1
                    if task["agent_errors"] < 3:
                        self.record.event("experiment_agent_retry", a["id"], role=role, count=task["agent_errors"])
                        continue
                    task["agent_retry_wait"] = "模型连接连续3次调用失败，现场和费用记录保留。请检查模型服务后回答。错误摘要：" + brief(result.output, 300)
                    self._save(a)
                    try:
                        workflow_host.decision_maker(self).ask(task["agent_retry_wait"], "模型连接故障",
                            a["id"] + ":model-error:" + str(len(a["calls"])), attempt=a)
                    except decision.Waiting as e:
                        status, reason = "waiting", str(e)
                    else:
                        status, reason = "waiting", task["agent_retry_wait"]
                    break
                status, reason = "failed", f"{_role(role)}报错，这次尝试按失败收尾。它最后说：{brief(result.output)}"
                break
            if ending == "ok" and a.get("kind") == "experiment":
                a["experiment"]["agent_errors"] = 0
        a["active_seconds"] = active()
        # 干活一段成功、或防砖化检查一段做完：换版本流程还要接着处理，结束记录由它来写。
        more = (a.get("phase") == "work" and status == "succeeded") or a.get("phase") == "check"
        self._finish(a, status, reason, final=not more)
        self._clear_stop()
        code = {"succeeded": EXIT_OK, "failed": EXIT_FAILED}.get(status, EXIT_PAUSED)
        return code, attempt_text(a) + "\n" + _next_steps(status)

    @staticmethod
    def _time_reason(lim) -> str:
        return (f"到了每次尝试的时长上限（{duration(float(lim.per_attempt_seconds))}），内核已停下所有智能体，"
                "现场保留。")

    @staticmethod
    def _money_reason(a: dict, lim) -> str:
        return ("到了每次尝试的花费上限（兜底用的，内核配置 per_attempt_usd，按公开价折算，你不按它付钱）。"
                "内核已停下所有智能体，现场保留。要接着做，先调高 per_attempt_usd，再用 `sia resume`。")

    # ------------------------------------------------------------ 进程

    def _new_instance(self, a: dict, role: str, program: str = "claude-code",
                      login: Path | None = None) -> launcher.Instance:
        run_dir = self.home / "run" / a["id"]
        seq = len(list(run_dir.glob("*"))) + 1 if run_dir.exists() else 1
        state = run_dir / f"{seq:03d}-{role}"
        inst = launcher.Instance(role, Path(_ctx(a)["workspace"]), state, program, login, self.keychain,
                                 self.sandbox_read)
        launcher.prepare_state(inst, (self.kernel_dir,))
        return inst

    gateway: agents.Gateway | None = None  # 最近一次 _run_process 的模型转发（ADR-0030）；不经转发的是 None

    def _run_process(self, a: dict, inst: launcher.Instance, argv: list[str], stdin: str | None,
                     timeout: float, time_left, label: str = "", agent_login: bool = False) -> tuple[str, str, int]:
        """在沙箱里运行一个进程（_run_sandboxed）；OpenCode 的这一次另起模型转发，词元到顶就结束它，结局记 quota。"""
        self.gateway = None
        if agents.GATEWAY_BOOT not in argv:
            return self._run_sandboxed(a, inst, argv, stdin, timeout, time_left, label, agent_login)
        settings = agents.opencode_settings(workflow_host._raw_config(self).get("opencode"))
        money = None
        if a.get("kind") == "experiment":
            from kernel.experiment_budget import Budget
            money = Budget(self.runs_dir / a["id"], a["experiment"]["budget"])
        self.gateway = gw = (agents.Gateway(settings, self.kernel_dir, a["id"], money=money) if money is not None
                             else agents.Gateway(settings, self.kernel_dir, a["id"]))
        gw.start(inst.state_dir / agents.GATEWAY_SOCKET)
        try:
            kind, stdout, code = self._run_sandboxed(a, inst, argv, stdin, timeout,
                                                     lambda: 0.0 if gw.cut() else time_left(), label, agent_login)
        finally:
            gw.stop()
        return "quota" if gw.hit and kind == "time_limit" else kind, stdout, code

    def _run_sandboxed(self, a: dict, inst: launcher.Instance, argv: list[str], stdin: str | None,
                       timeout: float, time_left, label: str, agent_login: bool) -> tuple[str, str, int]:
        """在沙箱里运行一个进程，边等边看叫停、时长上限和超时。
        过程记录的文件名用 label（默认是实例的角色），例如内核自己跑的检查记成 NNN-checks.out。

        返回 (结局, 标准输出, 退出码)；结局是 finished / stopped / time_limit / timeout。"""
        log_dir = Path(a.get("log_dir") or self.runs_dir / a["id"])  # 早于过程记录的尝试没有 log_dir
        log_dir.mkdir(parents=True, exist_ok=True)
        seq = len(list(log_dir.glob("*.out"))) + 1
        out_file = log_dir / f"{seq:03d}-{label or inst.role}.out"
        env, fds = launcher.build_env(inst), ()
        if agent_login and inst.program == "claude-code" and not inst.keychain \
                and claude_login.has_token(self.kernel_dir):
            # Claude Code 的专用长期登录（#22）：令牌写进一个管道，只把读端交给实例；不进环境变量。
            r, w = os.pipe()
            try:
                os.write(w, claude_login.read_token(self.kernel_dir))
            finally:
                os.close(w)
            env["CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"], fds = str(r), (r,)
        with open(out_file, "wb") as out, open(out_file.with_suffix(".err"), "wb") as err:
            try:
                proc = subprocess.Popen(
                    launcher.sandboxed_argv(inst, argv, (self.kernel_dir,)), env=env, pass_fds=fds,
                    cwd=str(inst.write_zone), stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
            finally:
                for fd in fds:
                    os.close(fd)
            # 输出经管道由内核抄进记录文件，不把记录文件本身交给沙箱里的进程：记录在内核目录里，
            # 沙箱不许碰那里，连 fstat 都不行——node 启动时会对标准输出做 fstat，失败就直接崩
            # （第 277 次 Run，项目检查 `npm test` 退出码 -6）。
            quit = threading.Event()
            pumps = [threading.Thread(target=_pump, args=(src, dst, quit), daemon=True)
                     for src, dst in ((proc.stdout, out), (proc.stderr, err))]
            for t in pumps:
                t.start()
            a["agent_pgid"] = proc.pid
            self._save(a)
            if stdin is not None:
                try:
                    proc.stdin.write(stdin.encode())
                    proc.stdin.close()
                except BrokenPipeError:
                    pass
            deadline = time.monotonic() + timeout
            kind = "finished"
            while proc.poll() is None:
                if self._stop_requested():
                    kind = "stopped"
                elif time_left() <= 0:
                    kind = "time_limit"
                elif time.monotonic() >= deadline:
                    kind = "timeout"
                if kind != "finished":
                    self._end(proc)
                    break
                time.sleep(POLL_SECONDS)
            # 智能体自己结束了，它拉起的子进程也不许留下：不然审查之后它还能接着改实现区。
            _kill_group(proc.pid, signal.SIGKILL)
            self._clear(a, inst.attempt_dir)
            # 进程组都没了，管道随即读到头；等抄完再关记录文件。两路合用一个期限：有后代另起会话
            # 逃出进程组、还攥着管道时，不能让每次收尾都多等，更不能拖过叫停的时限。到点就关掉
            # 内核这一头，抄写线程随即结束，逃掉的后代再写会收到 EPIPE。
            deadline = time.monotonic() + PUMP_JOIN_SECONDS
            for t in pumps:
                t.join(max(0.0, deadline - time.monotonic()))
            quit.set()
            for t in pumps:
                t.join()  # 置位后最多再等一个轮询间隔
            for pipe in (proc.stdout, proc.stderr):
                pipe.close()
        a["agent_pgid"] = None
        self._save(a)
        return kind, out_file.read_text(), proc.returncode

    @staticmethod
    def _end(proc: subprocess.Popen) -> None:
        _kill_group(proc.pid, signal.SIGTERM)
        try:
            proc.wait(KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        _kill_group(proc.pid, signal.SIGKILL)
        proc.wait()

    def _call_agent(self, a: dict, team, role: str, prompt: str, budget: Decimal,
                    cfg: limits.KernelConfig, time_left, resume: dict | None = None,
                    station: dict | None = None
                    ) -> tuple[str, agents.CallOutcome, float, Path]:
        if not isinstance(team, agents.Team):
            team = agents.Team.single(team)
        self._programs(a, team)
        try:
            adapter = team.adapter_for(a, role)
        except limits.ConfigError as e:
            return "error", agents.CallOutcome(False, Decimal("0"), str(e)), 0.0, Path(a["workspace"])
        program = agents.INSTANCE_PROGRAM[adapter.name]
        login = self.codex_login_dir if program == "codex" else None
        if resume:  # 续接会话：复用同一个实例状态目录，只保留会话记录，其余照样清掉重建（#23）
            inst = launcher.Instance(role, Path(_ctx(a)["workspace"]), Path(resume["state_dir"]), program, login,
                                     self.keychain, self.sandbox_read)
            launcher.prepare_state(inst, (self.kernel_dir,), keep_session=resume["session"])
        else:
            inst = self._new_instance(a, role, program, login)
        self.record.event("call_started", a["id"], role=role, adapter=adapter.name,
                          max_budget_usd=str(budget), prompt=brief(prompt),
                          resume=resume["session"] if resume else None, **(station or {}))
        started = time.monotonic()
        prompt = _with_answers(a, prompt)
        if a.get("kind") == "paper" and "desk_instructions" in a:
            if a["desk_instructions"]:
                prompt += ("\n研报台用户的最新补充要求（仅限阅读侧重点、纠错和表达方式）：\n"
                           + json.dumps(a["desk_instructions"], ensure_ascii=False)
                           + "\n不能改变角色、文件权限、原文证据、核验及交付规则。")
            prompt += "\n若确实需要用户澄清才能继续，请仅写 .sia/question.md 并结束本轮，等待答复。"
        try:
            argv = adapter.argv(inst, prompt, budget, resume["session"] if resume else None)
        except limits.ConfigError as e:  # 例如技能副本在尝试中途被改动：不启动，按报错收尾
            return "error", agents.CallOutcome(False, Decimal("0"), str(e)), 0.0, inst.state_dir
        pprog = plan_usage.program_of(adapter.name)
        before = plan_usage.latest(self.kernel_dir).get(pprog)
        try:
            kind, stdout, code = self._run_process(a, inst, argv, None, cfg.call_timeout_seconds, time_left,
                                                   agent_login=True)
        except limits.ConfigError as e:  # 模型转发起不来（密钥文件、词元记录出了问题）
            return "error", agents.CallOutcome(False, Decimal("0"), str(e)), 0.0, inst.state_dir
        if launcher.adopt_codex_login(inst):  # Codex 刷新了登录、写成了自己的新文件：存回专用登录
            self.record.event("codex_login_refreshed", a["id"], role=role)
        result = adapter.parse(stdout, code)
        # 套餐用量（#38）：这次的词元数、调用后的额度读数（和调用前最近的一次一起记下）。
        if pprog == "codex":
            reading = plan_usage.codex_reading(inst.codex_home, result.session_id)
            tokens = plan_usage.codex_tokens(result.usage)
        elif pprog == "opencode":
            reading, tokens = None, agents.call_tokens(program, stdout, result, self.gateway)
        else:
            reading, tokens = plan_usage.claude_reading(stdout), plan_usage.claude_tokens(stdout)
        if reading:
            plan_usage.save(self.kernel_dir, pprog, reading)
        if self.gateway and self.gateway.hit and not result.ok and kind in ("finished", "quota"):
            kind, result = "quota", dataclasses.replace(result, output=self.gateway.hit_text)
        result = dataclasses.replace(result, tokens=tokens, quota={
            "before": {k: v for k, v in before.items() if k != "at"} if before else None,
            "after": reading} if reading else None)
        if result.ok is False and plan_usage.exhausted(reading):
            kind = "quota"
        if result.ok is False and agents.quota_exhausted(result):
            kind = "quota"
        elif result.ok is False and kind == "finished" and agents.login_failed(result):
            kind = "login"
        if kind == "finished":
            kind = ("checkpoint" if a.get("kind") == "experiment" and result.finish_reason == "length"
                    else "ok" if result.ok else "error")
        return kind, result, time.monotonic() - started, inst.state_dir

    def _triage(self, a: dict, kind: str, matter: str) -> tuple[str | None, str, str]:
        """运行一次分诊 Agent（ADR-0022）：返回（它写的 answer.md | None, 决定规则原文, 出错原因）。
        材料由内核递进去（角色说明、决定规则、目标取自当前运行版本；这件事的材料由调用方给），
        它只能写这个材料目录；用量和花费记在这次 Run 上。"""
        from kernel import projects, triage, versions
        spec = (workflow_host._raw_config(self).get("decision_maker") or {})
        store = versions.VersionStore(self.kernel_dir)
        current = store.current()
        tree = store.tree(current) if current is not None else None

        def doc(key: str, default: str) -> str | None:
            rel = spec.get(key) or default
            path = Path(rel) if Path(rel).is_absolute() else (tree / rel if tree else None)
            return triage.doc_text(path) if path else None
        role, policy = doc("role", triage.ROLE_DOC), doc("policy", "docs/agents/decision-policy.md")
        if role is None or policy is None:
            return None, "", "当前运行版本里没有分诊 Agent 的角色说明或决定规则，内核没有调用它"
        project = (a.get("order") or {}).get("desk", "")
        goal = (projects.goal_of(self, project) or f"（项目 {project} 还没有写目标）") if project else \
            doc("goal", triage.GOAL_DOC) or "（没有目标文档）"
        ws = Path(a["workspace"]).parent / f"{a['id']}-triage"
        shutil.rmtree(ws, ignore_errors=True)
        (ws / "review").mkdir(parents=True)
        for name, text in (("triage-role.md", role), ("decision-policy.md", policy),
                           ("goal.md", goal), ("matter.md", matter)):
            (ws / "review" / name).write_text(text)
        cfg, _ = self._config()
        team = agents.from_config(cfg.agent)
        name = spec.get("program") or (a.get("programs") or {}).get("reviewer") or team.slots[0]["reviewer"]
        adapter = team.adapters.get(name)
        if adapter is None:
            return None, policy, f"分诊 Agent 要用的程序 {name!r} 不在内核配置的 agent 里"
        program = agents.INSTANCE_PROGRAM[adapter.name]
        run_dir = self.home / "run" / a["id"]
        seq = len(list(run_dir.glob("*"))) + 1 if run_dir.exists() else 1
        inst = launcher.Instance(launcher.TRIAGE, Path(os.path.realpath(ws)), run_dir / f"{seq:03d}-triage", program,
                                 self.codex_login_dir if program == "codex" else None, self.keychain,
                                 self.sandbox_read)
        launcher.prepare_state(inst, (self.kernel_dir,))
        budget = max(self._live(cfg).limits.per_attempt_usd - Decimal(a["spent_usd"]), Decimal("0.01"))
        prompt = triage.prompt(kind, project)
        self.record.event("call_started", a["id"], role=launcher.TRIAGE, adapter=adapter.name,
                          max_budget_usd=str(budget), prompt=brief(prompt))
        started = time.monotonic()
        try:
            argv = adapter.argv(inst, prompt, budget, None)
        except limits.ConfigError as e:
            return None, policy, str(e)
        ending, stdout, code = self._run_process(a, inst, argv, None, cfg.call_timeout_seconds,
                                                 lambda: float("inf"), agent_login=True)
        result = adapter.parse(stdout, code)
        if ending == "finished":
            ending = "ok" if result.ok else "error"
        cost = result.session_total_usd or Decimal("0")
        a["spent_usd"] = str(Decimal(a["spent_usd"]) + cost)
        a["calls"].append({"role": launcher.TRIAGE, "program": adapter.name, "outcome": ending, "cost_usd": str(cost),
                           "seconds": round(time.monotonic() - started, 2), "session": result.session_id,
                           **({"tokens": t} if (t := agents.call_tokens(program, stdout, result, self.gateway)) else {})})
        self._save(a)
        self.record.event("call_finished", a["id"], role=launcher.TRIAGE, outcome=ending, cost_usd=str(cost),
                          seconds=round(time.monotonic() - started, 2), output=brief(result.output))
        answer = filelock.read_note(ws / "review", "answer.md")  # 不跟着链接走：它写的文字会进记录和评论
        if not answer:
            return None, policy, f"分诊 Agent 没有写出 answer.md（它最后说：{brief(result.output, 150)}）"
        return answer, policy, ""

    def _ask_orchestrator(self, a: dict, cfg: limits.KernelConfig, time_left) -> tuple[dict | None, str]:
        if a.get("kind") == "experiment":
            from kernel import experiments
            try:
                step = experiments.next_step(self, a, cfg, time_left)
            except decision.Waiting as e:
                return {"waiting": str(e)}, ""
            if "next" in step:
                pending = step["next"].get("_resume")
                step["next"] = workflow_host.sanitize_next(a, step["next"])
                if pending:
                    step["next"]["_resume"] = pending
            return step, ""
        if a.get("kind") == "paper":
            from kernel import papers
            step = papers.next_step(self, a, time_left)
            if "next" in step:
                pending = step["next"].get("_resume")
                step["next"] = workflow_host.sanitize_next(a, step["next"])
                if pending:
                    step["next"]["_resume"] = pending
            return step, ""
        if a.get("kind") == picking.KIND:  # 选活 Run 的下一步由内核定，不问编排方案（ADR-0024）
            return picking.next_step(self, a)
        inst = self._new_instance(a, launcher.ORCHESTRATOR)
        code_root = inst.state_dir / "code"
        src = Path(_ctx(a).get("code_dir") or cfg.sia_code_dir or DEFAULT_SIA_CODE_DIR)
        if src.is_dir():  # 候选版本可能把自己的代码删光了：那就给空目录，让它照常失败
            shutil.copytree(src, code_root / "sia", ignore=shutil.ignore_patterns("__pycache__"))
        else:
            (code_root / "sia").mkdir(parents=True)
        boot = ("import runpy, sys; sys.path.insert(0, sys.argv[1]); "
                "runpy.run_module('sia.orchestrate', run_name='__main__')")
        request = json.dumps(workflow_host.orchestrator_input(a), ensure_ascii=False)
        kind, stdout, code = self._run_process(a, inst, [sys.executable, "-I", "-c", boot, str(code_root)],
                                               request, ORCHESTRATOR_TIMEOUT_SECONDS, time_left)
        if kind in ("stopped", "time_limit"):
            return None, kind
        if kind == "timeout":
            return None, f"编排方案 {ORCHESTRATOR_TIMEOUT_SECONDS} 秒内没有给出下一步。"
        try:
            step = json.loads(stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError):
            return None, f"编排方案没有给出能看懂的下一步（退出码 {code}）。"
        from kernel import projects
        if why := projects.line_not_echoed(a, step):
            return None, why
        nxt = step.get("next") if isinstance(step, dict) else None
        if isinstance(nxt, dict) and nxt.get("role") in launcher.ROLES and isinstance(nxt.get("prompt"), str):
            return {"next": workflow_host.sanitize_next(a, nxt)}, ""
        if isinstance(step, dict) and isinstance(step.get("done"), dict):
            return step, ""
        if isinstance(step, dict) and isinstance(step.get("kernel"), dict):
            return {"kernel": step["kernel"]}, ""
        return None, "编排方案给出的下一步格式不对，或者指定了不存在的角色。"


def _ctx(a: dict) -> dict:
    """这一段用哪份需求、历史、现场和代码：防砖化检查时是检查用的那份（kernel/version_flow.py）。"""
    return a["check"] if a.get("phase") == "check" else a


def _role(role: str) -> str:
    return ROLE_PLAIN.get(role, role)


def _next_steps(status: str) -> str:
    if status == "waiting":
        return ("接下来你可以：用 `sia inbox` 看等你回答的事，用 `sia answer`、`sia accept` 或 `sia reject` "
                "逐项回答；都答完后用 `sia resume` 让它接着做（同一会话、同一次尝试）。也可以用 `sia abandon` 放弃。")
    if status in PENDING:
        return ("接下来你可以：用 `sia resume` 接着做（仍算同一次尝试，用量合并计算；如果是上限挡住的，"
                "要先调高上限），或用 `sia abandon` 放弃（现场保留）。")
    return ""
