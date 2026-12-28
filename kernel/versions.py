"""版本库（受保护的内核，ADR-0005；任务单 #13）：只管存放，不管流程。

一个版本就是 SIA 可改部分的一个完整状态，也就是一棵文件树：代码和它自己的测试（tree/sia）、
规范、术语表、SIA 自己的决策记录、技能配置。树里的路径就是仓库里的路径（ADR-0014，kernel/ownership.py）。
版本库放在内核存储里，只有内核写；智能体和编排方案都在沙箱里运行，
内核存储对它们不可写，也不在读放行清单里。

  kernel/versions/v-0001/tree/        这一版的文件
  kernel/versions/v-0001/meta.json    编号、换上时间、变更说明、花费、出自哪次尝试、上一版
  kernel/versions/current             当前运行版本的编号（整体替换写入）
  kernel/versions/candidates/<尝试>/tree   候选版本：在运行版本之外存放和验证

版本一旦写入就不再改动；退回只改 current，所以任何旧版本都能再换回来。
换版本的流程（验证、防砖化检查、替换、退回命令）在 kernel/version_flow.py。
"""

from __future__ import annotations

import filecmp
import fnmatch
import json
import os
import re
import shutil
from pathlib import Path

from kernel import filelock, ownership, zone_copy
from kernel.records import now

# 不算进版本的东西：ownership.NOISE（缓存、git 元数据、实例的工作笔记 .sia、假智能体的记录）。
_IGNORE = shutil.ignore_patterns(*ownership.NOISE)
_VDIR = re.compile(r"^v-(\d{4,})$")

SEED_NOTE = "种子：SIA 的第一个版本，由 SIA 之外的会话搭好。"


class NotPlain(Exception):
    """实现区里有符号链接、管道之类，不是普通文件和目录。"""


def copy_plain(source: Path, dest: Path) -> None:
    """把实现区 source 复制成 dest（dest 必须还不存在），不算 ownership.NOISE；里面只许有普通文件和目录，
    否则抛 NotPlain，dest 也不留（#598）。

    内核不在沙箱里：跟着链接走，就是替动手方去读实现区以外的文件，而把关方在审查副本里只看得到一条链接。
    一条不留、不分指向哪：SIA 的代码里一条链接也没有，分"区内的可以"要多一套容易判错的规则。
    空目录不留：git 不记空目录，把关方看不到它。"""
    try:
        found = zone_copy.copy_tree(source, dest, skip=ownership.is_noise)
    except zone_copy.CopyFailed as e:
        shutil.rmtree(dest, ignore_errors=True)
        raise NotPlain(f"实现区内核收不下来：{e}。里面只能有内核读得了的普通文件和目录") from None
    odd = [rel for rel, what in found.items() if what != "file"]
    if odd:
        from kernel import kernel_line
        shutil.rmtree(dest)
        shown = "、".join(kernel_line.show(rel) for rel in sorted(odd)[:5]) + (f" 等 {len(odd)} 处" if len(odd) > 5 else "")
        raise NotPlain(f"实现区里有符号链接（或管道之类不是普通文件的东西）：{shown}。把关方看到的是一条链接，"
                       "装进版本的会是它指向的内容，两边对不上，所以内核不收；请换成普通文件")
    for d, _, _ in os.walk(dest, topdown=False):
        if d != str(dest) and not os.listdir(d):
            os.rmdir(d)


