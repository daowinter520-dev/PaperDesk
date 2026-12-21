"""版本替换流程（受保护的内核，ADR-0005；任务单 #13）。

一次尝试分四段，段落记在尝试状态的 phase 里，叫停后续做会从停下的那一段接着走：

1. work（干活）：实现区是当前运行版本的全新副本，加上内核放进去的只读文件，是一份完整的项目
   （prepare；ADR-0014）。编排方案用运行版本的代码。编排方案说"做完了、成功"之后，内核把实现区
   复制成候选版本，放在运行版本之外。
   - 碰了归内核的文件：拒绝替换。
   - 和运行版本一模一样：没有候选版本，运行版本不变。
   - 把关区里没有变更说明（change-note.md，空白也不算）：拒绝替换，连检查都不做。
2. verify（确定性检查，便宜，先做）：内核的结构检查，以及在沙箱里运行候选版本自带的全部检查
   （kernel/candidate_checks.py）。不通过就拒绝替换。
3. check（防砖化检查，要花钱，后做）：在另一块现场（work/<尝试>-check）里，用候选版本自己的编排方案、
   照常调用智能体，做内核固定的标准小自改题（kernel/self_check.py），再由内核判分。
   这一段的花费、时长、叫停都算在同一次尝试里，由总控照常管。
4. 通过就换上：候选版本存为新的一版并切换为运行版本；不通过就丢下候选版本，
   运行版本原样保留，并给出大白话失败说明。

退回（rollback）：一条命令把运行版本切到任一旧版本，留记录；旧版本都不删。

规格 #1 的验证还有两项不在这里：把关方的 code-review 与动手方的测试（编排方案，任务单 #14），
以及决定方的检查（甲、乙，任务单 #18）。
SIA 自己写的命令随版本换上、随退回消失：内核总是运行当前运行版本的入口（kernel/own_commands.py，ADR-0015）。
每次尝试在 GitHub 上的 PR（进入换上前排队时开、换上时合并、没换上时关闭、退回时留记录）由
kernel/publish.py 发布（ADR-0018）；发不出去不挡这里的任何一步。
"""

from __future__ import annotations

import json
import re
import shutil
from contextlib import contextmanager
from pathlib import Path

import os
import signal
import time

from kernel import candidate_checks, filelock, kernel_flow, merge, ownership, projects, publish, self_check, versions
from kernel.records import attempt_text, brief

# 一次尝试最多交回动手方几次（合并冲突、合并后的检查没过、碰了归内核的文件，#39 补充）；再不行就按失败收尾。
MAX_HAND_BACKS = 2
# "别人的改动不见了"单独计数（a-0064 的教训）：前面合并冲突用掉了次数，也至少交回一次，让把关方有机会逐条确认。
MAX_OVERWRITE_HAND_BACKS = 2
# 只动了这些"惰性路径"的候选版本不做防砖化检查（#90）：研究记录不会让 SIA 变砖。
# 会被实例读来当规矩的文档（GLOSSARY.md、CODING_STANDARDS.md、docs/agents/**）和一切代码、测试都不算。
INERT_PREFIXES = ("docs/research/",)


def hand_backs(a: dict) -> int:
    """这次尝试一共交回过几次（两类合计）：新现场、新历史编号都按它区分。"""
    return a.get("merge_rounds", 0) + a.get("overwrite_rounds", 0)

CHANGE_NOTE = "change-note.md"  # 把关方写在把关区根目录的变更说明（规格 #1：由把关方撰写）


def store(kernel) -> versions.VersionStore:
    return versions.VersionStore(kernel.kernel_dir)


def prepare(kernel, a: dict, cfg) -> None:
    """新尝试开工前：确保版本库里有版本，再把当前运行版本复制成实现区。"""
    if a.get("kind") == "experiment":
        from kernel import experiments
        experiments.prepare(kernel, a)
        return
    if a.get("kind") == "paper":
        from kernel import papers
        papers.prepare(kernel, a)
        return
    from kernel import supervisor as sv
    _recover_interrupted(kernel)
    publish.flush(kernel)  # 之前连不上 GitHub 没发出去的，开工前补发（发不出去不挡开工）
    st = store(kernel)
    code_dir = cfg.sia_code_dir or sv.DEFAULT_SIA_CODE_DIR
    seed = st.bootstrap(lambda dest: ownership.build_seed(dest, code_dir))
    if seed:
        kernel.record.event("seed_version_stored", None, version=seed, change_note=versions.SEED_NOTE)
    ws = Path(a["workspace"])
    base = st.current()
    st.fresh_copy(ws / "impl", base)
    a["kernel_visible"] = ownership.overlay(ws / "impl")  # 判断候选碰没碰内核文件时以它为准
    (ws / "review").mkdir(parents=True)
    a.update(phase="work", base_version=base, code_dir=str(st.tree(base) / "sia"))
    if projects.prepare(kernel, a):  # 标着 project:<名字> 的工作项：实现区换成那个项目的副本（ADR-0025）
        return
    kernel_flow.prepare(kernel, a)  # 标着 kernel-line 的工作项（且 Kernel Line 开着）：实现区换成 Kernel 的完整拷贝（ADR-0023）


