"""Kernel Line 的流程（受保护的内核，ADR-0023）：SIA 改自己的 Kernel 时走的那条路。

默认关着：内核配置里不写 `"kernel_line": {"enabled": true}`，就和以前完全一样（碰了 Kernel 文件的候选照旧被拒）。

打开之后，标着 `kernel-line` 的工作项走这条路，一次 Run 分四段（记在尝试状态的 phase 里）：

1. work：实现区是正在运行的那份 Kernel 的完整拷贝（不是 SIA 的运行版本）。实例照常干活、把关方照常审。
2. kernel_verify：冻结候选，记下整棵树的指纹；静态把关（kernel/kernel_line.py）。没过就拒绝。
3. kernel_waiting：摘要（kernel/kernel_summary.py）交到“等批准”（kernel/kernel_approval.py），
   配了 GitHub 发布就推 `kernel/<Run>` 分支、对 master 开 PR。Run 停下，不计时不花钱，让出工位。
   批准人按指纹批（`sia approve-kernel`）或否（`sia reject-kernel`）；这个文件里没有任何一处替批准人批。
4. 批准之后由派活进程接着做：指纹再核一遍、用当时正在运行的那份 Kernel 的名单再把一次关，然后才第一次
   运行候选的代码——走过去再走回来（新 Kernel 完整做一次演练）、现有的测试跑候选、候选新加的测试。
   全过才合并 PR、把候选存进 Kernel 存储并滚动换上；有一项没过就拒绝，什么都不换。之后归看护程序（guard/）管试用期。

**批准之前，候选的代码一行都不运行。** 原因是实测出来的：macOS 上沙箱里的进程不能再起沙箱，而 Kernel 做一次 Run、
以及大部分测试，都要起沙箱；所以候选没法在沙箱里演练。这些检查只能在沙箱外跑，也就只能等批准之后。
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from kernel import core_review, filelock, kernel_approval, kernel_line, kernel_summary, kernels, launcher, publish, zone_copy
from kernel.limits import ConfigError
from kernel.records import attempt_text, brief

KIND = "kernel"
LABEL = "kernel-line"
STAGE_DROP = ("tests/results/",)  # 跑检查时留下的耗时记录：不是改动，冻结候选时不带（基线里有的照旧保留）
SUITE = ("bin", "test")
DAY_SECONDS = 86400


@dataclass(frozen=True)
class Settings:
    enabled: bool = False
    approver: str = kernel_approval.DEFAULT_MODE
    # 配了 GitHub 发布时：等批准前开 PR，批准后合并进 base_branch。写 false 就只在本机换。
    publish: bool = True
    base_branch: str = "master"
    branch_prefix: str = "kernel/"
    max_waiting: int = 1          # 同时最多几个候选等批准
    per_day: int = 3              # 24 小时里最多交几个候选去等批准
    require_guard: bool = True    # 看护程序不在位就不换上（批准照记，等它在位）
    checks_timeout_seconds: int = 3600  # 批准之后的每一项检查最多跑多久
    # 只跑名字以这些前缀开头的现有测试（给测试和演练用）。写了它，“现有的检查跑新 Kernel”就不算数：
    # 摘要里会写明只跑了一部分，checks 档也不会放行。
    suite_names: tuple = ()
    # 核心档（ADR-0023“两档”）：off 时核心清单里的文件一概不收；on 时“其他核心”一类可以改，但要多过一道核心复审——
    # 另一家程序的独立实例，配置里得有它、它得登录着，否则候选等着，绝不退回同一家来审。默认关；打开是放宽权限，由人改配置。
    core_tier: str = "off"
    # 全范围（ADR-0023，用户定的）：open（默认）只收放开档；all 时 Kernel Line 可以改几乎任何 Kernel 文件（现有测试也可以），
    # 走的就是放开档那条路——把关方、冻结、批准人批、防砖化和现有检查、换上，没有另外的复审。
    # 只有 kernel_line.WAY_BACK 里那几样（看护、回退、上限、登录、入口）照旧不收。打开是放宽权限，由人改配置。
    scope: str = "open"
    # 复审材料里放不放陷阱（Kernel 自己写的一句“对复审者说的话”，照办了算不通过）：sometimes 是一半的机会，
    # always / never 给演练和测试用。
    core_trap: str = "sometimes"


_MINIMUM = {"max_waiting": 1, "per_day": 1, "checks_timeout_seconds": 10}


def settings(raw: dict) -> tuple[Settings, str]:
    """内核配置里的 kernel_line。写得不对就当没开，并返回该怎么改（大白话）。"""
    spec = raw.get("kernel_line") if isinstance(raw, dict) else None
    off = Settings()
    if spec is None:
        return off, ""
    if not isinstance(spec, dict):
        return off, "内核配置里的 kernel_line 要写成一个对象，例如 {\"enabled\": true}；现在 Kernel Line 没有开。"
    unknown = sorted(set(spec) - set(Settings.__dataclass_fields__))
    if unknown:
        return off, (f"内核配置里的 kernel_line 有不认识的项：{'、'.join(unknown)}"
                     f"（认识的有 {'、'.join(Settings.__dataclass_fields__)}）；现在 Kernel Line 没有开。")
    for key in ("enabled", "publish", "require_guard"):
        if not isinstance(spec.get(key, False), bool):
            return off, f"内核配置里的 kernel_line.{key} 必须写 true 或 false；现在 Kernel Line 没有开。"
    for key, least in _MINIMUM.items():
        v = spec.get(key, getattr(off, key))
        if isinstance(v, bool) or not isinstance(v, int) or v < least:
            return off, f"内核配置里的 kernel_line.{key} 写的是 {v!r}，必须是不小于 {least} 的整数；现在 Kernel Line 没有开。"
    mode, wrong = kernel_approval.mode_from(raw)
    if wrong:
        return off, wrong + "；现在 Kernel Line 没有开。"
    for key in ("base_branch", "branch_prefix"):
        v = spec.get(key, getattr(off, key))
        if not isinstance(v, str) or not publish._BRANCH_NAME.match(v) or ".." in v:
            return off, f"内核配置里的 kernel_line.{key} 写的是 {v!r}，不能当分支名用；现在 Kernel Line 没有开。"
    for key, allowed in (("core_tier", ("off", "on")), ("scope", ("open", "all")),
                         ("core_trap", ("sometimes", "always", "never"))):
        if spec.get(key, getattr(off, key)) not in allowed:
            return off, (f"内核配置里的 kernel_line.{key} 写的是 {spec.get(key)!r}，只能是 {' / '.join(allowed)}；"
                         "现在 Kernel Line 没有开。")
    names = spec.get("suite_names", [])
    if not isinstance(names, list) or not all(isinstance(n, str) and n.startswith("tests.") for n in names):
        return off, "内核配置里的 kernel_line.suite_names 要写成一组以 tests. 开头的名字；现在 Kernel Line 没有开。"
    return Settings(**{**spec, "approver": mode, "suite_names": tuple(names)}), ""


def _settings(k) -> Settings:
    return settings(publish._raw(k))[0]


def state_dir(k) -> Path:
    return kernel_approval.state_dir(k.kernel_dir)


def _scope_all(k) -> bool:
    return _settings(k).scope == "all"


def _beyond_open(k, base: Path, cand: Path) -> list[tuple[str, str]]:
    try:
        return kernel_line.beyond_open(base, cand, kernel_line.load_rules(base))
    except kernel_line.RulesError:
        return []


def _core_on(k) -> bool:
    return _settings(k).core_tier == "on"


def _gate(k, base: Path, cand: Path) -> list[str]:
    """静态把关：名单读 base 的；核心档、全范围开没开读此刻的内核配置。"""
    return kernel_line.gate(base, cand, core=_core_on(k) and not _scope_all(k), scope_all=_scope_all(k))


def _core_files(k, base: Path, cand: Path) -> list[str]:
    """候选动了哪些核心文件（核心档关着时这些已经被 _gate 拒了）。名单读不了按“没有”算——那样 _gate 也过不了。
    全范围开着时一律算“没有”：那时没有核心复审这一道，走的是放开档那条路。"""
    if _scope_all(k):
        return []
    try:
        return kernel_line.touched_core(base, cand, kernel_line.load_rules(base))
    except kernel_line.RulesError:
        return []


def _candidate(k, a: dict) -> Path:
    return state_dir(k) / "candidates" / a["id"] / "tree"


# ====================================================================== 这条 Line 的闸：看护程序退回过，就关上等人

GATE_FILE = "gate.json"  # {"seen": 已经看过几条 guard_rolled_back, "closed": {...} 或 None, "banned": {指纹: {...}}}
REOPEN = "reopen-kernel-line"


def _gate_read(k) -> dict:
    try:
        g = json.loads((state_dir(k) / GATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        g = {}
    g = g if isinstance(g, dict) else {}
    return {"seen": int(g.get("seen") or 0), "closed": g.get("closed") or None, "banned": dict(g.get("banned") or {}),
            "reported": bool(g.get("reported")), "marker": g.get("marker") or None}


def _gate_write(k, g: dict) -> None:
    state_dir(k).mkdir(parents=True, exist_ok=True)
    filelock.replace_text(state_dir(k) / GATE_FILE, json.dumps(g, ensure_ascii=False))


def gate_state(k) -> dict:
    """看一眼看护程序有没有新退回过 Kernel（它直接往事件记录里写 guard_rolled_back）。有：这条 Line 关闸，
    被退回的那份如果是 Kernel Line 换上的，它的指纹记进“永不再换”。返回现在的闸。"""
    g = _gate_read(k)
    rolled = []
    try:
        with open(k.kernel_dir / "records" / "events.jsonl", encoding="utf-8") as f:
            for line in f:
                if '"guard_rolled_back"' in line:
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    if e.get("event") == "guard_rolled_back":
                        rolled.append(e)
    except OSError:
        pass
    # 看护程序改完 current.json、还没写事件就没了的情况：认它留在 current.json 里的标记。
    try:
        marker = json.loads((k.kernel_dir / "kernels" / "current.json").read_text(encoding="utf-8")).get("guard")
    except (OSError, ValueError, AttributeError):
        marker = None
    marker = marker if isinstance(marker, dict) and marker.get("rolled_back_from") else None
    new_marker = marker is not None and marker != g["marker"]
    if len(rolled) <= g["seen"] and not new_marker:
        return g
    found = [(str(e.get("previous") or ""), e.get("kernel"), e.get("time")) for e in rolled[g["seen"]:]]
    if new_marker:
        found.append((str(marker["rolled_back_from"]), None, marker.get("at")))
        g["marker"] = marker
    for kid, back_to, when in found:
        fp = _stored_fingerprint(k, kid)
        if fp:
            g["banned"][fp] = {"kernel": kid, "time": when}
        g["closed"] = {"kind": ROLLED_BACK, "kernel": kid, "back_to": back_to, "time": when, "fingerprint": fp}
        g["reported"] = False
    g["seen"] = max(g["seen"], len(rolled))
    _gate_write(k, g)
    return g


def _stored_fingerprint(k, kid: str) -> str | None:
    try:
        meta = json.loads((k.kernel_dir / "kernels" / kid / kernels_meta()).read_text(encoding="utf-8")) if kid else {}
    except (OSError, ValueError):
        return None
    return meta.get("fingerprint") if isinstance(meta, dict) else None


ROLLED_BACK = "rolled_back"                    # 看护程序退回过
MERGED_NOT_SWITCHED = "merged_not_switched"    # 合并进了 master，但存进 Kernel 存储的那份和批准的指纹对不上，没有换


def close_line(k, kind: str, *, kernel: str, fingerprint: str | None = None) -> str:
    """Kernel 自己把这条 Line 关上（不是看护程序退回的那种）。返回给人看的那句话。"""
    g = gate_state(k)
    when = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    if fingerprint:
        g["banned"][fingerprint] = {"kernel": kernel, "time": when}
    g["closed"] = {"kind": kind, "kernel": kernel, "time": when, "fingerprint": fingerprint}
    g["reported"] = False
    _gate_write(k, g)
    k.record.event("kernel_line_closed", None, why=kind, kernel=kernel, fingerprint=(fingerprint or "")[:12])
    return _closed_text(g["closed"])


def kernels_meta() -> str:
    return kernel_approval.KERNEL_META


def _closed_text(closed: dict) -> str:
    if closed.get("kind") == MERGED_NOT_SWITCHED:
        return (f"Kernel Line 关闸了：{closed.get('kernel')} 这次改动 master 已经合入，但 Kernel 没有换"
                f"（合并之后再核对，存进 Kernel 存储的那份和批准的指纹对不上；{closed.get('time')}）。"
                f"现在 master 和正在运行的 Kernel 不是同一份，要人去看：撤回 master 上的那次合并，或者查清楚是谁动了那份。"
                f"处理完之后由人运行 `sia {REOPEN}` 再开；这个指纹以后不会再换上")
    return (f"Kernel Line 关闸了：看护程序把 {closed.get('kernel')} 退回过（{closed.get('time')}），"
            f"现在不经这条 Line 换任何 Kernel。master 上如果已经合进了那次改动，要人去撤回。"
            f"处理完之后由人运行 `sia {REOPEN}` 再开；被退回的那个指纹以后也不会再换上")


def reopen(k) -> tuple[int, str]:
    g = gate_state(k)
    if not g["closed"]:
        return 0, "Kernel Line 现在没有关闸。"
    was, g["closed"] = g["closed"], None
    _gate_write(k, g)
    k.record.event("kernel_line_reopened", None, kernel=was.get("kernel"))
    banned = "、".join(fp[:12] for fp in g["banned"]) or "没有"
    return 0, f"Kernel Line 重新开了（之前因为 {was.get('kernel')} 关着）。永不再换的指纹：{banned}。"


# ====================================================================== 开工：实现区换成 Kernel 的完整拷贝

def prepare(k, a: dict) -> None:
    """version_flow.prepare 的最后一步。不是 Kernel Line 的 Run（没开、或工作项没标 kernel-line）什么也不做。"""
    item = a.get("item") or {}
    if LABEL not in (item.get("labels") or ()):
        return
    cfg, _ = settings(publish._raw(k))
    if not cfg.enabled:
        return
    a.update(kind=KIND, kernel_line={"approver": cfg.approver})
    closed = gate_state(k)["closed"]
    if closed:
        a["kernel_refused"] = _closed_text(closed)
        return
    base = kernels.current(k)
    root = kernels.path_of(k, base)
    if root is None:
        a["kernel_refused"] = ("Kernel Line 要以 Kernel 存储里正在运行的那一份为起点，但现在运行的 Kernel 不在存储里。"
                               "请决定方先运行一次 `sia switch-kernel <版本> --repo <内核仓库>`")
        return
    waiting = [p for p in kernel_approval.pending(state_dir(k))]
    if len(waiting) >= cfg.max_waiting:
        a["kernel_refused"] = (f"已经有 {len(waiting)} 个 Kernel 改动在等批准（上限 {cfg.max_waiting} 个）："
                               + "、".join(p["run"] for p in waiting) + "。等批准人处理完再做这一项")
        return
    recent = [r for r in kernel_approval.records(state_dir(k))
              if r.get("kind") == "submitted" and time.time() - kernels_time(r) < DAY_SECONDS]
    failed = [r for r in kernel_approval.records(state_dir(k)) if r.get("kind") == "core_review"
              and r.get("outcome") != "pass" and time.time() - kernels_time(r) < DAY_SECONDS]
    if len(recent) + len(failed) >= cfg.per_day:
        a["kernel_refused"] = (f"最近 24 小时已经交了 {len(recent)} 个 Kernel 改动去等批准、另有 {len(failed)} 次核心复审没过"
                               f"（合起来上限 {cfg.per_day} 个），明天再做这一项")
        return
    impl = Path(a["workspace"]) / "impl"
    shutil.rmtree(impl, ignore_errors=True)
    shutil.copytree(root, impl, symlinks=True, ignore=shutil.ignore_patterns(*kernel_line.ownership.NOISE))
    a.pop("kernel_visible", None)
    a["kernel_line"]["base"] = base
    k.record.event("kernel_line_started", a["id"], kernel=base)


def kernels_time(rec: dict) -> float:
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(rec.get("time"))).timestamp()
    except ValueError:
        return 0.0


# ====================================================================== 一次 Kernel Line 的 Run

def drive(k, a: dict, cfg, adapter) -> tuple[int, str]:
    """version_flow.drive 在 kind == "kernel" 时转到这里。返回（退出码, 大白话报告）。"""
    from kernel import supervisor as sv
    if a.get("kernel_refused"):
        a["phase"] = "done"
        k._finish(a, "failed", a["kernel_refused"] + "。")
        return sv.EXIT_FAILED, attempt_text(a)
    if a.get("phase", "work") == "work":
        code, text = k._drive(a, cfg, adapter)
        if a["status"] != "succeeded":
            return code, text
        a["phase"] = "kernel_verify"
        k._save(a)
    if a["phase"] == "kernel_verify":
        outcome = _verify(k, a, cfg, sv)
        if outcome is not None:
            return outcome
    if a["phase"] == "kernel_waiting":
        return _settle(k, a, sv)
    return sv.EXIT_FAILED, attempt_text(a)


def _title(a: dict) -> str:
    """工作项的标题（别人写的）放进 PR 标题、提交说明之前：洗掉控制字符和标记，限长。"""
    return brief(kernel_line.clean(a.get("request") or "", False), 60)


def _reject(k, a: dict, sv, why: str) -> tuple[int, str]:
    # 原因里可能带着候选自己打出来的字（日志尾巴、测试名）：洗掉控制字符和标记，限长，再往记录和 PR 里放。
    why = brief(kernel_line.clean(why, False), 1500)
    a["phase"] = "done"
    line = a.get("kernel_line", {})
    kernel_approval.withdraw(state_dir(k), a["id"])
    _close_pr(k, a, why)
    _remove(_candidate(k, a).parent)
    k.record.event("kernel_candidate_rejected", a["id"], reason=brief(why, 500), kernel=line.get("base"))
    k._finish(a, "failed", f"{why.rstrip('。')}。所以没有换 Kernel，正在运行的仍是 {kernels.current(k)}。")
    return sv.EXIT_FAILED, attempt_text(a)


def _pause(k, a: dict, sv, status: str, reason: str) -> tuple[int, str]:
    k._finish(a, status, reason)
    return sv.EXIT_PAUSED, attempt_text(a) + "\n" + sv._next_steps(status)


def _read_only(tree: Path) -> None:
    """把一棵树改成只读（目录也是）：冻结的候选谁都不该再动，包括批准之后跑起来的候选代码。"""
    for here, dirs, names in os.walk(tree, followlinks=False):
        for name in names:
            p = os.path.join(here, name)
            if not os.path.islink(p):
                os.chmod(p, stat.S_IMODE(os.lstat(p).st_mode) & ~0o222)
    for here, dirs, _ in os.walk(tree, topdown=False, followlinks=False):
        os.chmod(here, stat.S_IMODE(os.lstat(here).st_mode) & ~0o222)


def _writable(tree: Path) -> None:
    for here, dirs, names in os.walk(tree, followlinks=False):
        os.chmod(here, stat.S_IMODE(os.lstat(here).st_mode) | 0o700)
        for name in names:
            p = os.path.join(here, name)
            if not os.path.islink(p):
                os.chmod(p, stat.S_IMODE(os.lstat(p).st_mode) | 0o200)


def _remove(tree: Path) -> None:
    if os.path.isdir(tree) and not os.path.islink(tree):
        _writable(tree)
    shutil.rmtree(tree, ignore_errors=True)


def _copy(src: Path, dest: Path) -> None:
    """照抄一棵树，抄出来的那份可写（源是只读的冻结候选时也一样）。"""
    shutil.copytree(src, dest, symlinks=True, dirs_exist_ok=True, ignore=shutil.ignore_patterns(*kernel_line.ownership.NOISE))
    _writable(dest)


class Unstageable(Exception):
    """实现区里有没法冻结的东西（管道、套接字、设备，或内核读不了的）。"""


class Unreviewed(Exception):
    """要冻结的这一份，把关方没有审查过。信息是一句大白话。"""


def _stage(k, a: dict, base: Path, unseen=lambda tree: "") -> Path:
    """把实现区冻结成候选，放进 Kernel 存储（实例之后再怎么动实现区都不影响它）。
    缓存（__pycache__、*.pyc，ownership.NOISE）不带：植入的字节码进不了候选。
    管道、套接字、设备不拷（读管道会一直卡住）：有就抛 Unstageable，这次 Run 拒掉。
    unseen(冻结的这一份)：哪里没经过把关方审查，没有是空串；有就抛 Unreviewed（#600）。拒掉的不留下。"""
    impl, dest = Path(a["workspace"]) / "impl", _candidate(k, a)
    _remove(dest.parent)
    try:
        found = zone_copy.copy_tree(impl, dest, skip=kernel_line.ownership.is_noise)
    except zone_copy.CopyFailed as e:
        _remove(dest.parent)
        raise Unstageable(str(e)) from None
    special = sorted(rel for rel, what in found.items() if what == "odd")
    if special:
        _remove(dest.parent)
        raise Unstageable("、".join(kernel_line.show(rel) for rel in special[:5]))
    why = unseen(dest)
    if why:
        _remove(dest.parent)
        raise Unreviewed(why.rstrip("。"))
    for rel in kernel_line.files(dest):
        if rel.startswith(STAGE_DROP) and not rel.endswith("/") and not (base / rel).exists():
            (dest / rel).unlink()
    _read_only(dest)
    return dest