class VersionStore:
    def __init__(self, kernel_dir: Path) -> None:
        self.dir = Path(kernel_dir) / "versions"
        self.current_file = self.dir / "current"
        self.candidates = self.dir / "candidates"

    # ------------------------------------------------------------ 读

    def _vdir(self, number: int) -> Path:
        return self.dir / f"v-{number:04d}"

    def numbers(self) -> list[int]:
        if not self.dir.is_dir():
            return []
        out = []
        for p in self.dir.iterdir():
            m = _VDIR.match(p.name)
            if m and (p / "meta.json").is_file():
                out.append(int(m.group(1)))
        return sorted(out)

    def current(self) -> int | None:
        try:
            return int(self.current_file.read_text().strip())
        except (OSError, ValueError):
            return None

    def meta(self, number: int) -> dict:
        return json.loads((self._vdir(number) / "meta.json").read_text())

    def tree(self, number: int) -> Path:
        return self._vdir(number) / "tree"

    def same_as(self, tree: Path, number: int) -> bool:
        """tree 与第 number 版的文件是否完全一样（不算 ownership.NOISE）。"""
        return _same_tree(Path(tree), self.tree(number))

    # ------------------------------------------------------------ 写（只有内核调用）

    def bootstrap(self, build_seed) -> int | None:
        """版本库还是空的，就用 build_seed(目录) 拼出种子版本、存成第 1 版；返回新建的版本号，
        已有版本时返回 None。"""
        if self.current() is not None:
            return None
        have = self.numbers()
        if have:
            # 上次写完新版本、还没来得及记下 current 就意外退出：最新写完的那一版就是当时要换上的。
            self.set_current(have[-1])
            return None
        tree = self.dir / "v-0001.tmp" / "tree"
        shutil.rmtree(tree.parent, ignore_errors=True)
        tree.mkdir(parents=True)
        build_seed(tree)
        return self._commit(1, tree, SEED_NOTE, "0", attempt=None, parent=None)

    def fresh_copy(self, dest: Path, number: int | None = None) -> None:
        """把第 number 版（默认当前运行版本）完整复制到 dest（dest 必须还不存在）：一次尝试的实现区起点。
        几次尝试同时进行时运行版本随时会换，调用方先读定版本号再传进来，免得记下的和复制的不是同一版。"""
        shutil.copytree(self.tree(self.current() if number is None else number), dest, ignore=_IGNORE)

    def stage(self, attempt_id: str, source: Path) -> Path:
        """把 source（实现区）复制成候选版本，放在运行版本之外；返回候选版本的文件树。
        里面有符号链接之类的就抛 NotPlain，什么也不留下。"""
        tree = self.candidates / attempt_id / "tree"
        shutil.rmtree(tree, ignore_errors=True)
        copy_plain(source, tree)
        return tree

    def install(self, candidate_tree: Path, change_note: str, cost_usd: str, attempt: str,
                parent: int | None, self_check: bool = True) -> int:
        """把验证通过的候选版本存成新的一版，并切换为运行版本；返回新版本号。"""
        number = (self.numbers() or [0])[-1] + 1
        staging = self.dir / f"v-{number:04d}.tmp"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True)
        os.replace(candidate_tree, staging / "tree")
        shutil.rmtree(Path(candidate_tree).parent, ignore_errors=True)  # 候选版本已经搬走，删掉空目录
        return self._commit(number, staging / "tree", change_note, cost_usd, attempt, parent, self_check)

    def set_current(self, number: int) -> None:
        filelock.replace_text(self.current_file, str(number))

    def _commit(self, number: int, tree: Path, change_note: str, cost_usd: str, attempt: str | None,
                parent: int | None, self_check: bool = True) -> int:
        # self_check：换上前做没做防砖化检查（只动研究记录的版本不做，#90）。
        meta = {"number": number, "installed_at": now(), "change_note": change_note,
                "cost_usd": str(cost_usd), "attempt": attempt, "parent": parent, "self_check": self_check}
        (tree.parent / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1))
        os.replace(tree.parent, self._vdir(number))  # 整个目录一次换名：要么整版都在，要么不在
        self.set_current(number)
        return number


def _same_tree(a: Path, b: Path) -> bool:
    def files(root: Path) -> set[str]:
        out = set()
        for p in root.rglob("*"):
            rel = p.relative_to(root)
            if any(fnmatch.fnmatch(part, pat) for part in rel.parts for pat in ownership.NOISE):
                continue
            if p.is_file() or p.is_symlink():
                out.add(str(rel))
        return out

    fa, fb = files(a), files(b)
    if fa != fb:
        return False
    return all(filecmp.cmp(a / f, b / f, shallow=False) for f in fa)