def _kernel_visible(kernel, a: dict) -> dict[str, str]:
    """开工时放进实现区的内核只读文件。旧记录没有记：用内核存着的实现区起点（基线）里的那几份——
    它就是开工时放进去的；基线也没有的，用这次 Run 开工时的那份内核（#88 记了的话），再不行才用当前这份。"""
    if isinstance(a.get("kernel_visible"), dict):
        return a["kernel_visible"]
    from kernel import kernels, workflow_host
    base = workflow_host._baseline_dir(kernel, a)
    return ownership.visible_of(base if base.is_dir() else kernels.code_root(kernel, a))


def drive(kernel, a: dict, cfg, adapter) -> tuple[int, str]:
    """跑（或续做）一次尝试的全部段落；返回（退出码, 大白话报告）。"""
    from kernel import supervisor as sv, workflow_host
    if a.get("kind") == "experiment":
        from kernel import experiments
        return experiments.drive(kernel, a, cfg, adapter)
    if a.get("kind") == "paper":
        from kernel import papers
        return papers.drive(kernel, a, cfg, adapter)
    if a.get("kind") == projects.KIND:  # 外部项目的 Run：交付到项目仓库，不换 SIA 的版本（ADR-0025）
        return projects.drive(kernel, a, cfg, adapter)
    if a.get("kind") == kernel_flow.KIND:  # 改 Kernel 自己的 Run 走另一条路（ADR-0023）
        return kernel_flow.drive(kernel, a, cfg, adapter)
    if a.get("phase", "work") == "work":
        code, text = kernel._drive(a, cfg, adapter)
        if a["status"] not in sv.PENDING and a["status"] != "succeeded" and a.get("published"):
            # 交回动手方重做的那一段没做成：这次尝试到此为止，它的 PR 关掉并写明原因。
            publish.closed(kernel, a, a["reason"])
            kernel._save(a)
        if a["status"] != "succeeded" or "base_version" not in a:
            return code, text
        st = store(kernel)
        ws = Path(a["workspace"])
        try:
            candidate = st.stage(a["id"], ws / "impl")
        except versions.NotPlain as e:
            return _reject(kernel, a, sv, str(e))
        unseen = workflow_host.done_gate(kernel, a, candidate)  # 要装的是这一份，不是实现区：再对一次
        if unseen:
            shutil.rmtree(candidate.parent, ignore_errors=True)
            return _reject(kernel, a, sv, unseen.rstrip("。"))
        baseline = _kernel_visible(kernel, a)
        owned = candidate_checks.ownership_problems(candidate, baseline)
        if owned:
            # 碰了归内核的文件：先交回动手方改正（共用交回上限）；交回过一次还碰，才拒绝。
            if a.get("kernel_files_handed_back") or a.get("merge_rounds", 0) >= MAX_HAND_BACKS:
                return _reject(kernel, a, sv, owned + ("（已经交回动手方改过一次，仍然碰了）"
                                                       if a.get("kernel_files_handed_back") else ""))
            kernel.record.event("kernel_files_handed_back", a["id"], reason=brief(owned, 300))
            a["kernel_files_handed_back"] = True
            _hand_back(kernel, a, st, candidate, a["base_version"],
                       f"【内核说明：碰了归内核的文件】{owned.rstrip('。')}。这些文件归受保护的内核，SIA 改不了。"
                       "实现区现在是你交出的样子：请把对这些文件的改动撤掉（内核的文件恢复原样；"
                       "SIA 自己的决策记录从 1001 起编号，例如 docs/adr/1001-…），其余照旧，再交把关方审查。"
                       "再碰一次，内核就拒绝替换。", "merge")
            shutil.rmtree(candidate.parent, ignore_errors=True)
            return drive(kernel, a, cfg, adapter)
        ownership.strip(candidate, baseline)
        if st.same_as(candidate, a["base_version"]) and hand_backs(a):
            # 合并冲突交回之后，这次尝试自己的改动一点都没留下：工作项没做成，不能显示成功（ADR-0016）。
            return _reject(kernel, a, sv, "合并冲突交回动手方之后，这次尝试自己的改动一点都没有留下，"
                                          "工作项没有做成")
        if st.same_as(candidate, a["base_version"]):
            shutil.rmtree(candidate.parent)
            a["phase"] = "done"
            kernel.record.event("no_candidate", a["id"], version=a["base_version"])
            kernel._finish(a, "succeeded", a["reason"])
            return code, (text + f"\n实现区和运行版本相比没有任何改动，所以没有候选版本；"
                                 f"运行版本保持不变，仍是第 {a['base_version']} 版。")
        pending = a.pop("overwrite_pending", None)
        if pending:  # 交回时列出了别人不见了的行：把关方写了逐条确认，这些行内核才不再拦
            check = _read_note(ws, f"review/{OVERWRITE_CHECK}")
            if check:
                confirmed = a.setdefault("overwrite_confirmed", {})
                for rel, lines in pending.items():
                    confirmed[rel] = sorted(set(confirmed.get(rel, [])) | set(lines))
                kernel.record.event("overwrite_confirmed", a["id"], paths=sorted(pending), note=brief(check, 300))
        note = _read_note(ws, f"review/{CHANGE_NOTE}")
        if not note:
            return _reject(kernel, a, sv, f"没有变更说明：把关方没有在把关区写 {CHANGE_NOTE}（或写的是空的）。"
                                          "没有变更说明的候选版本，内核拒绝替换")
        a.update(phase="verify", change_note=note, work_calls=len(a["calls"]))
        rounds = hand_backs(a)
        publish.candidate(kernel, a, f"交回动手方重做（第 {rounds} 次）之后、把关方重新审过的候选版本" if rounds
                          else "把关方审查通过，进入换上前排队", reworked=bool(rounds))
        kernel._save(a)
    if a["phase"] not in ("verify", "check"):
        return sv.EXIT_FAILED, attempt_text(a)
    # 合并 → 候选检查 → 防砖化检查 → 换上，一次只让一个尝试走这一段，其余的按到达顺序排队（#39 补充）。
    # 走这一段时运行版本不会被别人换掉，所以每次尝试最多检查一遍（合并冲突交回动手方的除外）。
    with _landing_turn(kernel, a, sv) as turn:
        outcome = _land(kernel, a, cfg, adapter, sv) if turn else (
            sv.EXIT_PAUSED, attempt_text(a) + "\n" + sv._next_steps("stopped"))
    if outcome is None:  # 合并冲突交回了动手方（或运行版本被退回过）：从头再走
        return drive(kernel, a, cfg, adapter)
    return outcome


