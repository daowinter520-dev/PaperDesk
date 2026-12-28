"""候选版本换上之前的三方合并与"不盖掉别人的改动"核对（受保护的内核，ADR-0016；任务单 #25）。

几次尝试同时进行时，一次尝试做完，运行版本可能已经被别的尝试换过了。这时内核把这次尝试的改动
（出发时的版本 → 候选版本）合到新的运行版本上：
- 一个文件只有一边改了，取改了的那边；两边改得一样，照样取。
- 两边都改了同一个文本文件：按行合并（git merge-file）；改的地方不重叠就合得上。
- 合不上的（改了同一处、一边删一边改、二进制文件两边都改）：文本文件里留下冲突标记，其余取新的
  运行版本那边，交回这次尝试的动手方解决。

只在内核自己新建的临时目录里对内核写的文件运行 git merge-file：不读全局配置，没有仓库，没有钩子。
"""

from __future__ import annotations

import difflib
import shutil
import subprocess
import tempfile
from collections import Counter
from fnmatch import fnmatch
from pathlib import Path

from kernel import ownership

OURS_LABEL = "这次尝试的改动"
BASE_LABEL = "这次尝试出发时的版本"
THEIRS_LABEL = "新的运行版本（别的尝试已经换上的改动）"


def files(root: Path) -> dict[str, bytes]:
    """root 下所有普通文件的内容（不算 ownership.NOISE）。"""
    out = {}
    if not root.is_dir():
        return out
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if any(fnmatch(part, pat) for part in rel.parts for pat in ownership.NOISE):
            continue
        if p.is_file() and not p.is_symlink():
            out[rel.as_posix()] = p.read_bytes()
    return out


def changed(old: dict[str, bytes], new: dict[str, bytes]) -> set[str]:
    return {rel for rel in set(old) | set(new) if old.get(rel) != new.get(rel)}


def merge_trees(base: Path, ours: Path, theirs: Path, dest: Path) -> list[str]:
    """把 ours 相对 base 的改动合到 theirs 上，结果写成 dest（dest 必须还不存在）。
    返回合不上的路径（空列表就是干净地合上了）。"""
    b, o, t = files(base), files(ours), files(theirs)
    shutil.copytree(theirs, dest, ignore=shutil.ignore_patterns(*ownership.NOISE))
    conflicts = []
    for rel in sorted(set(b) | set(o) | set(t)):
        bb, oo, tt = b.get(rel), o.get(rel), t.get(rel)
        if oo == tt or oo == bb:
            continue  # 这次尝试没改它，或者两边改得一样：dest 里已经是对的
        if tt == bb:
            _put(dest / rel, oo)  # 只有这次尝试改了
            continue
        if bb is None or oo is None or tt is None or not all(_text(x) for x in (bb, oo, tt)):
            conflicts.append(rel)  # 一边删一边改、两边各自新建、二进制：留新的运行版本那边
            continue
        merged, clean = _merge_text(bb, oo, tt)
        _put(dest / rel, merged)
        if not clean:
            conflicts.append(rel)
    return conflicts


def lost_lines(first_base: Path, current: Path, original: Path, candidate: Path) -> dict[str, list[str]]:
    """别的尝试在这次尝试出发之后换上的改动（first_base → current），在 candidate 里有没有被盖掉。

    original 是这次尝试最初交出的候选版本，用来认出它自己本来改了哪些文件：
    - 它本来没碰的文件，candidate 里必须和 current 一模一样；
    - 两边都改了的文件，别的尝试加进来的每一行都必须还在（删掉的文件必须还是删掉的）。
    返回 {路径: 不见了的那些行的原文}（整个文件的情况用一句括号里的说明代替行）。"""
    b, c, o, cand = files(first_base), files(current), files(original), files(candidate)
    ours = changed(b, o)
    lost: dict[str, list[str]] = {}
    for rel in sorted(changed(b, c)):
        if c.get(rel) is None:
            if cand.get(rel) is not None:
                lost[rel] = ["（别的尝试删掉了这个文件，候选版本里它又回来了）"]
        elif cand.get(rel) is None:
            lost[rel] = ["（别的尝试改过的这个文件，在候选版本里整个不见了）"]
        elif rel not in ours:
            if cand[rel] != c[rel]:
                lost[rel] = _missing(c[rel], cand[rel]) or ["（这个文件和新的运行版本不一样）"]
        else:
            missing = _missing_added(b.get(rel) or b"", c[rel], cand[rel])
            if missing:
                lost[rel] = missing
    return lost


def _missing(theirs: bytes, result: bytes) -> list[str]:
    if not (_text(theirs) and _text(result)):
        return ["（二进制文件和新的运行版本不一样）"]
    have = Counter(result.decode().splitlines())
    out = []
    for line in theirs.decode().splitlines():
        if line.strip() and have[line] <= 0:
            out.append(line)
        have[line] -= 1
    return out


def _missing_added(base: bytes, theirs: bytes, result: bytes) -> list[str]:
    if not all(_text(x) for x in (base, theirs, result)):
        return [] if theirs == result else ["（二进制文件和新的运行版本不一样）"]
    bl, tl = base.decode().splitlines(), theirs.decode().splitlines()
    added = Counter()
    for op, _, _, j1, j2 in difflib.SequenceMatcher(a=bl, b=tl, autojunk=False).get_opcodes():
        if op in ("insert", "replace"):
            added.update(tl[j1:j2])
    have = Counter(result.decode().splitlines())
    return [line for line, n in added.items() if line.strip() and have[line] < n]


def _text(data: bytes) -> bool:
    if b"\0" in data:
        return False
    try:
        data.decode()
    except UnicodeDecodeError:
        return False
    return True


def _put(path: Path, data: bytes | None) -> None:
    if data is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _merge_text(base: bytes, ours: bytes, theirs: bytes) -> tuple[bytes, bool]:
    with tempfile.TemporaryDirectory(prefix="sia-merge-") as d:
        paths = []
        for name, data in (("ours", ours), ("base", base), ("theirs", theirs)):
            p = Path(d) / name
            p.write_bytes(data)
            paths.append(str(p))
        env = {"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "HOME": d, "LANG": "en_US.UTF-8",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        r = subprocess.run(["git", "merge-file", "-p", "-L", OURS_LABEL, "-L", BASE_LABEL, "-L", THEIRS_LABEL,
                            *paths], cwd=d, env=env, capture_output=True)
    if r.returncode < 0 or r.returncode > 127:
        raise OSError(f"git merge-file 出错：{r.stderr.decode(errors='replace')}")
    return r.stdout, r.returncode == 0

