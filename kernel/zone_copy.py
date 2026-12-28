"""把实例掌握的目录复制成内核自己手里的一份（受保护的内核，工作项 #598）。

内核不在沙箱里，跟着一条链接走，就是替实例去读区外的文件。"先看是目录、再按路径进去"也不行：看完到进去之间，
目录可以被换成链接。所以每一段路都从已经打开的目录往下开（dir_fd + O_NOFOLLOW），打开的是什么就复制什么。
只带内容和可执行位；锁定标志、扩展属性、时间都不带，复制出来的这份内核一定删得掉。
"""

from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path

MAX_DEPTH = 100  # 目录套多少层；再深，路径长得内核自己也打不开了
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class CopyFailed(Exception):
    """有东西复制不了（读不了、套得太深、复制途中被换掉了）。信息是一句大白话。"""


def copy_tree(source: Path, dest: Path, skip=lambda name: False, closed=lambda dirs: set()) -> dict[str, str]:
    """source 复制成 dest（没有就建）。链接原样复制成链接，管道之类不读、跳过。
    返回 {相对路径: "file" / "link" / "odd"}（odd 是跳过的那些）。复制不了就抛 CopyFailed，dest 留着半份，由调用方删。

    skip(名字)：不复制的名字。closed(一层的目录)：其中只建目录、不进去的。"""
    found: dict[str, str] = {}
    dest.mkdir(parents=True, exist_ok=True)
    root = _opened(source, os.path.basename(source))
    try:
        level = [""]
        for _ in range(MAX_DEPTH):
            below = []
            for rel in level:
                below += _copy_dir(root, rel, dest, skip, found)
            shut = closed(below) if below else set()
            level = [d for d in below if d not in shut]
            if not level:
                return found
        raise CopyFailed(f"目录套了 {MAX_DEPTH} 层还不止，复制不了")
    finally:
        os.close(root)


def _opened(path, shown: str, parent: int | None = None, flags: int = _DIR) -> int:
    try:
        return os.open(path, flags, dir_fd=parent)
    except OSError as e:
        raise _failed(shown, e) from None


def _failed(rel: str, e: OSError) -> CopyFailed:
    from kernel import kernel_line
    return CopyFailed(f"{kernel_line.show(rel)} 复制不了（{e.strerror or e}）")


def _copy_dir(root: int, rel: str, dest: Path, skip, found: dict[str, str]) -> list[str]:
    """复制 rel 这一层，返回它下面的目录。"""
    fd = os.dup(root)
    try:
        for part in rel.split("/") if rel else ():
            upper, fd = fd, _opened(part, rel, fd)
            os.close(upper)
        below = []
        for name in sorted(os.listdir(fd)):
            if skip(name):
                continue
            path = f"{rel}/{name}" if rel else name
            try:
                mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):
                    (dest / path).mkdir(exist_ok=True)
                    below.append(path)
                elif stat.S_ISLNK(mode):
                    os.symlink(os.readlink(name, dir_fd=fd), dest / path)
                    found[path] = "link"
                elif stat.S_ISREG(mode):
                    found[path] = "file" if _copy_file(fd, name, path, dest / path) else "odd"
                else:
                    found[path] = "odd"
            except OSError as e:
                raise _failed(path, e) from None
        return below
    finally:
        os.close(fd)


def _copy_file(parent: int, name: str, rel: str, dest: Path) -> bool:
    with os.fdopen(_opened(name, rel, parent, _FILE), "rb") as src:
        mode = os.fstat(src.fileno()).st_mode
        if not stat.S_ISREG(mode):
            return False
        with open(dest, "xb") as out:
            shutil.copyfileobj(src, out, 1 << 20)
            os.fchmod(out.fileno(), 0o755 if mode & 0o111 else 0o644)
    return True