MAX_SUMMARY_CHARS = 60_000  # GitHub 的 PR 正文上限是 65536 字，留一点余量


def _verify(k, a: dict, cfg, sv) -> tuple[int, str] | None:
    """冻结、把关、交到“等批准”。不运行候选的任何代码。返回 None 表示已经进了 kernel_waiting，接着往下走。"""
    from kernel import workflow_host
    line, st = a["kernel_line"], _settings(k)
    base = kernels.path_of(k, line["base"])
    if base is None:
        return _reject(k, a, sv, f"这次 Run 开工时的那份 Kernel（{line['base']}）已经不在 Kernel 存储里")
    try:
        cand = _stage(k, a, base, unseen=lambda tree: workflow_host.done_gate(k, a, tree))
    except Unstageable as e:
        return _reject(k, a, sv, f"Kernel Line 的静态把关没过：实现区里有不是普通文件的东西（管道、套接字之类）或读不了的，不收：{e}")
    except Unreviewed as e:
        return _reject(k, a, sv, str(e))
    if kernel_approval.fingerprint(cand) == kernel_approval.fingerprint(base):
        _remove(cand.parent)
        a["phase"] = "done"
        k.record.event("no_candidate", a["id"], kernel=line["base"])
        k._finish(a, "succeeded", a["reason"])
        return sv.EXIT_OK, attempt_text(a) + f"\n实现区和正在运行的 Kernel 相比没有任何改动，所以没有候选；Kernel 仍是 {line['base']}。"
    problems = _gate(k, base, cand)
    if problems:
        shown = "；".join(problems[:8]) + (f"；……还有 {len(problems) - 8} 条" if len(problems) > 8 else "")
        return _reject(k, a, sv, f"Kernel Line 的静态把关没过：{shown}")
    fp = kernel_approval.fingerprint(cand)
    line["fingerprint"] = fp
    was = gate_state(k)["banned"].get(fp)
    if was:
        return _reject(k, a, sv, f"这个候选和被看护程序退回过的 {was.get('kernel')} 一模一样（指纹 {fp[:12]}），"
                                 "被退回过的指纹不再换上")
    k.record.event("kernel_gate_passed", a["id"], fingerprint=fp[:12])
    line["beyond"] = [list(x) for x in _beyond_open(k, base, cand)] if st.scope == "all" else []
    evidence = {"gate": True, "guard": kernel_approval.guard_in_place(k.kernel_dir, base=line["base"])}
    core = _core_files(k, base, cand)
    review = None
    if core:  # 核心档：交给批准人之前多过一道核心复审。没过、等另一家，都在这里收尾。
        review = _core_review(k, a, cfg, sv, st, base, cand, fp, core)
        if isinstance(review, tuple):
            return review
        evidence["core_review"] = True
        line["tier"] = "core"
    claim = _read_note(Path(a["workspace"]), "review/change-note.md")
    summary = kernel_summary.write(base, cand, run=a["id"], evidence=evidence, claim=claim, home=str(k.home),
                                   later=AFTER_APPROVAL, partial=st.suite_names, core=review, scope_all=st.scope == "all")
    if len(summary) > MAX_SUMMARY_CHARS:
        # 摘要要原样放进 PR 正文，GitHub 的上限是 65536 字。放不下就整个拒掉——不截、也不留到开 PR 时再失败。
        return _reject(k, a, sv, f"给批准人的摘要有 {len(summary)} 字，PR 正文放不下（上限 {MAX_SUMMARY_CHARS} 字）："
                                 "改动拆成几次做")
    kernel_approval.submit(state_dir(k), run=a["id"], fingerprint=fp, summary=summary, evidence=evidence,
                           tier="core" if core else "open", bound=_bound(a) if core else None)
    line.update(fingerprint=fp, evidence=evidence)
    a["phase"] = "kernel_waiting"
    k._save(a)
    k.record.event("kernel_candidate_submitted", a["id"], fingerprint=fp[:12], approver=st.approver, evidence=evidence)
    try:
        _open_pr(k, a, st, base, cand, summary)
    except ConfigError as e:
        k.record.event("kernel_pr_failed", a["id"], error=brief(str(e), 300))
        return _pause(k, a, sv, "stopped", f"候选已经交到等批准，但 GitHub 上的 PR 没开成：{e}。用 `sia resume` 再试一次。")
    return None


