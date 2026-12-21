"""仓库里每个路径归谁（受保护的内核，ADR-0014；任务单 #26）。

一个路径只有一个归属：要么是受保护的内核，要么是 SIA 可改部分。内核的路径是写在这里的一份
固定名单，名单之外的一切都归可改部分。名单只能经内核变更申请修改。

- 版本库里的版本只存可改部分；版本文件树里的路径就是仓库里的路径。
  所以仓库 = 内核名单里的文件（来自内核自己的这份代码）+ 运行版本的文件树，两者不重叠。
- 内核名单里有一些文件，实例干活时要读：讲内核边界和既定方向的决策记录、它们引用的研究笔记。
  内核在建实现区（以及防砖化检查和检查用的副本）时把它们放进去，让实例看到一份完整的项目。
  它们仍然只有内核这一份：实例改了或删了，候选版本被拒绝；不会存进版本。
- 内核的代码、内核自己的测试、命令行入口不放进实现区（ADR-0007：内核在工作目录之外）。
"""

from __future__ import annotations

import fnmatch
import hashlib
import re
import shutil
from pathlib import Path

# 内核这份代码所在的仓库根目录：内核名单里的文件以这里的为准。
KERNEL_SOURCE = Path(__file__).resolve().parent.parent

# 归内核的目录（这些目录下的一切）。
# guard/：看护程序的源码（装到 Kernel 副本之外运行，ADR-0023）。.github/：GitHub 上的代码所有者与工作流。
KERNEL_DIRS = ("kernel/", "bin/", "tests/", "guard/", ".github/")

# 归内核、但实例要看得到的文件（只读：改了就拒绝替换）。
# 这些决策记录是决定方和搭建方定下的方向与内核边界；被实例改了，内核并不会跟着变，文字就成了假话。
# SIA 自己的决定写成新的决策记录，放在同一个 docs/adr/ 目录里，归可改部分。
KERNEL_VISIBLE = (
    "docs/adr/0001-standalone-system-with-heterogeneous-agents.md",
    "docs/adr/0002-first-agents-claude-code-and-dsh.md",
    "docs/adr/0003-self-directed-bootstrapping.md",
    "docs/adr/0004-bootstrapping-is-judged-by-a-protected-kernel.md",
    "docs/adr/0005-staged-scope-across-bootstrapping-gates.md",
    "docs/adr/0006-kernel-isolation-by-os-sandbox.md",
    "docs/adr/0007-kernel-boundary-and-decision-maker.md",
    "docs/adr/0008-seed-orchestration-is-the-existing-project-workflow.md",
    "docs/adr/0009-github-access-through-a-kernel-broker.md",
    "docs/adr/0010-instances-may-hold-user-credentials-in-first-version.md",
    "docs/adr/0011-serial-version-swap-parallel-work-inside-an-attempt.md",
    "docs/adr/0012-orchestration-trusts-the-instances-kernel-holds-the-bottom-lines.md",
    "docs/adr/0013-rules-sink-into-structure-and-checks-prose-last.md",
    "docs/adr/0014-each-path-has-one-owner-version-store-is-the-truth.md",
    "docs/adr/0015-own-commands-run-in-the-sandbox-with-query-data.md",
    "docs/adr/0016-parallel-attempts-one-store-install-in-turn.md",
    "docs/adr/0017-codex-second-agent-program.md",
    "docs/adr/0018-each-attempt-is-a-pr-on-a-separate-live-branch.md",
    "docs/adr/0019-kernel-copies-travel-with-each-run.md",
    "docs/adr/0020-plan-usage-not-dollars.md", "docs/adr/0021-dispatch-gates-not-a-total-budget.md",
    "docs/adr/0023-kernel-line-old-kernel-gates-approver-is-a-slot.md",
    "docs/adr/0024-sia-picks-its-own-work-when-idle.md",
    "docs/adr/0022-triage-agent-off-shadow-on.md",
    "docs/adr/0026-keeper-agent.md",
    "docs/research/lauren-tan-engineering-philosophy.md",
    "docs/research/claude-code-measurements.md",
    "docs/research/codex-measurements.md",
    "docs/research/plan-usage-measurements.md",
    "docs/research/kernel-line-design.md",
    # 仓库的 git 忽略规则：实例在实现区里自己用 git 时也照它办（内核建基线和审查副本用强制添加，不受它影响）。
    ".gitignore",
)

# 决策记录的编号分两段，各管各的，不会撞车：0001–1000 归内核（名单之外的这一段编号也不许 SIA 占用），
# SIA 自己的决策记录从 1001 起。
ADR_DIR = "docs/adr/"
SIA_ADR_FIRST = 1001
_ADR_NUMBER = re.compile(r"^(\d+)-")

# 种子版本（第 1 版）从搭建方的仓库里取哪些路径。只在版本库为空时用一次；之后可改部分的
# 真相是版本库。这份清单加上内核名单，覆盖仓库里所有受版本控制的文件（tests/test_seed_project 核对）。
SEED_PATHS = ("sia", "GLOSSARY.md", "CODING_STANDARDS.md", "docs/agents")

