"""内核存储里共享文件的写法与互斥（受保护的内核，ADR-0016）。

几次尝试同时进行时，各自的总控进程会改同一些文件（工作项的批准与锁定、决定方的待办、花费预留），
也会排队换版本。每处用一个锁文件；锁随进程退出自动释放，所以进程意外退出不会留下死锁。
"""

from __future__ import annotations

import fcntl
import os
import stat
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def hold(lock_file: Path):
    """独占 lock_file（不存在就建），直到离开 with。别人占着就等。"""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def replace_text(path: Path, text: str) -> None:
    """整份换掉 path 的内容：先写临时文件再改名，读的人只会看到旧的或新的一整份。
    临时文件名带进程号：几个总控进程同时写同一个文件时不会互相踩到。"""
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(text)
    tmp.replace(path)


NOTE_MAX_BYTES = 1_000_000


def read_note(root: Path, rel: str) -> str:
    """读实例写在 root 下的一份说明。路径上任何一段是符号链接、或者最后那个不是普通文件，都当没有：
    这些文字会进 PR 正文和给批准人的摘要，不能让实例借一个链接把别处的文件带出去。"""
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fds = []
    try:
        fds.append(os.open(root, os.O_RDONLY | os.O_DIRECTORY))
        *dirs, name = rel.split("/")
        for part in dirs:
            fds.append(os.open(part, flags | os.O_DIRECTORY, dir_fd=fds[-1]))
        fds.append(os.open(name, flags | os.O_NONBLOCK, dir_fd=fds[-1]))
        if not stat.S_ISREG(os.fstat(fds[-1]).st_mode):
            return ""
        with os.fdopen(fds.pop(), "rb") as f:
            return f.read(NOTE_MAX_BYTES).decode("utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""
    finally:
        for fd in fds:
            os.close(fd)