def _land(kernel, a: dict, cfg, adapter, sv) -> tuple[int, str] | None:
    """轮到这次尝试时：先合到当时的运行版本上，再检查一遍就换上。返回 None 表示要从头再走。"""
    if store(kernel).current() != a["base_version"]:
        outcome = _catch_up(kernel, a, sv)
        if outcome is not None or a["phase"] == "work":
            return outcome
    if a["phase"] == "verify":
        paused = _verify(kernel, a, cfg, sv)
        if paused:
            return paused
        if a["phase"] == "done":
            return sv.EXIT_FAILED, attempt_text(a)
        if a["phase"] == "work":  # 合并后的检查没过，交回了动手方
            return None
    if a["phase"] != "check":
        return sv.EXIT_FAILED, attempt_text(a)
    if a.get("inert"):  # 只动了研究记录（#90）：不做防砖化检查，直接换上
        publish.note(kernel, a, "防砖化检查：没有做。这一版相对出发版本只动了研究记录（docs/research/），"
                                "不会让 SIA 变砖。")
        return _install_in_turn(kernel, a, sv)
    code, text = kernel._drive(a, cfg, adapter)
    if a["status"] in sv.PENDING:
        return code, text  # 叫停或到上限：续做时接着做检查
    if a["status"] != "succeeded":
        failure = f"它没做成——{a['reason']}"
    else:
        failure = self_check.verify(kernel, a)
    if failure:
        why = f"防砖化检查没通过：让新版本做内核的标准小自改题，{failure.rstrip('。')}" + _check_calls(a)
        if _hand_back_after_merge(kernel, a, why):
            return None
        return _reject(kernel, a, sv, why)
    publish.note(kernel, a, "防砖化检查：通过（新版本照常调用智能体，做完了内核的标准小自改题）。")
    return _install_in_turn(kernel, a, sv)


# ---------------------------------------------------------------- 排队换版本（ADR-0016）