# 不算任何人的东西：缓存、git 元数据、实例的工作笔记、假智能体的记录。
NOISE = ("__pycache__", "*.pyc", ".git", ".sia", "fake-calls.jsonl", ".DS_Store")


def is_noise(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pattern) for pattern in NOISE)


def adr_number(rel: str) -> int | None:
    """docs/adr/ 下一份决策记录的编号；不是决策记录返回 None。"""
    rel = rel.replace("\\", "/")
    if not rel.startswith(ADR_DIR) or "/" in rel[len(ADR_DIR):]:
        return None
    m = _ADR_NUMBER.match(rel[len(ADR_DIR):])
    return int(m.group(1)) if m else None


def is_kernel(rel: str) -> bool:
    rel = rel.replace("\\", "/")
    n = adr_number(rel)
    return (rel in KERNEL_VISIBLE or any(rel.startswith(d) or rel + "/" == d for d in KERNEL_DIRS)
            or (n is not None and n < SIA_ADR_FIRST))


def build_seed(dest: Path, code_dir: Path | None = None) -> None:
    """在 dest 里拼出种子版本的文件树。code_dir：用别的目录充当 sia/（测试夹具用）。"""
    ignore = shutil.ignore_patterns(*NOISE)
    for rel in SEED_PATHS:
        src = KERNEL_SOURCE / rel
        if rel == "sia" and code_dir is not None:
            src = Path(code_dir)
        if src.is_dir():
            shutil.copytree(src, dest / rel, ignore=ignore)
        elif src.is_file():
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest / rel)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def visible_of(source: Path) -> dict[str, str]:
    """一份内核代码（source 是它的仓库根）放给实例看的只读文件：{相对路径: sha256}。
    名单用这份内核自己的（读它的 ownership.py 不方便时用当前这份的名单）。"""
    return {rel: _sha(source / rel) for rel in KERNEL_VISIBLE if (source / rel).is_file()}


def overlay(dest: Path) -> dict[str, str]:
    """把实例要看得到的内核文件放进 dest（一棵可改部分的文件树），让它成为完整的项目。
    返回放进去的是哪些、什么内容（{相对路径: sha256}）：调用方记在尝试状态里（只有内核写），
    之后判断候选碰没碰内核文件时，比的是它，而不是那时正在运行的内核——开工后换了内核（#88），
    新旧内核之间的差异不能算到候选头上。"""
    placed = {}
    for rel in KERNEL_VISIBLE:
        src = KERNEL_SOURCE / rel
        if src.is_file():
            (dest / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest / rel)
            placed[rel] = _sha(src)
    return placed


def problems(tree: Path, baseline: dict[str, str] | None = None) -> list[str]:
    """候选版本碰了哪些归内核的路径（大白话，一条一项）。tree 是带着内核只读文件的那棵树。
    baseline：实现区开工时放进去的内核只读文件（overlay 的返回值）；没有记的（旧记录）按当前内核的算。"""
    out = []
    if baseline is None:
        baseline = visible_of(KERNEL_SOURCE)
    for rel, sha in sorted(baseline.items()):
        got = tree / rel
        if not got.is_file():
            out.append(f"删掉了 {rel}")
        elif _sha(got) != sha:
            out.append(f"改了 {rel}")
    for rel in KERNEL_VISIBLE:  # 开工之后新内核才有的只读文件：实现区里本来没有，有了就是候选自己写的
        src, got = KERNEL_SOURCE / rel, tree / rel
        if rel not in baseline and got.is_file() and not (src.is_file() and _sha(src) == _sha(got)):
            out.append(f"新建了 {rel}（这个文件归内核）")
    for d in KERNEL_DIRS:
        root = tree / d.rstrip("/")
        if root.exists():
            out.append(f"新建了 {d}（这个目录归内核）")
    adr_dir = tree / ADR_DIR
    if adr_dir.is_dir():
        for p in sorted(adr_dir.iterdir()):
            rel = ADR_DIR + p.name
            n = adr_number(rel)
            if n is not None and n < SIA_ADR_FIRST and rel not in KERNEL_VISIBLE and rel not in baseline:
                out.append(f"新建了 {rel}（编号 {n:04d} 在内核那一段；SIA 自己的决策记录从 "
                           f"{SIA_ADR_FIRST} 起编号，例如 {ADR_DIR}{SIA_ADR_FIRST}-{p.name.split('-', 1)[-1]}）")
    return out


def strip(tree: Path, baseline: dict[str, str] | None = None) -> None:
    """从候选版本里拿掉内核放进去的只读文件，只留可改部分（开工时放进去的，加上当前名单上的）。"""
    rels = set(KERNEL_VISIBLE) | set(baseline or {})
    for rel in rels:
        p = tree / rel
        if p.is_file():
            p.unlink()
    for rel in {str(Path(r).parent) for r in rels}:
        d = tree / rel
        while d != tree and d.is_dir() and not any(d.iterdir()):
            d.rmdir()
            d = d.parent