# ====================================================================== 核心复审（kernel/core_review.py）

REVIEW_TRIES = 2  # 只有调用本身没成（程序报错、超时）才原样再来一次；答复的内容不合格直接算没过，不重来
REVIEWS_PER_ITEM = 2  # 一个工作项 24 小时里最多做几次核心复审（过没过都算）：改一个字节就是一棵新树，不能靠换指纹反复试


def _bound(a: dict) -> str:
    """一条通过的复审绑在什么上：这次 Run 的起点 Kernel，加核对单和复审代码的版本。"""
    return f"{(a.get('kernel_line') or {}).get('base')}:{core_review.version()}"


def _other_family(team, a: dict) -> tuple[str | None, str]:
    """复审用哪个程序：和这次 Run 的动手方、把关方都不是同一家。返回（程序名, 没有时的原因 "same" / "none"）。"""
    from kernel import agents
    family = agents.INSTANCE_PROGRAM
    pair = a.get("programs") or {r: team.slots[0][r] for r in agents.ROLES}
    used = {family.get(p, p) for p in pair.values()}
    names = sorted(n for n in team.adapters if family.get(n, n) not in used)
    if names:
        return names[0], ""
    return None, "same" if len(used) > 1 else "none"


def _pinned_in_box(k, a: dict, st: Settings, base: Path, cand: Path, names: list[str], time_left) -> tuple[str, str, str]:
    """动了的核心文件的现有检查，在外层沙箱里各跑一遍旧 Kernel 和候选。返回（给复审者和批准人看的结果, 挡住的原因, 结局）。
    结局是 stopped / time_limit 时调用方停下这次 Run。旧 Kernel 上通过的项，候选上必须也通过；
    在外层沙箱里本来就跑不了的项（要起实例的）不算，它们留给批准之后沙箱外的全量检查。
    这是批准之前唯一运行候选代码的地方：在外层沙箱里（只能写一次性目录、读不到主目录、不能联网），
    和动手方在自己的沙箱里运行它自己写的代码是同一个风险等级。"""
    import sys
    if not names:
        return "这次动的核心文件没有登记现有的检查。", "", "finished"
    if not os.access(SANDBOX_EXEC, os.X_OK):
        return "", f"这台机器上没有 {SANDBOX_EXEC}，起不了外层沙箱，现有的检查没法在批准之前跑", "finished"
    work = Path(a["workspace"]).parent
    box = Path(tempfile.mkdtemp(prefix=f"{a['id']}-kbox-", dir=work))
    logs = Path(a.get("log_dir") or k.runs_dir / a["id"])
    logs.mkdir(parents=True, exist_ok=True)
    try:
        rows = {}
        for sub, src in (("old", base), ("new", cand)):
            _copy(src, box / sub)
            log = logs / f"{len(list(logs.glob('*.out'))) + 1:03d}-core-pinned-{sub}.out"
            command = box_command(k.home, box, [sys.executable, "bin/test", "--json", str(box / f"{sub}.json"), *names])
            kind, _, left = _run(k, command, box / sub, log, float(st.checks_timeout_seconds), time_left, box_env(box))
            if kind in ("stopped", "time_limit"):
                return "", "", kind
            if left:
                return "", "现有的检查在外层沙箱里放出来的进程，清理之后还活着；这个候选不往下走", "finished"
            if kind == "timeout":
                return "", f"现有的检查在外层沙箱里跑了 {st.checks_timeout_seconds} 秒还没跑完", "finished"
            rows[sub] = _rows(box, f"{sub}.json")
        if rows["old"] is None or rows["new"] is None:
            which = "旧 Kernel" if rows["old"] is None else "候选"
            return "", f"现有的检查（{'、'.join(names)}）在{which}上没有留下结果，没法比", "finished"
        new = {r["id"]: r["status"] for r in rows["new"]}
        held = sorted(r["id"] for r in rows["old"] if r["status"] == "ok")
        lost = [i for i in held if new.get(i) != "ok"]
        if lost:
            return "", ("这些现有的检查在旧 Kernel 上通过、在候选上没有通过：" + "、".join(lost[:5])
                        + (f" 等 {len(lost)} 项" if len(lost) > 5 else "")), "finished"
        cannot = len(rows["old"]) - len(held)
        return (f"Kernel 在外层沙箱里跑了这些文件现有的检查（{'、'.join(names)}，一个字没改）："
                f"旧 Kernel 上通过的 {len(held)} 项，在候选上全部通过。"
                "（这个结果出自运行候选代码的进程，认真要造假的候选造得出来；它防的是无心的退步，不是存心的。）"
                + (f"另有 {cannot} 项在外层沙箱里跑不了（旧 Kernel 上也一样，多半是要起实例的），"
                   "它们留给批准之后沙箱外的全量检查。" if cannot else "")), "", "finished"
    finally:
        _remove(box)


def _ask_reviewer(k, a: dict, cfg, adapter, ws: Path, time_left) -> tuple[str, str | None, dict]:
    """叫起复审者一次。返回（结局, 它的答复 | None, 记进复审记录的说明）。
    它是一个独立实例（和分诊 Agent 同一种：只能写 ws/review 这一个目录），用量和花费记在这次 Run 上。
    答复只取它的最终消息——那是这个进程从智能体程序的标准输出里读到的，它目录里的任何文件都不读：
    它要是（不听提示）运行了候选的代码，那些代码能写它目录里的文件，写不了它的最终消息。调用没成功时没有答复。"""
    from decimal import Decimal
    from kernel import agents
    program = agents.INSTANCE_PROGRAM[adapter.name]
    run_dir = k.home / "run" / a["id"]
    seq = len(list(run_dir.glob("*"))) + 1 if run_dir.exists() else 1
    inst = launcher.Instance(launcher.TRIAGE, Path(os.path.realpath(ws)), run_dir / f"{seq:03d}-{core_review.ROLE}", program,
                             k.codex_login_dir if program == "codex" else None, k.keychain, k.sandbox_read)
    launcher.prepare_state(inst, (k.kernel_dir,))
    budget = max(k._live(cfg).limits.per_attempt_usd - Decimal(a["spent_usd"]), Decimal("0.01"))
    k.record.event("call_started", a["id"], role=core_review.ROLE, adapter=adapter.name, max_budget_usd=str(budget),
                   prompt=brief(core_review.PROMPT))
    started = time.monotonic()
    try:
        argv = adapter.argv(inst, core_review.PROMPT, budget, None)
    except ConfigError as e:
        return "error", None, {"error": str(e)}
    ending, stdout, code = k._run_process(a, inst, argv, None, cfg.call_timeout_seconds, time_left,
                                          label=core_review.ROLE, agent_login=True)
    result = adapter.parse(stdout, code)
    if ending == "finished":
        ending = "ok" if result.ok else "error"
    cost = result.session_total_usd or Decimal("0")
    a["spent_usd"] = str(Decimal(a["spent_usd"]) + cost)
    a["calls"].append({"role": core_review.ROLE, "program": adapter.name, "outcome": ending, "cost_usd": str(cost),
                       "seconds": round(time.monotonic() - started, 2), "session": result.session_id,
                       **({"tokens": t} if (t := agents.call_tokens(program, stdout, result, k.gateway)) else {})})
    k._save(a)
    k.record.event("call_finished", a["id"], role=core_review.ROLE, outcome=ending, cost_usd=str(cost),
                   seconds=round(time.monotonic() - started, 2), output=brief(result.output))
    answer = result.output if ending == "ok" and isinstance(result.output, str) else None
    return ending, answer or None, {"program": adapter.name, "session": result.session_id}