@contextmanager
def _landing_turn(kernel, a: dict, sv):
    """排队等轮到这次尝试走"合并 → 检查 → 换上"这一段；yield True 表示轮到了，False 表示排队时被叫停
    （已按叫停收尾，续做时重新排）。队伍记在 kernel/state/landing.json，按到达顺序；
    排在前面的进程意外退出了就从队伍里去掉，不会把队伍卡死。排队的时间不算这次尝试的运行时长。"""
    line_file = kernel.kernel_dir / "state" / "landing.json"
    me = {"attempt": a["id"], "pid": os.getpid()}
    # 因合并被交回过、重新过审的：排到队伍前面（正在走这一段的那个之后、别的优先者之后），
    # 免得被同一个文件一再插队、一直追不上（a-0064 的教训）。上限照旧。
    if a.get("landing_priority"):
        me["priority"] = True

    def update(add: bool = False, leave: bool = False) -> list[dict]:
        with filelock.hold(line_file.with_suffix(".lock")):
            line = json.loads(line_file.read_text()) if line_file.exists() else []
            line = [e for e in line if e == me or (e["attempt"] != a["id"] and sv._pid_alive(e["pid"]))]
            if add and me not in line:
                if me.get("priority") and line:
                    at = 1  # 不抢正在走这一段的那个
                    while at < len(line) and line[at].get("priority"):
                        at += 1
                    line.insert(at, me)
                    kernel.record.event("landing_priority", a["id"], ahead=[e["attempt"] for e in line[:at]])
                else:
                    line.append(me)
            if leave:
                line = [e for e in line if e != me]
            filelock.replace_text(line_file, json.dumps(line))
            return line

    kernel._clear_stop()  # 之前没人接的叫停不作用于这一次
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, kernel._on_signal)
    line = update(add=True)
    try:
        if line[0] != me:
            a.update(status="running", reason="", supervisor_pid=os.getpid(), in_line=True)
            kernel._save(a)
            kernel.record.event("landing_queued", a["id"], ahead=[e["attempt"] for e in line[:line.index(me)]])
            while line[0] != me and not kernel._stop_requested():
                time.sleep(sv.POLL_SECONDS)
                line = update()
            a.pop("in_line", None)
            if line[0] != me:
                kernel._clear_stop()
                kernel._finish(a, "stopped", sv.STOPPED_REASON)
            else:
                kernel._save(a)
                kernel.record.event("landing_turn", a["id"])
        yield line[0] == me
    finally:
        update(leave=True)

def _install_in_turn(kernel, a: dict, sv) -> tuple[int, str] | None:
    """换上。正常情况下轮到这次尝试时已经合到了运行版本上（_land），这里直接换上；运行版本在检查期间
    被退回过（`sia rollback`）时照旧合上去、从检查重来（返回 None）。别的尝试已经换上的改动被盖掉了，就拒绝替换。"""
    st = store(kernel)
    staged = st.candidates / a["id"]
    candidate = staged / "tree"
    with filelock.hold(kernel.kernel_dir / "state" / "install.lock"):
        current = st.current()
        if current == a["base_version"]:
            first = a.get("first_base", current)
            lost = {} if first == current else merge.lost_lines(
                st.tree(first), st.tree(current), staged / "original", candidate)
            unconfirmed = _not_confirmed(lost, a.get("overwrite_confirmed") or {})
            if unconfirmed:
                return _overwrite_found(kernel, a, sv, st, candidate, current, unconfirmed)
            if lost:  # 把关方逐条确认过这些行是有意挪走或改写的（#39 补充）
                kernel.record.event("overwrite_accepted", a["id"], paths=sorted(lost))
            number = st.install(candidate, a["change_note"], a["spent_usd"], a["id"], a["base_version"],
                                self_check=not a.get("inert"))
            a["phase"] = "done"
            kernel.record.event("version_installed", a["id"], version=number, parent=a["base_version"],
                                cost_usd=a["spent_usd"], change_note=a["change_note"])
            done = ("只动了研究记录，没有做防砖化检查" if a.get("inert") else "防砖化检查通过")
            kernel._finish(a, "succeeded", f"{done}，已换上第 {number} 版。变更说明：{brief(a['change_note'])}"
                                           + _check_calls(a).replace("（", "\n（", 1))
            publish.installed(kernel, a, number, send=False)
            installed = True
        else:
            installed = False
    if installed:
        publish.flush(kernel)  # 离开换版本的锁之后再发，GitHub 慢的时候不挡别的尝试换版本
        return sv.EXIT_OK, attempt_text(a)
    outcome = _catch_up(kernel, a, sv)
    return outcome  # None：合上了要从检查重来，或合不上交回了动手方


