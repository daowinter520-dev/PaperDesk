"""Claude Code 的专用长期登录（受保护的内核；任务单 #22；ADR-0006 的延伸）。

`sia claude-login` 由用户本人在终端运行一次：
- 内核在一个伪终端里替用户运行 `claude setup-token`。登录网址、提示、粘贴码这些照常显示给用户；
- 一出现"令牌已生成"那一段，内核就不再往屏幕上转发，令牌从那段输出里取出，直接存进内核存储
  （<主目录>/kernel/credentials/claude-oauth-token，目录和文件都只有本人可读）；
- 令牌全程不显示、不进命令行参数、不进命令历史、不经剪贴板和任何聊天窗口。

之后每个 Claude Code 实例都用这个令牌登录：内核开一个管道把令牌写进去，只把管道的读端交给实例
（CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR）。令牌不在实例的环境变量里，实例运行的命令也拿不到这个管道
（Claude Code 起的子进程只继承标准输入输出）。实例不再需要读钥匙串（launcher.Instance.keychain）。
"""

from __future__ import annotations

import os
import re
import select
import sys

TOKEN_RE = re.compile(rb"sk-ant-oat[0-9A-Za-z_\-]{20,}")
ANSI_RE = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][A-Za-z0-9]")
# 出现其中任一句，就不再往屏幕上转发（令牌紧跟在后面）。
STOP_AT = (b"Long-lived authentication token created", b"Your OAuth token", b"sk-ant-")
SAVED_NOTE = "（令牌没有显示：内核已把它直接存进内核存储，只有你本人可读。）"


def token_file(kernel_dir) -> "os.PathLike":
    from pathlib import Path
    return Path(kernel_dir) / "credentials" / "claude-oauth-token"


def has_token(kernel_dir) -> bool:
    return token_file(kernel_dir).is_file()


def read_token(kernel_dir) -> bytes:
    """内核把令牌交给实例时用（读出来直接写进管道，不打印、不记录）。"""
    return token_file(kernel_dir).read_bytes().strip()


def save_token(kernel_dir, token: bytes) -> None:
    f = token_file(kernel_dir)
    f.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(f.parent, 0o700)
    tmp = f.with_name(f".{f.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, token + b"\n")
    finally:
        os.close(fd)
    os.replace(tmp, f)


def _held_suffix(buf: bytes) -> int:
    """buf 末尾有多少字节可能是 STOP_AT 里某一句的开头（先扣住不转发，等下一段来了再判断）。"""
    best = 0
    for phrase in STOP_AT:
        for n in range(min(len(phrase) - 1, len(buf)), 0, -1):
            if buf.endswith(phrase[:n]):
                best = max(best, n)
                break
    return best


class Filter:
    """把 setup-token 的输出转发给用户，直到"令牌已生成"那一段；之后的只收下，不转发。"""

    def __init__(self, out) -> None:
        self.out, self.pending, self.captured, self.stopped = out, b"", b"", False

    def feed(self, data: bytes) -> None:
        if self.stopped:
            self.captured += data
            return
        buf = self.pending + data
        cut = min((i for i in (buf.find(p) for p in STOP_AT) if i >= 0), default=-1)
        if cut >= 0:
            self._emit(buf[:cut])
            self.captured += buf[cut:]
            self.stopped = True
            self.pending = b""
            return
        hold = _held_suffix(buf)
        self._emit(buf[:len(buf) - hold])
        self.pending = buf[len(buf) - hold:]

    def _emit(self, data: bytes) -> None:
        if data:
            self.out.write(TOKEN_RE.sub(b"[...]", data))
            self.out.flush()

    def token(self) -> bytes | None:
        plain = ANSI_RE.sub(b"", self.captured + self.pending)  # 终端开得够宽，令牌不会折行：换行就是它的边界
        m = TOKEN_RE.search(plain)
        return m.group(0) if m else None


def run(kernel_dir, binary: str, env: dict | None = None, out=None, stdin_fd: int | None = None) -> tuple[int, str]:
    """在伪终端里运行 `<binary> setup-token`，取出令牌存进内核存储。返回（退出状态，大白话）。"""
    import fcntl
    import pty
    import struct
    import termios
    import tty
    out = out or sys.stdout.buffer
    stdin_fd = sys.stdin.fileno() if stdin_fd is None else stdin_fd
    pid, master = pty.fork()
    if pid == 0:  # 子进程：在伪终端里运行 setup-token
        try:
            os.execve(binary, [binary, "setup-token"], env if env is not None else dict(os.environ))
        finally:
            os._exit(127)
    # 宽一点的终端：令牌不会被折行。
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 400, 0, 0))
    raw = os.isatty(stdin_fd)
    saved = termios.tcgetattr(stdin_fd) if raw else None
    if raw:
        tty.setraw(stdin_fd)
    filt = Filter(out)
    try:
        fds = [master, stdin_fd]
        while True:
            try:
                ready, _, _ = select.select(fds, [], [], 0.5)
            except InterruptedError:
                continue
            if master in ready:
                try:
                    data = os.read(master, 4096)
                except OSError:
                    data = b""
                if not data:
                    break
                filt.feed(data)
            if stdin_fd in ready:
                data = os.read(stdin_fd, 1024)
                if data:
                    os.write(master, data)
                else:
                    fds = [master]
    finally:
        if raw:
            termios.tcsetattr(stdin_fd, termios.TCSAFLUSH, saved)
        os.close(master)
    _, status = os.waitpid(pid, 0)
    token = filt.token()
    if not token:
        return 3, ("\n没有拿到令牌：claude setup-token 没有完成（或它的输出格式变了），内核存储里什么都没写。"
                   "可以再运行一次 `sia claude-login`。")
    save_token(kernel_dir, token)
    return 0, (f"\n{SAVED_NOTE}\nClaude Code 的专用长期登录已存好。之后 SIA 的 Claude 实例都用它登录，"
               "不再读钥匙串；你自己在终端里用的 Claude Code 登录不受影响。")
