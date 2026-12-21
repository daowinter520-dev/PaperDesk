"""Kernel Line 的批准：落在哪、谁能批、三档批准人（受保护的内核，ADR-0023 第 5 条）。

批准对着的是候选那棵树的指纹（fingerprint）：检查通过并冻结的是哪棵树，批准的就是哪棵树；树变了，批准作废。

批准记在 <主目录>/kernel/state/kernel_line/ 里（Kernel 存储：实例读不到、写不了）：
- pending/<Run>.json：等批准的候选——指纹、Kernel 写的摘要、各项检查的结果。由换版本流程交上来（submit）。
- approvals.jsonl：只追加。每条写明谁、何时、对哪个指纹、看了什么摘要。

批准人是一个可以换的位置，写在内核配置 "kernel_line": {"approver": …}（实例够不着；换档是放宽权限）：
- coordinator（默认）：决定方代理显式运行一条命令才算批准。
      python3 -m kernel.kernel_approval approve <Run> <指纹前 12 位以上> --home <SIA 主目录> [--note 说明]
  指纹必须亲手写上：批准的是看过的那一棵树，不是“这个 Run 最新的随便什么”。
- shadow：仍由决定方代理批；同时记下“只看检查会不会批”，之后统计两者是否一致（agreement）。
- checks：REQUIRED_EVIDENCE 里的检查全部通过就算批准，同样留痕。缺一项、有一项没过，就退回 coordinator 档等人。
  静态把关（kernel_line.gate）是其中一项：白名单之外、FROZEN 里的改动永远不会被自动批准。

派活进程不会自己产生 coordinator 的批准：give_verdict 只有这个文件的命令行入口调用（tests/test_kernel_approval.py 把守）。
还没有接进换版本流程，也还没有 `sia` 的子命令（kernel/cli.py 别的会话在改，见 ADR-0023 的接入清单）。
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from kernel import filelock, kernel_line

MODES = ("coordinator", "shadow", "checks")
DEFAULT_MODE = "coordinator"
# checks 档下必须全部为 True 才算批准。少一项就退回 coordinator 档。
REQUIRED_EVIDENCE = (
    "gate",        # 静态把关通过（只动了白名单、没碰 FROZEN、旧测试和假件逐字节不变、没有新增危险能力）
    "old_tests",   # 旧 Kernel 的测试集跑候选：全过，项数和跳过数与基准相同
    "new_tests",   # 候选新加的测试：全过
    "canary",      # 候选 Kernel 完整做完一次假 Run
    "roundtrip",   # 走过去再走回来（kernel/roundtrip_check.py）
    "guard",       # 看护程序在位（guard_in_place）
)
EVIDENCE_PLAIN = {"gate": "静态把关", "old_tests": "旧测试跑候选", "new_tests": "新加的测试", "canary": "候选做完一次演练",
                  "roundtrip": "走过去再走回来", "guard": "看护程序在位"}
MIN_FINGERPRINT_CHARS = 12
GUARD_MAX_SILENCE_SECONDS = 300


class Refused(Exception):
    """这次批准或否决没有记下；str() 是大白话原因。"""


@dataclass(frozen=True)
class Decision:
    approved: bool
    waiting: bool      # 还在等决定方代理（没批准也没否决）
    by: str | None     # coordinator / checks
    note: str


def state_dir(kernel_dir: Path) -> Path:
    return Path(kernel_dir) / "state" / "kernel_line"


def mode_from(raw: dict) -> tuple[str, str]:
    """内核配置里的批准人档位。没写是 coordinator；写错了也按 coordinator（最严的一档），并返回大白话问题。"""
    section = raw.get("kernel_line") if isinstance(raw, dict) else None
    if section is None:
        return DEFAULT_MODE, ""
    value = section.get("approver", DEFAULT_MODE) if isinstance(section, dict) else section
    if isinstance(section, dict) and isinstance(value, str) and value in MODES:
        return value, ""
    return DEFAULT_MODE, (f"内核配置里 kernel_line 的 approver 写的是 {value!r}，只能是 "
                          + " / ".join(MODES) + "；现在按 coordinator（要决定方代理显式批准）处理")


KERNEL_META = ".sia-kernel.json"  # Kernel 存储给每一份贴的标签（kernels._install_tree 写的），不是 Kernel 的内容


def fingerprint(tree: Path) -> str:
    """一棵文件树的指纹：每个文件的路径和内容都算进去（不算 ownership.NOISE，不算 Kernel 存储贴的那张标签——
    所以候选存进 Kernel 存储之后还能拿同一个指纹来核对；候选里动了那张标签，静态把关会拒）。"""
    h = hashlib.sha256()
    for rel, sha in sorted(kernel_line.files(tree).items()):
        if rel == KERNEL_META:
            continue
        h.update(f"{rel}\0{sha}\n".encode())
    return h.hexdigest()


def guard_problem(kernel_dir: Path, base: str | None, now: float | None = None) -> str:
    """看护程序现在看不看得住：空串是看得住，否则是一句原因。

    两样都要：它在跑（每分钟写一次自己的状态文件，几分钟没写就当它不在）；它记下的“最近一份好的”
    就是 base（现在运行的这一份）——不然新 Kernel 出事时没有地方可回。base 是 None 时只看第一样。"""
    f = Path(kernel_dir) / "guard" / "state.json"
    try:
        age = (time.time() if now is None else now) - f.stat().st_mtime
    except OSError:
        return "看护程序没有装（或没运行过）"
    if age > GUARD_MAX_SILENCE_SECONDS:
        return f"看护程序没在跑（它的状态文件 {int(age)} 秒没更新了）"
    if f.with_name("stopped").exists():
        return "看护程序处于“已停”状态（紧急停止之后还没有人运行 guard resume），现在不看护"
    if base is None:
        return ""
    try:
        state = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "看护程序的状态文件读不懂"
    good = state.get("good") if isinstance(state, dict) else None
    if good != base:
        return (f"看护程序记下的“最近一份好的”Kernel 是 {good or '（还没有）'}，不是现在运行的 {base}"
                "（现在这一份还在试用期，或者看护刚装上）：出事时没有地方可回")
    return ""


def guard_in_place(kernel_dir: Path, now: float | None = None, base: str | None = None) -> bool:
    return not guard_problem(kernel_dir, base, now)


def auto_verdict(evidence: dict | None) -> tuple[bool, list[str]]:
    """只看检查：会不会批。返回（会, 缺的或没过的项）。只认 True，别的值都算没过。"""
    evidence = evidence if isinstance(evidence, dict) else {}
    lacking = [name for name in REQUIRED_EVIDENCE if evidence.get(name) is not True]
    return not lacking, lacking


# ---------------------------------------------------------------- 记录

def _pending_file(d: Path, run: str) -> Path:
    if not run or any(c in run for c in "/\\\0") or run.startswith("."):
        raise Refused(f"Run 的编号不对：{run!r}")
    return Path(d) / "pending" / f"{run}.json"


CORRUPT_NOTE = ("批准记录（approvals.jsonl）里有 {n} 行读不懂，可能被动过或写坏了：在有人看过、修好之前，"
                "里面的批准一条都不认（否决照认），也不收新的批准")


def _lines(d: Path) -> tuple[list[dict], int]:
    """（读得懂的记录, 读不懂的行数）。读不懂：不是 JSON、不是一个对象、字节解不成字。"""
    try:
        lines = (Path(d) / "approvals.jsonl").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return [], 0
    good, bad = [], 0
    for x in lines:
        if not x.strip():
            continue
        try:
            r = json.loads(x)
        except (ValueError, RecursionError):
            r = None
        if isinstance(r, dict):
            good.append(r)
        else:
            bad += 1
    return good, bad


def records(d: Path) -> list[dict]:
    """读得懂的记录。有读不懂的行时不抛（一行坏字不能让 Kernel 起不来），但见 corrupt：那时批准一条都不认。"""
    return _lines(d)[0]


def corrupt(d: Path) -> int:
    """批准记录里读不懂的行数。不是 0 的时候，这份记录里的批准都不算数。"""
    return _lines(d)[1]


def _append(d: Path, rec: dict) -> dict:
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    rec = {"time": datetime.now().astimezone().isoformat(timespec="seconds"), **rec}
    with filelock.hold(d / "approvals.lock"):
        fd = os.open(d / "approvals.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, (json.dumps(rec, ensure_ascii=False) + "\n").encode())
        finally:
            os.close(fd)
    return rec


def submit(d: Path, *, run: str, fingerprint: str, summary: str, evidence: dict, tier: str = "open",
           bound: str | None = None) -> None:
    """换版本流程把一个等批准的候选交上来（同一个 Run 再交，就换成新的那棵树）。
    tier：open（只动了放开档的文件）或 core（动了核心清单里的文件，要有一条核心复审通过的记录）。"""
    f = _pending_file(d, run)
    f.parent.mkdir(parents=True, exist_ok=True)
    filelock.replace_text(f, json.dumps({"run": run, "fingerprint": fingerprint, "summary": summary,
                                         "evidence": evidence, "tier": tier, "bound": bound},
                                        ensure_ascii=False, indent=1))
    _append(d, {"kind": "submitted", "run": run, "fingerprint": fingerprint, "tier": tier})


def note_core_review(d: Path, **fields) -> dict:
    """记一条核心复审的结论（只追加）。outcome 是 pass 或 fail；答复原文、谁审的、材料的哈希一起记下。"""
    return _append(d, {"kind": "core_review", **fields})


def core_review_for(d: Path, fp: str, bound: str | None = None) -> dict | None:
    """这棵树（按指纹认，不看是哪个 Run）的核心复审结论。有过一条“没过”就是没过——之后再记通过也不算，不管当时绑的是什么；
    否则是最后一条**绑定对得上**的通过；没有返回 None。
    bound：通过是在什么之下得来的——“当时正在运行的 Kernel:核对单和复审代码的版本”（core_review.version）。
    Kernel 换过了、核对单或复审的代码变了，旧的通过不算，要重新审：同一棵树对着新的 Kernel，差异是另一份差异。
    记录里有读不懂的行时，通过不认（坏掉的那一行可能正是一条“没过”）。"""
    good, bad = _lines(d)
    found = None
    for r in good:
        if r.get("kind") == "core_review" and r.get("fingerprint") == fp and fp:
            if r.get("outcome") != "pass":
                return r
            if r.get("bound") == bound:
                found = r
    return None if bad else found


def core_reviews_today(d: Path, item=None) -> int:
    """最近 24 小时做了几次核心复审（过没过都算）；给了 item 只数这个工作项的。复审是花钱、也是能反复试的东西：
    改一个字节就是一棵新树，所以数量按次数和工作项管，不按指纹。"""
    from datetime import datetime, timedelta
    since = datetime.now().astimezone() - timedelta(days=1)
    n = 0
    for r in _lines(d)[0]:
        if r.get("kind") != "core_review" or (item is not None and r.get("item") != item):
            continue
        try:
            n += datetime.fromisoformat(str(r.get("time"))) >= since
        except (ValueError, TypeError):
            n += 1
    return n


CORE_NO_PASS = "这个候选动了核心文件（核心档），而这棵树没有一条核心复审通过的记录"


def withdraw(d: Path, run: str) -> None:
    """这个候选不再等批准了（换上了、被拒了、它的 Run 被放弃了）：从“等批准”里拿掉。批准记录原样留着。"""
    _pending_file(d, run).unlink(missing_ok=True)


def note_checks(d: Path, run: str, fp: str, evidence: dict, counts: dict) -> None:
    """批准之后、换上之前跑的检查结果，记进同一份只追加的记录。"""
    _append(d, {"kind": "checked", "run": run, "fingerprint": fp, "evidence": evidence, "counts": counts})


def verdict_for(d: Path, run: str, fp: str) -> dict | None:
    """这个 Run 的这棵树有没有结论；有就是最后那一条。"""
    return _verdict(d, run, fp) if fp else None


def pending(d: Path) -> list[dict]:
    out = []
    for f in sorted((Path(d) / "pending").glob("*.json")):
        try:
            p = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not (isinstance(p, dict) and isinstance(p.get("run"), str) and isinstance(p.get("fingerprint"), str)):
            continue
        if _verdict(d, p["run"], p["fingerprint"]) is None:
            out.append(p)
    return out


def _verdict(d: Path, run: str, fp: str) -> dict | None:
    """这个 Run 的这棵树的结论。有过否决就是否决（先到的那条，之后再记批准也不算）；否则是最后一条。
    记录里有读不懂的行时，批准不认（返回 None，等人来看）：坏掉的那一行可能正是一条否决。"""
    good, bad = _lines(d)
    found = None
    for r in good:
        if r.get("kind") == "verdict" and r.get("run") == run and r.get("fingerprint") == fp:
            if r.get("verdict") == "reject":
                return r
            if r.get("verdict") == "approve" and isinstance(r.get("by"), str) and isinstance(r.get("time"), str):
                found = r
    return None if bad else found


def give_verdict(d: Path, *, run: str, fingerprint: str, verdict: str, note: str = "") -> dict:
    """决定方代理批准或否决一个等着的候选。fingerprint 要亲手给（至少前 12 位），对不上就不记。"""
    if verdict not in ("approve", "reject"):
        raise Refused(f"结论只能是 approve 或 reject：{verdict!r}")
    if verdict == "approve" and corrupt(d):
        raise Refused(CORRUPT_NOTE.format(n=corrupt(d)) + "。")
    try:
        p = json.loads(_pending_file(d, run).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Refused(f"没有等批准的 {run}。") from None
    if len(fingerprint) < MIN_FINGERPRINT_CHARS or not p["fingerprint"].startswith(fingerprint):
        raise Refused(f"指纹对不上：{run} 现在等批准的那棵树是 {p['fingerprint'][:MIN_FINGERPRINT_CHARS]}…"
                      f"（要写至少前 {MIN_FINGERPRINT_CHARS} 位）。树变过的话，请重新看摘要再批。")
    if verdict == "approve" and p.get("tier", "open") != "open":
        review = core_review_for(d, p["fingerprint"], p.get("bound"))
        if review is None or review.get("outcome") != "pass":
            raise Refused(CORE_NO_PASS + "，批准不收。")
    earlier = _verdict(d, run, p["fingerprint"])
    if earlier and earlier.get("verdict") == "reject" and verdict == "approve":
        raise Refused(f"{run} 的这棵树已经被否决过，否决之后再批不算数。要换上它，得重新走一遍（新的 Run、新的指纹）。")
    ok, lacking = auto_verdict(p.get("evidence"))
    return _append(d, {"kind": "verdict", "run": run, "fingerprint": p["fingerprint"], "verdict": verdict,
                       "by": "coordinator", "os_user": getpass.getuser(), "note": note, "summary": p["summary"],
                       "evidence": p.get("evidence"), "checks_would_approve": ok, "checks_lacking": lacking})


def decide(d: Path, run: str, fp: str, mode: str, evidence: dict | None = None, core: bool = False,
           bound: str | None = None) -> Decision:
    """这个 Run 的这棵树（指纹 fp）现在算不算批准了。

    coordinator、shadow 两档下，这个函数永远不会写出批准；checks 档下检查全过时记一条 by=checks 的批准。
    core：这个候选动了核心文件（调用方从两棵树算的）。核心档有两条硬规矩，都在这里：
    - 这棵树没有一条核心复审通过的记录，批准人批了也不算（有过“没过”的，直接算否）；
    - checks 档永远不自动批准核心档，一律等批准人。"""
    if mode not in MODES:
        mode = DEFAULT_MODE
    if core:
        review = core_review_for(d, fp, bound)
        if review is not None and review.get("outcome") != "pass":
            return Decision(False, False, "core_review", f"核心复审没过：{review.get('why') or '没写原因'}")
        if review is None:
            return Decision(False, True, None, CORE_NO_PASS + "：批准人批了也不算，等复审")
        if mode == "checks":
            mode = DEFAULT_MODE
    last = _verdict(d, run, fp)
    if last:
        if last["verdict"] == "approve":
            return Decision(True, False, last["by"], f"{last['by']} 于 {last['time']} 批准")
        return Decision(False, False, last.get("by"),
                        f"{last.get('by')} 于 {last.get('time')} 否决：{last.get('note') or '没写原因'}")
    broken = corrupt(d)
    if broken:
        return Decision(False, True, None, CORRUPT_NOTE.format(n=broken))
    stale = [r for r in records(d) if r.get("kind") == "verdict" and r.get("run") == run
             and r.get("verdict") == "approve"]
    note = "之前的批准对着的是另一棵树，树变了，批准作废；" if stale else ""
    ok, lacking = auto_verdict(evidence)
    if mode == "checks":
        if ok:
            _append(d, {"kind": "verdict", "run": run, "fingerprint": fp, "verdict": "approve", "by": "checks",
                        "evidence": evidence, "note": "检查全部通过，按 checks 档视为批准"})
            return Decision(True, False, "checks", note + "检查全部通过，按 checks 档视为批准")
        return Decision(False, True, None, note + "退回 coordinator 档，等决定方代理批准：这几项检查缺了或没过——"
                        + "、".join(f"{EVIDENCE_PLAIN[n]}（{n}）" for n in lacking))
    if mode == "shadow" and not any(r.get("kind") == "shadow" and r.get("run") == run and r.get("fingerprint") == fp
                                    for r in records(d)):
        _append(d, {"kind": "shadow", "run": run, "fingerprint": fp, "would_approve": ok, "lacking": lacking})
    return Decision(False, True, None, note + "等决定方代理批准")


def agreement(d: Path) -> dict:
    """shadow 档的成绩：检查的结论和决定方代理的结论，比过几次、一致几次、最近连续一致几次、
    其中两边都说“不批”的有几次（只会说“批”的检查，一致也说明不了什么）。"""
    shadows = {(r.get("run"), r.get("fingerprint")): r.get("would_approve") for r in records(d)
               if r.get("kind") == "shadow"}
    compared = agreed = streak = rejections = 0
    for r in records(d):
        key = (r.get("run"), r.get("fingerprint"))
        if r.get("kind") != "verdict" or r.get("by") != "coordinator" or key not in shadows:
            continue
        same = shadows.pop(key) == (r.get("verdict") == "approve")
        compared += 1
        agreed += same
        streak = streak + 1 if same else 0
        rejections += same and r.get("verdict") == "reject"
    return {"compared": compared, "agreed": agreed, "streak": streak, "agreed_rejections": rejections}


# ---------------------------------------------------------------- 决定方代理的命令

def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m kernel.kernel_approval", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("pending", "approve", "reject", "agreement"))
    ap.add_argument("run", nargs="?")
    ap.add_argument("fingerprint", nargs="?", default="")
    ap.add_argument("--home", required=True, help="SIA 主目录")
    ap.add_argument("--note", default="")
    args = ap.parse_args(argv)
    d = state_dir(Path(os.path.realpath(args.home)) / "kernel")
    if args.cmd == "pending":
        waiting = pending(d)
        for p in waiting:
            ok, lacking = auto_verdict(p.get("evidence"))
            print(f"{p['run']}  指纹 {p['fingerprint'][:MIN_FINGERPRINT_CHARS]}  "
                  + ("检查全过" if ok else "没过或缺：" + "、".join(lacking)) + f"\n{p['summary']}\n")
        if not waiting:
            print("没有等批准的 Kernel 改动。")
        return 0
    if args.cmd == "agreement":
        print(json.dumps(agreement(d), ensure_ascii=False))
        return 0
    try:
        rec = give_verdict(d, run=args.run or "", fingerprint=args.fingerprint, verdict=args.cmd, note=args.note)
    except Refused as e:
        print(f"没有记下：{e}")
        return 2
    print(f"已记下：{rec['run']}（指纹 {rec['fingerprint'][:MIN_FINGERPRINT_CHARS]}）"
          + ("批准。" if args.cmd == "approve" else "否决。"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