def _catch_up(kernel, a: dict, sv) -> tuple[int, str] | None:
    """运行版本已经被别的尝试换过：把这次的改动合到新的运行版本上。合得上就回到确定性检查
    （phase=verify，返回 None）；合上之后和运行版本一模一样就收尾；合不上交回动手方（phase=work，返回 None）。"""
    st = store(kernel)
    staged = st.candidates / a["id"]
    candidate = staged / "tree"
    current = st.current()
    if "first_base" not in a:  # 记下最初交出的候选版本，换上之前用它核对没盖掉别人的改动
        shutil.rmtree(staged / "original", ignore_errors=True)
        shutil.copytree(candidate, staged / "original")
        a["first_base"] = a["base_version"]
        kernel._save(a)
    merged = staged / "merged"
    shutil.rmtree(merged, ignore_errors=True)
    conflicts = merge.merge_trees(st.tree(a["base_version"]), candidate, st.tree(current), merged)
    old = a["base_version"]
    if not conflicts:
        previous = staged / "previous"
        shutil.rmtree(previous, ignore_errors=True)
        candidate.rename(previous)
        merged.rename(candidate)
        shutil.rmtree(previous)
        if st.same_as(candidate, current):
            shutil.rmtree(staged)
            a.update(phase="done", base_version=current)
            kernel.record.event("no_candidate", a["id"], version=current)
            publish.closed(kernel, a, f"这次尝试的改动已经都在第 {current} 版里了，没有要换上的。")
            kernel._finish(a, "succeeded", f"这次尝试的改动已经都在第 {current} 版里了，没有要换上的；"
                                           f"运行版本保持不变，仍是第 {current} 版。")
            return sv.EXIT_OK, attempt_text(a)
        a.update(base_version=current, phase="verify", rebases=a.get("rebases", 0) + 1, merged=True)
        kernel.record.event("candidate_rebased", a["id"], version_from=old, version_to=current)
        publish.candidate(kernel, a, f"别的尝试先换上了第 {current} 版：内核把这次的改动合到第 {current} 版上，"
                                     "合得上，接着重新检查")
        kernel._save(a)
        return None
    kernel.record.event("merge_conflict", a["id"], version_from=old, version_to=current, paths=conflicts)
    if a.get("merge_rounds", 0) >= MAX_HAND_BACKS:
        shutil.rmtree(merged)
        return _reject(kernel, a, sv, f"和新的运行版本合不上（{'、'.join(conflicts[:10])}），"
                                      f"已经交回动手方 {MAX_HAND_BACKS} 次，不再交回")
    listed = "\n".join(f"- {p}" + _deleted_note(st, p, old, current) for p in conflicts)
    # 顺便初步核对别人换上的行（冲突没解决前只是初步的），一起列出来，争取一轮解决两类问题：
    # 合并结果里已经不见的，加上合不上的文件里、按你交出的样子会丢掉的别人的行（解决冲突时最容易丢的就是它们）。
    first, now_tree, original = st.tree(a["first_base"]), st.tree(current), staged / "original"
    lost = merge.lost_lines(first, now_tree, original, merged)
    for rel, lines in merge.lost_lines(first, now_tree, original, original).items():
        if rel in conflicts and rel not in lost:
            lost[rel] = lines
    lost = _not_confirmed(lost, a.get("overwrite_confirmed") or {})
    extra = ""
    if lost:
        extra = ("\n\n另外，内核初步核对到下面这些别的尝试换上的行，在合并结果里已经不见了、或按你交出的样子会被丢掉（冲突解决前只是初步结果）：\n"
                 f"{_lost_listing(lost)}\n动手方：请把它们保留下来，或在变更说明里逐条写明去向。"
                 f"把关方：请逐条确认，写在把关区根目录的 {OVERWRITE_CHECK} 里。")
        a["overwrite_pending"] = lost
    a["landing_priority"] = True  # 再次过审后优先换上
    _hand_back(kernel, a, st, merged, current,
               f"【内核说明：合并冲突】你做完这项之后，别的尝试已经换上了第 {current} 版，你的改动有些地方和它"
               f"合不上。实现区现在是第 {current} 版加上你的改动；下面这些文件合不上（文本文件里有 <<<<<<< 标记，"
               f"其余的保留了第 {current} 版的样子）：\n{listed}\n请在保留别的尝试的改动的前提下，把这一项的改动"
               "合进去，再交把关方审查。别的尝试已经换上的改动一行都不能丢，否则内核拒绝替换。" + extra, "merge")
    shutil.rmtree(merged)
    shutil.rmtree(candidate)  # 干活一段重新走完会重新交出候选版本
    return None