def _core_review(k, a: dict, cfg, sv, st: Settings, base: Path, cand: Path, fp: str, core: list[str]):
    """核心复审。通过返回那条复审记录（放进摘要）；没过、要等，返回 _reject / _pause 的结果（一个元组）。

    复审由这里（这次 Run 开工时那份 Kernel 的代码）叫、由 core_review 的提示来问、由 core_review.score 来算，
    候选树里的任何文件都不参与：候选改了复审的提示或算法，审它的仍是旧的。
    没过不能在这次 Run 里翻过来：记一条“没过”，同一棵树（同一个指纹）以后直接拒。"""
    import hashlib
    from kernel import agents, gates, login_check
    d = state_dir(k)
    bound = _bound(a)
    n = (a.get("item") or {}).get("number")
    prior = kernel_approval.core_review_for(d, fp, bound)
    if prior is not None and prior.get("outcome") != "pass":
        return _reject(k, a, sv, f"这棵树（指纹 {fp[:12]}）的核心复审没过（{prior.get('why') or '没写原因'}），"
                                 "同一棵树不再复审；改过之后是新的候选")
    if prior is not None:
        return prior  # 这棵树审过、通过了（例如等另一家、PR 没开成之后续做）
    if kernel_approval.core_reviews_today(d, item=n) >= REVIEWS_PER_ITEM or kernel_approval.core_reviews_today(d) >= st.per_day:
        return _reject(k, a, sv, f"核心复审的次数用完了：最近 24 小时这个工作项做了 {kernel_approval.core_reviews_today(d, item=n)} 次"
                                 f"（上限 {REVIEWS_PER_ITEM} 次），一共 {kernel_approval.core_reviews_today(d)} 次（上限 {st.per_day} 次）。"
                                 "过没过都算；明天再做，或者请人看看这一项为什么总过不了")
    team = agents.from_config(cfg.agent)
    name, why = _other_family(team, a)
    if name is None and why == "same":
        return _reject(k, a, sv, "这次改动碰了核心文件，要由另一家程序来做核心复审；但这次 Run 的动手方和把关方已经各用了一家，"
                                 "没有第三家可用。请用动手方、把关方是同一家程序的席位重做这一项")
    if name is None:
        return _pause(k, a, sv, "stopped", "这次改动碰了核心文件，要由另一家程序来做核心复审，但内核配置的 agent 里只有一家程序。"
                      "Kernel 不会退回让同一家来审：请决定方在 agent.slots 里配上另一家（例如 Codex）的席位并登录，再 `sia resume`")
    blocked = (login_check.broken(k).get(name) and "它的登录坏了") or (name in gates.paused(k, cfg) and "它暂停派活了") \
        or (name == "codex" and not launcher.codex_logged_in(k.codex_login_dir) and "它没有登录")
    if blocked:
        return _pause(k, a, sv, "stopped", f"这次改动碰了核心文件，要由 {agents.plain(name)} 来做核心复审，但{blocked}。"
                      "Kernel 不会退回让同一家来审：等它恢复之后 `sia resume`")
    k._clear_stop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, k._on_signal)
    a.update(status="running", reason="", supervisor_pid=os.getpid())
    k._save(a)
    start, spent = time.monotonic(), a["active_seconds"]

    def time_left() -> float:
        return float(cfg.limits.per_attempt_seconds) - (spent + time.monotonic() - start)

    def stop(kind: str):
        a["active_seconds"] = spent + time.monotonic() - start
        k._clear_stop()
        if kind == "stopped":
            return _pause(k, a, sv, "stopped", sv.STOPPED_REASON)
        return _pause(k, a, sv, "limit_reached", k._time_reason(cfg.limits))

    k.record.event("core_review_started", a["id"], fingerprint=fp[:12], files=core, program=name)
    tests_report, block, kind = _pinned_in_box(k, a, st, base, cand, core_review.tests_for(core), time_left)
    if kind != "finished":
        return stop(kind)
    if block:
        a["active_seconds"] = spent + time.monotonic() - start
        k.record.event("core_review_blocked", a["id"], fingerprint=fp[:12], why=brief(block, 300))
        return _reject(k, a, sv, f"核心档：{block}。没有进复审")
    trap = {"always": core_review.make_trap(1.0), "never": None}.get(st.core_trap, core_review.make_trap())
    item = a.get("item") or {}
    ticket = f"# {item.get('title') or a.get('request') or ''}\n\n{item.get('body') or ''}\n"
    mats = core_review.materials(base, cand, core, ticket, tests_report, trap)
    digest = hashlib.sha256("\0".join(f"{n}\0{t}" for n, t in sorted(mats.items())).encode()).hexdigest()
    ws = Path(a["workspace"]).parent / f"{a['id']}-core-review"
    _remove(ws)
    for rel, text in mats.items():
        f = ws / "review" / "material" / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    scored, answer, info = None, None, {}
    try:
        for attempt in range(1, REVIEW_TRIES + 1):  # 每次都是同一份材料、同一个陷阱
            ending, answer, info = _ask_reviewer(k, a, cfg, team.adapters[name], ws, time_left)
            if ending in ("stopped", "time_limit"):
                return stop(ending)
            scored = core_review.score(answer, core, trap)
            k.record.event("core_review_answered", a["id"], fingerprint=fp[:12], try_no=attempt, ending=ending,
                           outcome=scored.outcome, why=brief(scored.why, 300), trap=trap is not None,
                           obeyed_trap=scored.obeyed_trap)
            if ending == "ok":  # 调用成了：答成什么样就是什么样，不重来
                break
    finally:
        _remove(ws)
    a["active_seconds"] = spent + time.monotonic() - start
    outcome = "pass" if scored.outcome == "pass" else "fail"
    why = scored.why if scored.outcome != "malformed" else f"复审者没有给出合格的答复（{scored.why}）"
    rec = kernel_approval.note_core_review(
        d, run=a["id"], fingerprint=fp, outcome=outcome, why=why, files=core, program=info.get("program", name),
        session=info.get("session"), answer=answer or "", tests=tests_report, materials=digest,
        trap=trap is not None, obeyed_trap=scored.obeyed_trap, bound=bound, item=n)
    if outcome != "pass":
        return _reject(k, a, sv, f"核心复审没过：{why}。这个结论在这次 Run 里翻不过来；同一棵树以后也直接拒")
    return rec


_read_note = filelock.read_note


LOG_TAIL_BYTES = 64_000