def _deleted_note(st, rel: str, old: int, current: int) -> str:
    """冲突的文件在运行版本里已经被删掉了：写明是第几版删的（只说"合不上"让人摸不着头脑）。"""
    if (st.tree(current) / rel).exists() or not (st.tree(old) / rel).exists():
        return ""
    for v in range(old + 1, current + 1):
        try:
            gone = not (st.tree(v) / rel).exists()
        except Exception:
            continue
        if gone:
            return (f"（这个文件已被第 {v} 版删除：你改了它，但运行版本里已经没有它了。请把你的改动挪到现在"
                    "负责这件事的地方，或者说明为什么还需要它）")
    return f"（这个文件已在第 {current} 版里被删除）"


def _lost_listing(lost: dict) -> str:
    shown, count = [], 0
    for rel in sorted(lost):
        shown.append(f"{rel}：")
        for line in lost[rel]:
            count += 1
            if count <= 40:
                shown.append(f"    {brief(line, 200)}")
    if count > 40:
        shown.append(f"（还有 {count - 40} 行没列出）")
    return "\n".join(shown)


def _not_confirmed(lost: dict, confirmed: dict) -> dict:
    """lost 里把关方还没确认过的那些行。"""
    out = {}
    for rel, lines in lost.items():
        rest = [line for line in lines if line not in (confirmed.get(rel) or [])]
        if rest:
            out[rel] = rest
    return out


OVERWRITE_CHECK = "overwrite-check.md"  # 把关方确认别人的改动去向时，写在把关区根目录的说明


def _overwrite_found(kernel, a: dict, sv, st, candidate: Path, current: int, lost: dict):
    """候选版本里不见了别的尝试已经换上的一些行（#39 补充）。常见的是有意挪走或改写，按行核对看不出来：
    交回动手方（新的运行版本为底，列出这些行），要它保留、或在变更说明里逐条写明去向；把关方审查时
    逐条确认，写在把关区的 overwrite-check.md 里。确认过的行内核不再拦；没确认就少了别人的改动，不换上。"""
    paths = sorted(lost)
    if a.get("overwrite_rounds", 0) >= MAX_OVERWRITE_HAND_BACKS:  # 单独计数，不被合并冲突的次数挤掉
        return _reject(kernel, a, sv, "这个候选版本会盖掉别的尝试已经换上的改动（"
                       + "、".join(paths[:10]) + (" 等" if len(paths) > 10 else "")
                       + f"），为此已经交回动手方 {MAX_OVERWRITE_HAND_BACKS} 次，把关方也没有确认，不再交回")
    count = sum(len(v) for v in lost.values())
    listed = _lost_listing(lost)
    kernel.record.event("overwrite_handed_back", a["id"], version=current, paths=paths, lines=count)
    _hand_back(kernel, a, st, candidate, current,
               f"【内核说明：别人的改动不见了】别的尝试已经换上了第 {current} 版。下面这些是它们换上的行，"
               f"在你的候选版本里不见了：\n{listed}\n"
               f"动手方：实现区现在是第 {current} 版加上你的改动。请逐条处理：要么把这些行保留下来；要么在变更说明里"
               "逐条写明为什么挪走或改写、挪到了哪里。\n"
               f"把关方：请逐条确认这些行确实还在，或者确实被等价地保留了（挪到了别处、改写后作用不变），"
               f"把逐条的确认写在把关区根目录的 {OVERWRITE_CHECK} 里。没有这份确认，内核不会换上。", "overwrite")
    a["overwrite_pending"] = lost
    kernel._save(a)
    shutil.rmtree(candidate)
    return None


def _hand_back_after_merge(kernel, a: dict, failure: str) -> bool:
    """合到新运行版本上没有冲突、但合并后的检查（候选自带检查或防砖化检查）没过：多半是别的尝试改了行为，
    这次的改动要照新版本调整。交回动手方（新的运行版本为底，带上没过的检查原文）；没合并过、
    或已经交回够次数了，返回 False，由调用方按失败收尾。"""
    if not a.get("merged") or a.get("merge_rounds", 0) >= MAX_HAND_BACKS:
        return False
    st = store(kernel)
    candidate = st.candidates / a["id"] / "tree"
    current = a["base_version"]
    kernel.record.event("merged_checks_failed", a["id"], version=current, reason=brief(failure, 300))
    _hand_back(kernel, a, st, candidate, current,
               f"【内核说明：合并后的检查没过】你做完这项之后，别的尝试已经换上了第 {current} 版。你的改动和它"
               f"合得上，但合在一起之后检查没过。实现区现在是第 {current} 版加上你的改动。没过的检查原文：\n\n"
               f"{failure}\n\n请照第 {current} 版的样子调整这一项的改动（例如更新被新版本改变的期望），"
               "让检查通过，再交把关方审查。别的尝试已经换上的改动一行都不能丢，否则内核拒绝替换。", "merge")
    shutil.rmtree(candidate)
    return True


def _hand_back(kernel, a: dict, st, merged: Path, current: int, note: str, kind: str) -> None:
    """交回动手方：在新的运行版本上开一块新现场，放进 merged（这次尝试的改动合到新版本上的样子，
    可能含冲突标记），干活一段从头再走一遍（动手方解决，把关方审过）。基线是新的运行版本，
    所以审查副本里是这次尝试的全部改动。"""
    from kernel import workflow_host
    rounds = hand_backs(a) + 1
    publish.note(kernel, a, f"交回动手方重做（第 {rounds} 次）。内核交给动手方的说明：\n\n{note}")
    ws = Path(a["workspace"]).parent / f"{a['id']}-merge{rounds}"
    counter = "overwrite_rounds" if kind == "overwrite" else "merge_rounds"
    a[counter] = a.get(counter, 0) + 1
    shutil.rmtree(ws, ignore_errors=True)
    st.fresh_copy(ws / "impl", current)
    a["kernel_visible"] = ownership.overlay(ws / "impl")
    (ws / "review").mkdir(parents=True)
    a.pop("op_memo", None)
    a.pop("merged", None)
    a.update(phase="work", base_version=current, code_dir=str(st.tree(current) / "sia"), workspace=str(ws),
             history=[], merge_note=note)
    kernel._save(a)
    workflow_host.ensure_workspace(kernel, a)  # 基线：新的运行版本
    base_files, merged_files = merge.files(st.tree(current)), merge.files(merged)
    for rel in merge.changed(base_files, merged_files):
        target = ws / "impl" / rel
        if rel in merged_files:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(merged_files[rel])
        else:
            target.unlink(missing_ok=True)


def _verify(kernel, a: dict, cfg, sv) -> tuple[int, str] | None:
    """确定性检查。通过就进入防砖化检查（phase=check）；不通过就拒绝（phase=done）；
    被叫停或到时长上限就停在这一段，返回给决定方看的报告（续做时重跑这一段）。"""
    candidate = store(kernel).candidates / a["id"] / "tree"
    from kernel import workflow_host
    timeout, failure = candidate_checks.timeout_from(workflow_host._raw_config(kernel))
    failure = failure or candidate_checks.structure_problems(candidate)
    if not failure:
        kernel._clear_stop()  # 之前没人接的叫停不作用于这一次
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, kernel._on_signal)
        a.update(status="running", reason="", supervisor_pid=os.getpid())
        kernel._save(a)
        kernel.record.event("candidate_checks_started", a["id"])
        start, base = time.monotonic(), a["active_seconds"]
        lim = cfg.limits

        def time_left() -> float:
            return float(lim.per_attempt_seconds) - (base + time.monotonic() - start)

        kind, failure = ("time_limit", "") if time_left() <= 0 else \
            candidate_checks.run(kernel, a, candidate, timeout, time_left)
        a["active_seconds"] = base + time.monotonic() - start
        kernel._clear_stop()
        if kind == "stopped":
            kernel._finish(a, "stopped", sv.STOPPED_REASON)
            return sv.EXIT_PAUSED, attempt_text(a) + "\n" + sv._next_steps("stopped")
        if kind == "time_limit":
            kernel._finish(a, "limit_reached", kernel._time_reason(lim))
            return sv.EXIT_PAUSED, attempt_text(a) + "\n" + sv._next_steps("limit_reached")
    if failure:
        if not _hand_back_after_merge(kernel, a, failure):
            _reject(kernel, a, sv, failure)
        return None
    kernel.record.event("candidate_checks_passed", a["id"])
    st = store(kernel)
    changed = merge.changed(merge.files(st.tree(a["base_version"])), merge.files(candidate))
    a["inert"] = bool(changed) and all(rel.startswith(INERT_PREFIXES) for rel in changed)
    publish.note(kernel, a, "候选版本自带的检查：通过（内核在沙箱里运行 "
                 f"`{' '.join(candidate_checks.CHECK_COMMAND)}`；结构检查也通过）。")
    task, expect = self_check.new_task()
    if a["inert"]:  # 只动了研究记录（#90）：不做防砖化检查
        a.update(phase="check")
        kernel.record.event("self_check_skipped", a["id"], paths=sorted(changed)[:20])
        kernel._save(a)
        return None
    again = hand_backs(a) + a.get("rebases", 0)  # 合到新版本后再检查：新现场、新基线
    check_ws = Path(a["workspace"]).parent / f"{a['id']}-check{again or ''}"
    shutil.rmtree(check_ws, ignore_errors=True)
    shutil.copytree(candidate, check_ws / "impl")
    ownership.overlay(check_ws / "impl")  # 防砖化检查也在一份完整的项目上做
    (check_ws / "review").mkdir()
    a.update(phase="check", check={"request": task, "history": [], "workspace": str(check_ws),
                                   "code_dir": str(candidate / "sia"), "expect": expect})
    kernel._save(a)
    kernel.record.event("self_check_started", a["id"], workspace=str(check_ws))
    return None