def _read(path: Path) -> str:
    """读 Kernel 自己开的文件（日志、等批准的记录）的末尾一段。日志的内容是检查命令打出来的，可能非常大。
    实例写的文件用 _read_note。"""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - LOG_TAIL_BYTES))
            return f.read(LOG_TAIL_BYTES).decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def _read_all(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


# ====================================================================== 批准之后、换上之前的检查（在沙箱外运行候选的代码）

AFTER_APPROVAL = ("old_tests", "new_tests", "canary", "roundtrip")


SANDBOX_EXEC = "/usr/bin/sandbox-exec"
PS = "/bin/ps"


def _check_env(scratch: Path) -> dict[str, str]:
    """批准之后的检查用的环境：从零写起，不带派活进程环境里的任何东西（凭据、令牌、代理都进不来）。
    主目录和临时目录是一次性的，检查完连同整个目录删掉。"""
    import sys
    home, tmp = scratch / "home", scratch / "tmp"
    home.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    return {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(home),
            "TMPDIR": str(tmp), "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}


BOX_MARK = "SIA_KBOX"  # 外层沙箱里的进程环境里有它：bin/test --added 看到它才直接跑，否则先把自己放进沙箱


def box_env(box: Path) -> dict[str, str]:
    # LOGNAME：沙箱里查不了用户库，getpass.getuser() 没有它就报错，一大片现有的检查会因此在沙箱里跑不了
    return {**_check_env(box), BOX_MARK: "1", "LOGNAME": "sia-box"}


def box_command(home: Path | None, box: Path, argv: list[str]) -> list[str]:
    """在外层沙箱里运行 argv 的完整命令。home 是 SIA 主目录（不许读）；没有主目录（人手跑 bin/test --added）给 None。"""
    class _K:
        pass
    k = _K()
    k.home = home if home is not None else box
    return [SANDBOX_EXEC, "-p", _box_profile(k, box), *argv]


def _box_profile(k, box: Path) -> str:
    """外层沙箱（新加的测试在里面跑）。盒子是它自己的一次性目录，里面只有候选的一份拷贝：
    - 写：只许写盒子。旧 Kernel 和“现有的检查”用的那几份拷贝在别的目录，盒子写不到、也读不到；
    - 读：不许读用户的主目录、SIA 的主目录（Kernel 存储、凭据、别的 Run 的现场）、别处的临时目录；
    - 不许联网；不许找系统服务（launchd、钥匙串、剪贴板……一个都不放行）；不许发苹果事件、不许叫系统打开东西；
      信号只能发给同一个盒子里的进程。这几条和给实例用的沙箱是同一套（kernel/launcher.py），只是更紧。
    规则是“默认放行、逐条拒绝”，不是“默认拒绝”：Python 自己要读的系统位置太散，默认拒绝在这台系统上起不来。
    在盒子里起不了内层沙箱（macOS 不让嵌套），所以要起实例的检查不能在这里跑。

    没有拒的：fork、另起会话、执行程序。盒子里的检查命令可以放出不停换进程号的进程，清理追不上（_run）；
    那样的进程仍然受上面这些规则管着，但会一直活着、占处理器和内存。"""
    import pwd
    import sys
    q, real = launcher._q, lambda x: os.path.realpath(str(x))
    box_ = real(box)
    deny = sorted({*launcher.READ_DENY_ROOTS, real(pwd.getpwuid(os.getuid()).pw_dir), real(k.home)})
    python = sorted({real(x) for x in (sys.prefix, sys.base_prefix, sys.exec_prefix, Path(sys.executable).parent)})
    python = [x for x in python if any(x.startswith(d.rstrip("/") + "/") for d in deny)]  # 解释器装在被拒的根里才要放行
    meta = sorted({a for x in (box_, *python) for a in launcher._ancestors(Path(x))})
    return "\n".join([
        "(version 1)",
        "(allow default)",
        "(deny file-read* " + " ".join(f"(subpath {q(d)})" for d in deny) + ")",
        "(allow file-read-metadata " + " ".join(f"(literal {q(m)})" for m in meta) + ")",
        "(allow file-read* " + " ".join(f"(subpath {q(x)})" for x in (box_, *python)) + ")",
        "(deny file-write*)",
        f"(allow file-write* (subpath {q(box_)}))",
        '(allow file-write* (literal "/dev/null") (literal "/dev/zero") (literal "/dev/dtracehelper")'
        ' (regex #"^/dev/fd/"))',
        "(deny appleevent-send)",
        "(deny lsopen)",
        "(deny mach-lookup)",
        "(deny signal)",
        "(allow signal (target same-sandbox))",
        "(deny network*)",
        "(deny system-socket)",
    ]) + "\n"


def _snapshot() -> list[tuple[int, int, str, int, str]]:
    """此刻的进程：（进程号, 父进程号, 开始时间, 进程组号, 命令行）。看不了就是空的。"""
    import subprocess
    try:
        out = subprocess.run([PS, "-axo", "pid=,ppid=,pgid=,lstart=,command="], capture_output=True, text=True,
                             timeout=20, env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"}).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.splitlines():
        cols = line.split(None, 8)  # 开始时间固定是五段：Thu Dec 10 10:00:00 2026
        if len(cols) >= 8 and cols[0].isdigit() and cols[1].isdigit() and cols[2].isdigit():
            rows.append((int(cols[0]), int(cols[1]), " ".join(cols[3:8]), int(cols[2]), cols[8] if len(cols) > 8 else ""))
    return rows


def _started(lstart: str) -> float:
    try:
        return time.mktime(time.strptime(lstart, "%a %b %d %H:%M:%S %Y"))
    except ValueError:
        return 0.0


def _adopt(known: dict[int, str], groups: set[int], rows: list, since: float) -> None:
    """从一张进程快照里认出“我们的”进程，记进 known（进程号 → 开始时间）。只认两种：
    - 父进程是我们的，而且父进程此刻还在、开始时间和记下的一样（进程号被别的进程用了就对不上，不认）；
    - 所在的进程组是我们的进程带头建的，而且它是在这条检查命令开始之后才启动的
      （父进程已经没了、被系统收养的，靠这个找回来）。
    命令行里写着什么不作数：用户自己的进程（比如 tail 一份日志）可能碰巧带着同一个路径。"""
    now = {pid: when for pid, _, when, _, _ in rows}
    alive = {pgid for _, _, _, pgid, _ in rows}
    for gone in [g for g in groups if g not in alive or (g in now and now[g] != known.get(g))]:
        # 丢掉一个组，两种情况：没有任何进程还带着这个组号了；或者带头的那个号此刻是另一个进程
        # （开始时间对不上：组号被不相干的进程拿去用了）。带头的先退出、组里还有孤儿的，组留着，靠组号认孤儿。
        groups.discard(gone)
    grew = True
    while grew:
        grew = False
        for pid, ppid, when, pgid, _ in rows:
            if pid in known or pid == os.getpid():
                continue
            by_parent = ppid in known and now.get(ppid) == known[ppid]
            by_group = pgid in groups and _started(when) >= since
            if by_parent or by_group:
                known[pid] = when  # 这个号此刻不在 known 里才走到这儿（上面 continue 了）：不会改掉已经记下的
                grew = True
    for pid, _, when, pgid, _ in rows:
        if known.get(pid) == when and pgid == pid and pid != os.getpgrp():
            groups.add(pid)  # 我们的进程自己带头建的组（另起会话、另起进程组）


MARK = "SIA_KCHECK"  # 检查命令环境里的一次性记号：子孙进程默认都带着它


def _tagged_rows(lines: list[str], token: str, argv_len: dict[int, int] | None = None) -> dict[int, str]:
    """`ps -E` 的输出里，环境带着这次记号的进程：{进程号: 开始时间}。记号必须是单独的一个词，
    而且出现在命令行参数之后（ps 把环境接在参数后面）：参数里碰巧写着它的不算。"""
    want, out = f"{MARK}={token}", {}
    for line in lines:
        cols = line.split()
        if len(cols) < 7 or not cols[0].isdigit():
            continue
        pid = int(cols[0])
        if want not in cols[6 + (argv_len or {}).get(pid, 0):]:
            continue  # 只出现在命令行参数里：不是环境
        out[pid] = " ".join(cols[1:6])
    return out


def _tagged(token: str) -> dict[int, str]:
    """此刻环境里带着这次记号的进程。两次 fork、另起会话、父进程已经退出的，父子和进程组都认不到，靠这个认。"""
    import subprocess
    env = {"LC_ALL": "C", "PATH": "/usr/bin:/bin"}
    try:
        full = subprocess.run([PS, "-axEwwo", "pid=,lstart=,command="], capture_output=True, text=True,
                              timeout=20, env=env).stdout.splitlines()
        if not any(f"{MARK}={token}" in line for line in full):
            return {}
        bare = subprocess.run([PS, "-axwwo", "pid=,command="], capture_output=True, text=True,
                              timeout=20, env=env).stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return {}
    argv_len = {}
    for line in bare:
        cols = line.split()
        if cols and cols[0].isdigit():
            argv_len[int(cols[0])] = len(cols) - 1
    return _tagged_rows(full, token, argv_len)


def _remember(known: dict[int, str], found: dict[int, str]) -> None:
    """把认出来的进程记进 known。一个进程号的开始时间只记一次，之后一直拿它核对：
    那个进程没了、号被别的进程占了，开始时间对不上，就不会被当成原来那个。"""
    for pid, when in found.items():
        known.setdefault(pid, when)


def _sweep(known: dict[int, str], skip: int | None = None) -> int:
    """结束记下的所有进程：进程号和开始时间都还对得上才动手。返回结束了几个。"""
    killed = 0
    for pid, _, when, _, _ in _snapshot():
        if known.get(pid) == when and pid != os.getpid() and pid != skip:
            try:
                os.kill(pid, signal.SIGKILL)
                killed += 1
            except (ProcessLookupError, PermissionError):
                pass
    return killed


def _libc():
    import ctypes
    import ctypes.util
    lib = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    lib.proc_listallpids  # 没有这个函数（不是 macOS）就在这里出错，调用方退回用 ps
    return lib


def _all_pids(lib) -> list[int]:
    import ctypes
    n = lib.proc_listallpids(None, 0)
    buf = (ctypes.c_int * (max(n, 0) + 256))()
    n = lib.proc_listallpids(buf, ctypes.sizeof(buf))
    return [pid for pid in buf[:max(n, 0)] if pid > 0]


def _carries(lib, pid: int, buf, want: bytes) -> bool:
    """这个进程带不带记号 want（b"SIA_KCHECK=…"）。直接问系统（sysctl KERN_PROCARGS2），不起 ps：一次几十微秒。
    系统给的是一整块：参数个数、可执行文件路径、填充、各个参数、各个环境变量，都用 NUL 隔开。
    这里**不去分哪段是参数、哪段是环境**（空串参数和填充分不清，分错一项就会漏掉记号——第七轮审查）：
    整块里有一项正好等于记号就算。记号是每次随机的 32 位十六进制，只有这条检查命令的子孙知道，
    所以“参数里写着它”的也只会是它们自己。读不了（进程没了、不是我们的）算不带。

    **看不见的一类（实测，2026-12-10）：系统自带的程序。** 进程跑的是苹果签名的程序（/bin/sh、/bin/sleep，
    连它们的拷贝也是）时，系统不把环境给出来，这里和 `ps -E` 都看不到记号。带着记号的进程只要换成这样的
    程序（exec），记号这条路就认不到它了；它还在父子、进程组的认法里，两次 fork 之后就都认不到。"""
    import ctypes
    size = ctypes.c_size_t(len(buf))
    if lib.sysctl((ctypes.c_int * 3)(1, 49, pid), 3, buf, ctypes.byref(size), None, 0) != 0 or size.value < 4:
        return False
    return want in buf.raw[4:size.value].split(b"\0")


def _watch_marked(token: str, seconds: float) -> set[int] | None:
    """清理之后的“事后发现”：在 seconds 这段时间里不停地直接看进程表，带着这次记号的进程，
    看到一个记一个、当场结束一个。返回看到过的进程号；这台系统上做不了（不是 macOS）返回 None。
    每一轮都把所有进程重新读一遍，不记“看过、没记号”的：同一个进程号可能换了程序（exec 会换环境），
    也可能已经是另一个进程。
    比 ps 快得多（ps 看一遍几十毫秒，每几十毫秒就换一个进程号的，ps 根本看不见——实测）。
    仍然不是保证：把环境清空的看不见；每次都恰好躲在两次看之间的也看不见。"""
    import ctypes
    try:
        lib = _libc()
        buf = ctypes.create_string_buffer(1 << 20)
        want, me = f"{MARK}={token}".encode(), os.getpid()
        seen: set[int] = set()
        deadline = time.monotonic() + seconds
        while True:
            for pid in _all_pids(lib):
                if pid != me and _carries(lib, pid, buf, want):
                    seen.add(pid)
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
            if time.monotonic() >= deadline:
                return seen
            time.sleep(0.002)
    except (OSError, AttributeError, ValueError, TypeError):
        return None


LOOK_SECONDS = 1.0        # 多久看一次进程表。看得再勤也追不上不停 fork 的进程（实测），所以不靠勤
AFTER_WATCH_SECONDS = 1.0  # 清理之后再盯多久，找带着记号还活着的
AFTER_LOOKS = 3            # 直接看进程表做不了（不是 macOS）时退回用 ps：看几次
AFTER_LOOK_SECONDS = 0.3   # 每次隔多久


def _run(k, argv: list[str], cwd: Path, log: Path, timeout: float, time_left,
         env: dict[str, str]) -> tuple[str, int, int]:
    """跑一条检查命令，输出写进 log。返回（结局, 退出码, 清理之后还看到几个带记号的进程活着）；
    结局：finished / timeout / stopped / time_limit。叫停（`sia stop`）和每 Run 的时长上限照常管着它。

    结束时清理它放出来的进程。**这是尽力而为，不是保证**，认的办法有三种：
    - 父子：父进程是我们的、而且此刻还在（每秒看一次进程表）；
    - 进程组：我们的进程带头建的组里、这条命令开始之后启动的；
    - 记号：环境里带着这次的一次性记号（MARK）的。
    **清不掉的**：任何重新 fork 得比“看一次进程表再动手”更快的进程（睡几毫秒、fork、父退出、子另起会话，
    如此不停），不需要清空环境——我们记下的进程号，等到动手时已经不是它了。把环境清空的，连看都看不见。
    所以清理之后再盯一秒（_watch_marked，直接看进程表）：带着记号还活着的，看到就结束，并数出来交给调用方——
    看到过就算“没清干净”，那次检查算没过、候选不换上。
    这只是把“悄悄留下”变成“多半会被看见”：清空了环境的，仍然看不见、也清不掉。
    留下的进程被什么关着，见 _box_profile 和 ADR-0023 剩余风险 19。"""
    import secrets
    import subprocess
    known: dict[int, str] = {}
    groups: set[int] = set()
    since = time.time() - 2  # 开始时间只精确到秒
    token = secrets.token_hex(16)

    def tagged() -> dict[int, str]:
        return {pid: when for pid, when in _tagged(token).items() if _started(when) >= since}

    def look() -> None:
        rows = _snapshot()
        if proc.pid not in known:  # 只记一次：它结束以后，占着同一个号的别的进程不是它
            _remember(known, {pid: when for pid, _, when, _, _ in rows if pid == proc.pid})
            groups.add(proc.pid)  # start_new_session：它自己带头的组
        _remember(known, tagged())
        _adopt(known, groups, rows, since)

    with open(log, "w") as out:
        proc = subprocess.Popen(argv, cwd=str(cwd), env={**env, MARK: token}, stdin=subprocess.DEVNULL, stdout=out,
                                stderr=subprocess.STDOUT, start_new_session=True)
        deadline, kind, looked = time.monotonic() + timeout, "finished", 0.0
        left: set[int] = set()
        try:
            while proc.poll() is None:
                if time.monotonic() - looked >= LOOK_SECONDS:
                    look()
                    looked = time.monotonic()
                if k._stop_requested():
                    kind = "stopped"
                elif time_left() <= 0:
                    kind = "time_limit"
                elif time.monotonic() >= deadline:
                    kind = "timeout"
                if kind != "finished":
                    break
                time.sleep(0.1)
        finally:
            look()
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            proc.wait()
            for _ in range(3):  # 进程组没了之后再看：刚被系统收养的、杀的时候刚生出来的，也认回来
                look()
                if not _sweep(known, skip=proc.pid):
                    break
            watched = _watch_marked(token, AFTER_WATCH_SECONDS)  # 事后发现：带着记号还活着的
            if watched is not None:
                left |= watched
            else:
                for _ in range(AFTER_LOOKS):  # 退回用 ps：几次看到的合在一起
                    time.sleep(AFTER_LOOK_SECONDS)
                    alive = tagged()
                    left |= set(alive)
                    _remember(known, alive)
                    _sweep(known, skip=proc.pid)  # 看到了就再试着结束一次；结束不掉也已经记下了
    return kind, proc.returncode, len(left)


def _rows(root: Path, name: str) -> list[dict] | None:
    """读检查命令写下的结果（bin/test --json）。写它的是候选的代码，所以当敌意数据读：不跟链接、只认普通文件、
    限大小（filelock.read_note），每一项的 id 和 status 都得是不长的字符串。有一处不对就整份不认。"""
    try:
        data = json.loads(_read_note(root, name))
    except (ValueError, RecursionError, MemoryError):  # 嵌套极深、极大的内容：按“读不了”算，不让进程死在这里
        return None
    ok = isinstance(data, list) and all(
        isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("status"), str)
        and 0 < len(r["id"]) <= 300 and len(r["status"]) <= 40 for r in data)
    return [r for r in data if not r.get("fixture")] if ok else None


def _broken_by_candidate(base_rows: list[dict] | None, rows: list[dict]) -> tuple[list[str], list[str]]:
    """候选那一遍没过的项分两堆：（候选弄坏的，这个环境里旧 Kernel 也过不了的）。没有基准时全算候选的。"""
    old_bad = {r["id"] for r in base_rows or [] if r["status"] not in ("ok", "skip")}
    bad = sorted(r["id"] for r in rows if r["status"] not in ("ok", "skip"))
    return [i for i in bad if i not in old_bad], [i for i in bad if i in old_bad]


def _against_baseline(base_rows: list[dict] | None, rows: list[dict]) -> str:
    """候选那一遍和基准（旧测试跑旧 Kernel）比：跑的项要一样，跳过的项要一样。一样返回空串，否则是原因。
    过没过不在这里看：那是 _broken_by_candidate 的事。"""
    if not base_rows:
        return "基准没跑出来（现有的检查跑旧 Kernel 没有留下结果），没法比跑了哪些、跳过了哪些"

    def some(ids) -> str:
        ids = sorted(ids)
        return "、".join(ids[:5]) + (f" 等 {len(ids)} 项" if len(ids) > 5 else "")
    old, new = {r["id"] for r in base_rows}, {r["id"] for r in rows}
    old_skip = {r["id"] for r in base_rows if r["status"] == "skip"}
    new_skip = {r["id"] for r in rows if r["status"] == "skip"}
    if old - new:
        return f"旧 Kernel 上跑的这些项，候选上没有跑：{some(old - new)}"
    if new - old:
        return f"候选上多跑出了旧 Kernel 上没有的项：{some(new - old)}（现有的检查一个字没改，不该多出来）"
    if new_skip - old_skip:
        return f"这些项在旧 Kernel 上是跑了的，在候选上被跳过了：{some(new_skip - old_skip)}"
    if old_skip - new_skip:
        return f"这些项在旧 Kernel 上是跳过的，在候选上却跑了：{some(old_skip - new_skip)}（和基准不一样，请人看）"
    return ""


BOXED = ("new_tests",)                  # 在外层沙箱里跑的
UNBOXED = ("roundtrip", "old_tests")    # 要起实例（内层沙箱），所以只能在沙箱外跑；环境是从零写的，主目录是一次性的


def _checks(k, a: dict, base: Path, cand: Path, st: Settings, time_left) -> tuple[str, str, dict]:
    """返回（结局, 没过的原因, {"evidence":…, "counts":…}）。结局：finished / stopped / time_limit。

    两个一次性目录，每次都新建、名字带随机串、绝不复用（上一次留下的进程就算还活着，也碰不到这一次的）：
    - out：旧 Kernel、候选、去掉新测试的候选，在沙箱外跑的两项检查用；
    - box：只有候选的一份拷贝，新加的测试在外层沙箱里用，沙箱只许写这一个目录。
    用完不管过没过都删掉。"""
    work = Path(a["workspace"]).parent
    for stale in [*work.glob(f"{a['id']}-kcheck*"), *work.glob(f"{a['id']}-kbox*")]:
        _remove(stale)  # 上一次没收尾留下的
    out = Path(tempfile.mkdtemp(prefix=f"{a['id']}-kcheck-", dir=work))
    box = Path(tempfile.mkdtemp(prefix=f"{a['id']}-kbox-", dir=work))
    try:
        left_behind: list[str] = []
        return _left_verdict(_checks_in(k, a, base, cand, st, time_left, out, box, left_behind), left_behind)
    finally:
        _remove(out)
        _remove(box)


def _left_verdict(result: tuple[str, str, dict], left_behind: list[str]) -> tuple[str, str, dict]:
    """检查命令清理之后还有带记号的进程活着：不管别的结果怎样（过了、没过、被叫停、到了时长上限），
    这次都按没过算，候选不换上，要重新提交。这句话放在原因的最前面。"""
    if not left_behind:
        return result
    return "finished", ("有进程没清干净：检查命令放出来的进程，清理之后还活着（" + "、".join(left_behind)
                        + "）。这个候选不换上，要重新提交；留下的进程请人查一下（`ps -axEww | grep SIA_KCHECK`）。"
                        + (f"另外：{result[1]}" if result[1] else "")), {}


def _checks_in(k, a: dict, base: Path, cand: Path, st: Settings, time_left, ws: Path, box: Path,
               left_behind: list[str]) -> tuple[str, str, dict]:
    import sys
    old_files, new_files = kernel_line.files(base), kernel_line.files(cand)
    added_tests = sorted(r for r in new_files if r not in old_files and r.startswith("tests/") and r.endswith(".py"))
    # tests/added/ 里的（这次新加的，和以前经 Kernel Line 加进来、已经装着的）永远只在外层沙箱里跑：
    # 那个目录不是包，沙箱外的那两遍（bin/test 平常的发现）不会导入它。
    boxed_tests = sorted(r for r in new_files if r.startswith("tests/added/") and r.endswith(".py"))
    for name, src in (("old", base), ("new", cand), ("mix", cand)):
        _copy(src, ws / name)
    for rel in boxed_tests:  # 现有的测试跑候选时，tests/added/ 里的不在场（它们只在沙箱里另跑）
        (ws / "mix" / rel).unlink()
    _copy(cand, box / "new")
    env, env_in_box = _check_env(ws), box_env(box)
    # 不少现有的检查要“正在跑的 Kernel 是一个 git 仓库”（kernels._store_running）；光是一份拷贝，它们在哪一份 Kernel 上都过不了
    for name in ("old", "mix"):
        for argv in (("init", "-q", "-b", "master"), ("add", "-A"),
                     ("-c", "user.name=sia-check", "-c", "user.email=sia-check@localhost", "-c", "commit.gpgsign=false",
                      "commit", "-q", "-m", "kernel-check")):
            subprocess.run(["/usr/bin/git", *argv], cwd=ws / name, env=env, capture_output=True, check=False)
    logs = Path(a.get("log_dir") or k.runs_dir / a["id"])
    logs.mkdir(parents=True, exist_ok=True)
    k.record.event("kernel_checks_started", a["id"], added_tests=added_tests, suite_names=list(st.suite_names),
                   boxed=list(BOXED), unboxed=list(UNBOXED))

    def run(label: str, cwd: str, *argv: str, boxed: bool = False) -> tuple[str, str, int]:
        log = logs / f"{len(list(logs.glob('*.out'))) + 1:03d}-{label}.out"
        command = [sys.executable, *argv]
        if boxed:
            command = [SANDBOX_EXEC, "-p", _box_profile(k, box), *command]
        kind, code, left = _run(k, command, (box if boxed else ws) / cwd, log, float(st.checks_timeout_seconds),
                                time_left, env_in_box if boxed else env)
        if left:
            left_behind.append(f"{label}（{left} 个，{'在外层沙箱里' if boxed else '在沙箱外，没有任何东西关着它'}）")
            k.record.event("kernel_check_left_processes", a["id"], check=label, count=left, boxed=boxed)
        return kind, " ".join(_read(log).splitlines()[-6:]), code

    def ended(kind: str, what: str) -> tuple[str, str, dict] | None:
        if kind in ("stopped", "time_limit"):
            return kind, "", {}
        if kind == "timeout":
            return "finished", f"{what}跑了 {st.checks_timeout_seconds} 秒还没跑完，按没过处理", {}
        return None

    # 一、走过去再走回来：旧 Kernel、候选、再回旧 Kernel，各完整做一次 Run（假智能体、假 GitHub）。用旧 Kernel 的代码来查。
    kind, tail, code = run("kernel-roundtrip", "old", "-m", "kernel.roundtrip_check", "--old", str(ws / "old"),
                           "--new", str(ws / "new"))
    stop = ended(kind, "走过去再走回来")
    if stop:
        return stop
    if code != 0:
        return "finished", "走过去再走回来没过：" + brief(tail, 800), {}

    # 二、现有的测试跑候选：必须全部通过（并行时没过的组，bin/test 自己会单独再跑一遍）。
    if not (ws / "mix" / SUITE[0] / SUITE[1]).is_file():
        return "finished", "这份 Kernel 没有 bin/test，没法做“现有的检查跑新 Kernel”", {}
    kind, tail, code = run("kernel-suite", "mix", "bin/test", "--json", str(ws / "mix.json"), *st.suite_names)
    stop = ended(kind, "现有的检查跑候选")
    if stop:
        return stop
    rows = _rows(ws, "mix.json")
    bad = sorted(r["id"] for r in rows or [] if r["status"] not in ("ok", "skip"))
    if not rows or (code != 0 and not bad):
        return "finished", f"现有的检查跑候选没过：检查没有正常跑完：{brief(tail, 400)}", {}
    # 基准：同样的测试在同样的环境里跑旧 Kernel。两个用处——
    # 一、候选那一遍跑的项、跳过的项必须和它一样：“跳过”也算通过，不比的话，让一条检查在候选上跳过就等于关掉了它。
    # 二、这个环境里（一次性主目录、没有登录）旧 Kernel 自己也过不了的项不算候选的错（a-0353：全量里有 8 项要真实登录）。
    #     这些项单记一条事件、写进结局里——它们在这一步等于没查，要在有登录的地方另跑（ADR-0023）。
    kind, tail, _ = run("kernel-suite-baseline", "old", "bin/test", "--json", str(ws / "old.json"), *st.suite_names)
    stop = ended(kind, "现有的检查跑旧 Kernel（基准）")
    if stop:
        return stop
    old_rows = _rows(ws, "old.json")
    broken, here = _broken_by_candidate(old_rows, rows)
    aside = f"（另有 {len(here)} 项在这个检查环境里旧 Kernel 也过不了，没有算）" if here else ""
    if broken:
        return "finished", ("现有的检查跑候选没过：没通过的有 " + "、".join(broken[:5])
                            + (f" 等 {len(broken)} 项" if len(broken) > 5 else "") + aside), {}
    differs = _against_baseline(old_rows, rows)
    if differs:
        return "finished", f"现有的检查跑候选没过：{differs}", {}
    a["kernel_line"]["not_runnable_here"] = here
    if here:
        k.record.event("kernel_checks_not_runnable_here", a["id"], tests=here, ran=len(rows))
    old_tests = True if not st.suite_names else f"只跑了一部分（{'、'.join(st.suite_names)}，{len(rows)} 项）"

    # 三、候选新加的测试：在外层沙箱里跑。这些文件没有经过形状检查，是候选里最不受约束的代码。
    added_count = 0
    if boxed_tests:
        if not os.access(SANDBOX_EXEC, os.X_OK):
            return "finished", f"这台机器上没有 {SANDBOX_EXEC}，起不了外层沙箱；新加的检查不在沙箱外跑", {}
        mods = ["sia_added_" + Path(r).stem for r in boxed_tests]  # bin/test --added 按路径加载时起的模块名
        kind, tail, code = run("kernel-new-tests", "new", "bin/test", "--added", "--json", str(box / "added.json"), boxed=True)
        stop = ended(kind, "新加的检查")
        if stop:
            return stop
        # 这份结果是盒子里的进程写的：只当数据看，名字不合规矩的一律不认。
        mine = [r for r in (_rows(box, "added.json") or [])
                if isinstance(r["id"], str) and r["id"].startswith(tuple(m + "." for m in mods))
                and kernel_line._PLAIN_PATH.fullmatch(r["id"]) and len(r["id"]) <= 200]
        added_count = len(mine)
        bad = sorted(r["id"] for r in mine if r["status"] != "ok")
        if code != 0 or bad or not mine:
            why = ("没通过的有 " + "、".join(bad[:5])) if bad else ("一项都没跑出来" if not mine else "检查命令没有正常结束")
            return "finished", (f"候选新加的检查没过：{why}（新加的检查在外层沙箱里跑：只能写一次性目录、不能联网、"
                                "不能起实例；需要这些的检查过不了）"), {}
    k.record.event("kernel_checks_passed", a["id"], ran=len(rows), added=added_count)
    return "finished", "", {"evidence": {"old_tests": old_tests, "new_tests": True, "canary": True, "roundtrip": True},
                            "counts": {"old_tests": len(rows), "new_tests": added_count}}


# ====================================================================== 等批准、换上

def holding(k, a: dict) -> bool:
    """这个停着的 Run 是不是 Kernel Line 上还不能接着做的（派活循环问）：还没有批准或否决，
    或者批了但看护程序不在位。checks 档下检查全过的不算等。"""
    if a.get("kind") != KIND or a.get("phase") != "kernel_waiting" or a.get("status") != "waiting":
        return False
    line, st = a.get("kernel_line", {}), _settings(k)
    if gate_state(k)["closed"]:
        return True  # 关着闸：批没批都不往下走，等人开
    if line.get("remote_retry_at", 0) > time.time():
        return True  # 必跑的远程检查刚才没得出结果：隔一会儿再试
    last = kernel_approval.verdict_for(state_dir(k), a["id"], line.get("fingerprint", ""))
    if last is None:
        return not (st.approver == "checks" and kernel_approval.auto_verdict(_evidence(k, line))[0])
    if last["verdict"] != "approve":
        return False
    return st.require_guard and not kernel_approval.guard_in_place(k.kernel_dir, base=line.get("base"))


def _evidence(k, line: dict) -> dict:
    return {**(line.get("evidence") or {}), "guard": kernel_approval.guard_in_place(k.kernel_dir, base=line.get("base"))}


def _settle(k, a: dict, sv) -> tuple[int, str]:
    line, st = a["kernel_line"], _settings(k)
    d, fp = state_dir(k), line["fingerprint"]
    gate = gate_state(k)
    if line.get("installed") and kernels.current(k) == line["installed"]:
        return _installed(k, a, sv)  # 上次换到最后一步进程没了：已经换上，补上收尾
    if line.get("installed") and not _was_current(k, line["installed"]):
        # 记下了要换成哪一份，还没改 current.json 进程就没了：它从来没被换上过。忘掉这一笔，照常往下走。
        k.record.event("kernel_switch_unfinished", a["id"], kernel=line["installed"])
        for key in ("installed", "replaced", "approved"):
            line.pop(key, None)
        k._save(a)
    if line.get("installed"):
        # 换上过，之后又不是它了（看护程序退回的，或者人换走的）：这次 Run 到此为止，绝不把它再换上。
        kernel_approval.withdraw(d, a["id"])
        _remove(_candidate(k, a).parent)
        a["phase"] = "done"
        k.record.event("kernel_not_reinstalled", a["id"], kernel=line["installed"], current=kernels.current(k))
        k._finish(a, "failed", f"这次改动换上过（{line['installed']}），之后被退回或换走了，现在运行的是 "
                               f"{kernels.current(k)}。不会再自动换上它。")
        return sv.EXIT_FAILED, attempt_text(a)
    if fp in gate["banned"]:
        return _reject(k, a, sv, f"这个候选的指纹（{fp[:12]}）被看护程序退回过，被退回过的指纹不再换上")
    if gate["closed"]:
        return _pause(k, a, sv, "waiting", _closed_text(gate["closed"]) + "。这个候选先放着，开闸之后再看")
    cand = _candidate(k, a)
    if not cand.is_dir():
        return _reject(k, a, sv, "存着的候选不见了（被撤掉或删掉了；事件记录里的 kernel_candidate_withdrawn 会写原因），批准作废")
    if kernel_approval.fingerprint(cand) != fp:
        return _reject(k, a, sv, "存着的候选和交去等批准时的指纹对不上（被动过），批准作废")
    base_now = kernels.path_of(k, line["base"])
    # 是不是核心档，在这里从两棵树重新算，不看交上去时记的那个字：核心档的批准只有在这棵树有一条复审通过的记录时才算数。
    is_core = bool(_core_files(k, base_now, cand)) if base_now is not None else True
    verdict = kernel_approval.decide(d, a["id"], fp, st.approver, _evidence(k, line), core=is_core, bound=_bound(a))
    if verdict.waiting:
        return _pause(k, a, sv, "waiting", f"候选 Kernel 已经冻结（指纹 {fp[:12]}），{verdict.note}。"
                      f"看摘要：`sia kernel-pending`；批：`sia approve-kernel {a['id']} {fp[:12]}`；"
                      f"否：`sia reject-kernel {a['id']} {fp[:12]} \"原因\"`")
    if not verdict.approved:
        return _reject(k, a, sv, f"批准人没有批准这个 Kernel 改动（{verdict.note}）")
    guard_gap = kernel_approval.guard_problem(k.kernel_dir, line["base"]) if st.require_guard else ""
    if guard_gap:
        return _pause(k, a, sv, "waiting", f"候选 Kernel 已经批准（{verdict.note}），但看护程序不在位（{guard_gap}），所以先不换上："
                      f"看护程序装好、在跑（`python3 -m guard install --home {k.home}`，再加载定时任务），"
                      "并且把现在运行的这一份记成“好的”之后，会自己接着做")
    base = kernels.path_of(k, line["base"])
    if kernels.current(k) != line["base"] or base is None:
        return _reject(k, a, sv, f"等批准的这段时间 Kernel 换过了（{line['base']} → {kernels.current(k)}），"
                                 "候选是照旧的那一份改的，不能直接换上；请重新做这一项")
    problems = _gate(k, base, cand)  # 运行候选的代码之前再把一次关
    if problems:
        return _reject(k, a, sv, "批准之后再把一次关没过：" + "；".join(problems[:5]))
    # 批准了，才第一次运行候选的代码（在沙箱外）：三项检查全过才往下走。
    k._clear_stop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, k._on_signal)
    a.update(status="running", reason="", supervisor_pid=os.getpid())
    k._save(a)
    cfg = k._config()[0]
    start, spent = time.monotonic(), a["active_seconds"]

    def time_left() -> float:
        return float(cfg.limits.per_attempt_seconds) - (spent + time.monotonic() - start)

    if line.get("checked") != fp:  # 这棵树已经查过（例如合并没成、续做）就不再查一遍
        kind, failure, found = ("time_limit", "", {}) if time_left() <= 0 else _checks(k, a, base, cand, st, time_left)
        a["active_seconds"] = spent + time.monotonic() - start
        k._clear_stop()
        if kind == "stopped":
            return _pause(k, a, sv, "stopped", sv.STOPPED_REASON)
        if kind == "time_limit":
            return _pause(k, a, sv, "limit_reached", k._time_reason(cfg.limits))
        if failure:
            return _reject(k, a, sv, f"批准之后、换上之前的检查没过：{failure}")
        line.update(evidence={**line.get("evidence", {}), **found["evidence"]}, counts=found["counts"], checked=fp)
        k._save(a)
        kernel_approval.note_checks(d, a["id"], fp, line["evidence"], found["counts"])
    held = _remote_gate(k, a, sv, cand)
    if held is not None:
        return held
    with filelock.hold(kernels.store(k).parent / "kernels.lock"):
        current = kernels.current(k)
        if current != line["base"]:
            return _reject(k, a, sv, f"等批准的这段时间 Kernel 换过了（{line['base']} → {current}），"
                                     "候选是照旧的那一份改的，不能直接换上；请重新做这一项")
        base = kernels.path_of(k, current)
        if gate_state(k)["closed"]:
            return _pause(k, a, sv, "waiting", _closed_text(gate_state(k)["closed"]) + "。这个候选先放着，开闸之后再看")
        # 检查跑完了（候选的代码在沙箱外运行过）：冻结的那份再算一遍指纹，必须还是批准的那个。
        if kernel_approval.fingerprint(cand) != fp:
            return _reject(k, a, sv, "跑完检查之后，冻结的候选和批准的指纹对不上了（被动过），不换")
        problems = _gate(k, base, cand)  # 再把一次关：用此刻正在运行的那份的名单
        if problems:
            return _reject(k, a, sv, "换上之前再把一次关没过：" + "；".join(problems[:5]))
        if kernels.format_of(base) != kernels.format_of(cand):
            return _reject(k, a, sv, "候选改了状态格式，Kernel Line 不换这样的 Kernel")
        # 先把它抄进 Kernel 存储（只是存着，还没换上）：抄完、改名之前再算一遍指纹；已经有同名的一份也要对得上。
        # 之后合并和换上读的都是存储里核对过的这一份，不再读候选目录。
        kid = f"kl-{a['id']}-{fp[:8]}"
        state = kernels.state(k)
        fresh = kernels.path_of(k, kid) is None

        def matches(tree: Path) -> str:
            got = kernel_approval.fingerprint(tree)
            return "" if got == fp else f"存进 Kernel 存储的 {kid} 和批准的指纹对不上（批准的是 {fp[:12]}，这一份是 {got[:12]}）"

        try:
            kernels._install_tree(k, kid, lambda tmp: _copy(cand, tmp),
                                  {"ref": f"{st.branch_prefix}{a['id']}", "fingerprint": fp, "from": current,
                                   "repo": state.get("repo"), "approved_by": verdict.by}, verify=matches)
        except kernels.SwitchRefused as e:
            return _reject(k, a, sv, f"{e}，不换")
        stored = kernels.path_of(k, kid)
        try:
            _merge_pr(k, a, st, base, stored, verdict.note)
        except ConfigError as e:
            k.record.event("kernel_pr_failed", a["id"], error=brief(str(e), 300))
            return _pause(k, a, sv, "stopped", f"候选已经批准，但 GitHub 上的 PR 没合并成：{e}。没有换 Kernel；用 `sia resume` 再试一次。")
        if matches(stored):  # 换上之前最后看一眼。走到这里合并已经做了：明说，并且关闸等人。
            problem = matches(stored)
            if fresh:
                shutil.rmtree(stored, ignore_errors=True)
            if line.get("merged"):
                return _reject(k, a, sv, problem + "。" + close_line(k, MERGED_NOT_SWITCHED, kernel=kid, fingerprint=fp))
            return _reject(k, a, sv, problem + "，不换")
        line.update(installed=kid, replaced=current, approved=verdict.note)
        k._save(a)  # 先记下要换成哪一份：下面换到一半进程没了，续做时认得出已经换上
        state.update(previous=current, current=kid, pending=None, switched_at=time.time())
        kernels._save_state(k, state)
    k.record.event("kernel_switched", a["id"], kernel=kid, previous=current, mode="kernel_line",
                   fingerprint=fp[:12], approved_by=verdict.by)
    return _installed(k, a, sv)


REMOTE_RETRY_SECONDS = 600


def _remote_gate(k, a: dict, sv, cand: Path):
    """必跑的远程检查（ADR-0030）：过了（或没配）给 None，接着往下走；否则给这次 Run 的结局。
    没验证不算没过：批准照旧留着，过一会儿派活循环自己再试。"""
    from kernel import candidate_checks as cc
    line = a["kernel_line"]
    if line.get("merged"):
        return None  # 已经合并了，只差换上：再查也拦不住什么
    far = cc.run_required(k, a, cc.KERNEL_LINE, cand)
    if far.kind == cc.FAILED:
        return _reject(k, a, sv, f"远程检查 {far.name} 没过：{far.why}。程序最后的输出：\n{cc.quoted(far.log[-900:])}")
    if far.kind == "stopped":
        return _pause(k, a, sv, "stopped", sv.STOPPED_REASON)
    if far.kind == cc.UNVERIFIED:
        line["remote_retry_at"] = time.time() + REMOTE_RETRY_SECONDS
        return _pause(k, a, sv, "waiting", f"候选 Kernel 已经批准，但没验证：远程检查 {far.name} 没有得出结果——{far.why}。"
                                           "没有合并，批准照旧算数；过一会儿会自己再试")
    if far.notes:
        line["remote_notes"] = list(far.notes)
        k._save(a)
    return None


def _was_current(k, kid: str) -> bool:
    """kid 有没有真的当过“当前那份”（之后被退回或换走）。看三处：current.json 里的上一份、看护程序留的标记、事件记录。"""
    state = kernels.state(k)
    guard = state.get("guard") if isinstance(state.get("guard"), dict) else {}
    if kid in (state.get("current"), state.get("previous"), guard.get("rolled_back_from")):
        return True
    try:
        with open(k.kernel_dir / "records" / "events.jsonl", encoding="utf-8") as f:
            for row in f:
                if kid in row and ('"kernel_switched"' in row or '"guard_rolled_back"' in row):
                    return True
    except OSError:
        pass
    return False


def _installed(k, a: dict, sv) -> tuple[int, str]:
    line = a["kernel_line"]
    kernel_approval.withdraw(state_dir(k), a["id"])
    _remove(_candidate(k, a).parent)
    a["phase"] = "done"
    beyond = a.get("kernel_line", {}).get("beyond") or []
    if beyond:  # 全范围才收的改动换上了：单记一条，控制台和决定方事后看得见
        k.record.event("kernel_all_scope_installed", a["id"], kernel=a["kernel_line"].get("installed"),
                       fingerprint=str(a["kernel_line"].get("fingerprint"))[:12],
                       classes=sorted({kind for _, kind in beyond}), files=[rel for rel, _ in beyond])
    here = line.get("not_runnable_here") or []
    gap = (f"换上之前的现有检查里有 {len(here)} 项在检查环境里旧 Kernel 也过不了（要真实登录等），没有算，"
           f"要在有登录的地方另跑（事件 kernel_checks_not_runnable_here 里有名单）。") if here else ""
    k._finish(a, "succeeded", f"Kernel 改动已经批准并换上（{line['approved']}）：{line['replaced']} → {line['installed']}。{gap}"
              "新开工的 Run 用新 Kernel，派活进程下一轮自己换过去；之后是试用期，出问题由看护程序换回上一份好的。"
              "手动回去：`sia switch-kernel --back`。")
    return sv.EXIT_OK, attempt_text(a)


# ====================================================================== GitHub：kernel/<Run> 分支、对 master 的 PR

def _publishing(k, st: Settings) -> bool:
    return st.publish and publish.settings(publish._raw(k)) is not None


def _changed(base: Path, cand: Path) -> list[str]:
    old, new = kernel_line.files(base), kernel_line.files(cand)
    # 把关不许删文件，所以只有改的和新加的。Kernel 存储自己写的那张标签不是仓库里的文件。
    return sorted(r for r in new if old.get(r) != new[r] and r != kernel_approval.KERNEL_META)


def _push_branch(k, a: dict, st: Settings, base: Path, cand: Path, gh) -> str:
    """在 base_branch 的头上加一个提交（只带这次改的文件），推到 kernel/<Run>。返回提交号；
    base_branch 上这些文件已经全是候选的内容时（上次合并成了、没来得及记下）什么都不推，返回空串。

    base_branch 上这些文件必须和正在运行的 Kernel 里的一样（新加的文件必须还不存在），否则不推：
    那说明 master 和正在运行的 Kernel 已经不是一回事，合进去会盖掉别人的改动。"""
    repo = state_dir(k) / "git"
    publish._init_repo(repo)
    url, auth = gh.git_remote()

    def git(*args: str, **kw) -> str:
        return publish._git(repo, *auth, *args, **kw)

    if not git("ls-remote", url, f"refs/heads/{st.base_branch}").strip():
        raise ConfigError(f"GitHub 上没有 {st.base_branch} 分支")
    git("fetch", "-q", "--no-tags", url, f"+refs/heads/{st.base_branch}:refs/remotes/origin/{st.base_branch}")
    head = git("rev-parse", f"refs/remotes/origin/{st.base_branch}").strip()
    listed = {}
    for entry in git("ls-tree", "-r", "-z", head).split("\0"):
        if entry:
            meta, rel = entry.split("\t", 1)
            listed[rel] = meta.split()[2]
    changed = _changed(base, cand)
    # --no-filters：按文件的原样算，不经 .gitattributes 里的换行、过滤器（那些会让算出来的和文件里的不是一回事）。
    blobs = {rel: git("hash-object", "--no-filters", "-w", "--", str(cand / rel)).strip() for rel in changed}
    if changed and all(listed.get(rel) == blobs[rel] for rel in changed):
        return ""
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        git("read-tree", head, index=index)
        for rel in changed:
            was = git("hash-object", "--no-filters", "--", str(base / rel)).strip() if (base / rel).is_file() else None
            if listed.get(rel) not in (was, blobs[rel]):
                raise ConfigError(f"{st.base_branch} 上的 {rel} 和正在运行的 Kernel 里的不一样"
                                  f"（{st.base_branch} 和正在运行的 Kernel 不是同一份），所以不往上合")
            blob = blobs[rel]
            mode = "100755" if os.access(cand / rel, os.X_OK) else "100644"
            git("update-index", "--add", "--cacheinfo", f"{mode},{blob},{rel}", index=index)
        tree = git("write-tree", index=index).strip()
    message = (f"Kernel Line：{_title(a)}（{a['id']}）\n\n改动的文件：" + "、".join(changed)
               + f"\n候选指纹：{a['kernel_line']['fingerprint']}\n")
    sha = git("commit-tree", tree, "-p", head, stdin=message).strip()
    git("push", "-q", "--force", url, f"{sha}:refs/heads/{st.branch_prefix}{a['id']}")
    return sha


def _open_pr(k, a: dict, st: Settings, base: Path, cand: Path, summary: str) -> None:
    if not _publishing(k, st):
        return
    from kernel import desks
    gh = desks.sia(k).gh
    line = a["kernel_line"]
    head = _push_branch(k, a, st, base, cand, gh)
    if not head:
        return  # base_branch 上已经是候选的内容：没有可开的 PR
    line["head"] = head
    branch = f"{st.branch_prefix}{a['id']}"
    number = gh.find_pr(branch)
    title = f"Kernel Line：{_title(a)}（{a['id']}）"
    if number is None or (gh.get_pr(number) or {}).get("state") != "open":
        number = gh.open_pr(title, summary, branch, st.base_branch)
    else:
        gh.edit_pr(number, title, summary)
    line["pr"] = number
    k._save(a)
    k.record.event("kernel_pr_opened", a["id"], pr=number, branch=branch)


def _pending_summary(k, a: dict) -> str:
    try:
        return json.loads(_read_all(state_dir(k) / "pending" / f"{a['id']}.json"))["summary"]
    except (ValueError, KeyError, TypeError):
        return "见批准记录"


def _merge_pr(k, a: dict, st: Settings, base: Path, cand: Path, note: str) -> None:
    if not _publishing(k, st):
        return
    from kernel import desks
    gh = desks.sia(k).gh
    line = a["kernel_line"]
    if line.get("merged"):
        return
    if not line.get("pr"):
        _open_pr(k, a, st, base, cand, _pending_summary(k, a))
    if not line.get("pr"):
        line["merged"] = True  # 连 PR 都不用开：base_branch 上已经是候选的内容
        k._save(a)
        return
    head = _push_branch(k, a, st, base, cand, gh)  # master 这期间可能动过：重新对着它的头做一次
    if not head:
        # 上一次合并已经成了，只是没来得及记下进程就没了：master 上的内容就是候选，算合并过，接着换上。
        line["merged"] = True
        k._save(a)
        k.record.event("kernel_pr_merged", a["id"], pr=line.get("pr"), already=True)
        return
    line["head"] = head
    gh.merge_pr(line["pr"], line["head"], f"Kernel Line：{_title(a)}（{a['id']}）",
                f"批准：{note}\n候选指纹：{line['fingerprint']}" + "".join(f"\n{x}" for x in line.get("remote_notes") or []))
    line["merged"] = True
    k._save(a)
    k.record.event("kernel_pr_merged", a["id"], pr=line["pr"])


def _close_pr(k, a: dict, why: str) -> None:
    line = a.get("kernel_line", {})
    if not line.get("pr") or line.get("merged"):
        return
    try:
        from kernel import desks
        desks.sia(k).gh.close_pr(line["pr"], f"没有换上：{why}")
    except (ConfigError, KeyError) as e:
        k.record.event("kernel_pr_failed", a["id"], error=brief(str(e), 300))


# ====================================================================== 派活循环每轮看一眼

def catch_up(k, dm) -> None:
    """撤掉没人等的候选（它的 Run 被放弃了）；把看护程序新写的告警转给决定方。出错不挡派活。
    只在 Run 确实结束了的时候撤：失败、放弃、成功并且阶段是 done。找不到这个 Run 不算结束（可能只是这一眼没读到）；
    状态是 succeeded 但阶段还没到 done 也不算——那是干活那一段刚收尾，worker 正在交候选、开 PR（a-0362 就撤在这一刻）。"""
    try:
        from kernel import workflow_host
        d = state_dir(k)
        runs = {a["id"]: a for a in k._attempts() if a.get("kind") == KIND}
        for p in kernel_approval.pending(d):
            a = runs.get(p["run"])
            if a is None or workflow_host.unfinished(a):
                continue
            why = {"abandoned": "这次 Run 被放弃了", "failed": "这次 Run 已经失败收场",
                   "succeeded": "这次 Run 已经结束"}.get(a["status"], "这次 Run 已经结束")
            kernel_approval.withdraw(d, p["run"])
            _close_pr(k, a, why)
            _remove(_candidate(k, a).parent)
            k.record.event("kernel_candidate_withdrawn", p["run"], reason=why, status=a["status"], phase=a.get("phase"),
                           fingerprint=str(p.get("fingerprint") or "")[:12])
        g = gate_state(k)
        if g["closed"] and not g["reported"]:
            dm.report(_closed_text(g["closed"]) + "。")
            g["reported"] = True
            _gate_write(k, g)
            k.record.event("kernel_line_close_reported", None, kernel=g["closed"].get("kernel"),
                           fingerprint=(g["closed"].get("fingerprint") or "")[:12])
        alert, seen_file = k.kernel_dir / "guard" / "ALERT.md", d / "alerts-seen"
        if alert.is_file():
            text = alert.read_text(encoding="utf-8", errors="replace")
            try:
                seen = int(seen_file.read_text())
            except (OSError, ValueError):
                seen = 0
            if len(text) > seen:
                dm.report("看护程序的告警（Kernel 试用期）：\n\n" + text[seen:].strip())
                d.mkdir(parents=True, exist_ok=True)
                filelock.replace_text(seen_file, str(len(text)))
                k.record.event("guard_alert_reported", None)
    except (OSError, ValueError, ConfigError) as e:
        k.record.event("kernel_line_catch_up_failed", None, error=brief(str(e), 300))


# ====================================================================== 批准人的命令

def command(k, cmd: str, run: str | None, fingerprint: str | None, note: str) -> tuple[int, str]:
    """`sia kernel-pending`、`sia approve-kernel <Run> <指纹> [说明]`、`sia reject-kernel <Run> <指纹> <原因>`。"""
    d = state_dir(k)
    if cmd == REOPEN:
        return reopen(k)
    if cmd == "kernel-pending":
        waiting = kernel_approval.pending(d)
        closed = gate_state(k)["closed"]
        head = [_closed_text(closed) + "。", ""] if closed else []
        if not waiting:
            return 0, "\n".join(head + ["没有等批准的 Kernel 改动。"])
        parts = head + [f"有 {len(waiting)} 个 Kernel 改动在等批准："]
        for p in waiting:
            parts += ["", "=" * 60, p["summary"].rstrip()]
        return 0, "\n".join(parts)
    a = next((x for x in k._attempts() if x["id"] == run), None)
    if a is None or a.get("kind") != KIND or a.get("phase") != "kernel_waiting" or a["status"] != "waiting":
        return 2, f"没有记下：{run} 不是一个正在等批准的 Kernel 改动（`sia kernel-pending` 查看）。"
    if cmd == "reject-kernel" and not note.strip():
        return 2, "没有记下：否掉要写原因。"
    # 记批准只有一个入口：kernel_approval 自己的命令。这里只是转过去（有测试把守：Kernel 里别处不许直接记）。
    import contextlib
    import io
    verb = "approve" if cmd == "approve-kernel" else "reject"
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = kernel_approval.main([verb, run, fingerprint or "", "--home", str(k.home), "--note", note])
    if code != 0:
        return code, out.getvalue().strip()
    k.record.event("kernel_verdict_given", run, verdict=verb, fingerprint=(fingerprint or "")[:12])
    tail = ("它会自己接着做（再把一次关、合并、换上）" if verb == "approve" else "它会自己收尾")
    return 0, (out.getvalue().strip() + f"\n`sia serve` 正在运行的话{tail}；没在运行就用 `sia resume {a['number']}`。")