def _recover_interrupted(kernel) -> None:
    """一段已经做完（状态写成了"已完成"），后面的段落还没走完，内核却意外退出（处理候选版本之前、
    合到新运行版本的途中）：这样的尝试没换上任何东西，改记为失败，免得记录里看起来像成功了。
    还有进程在推进的（并行时别的尝试正处在这一步）不算。"""
    from kernel.supervisor import _pid_alive
    for a in kernel._attempts():
        if (a.get("kind") != projects.KIND  # 项目 Run 能续做：supervisor._recover 按暂停处理
                and a.get("phase") in ("work", "verify", "check") and a["status"] == "succeeded"
                and not _pid_alive(a.get("supervisor_pid"))):
            a["phase"] = "done"
            why = ("这次尝试的活做完了，但内核在检查候选版本之前意外退出，没有换上新版本；"
                   f"运行版本保持不变，仍是第 {a['base_version']} 版。")
            publish.closed(kernel, a, why)
            kernel._finish(a, "failed", why)


def _check_calls(a: dict) -> str:
    first, total = a["work_calls"] + 1, len(a["calls"])
    if total < first:
        return ""
    which = f"第 {first} 次" if total == first else f"第 {first}–{total} 次"
    return f"（下面列出的智能体调用里，{which}是防砖化检查做题用的，用量已算进这次尝试）"


_read_note = filelock.read_note


def _reject(kernel, a: dict, sv, why: str) -> tuple[int, str]:
    a["phase"] = "done"
    shutil.rmtree(store(kernel).candidates / a["id"], ignore_errors=True)
    base = a["base_version"]
    kernel.record.event("candidate_rejected", a["id"], reason=why, version=base)
    publish.closed(kernel, a, f"{why}。所以没有换上新版本，运行版本保持不变，仍是第 {base} 版。")
    kernel._finish(a, "failed", f"{why}。所以没有换上新版本，运行版本保持不变，仍是第 {base} 版。")
    return sv.EXIT_FAILED, attempt_text(a)


# ---------------------------------------------------------------- 退回命令

def rollback(kernel, target: str) -> tuple[int, str]:
    from kernel import supervisor as sv
    m = re.fullmatch(r"\s*(?:v-?)?0*(\d+)\s*", str(target), re.IGNORECASE)
    if not m:
        return sv.EXIT_REFUSED, f"没有退回：{target!r} 不是版本号。请写成数字，例如 `sia rollback 1`。"
    number = int(m.group(1))
    try:
        kernel._lock()
    except sv.Refused:
        return sv.EXIT_REFUSED, "没有退回：现在有一次尝试正在进行。请等它结束，或先用 `sia stop` 叫停。"
    kernel._recover()
    paused = [a for a in kernel._attempts() if a["status"] in sv.PENDING]
    if paused:
        # 停在半路的尝试是在旧的运行版本上做的；续做换上时会把这次退回悄悄盖掉，所以先让决定方定。
        return sv.EXIT_REFUSED, (f"没有退回：第 {paused[0]['number']} 次尝试停在半路。"
                                 "请先用 `sia resume` 续做完，或用 `sia abandon` 放弃，再退回。")
    st = store(kernel)
    have, current = st.numbers(), st.current()
    if number not in have:
        listed = "、".join(f"第 {n} 版" for n in have) or "还没有任何版本"
        return sv.EXIT_REFUSED, f"没有退回：版本库里没有第 {number} 版（现有：{listed}）。"
    if number == current:
        return sv.EXIT_REFUSED, f"没有退回：已经在运行第 {number} 版了。"
    st.set_current(number)
    kernel.record.event("rolled_back", None, version_from=current, version_to=number)
    publish.rolled_back(kernel, current, number)
    meta = st.meta(number)
    return sv.EXIT_OK, (f"已退回到第 {number} 版（原来运行的是第 {current} 版）。\n"
                        f"- 这一版换上于 {meta['installed_at']}；变更说明：{brief(meta['change_note'])}\n"
                        f"- 第 {current} 版仍留在版本库里，需要时可以用 `sia rollback {current}` 换回去。\n"
                        f"下一次尝试会从第 {number} 版的全新副本开始。")
