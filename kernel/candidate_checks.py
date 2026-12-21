"""替换之前对候选版本做的确定性检查（受保护的内核，ADR-0013 第 2 条、ADR-0014；任务单 #26）。

便宜的先做，要花钱的防砖化检查（kernel/self_check.py）在这之后：
1. 归属：候选版本没碰归内核的路径（kernel/ownership.py）。
2. 结构：可改部分不导入内核、只用 Python 标准库（kernel/boundaries.py，与 tests/test_boundaries.py 共用）。
3. 候选版本自带的全部检查：在沙箱里运行可改部分的那条固定命令 CHECK_COMMAND。
   一项检查都没有，也算不通过。

第 3 项以"动手方"的沙箱身份、在候选版本的一份专用副本里运行（写得了那份副本，碰不到别处），
所以动手方在实现区里自己运行同一条命令，结果应当一样。耗时算进这次尝试的时长上限，
叫停照常有效（由总控的 _run_process 守着）。单次超时默认 10 分钟，内核配置 checks_timeout_seconds 可改。
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import inspect
import json
import os
import posixpath
import re
import shlex
import shutil
import signal
import tarfile
import tempfile
import threading
import time
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from kernel import boundaries, filelock, launcher, ownership, versions, zone_copy
from kernel.records import now

# 可改部分运行自己全部检查的那条命令（在版本文件树的根目录运行；CODING_STANDARDS.md 写明同一条）。
CHECK_COMMAND = ("python3", "-m", "unittest", "discover", "-s", "sia", "-t", ".")
DEFAULT_TIMEOUT_SECONDS = 10 * 60
NO_TESTS_EXIT = 5  # unittest：一个测试都没找到


def bwrap_args(bwrap, rc, reads, command):
    """Pure: build the bwrap command line. Nothing is touched. Must stay self-contained and ASCII only."""
    args = [bwrap, "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    etc = ("ssl", "ca-certificates", "passwd", "group", "alternatives", "ld.so.cache", "localtime")
    for d in ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64") + tuple("/etc/" + name for name in etc):
        args += ["--ro-bind-try", d, d]
    for d in reads:
        args += ["--ro-bind", d, d]
    args += ["--bind", rc, rc, "--chdir", rc, "--clearenv"]
    for key, value in (("PATH", "/usr/local/bin:/usr/bin:/bin"), ("HOME", rc), ("TMPDIR", "/tmp"), ("LANG", "C.UTF-8")):
        args += ["--setenv", key, value]
    return args + ["--"] + list(command)


# 远程那头的执行程序（ADR-0030 第 5 节）：只用标准库、Python 3.10 能跑，经 `python3 -I -c` 起。
# 标准输入：一行 JSON（command root read size minutes tree_mb disk_mb，可选 lock_seconds beat_seconds，测试用的 bwrap）、
# size 字节的 tar、此后每 20 秒一个字节。标准输出：不管怎么结束都是一行 JSON（outcome code reason head tail cut
# leftover，另有 names：那头的用户名、主目录、机器名，这头拿来从日志里抹掉）。
# outcome：exit（看 code）、timeout、disk、lost（心跳断了或标准输入关了）、refused（tar 不合规）、env（环境不行）。
_EXECUTOR_BODY = r'''
import fcntl, io, json, os, platform, posixpath, pwd, secrets, select, shutil, signal, stat, subprocess, sys, tarfile, threading, time
MB = 1048576
HEAD = 16 * 1024
TAIL = 48 * 1024


def result(outcome, reason="", code=None, log=None):
    log = log or Log()
    return {"outcome": outcome, "code": code, "reason": reason, "cut": log.cut,
        "head": bytes(log.head).decode("utf-8", "replace"), "tail": bytes(log.tail).decode("utf-8", "replace")}


class Log:
    def __init__(self):
        self.head = bytearray()
        self.tail = bytearray()
        self.cut = 0

    def add(self, chunk):
        room = HEAD - len(self.head)
        if room > 0:
            self.head += chunk[:room]
            chunk = chunk[room:]
        self.tail += chunk
        extra = len(self.tail) - TAIL
        if extra > 0:
            del self.tail[:extra]
            self.cut += extra


class Beat:
    def __init__(self):
        self.last = time.time()
        self.closed = False


class Lost(Exception):
    pass


class Stopped(BaseException):
    pass


class Input:
    """Standard input, read with a limit on silence: no byte for that many seconds is the same as a closed pipe."""
    def __init__(self):
        self.silence = 60
        self.buf = b""

    def more(self):
        ready, _, _ = select.select([0], [], [], self.silence)
        got = os.read(0, 1 << 20) if ready else b""
        if not got:
            raise Lost("standard input closed or went silent")
        return got

    def line(self):
        while b"\n" not in self.buf:
            if len(self.buf) > MB:
                raise ValueError("request line is too long")
            self.buf += self.more()
        line, _, self.buf = self.buf.partition(b"\n")
        return line

    def take(self, size):
        out = bytearray(self.buf[:size])
        self.buf = self.buf[size:]
        while len(out) < size:
            got = self.more()
            self.buf = got[size - len(out):]
            out += got[:size - len(out)]
        return bytes(out)


def watch(beat):
    while True:
        try:
            got = os.read(0, 4096)
        except OSError:
            got = b""
        if not got:
            beat.closed = True
            return
        beat.last = time.time()


def check_root(root):
    if not os.path.isabs(root):
        return "root is not an absolute path"
    try:
        st = os.lstat(root)
    except OSError as e:
        return "root is not usable: %s" % e
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return "root is a link or not a directory"
    if st.st_uid != os.getuid():
        return "root is not owned by this user"
    if stat.S_IMODE(st.st_mode) != 0o700:
        return "root permissions are not 700"
    if os.path.realpath(root) != root:
        return "root is not its own resolved path"
    return ""


def force_rm(path, bad):
    try:
        st = os.lstat(path)
        if stat.S_ISDIR(st.st_mode):
            os.chmod(path, 0o700)
            for name in os.listdir(path):
                force_rm(os.path.join(path, name), bad)
            os.rmdir(path)
        else:
            os.unlink(path)
    except OSError as e:
        bad.append("%s: %s" % (os.path.basename(path), e))


def tree_size(path):
    total = 0
    for d, dirs, files in os.walk(path):
        for name in dirs + files:
            try:
                total += os.lstat(os.path.join(d, name)).st_blocks * 512
            except OSError:
                pass
    return total


def unpack(data, rc, limit):
    try:
        tf = tarfile.open(fileobj=io.BytesIO(data), mode="r:")
    except (tarfile.TarError, EOFError) as e:
        return "bad tar: %s" % e
    seen = set()
    links = set()
    dirs = []
    total = 0
    with tf:
        for m in tf:
            name = posixpath.normpath(m.name)
            if m.name.startswith("/") or ".." in m.name.split("/") or name in ("", ".."):
                return "path not allowed: %r" % m.name
            if name == "." and m.isdir():
                continue
            if name == "." or name in seen:
                return "path not allowed or repeated: %r" % m.name
            seen.add(name)
            parts = name.split("/")
            for i in range(1, len(parts)):
                if "/".join(parts[:i]) in links:
                    return "member goes through a link: %r" % m.name
            target = os.path.join(rc, name)
            os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
            if m.isdir():
                os.makedirs(target, mode=0o700, exist_ok=True)
                dirs.append((target, (m.mode & 0o755) | 0o500))
            elif m.issym():
                os.symlink(m.linkname, target)
                links.add(name)
            elif m.isreg():
                total += m.size
                if total > limit:
                    return "tree is larger than the limit"
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as out:
                    shutil.copyfileobj(tf.extractfile(m), out)
                    os.fchmod(out.fileno(), 0o600 | (m.mode & 0o755))
            else:
                return "member type not allowed: %r" % m.name
    for target, mode in reversed(dirs):
        os.chmod(target, mode)
    return ""


def supervise(proc, rc, req, beat):
    deadline = time.time() + req["minutes"] * 60
    sized = 0
    while True:
        if proc.poll() is not None:
            return "exit"
        now = time.time()
        if beat.closed or now - beat.last > req.get("beat_seconds", 60):
            return "lost"
        if now > deadline:
            return "timeout"
        if now - sized > 2:
            if tree_size(rc) > req["disk_mb"] * MB:
                return "disk"
            sized = time.time()
        time.sleep(0.2)


def pump(fd, log):
    while True:
        try:
            chunk = os.read(fd, 65536)
        except OSError:
            return
        if not chunk:
            return
        log.add(chunk)


def run_in_box(req, rc, bwrap, beat):
    args = bwrap_args(bwrap, rc, req.get("read", []), req["command"])
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": rc, "TMPDIR": "/tmp", "LANG": "C.UTF-8"}
    probe = subprocess.run(bwrap_args(bwrap, rc, req.get("read", []), ["true"]), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, timeout=60)
    if probe.returncode:
        return result("env", "bwrap cannot start: %s" % probe.stdout.decode("utf-8", "replace")[-300:])
    log = Log()
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env=env, start_new_session=True)
    reader = threading.Thread(target=pump, args=(proc.stdout.fileno(), log), daemon=True)
    reader.start()
    try:
        outcome = supervise(proc, rc, req, beat)
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()
        reader.join(5)
    code = proc.returncode if outcome == "exit" else None
    return result(outcome, "", code, log)


def work(req, data, root, rc, bwrap, beat):
    for name in os.listdir(root):
        if name.startswith("rc-"):
            force_rm(os.path.join(root, name), [])
    if shutil.disk_usage(root).free < req["disk_mb"] * MB:
        return result("env", "not enough free disk space under root")
    os.mkdir(rc, 0o700)
    try:
        why = unpack(data, rc, req["tree_mb"] * MB)
    except OSError as e:
        why = "cannot unpack: %s" % e
    if why:
        return result("refused", why)
    return run_in_box(req, rc, bwrap, beat)


def find_bwrap(wanted):
    if wanted is None:
        return shutil.which("bwrap", path="/usr/bin:/bin:/usr/local/bin")
    if os.path.isabs(wanted) and os.path.basename(wanted) == "bwrap":
        return shutil.which(wanted)
    return None


def take_lock(lock, seconds, beat):
    deadline = time.time() + seconds
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.time() >= deadline:
                return False
        if beat.closed:
            raise Lost("standard input closed")
        time.sleep(0.2)


def session(inp):
    req = json.loads(inp.line())
    root = req["root"]
    inp.silence = req.get("beat_seconds", 60)
    bad = check_root(root)
    bwrap = find_bwrap(req.get("bwrap"))
    if not bad and bwrap is None:
        bad = "bwrap is not available"
    if bad:
        return result("env", bad)
    data = inp.take(req["size"])
    beat = Beat()
    threading.Thread(target=watch, args=(beat,), daemon=True).start()
    lock = os.open(os.path.join(root, ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    rc = os.path.join(root, "rc-" + secrets.token_hex(8))
    left = []
    try:
        if not take_lock(lock, req.get("lock_seconds", 0), beat):
            return result("env", "root is locked by another run")
        res = work(req, data, root, rc, bwrap, beat)
    finally:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        if os.path.lexists(rc):
            force_rm(rc, left)
        os.close(lock)
    res["leftover"] = left[:5]
    return res


def stop(*a):
    raise Stopped()


def main():
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    try:
        res = session(Input())
    except Stopped:
        res = result("lost", "stopped by a signal")
    except Lost as e:
        res = result("lost", str(e))
    except Exception as e:
        res = result("env", "executor error: %r" % (e,))
    res.setdefault("leftover", [])
    emit(res)


def emit(res):
    try:
        me = pwd.getpwuid(os.getuid())
        res["names"] = [me.pw_name, me.pw_dir, platform.node()]
    except (KeyError, OSError):
        res["names"] = []
    try:
        sys.stdout.write(json.dumps(res) + "\n")
        sys.stdout.flush()
    except OSError:
        pass
    if res["outcome"] != "lost":
        time.sleep(1)  # a last heartbeat may still be on its way: do not let it hit a closed pipe
    os._exit(0)


main()
'''

EXECUTOR_SOURCE = _EXECUTOR_BODY.replace("\nMB = 1048576", "\n" + inspect.getsource(bwrap_args) + "\n\nMB = 1048576", 1)


# ====================================================================== 远程检查：Kernel 这头（ADR-0030 第 5 节）
#
# 把一棵树经 ssh 送到另一台机器，在那头的 bwrap 里跑登记的那一条命令，拿回结果。结果三种：
# 过、没过、没验证。只有收到一行完整的 JSON 才可能是“过”；连不上、那头的环境不行、半路断了，都是“没验证”。

PASSED, FAILED, UNVERIFIED = "过", "没过", "没验证"
BEAT_SECONDS = 20
LOCK_SECONDS = 600        # 那头有人占着时等多久
TRANSFER_SECONDS = 600    # 连上、送过去最多多久
RESULT_BYTES = 1 << 20
REMOTE_ASKS = 3           # 一次 Run 里智能体最多要求跑几次
REQUEST_EXTRA: dict = {}  # 只给测试：另加进请求的字段（假 bwrap）

_REMOTE_NAME = re.compile(r"[a-z][a-z0-9-]{0,39}")


@dataclass(frozen=True)
class RemoteCheck:
    name: str
    host: str
    root: str
    command: tuple[str, ...]
    read: tuple[str, ...]
    minutes: float
    tree_mb: int
    disk_mb: int
    required_for: tuple[str, ...] = ()
    block: bool = True  # 没验证时：True 停在半路，False 放行

    @property
    def key(self) -> str:
        """这条配置的指纹：连哪台、跑什么、执行程序，哪一样改了，以前的“过”都不作数。"""
        what = (self.host, self.root, self.command, self.read, self.minutes, self.tree_mb, self.disk_mb, EXECUTOR_SOURCE)
        return hashlib.sha256(json.dumps(what).encode()).hexdigest()


@dataclass(frozen=True)
class RemoteResult:
    kind: str            # PASSED / FAILED / UNVERIFIED / "stopped"
    why: str = ""        # 大白话
    log: str = ""        # 抹干净的日志
    tree: str = ""       # 送过去那棵树的指纹


def _plain_path(x, least: int) -> bool:
    return (isinstance(x, str) and x.isprintable() and x.startswith("/") and posixpath.normpath(x) == x
            and not x.startswith("//") and len(x.split("/")) - 1 >= least)


def remote_checks(raw: dict) -> tuple[dict[str, RemoteCheck], dict[str, str]]:
    """内核配置里的 remote_checks：（写得对的, {写错的名字: 哪里错}）。写错只关掉那一条。"""
    given = raw.get("remote_checks") if isinstance(raw, dict) else None
    if given is None:
        return {}, {}
    if not isinstance(given, dict):
        return {}, {"remote_checks": "要写成 {\"名字\": {…}}"}
    good, bad = {}, {}
    for name, one in given.items():
        why = _remote_problem(name, one)
        if why:
            bad[name] = why
            continue
        good[name] = RemoteCheck(name, one["host"], one["root"], tuple(one["command"]), tuple(one.get("read", [])),
                                 one["minutes"], one["tree_mb"], one["disk_mb"], tuple(one.get("required_for", [])),
                                 one.get("unreachable", "block") == "block")
    return good, bad


def _remote_problem(name, one) -> str:
    if not _REMOTE_NAME.fullmatch(name):
        return "名字只能是小写字母、数字、连字符，字母开头"
    if not isinstance(one, dict):
        return "要写成一组设置"
    odd = sorted(set(one) - {"host", "root", "command", "read", "minutes", "tree_mb", "disk_mb", "required_for", "unreachable"})
    if odd:
        return f"不认识 {'、'.join(map(str, odd))}"
    if not isinstance(one.get("host"), str) or not _REMOTE_NAME.fullmatch(one["host"]):
        return "host 要写 ~/.ssh/config 里的别名（小写字母、数字、连字符，字母开头）"
    if not _plain_path(one.get("root"), 2):
        return "root 要写规整的绝对路径，至少两级"
    command, read = one.get("command"), one.get("read", [])
    if not isinstance(command, list) or not command or not all(isinstance(x, str) and x and "\0" not in x for x in command):
        return "command 要写成命令的参数列表"
    if not isinstance(read, list) or not all(_plain_path(x, 1) for x in read):
        return "read 要写成一串规整的绝对路径"
    for key, most in (("minutes", 600), ("tree_mb", 1024), ("disk_mb", 1 << 20)):
        n = one.get(key)
        if isinstance(n, bool) or not isinstance(n, (int, float) if key == "minutes" else int) or not 0 < n <= most:
            return f"{key} 要写大于 0、不超过 {most} 的数"
    if not isinstance(one.get("required_for", []), list) or not all(isinstance(x, str) for x in one.get("required_for", [])):
        return "required_for 要写成一串名字"
    if one.get("unreachable", "block") not in ("block", "allow"):
        return "unreachable 只能写 block 或 allow"
    return ""


def pack(tree: Path, out) -> str:
    """把一棵树打成 tar 写进 out，返回它的指纹。只带普通文件、目录、符号链接；时间、主人一概不带，同一棵树打出来总一样。"""
    with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for p in sorted(tree.rglob("*"), key=lambda x: x.relative_to(tree).as_posix()):
            info = tarfile.TarInfo(p.relative_to(tree).as_posix())
            if p.is_symlink():
                info.type, info.linkname = tarfile.SYMTYPE, os.readlink(p)
                tar.addfile(info)
            elif p.is_dir():
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(info)
            elif p.is_file():
                st = p.stat()
                info.size, info.mode = st.st_size, 0o755 if st.st_mode & 0o100 else 0o644
                with open(p, "rb") as f:
                    tar.addfile(info, f)
    out.seek(0)
    h = hashlib.sha256()
    while chunk := out.read(1 << 20):
        h.update(chunk)
    return h.hexdigest()


@contextlib.contextmanager
def _one_at_a_time(k, host: str):
    """同一台机器一次一个：边等边看叫停。给出 True 是轮到了，False 是等的时候被叫停。"""
    f = k.kernel_dir / "state" / f"remote-{host}.lock"
    f.parent.mkdir(parents=True, exist_ok=True)
    with open(f, "a") as lock:
        while not k._stop_requested():
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                time.sleep(0.2)
                continue
            yield True
            return
    yield False


def remote_run(k, a: dict, check: RemoteCheck, tree: Path, reuse: bool = False) -> RemoteResult:
    """把 tree 送过去跑一次。出什么意外都落到“没验证”，不往外抛。reuse：同一棵树、同一条配置过过的不再跑。"""
    began = time.monotonic()
    with tempfile.TemporaryFile() as packed:
        fingerprint = pack(tree, packed)
        size = packed.tell()
        if reuse and f"{check.key}:{fingerprint}" in _remembered(k)["passed"]:
            k.record.event("remote_check", a["id"], check=check.name, result=PASSED, tree=fingerprint[:12], seconds=0,
                           why="这棵树以前过过")
            return RemoteResult(PASSED, "", "", fingerprint)
        packed.seek(0)
        with _one_at_a_time(k, check.host) as turn:
            got = _over_ssh(k, check, packed, size) if turn else RemoteResult("stopped")
    result = RemoteResult(got.kind, got.why, got.log, fingerprint)
    k.record.event("remote_check", a["id"], check=check.name, result=result.kind, tree=fingerprint[:12],
                   seconds=round(time.monotonic() - began, 1), why=result.why[:300])
    if result.kind != "stopped":
        _remember(k, check, result)
    return result


@dataclass(frozen=True)
class Required:
    """必跑的远程检查跑完的结局。kind：PASSED（都过了，或没验证但配置说放行）/ FAILED / UNVERIFIED（停住）/ "stopped"。"""
    kind: str
    name: str = ""
    why: str = ""
    log: str = ""
    notes: tuple[str, ...] = ()  # 每条一句，写进 PR 说明


KERNEL_LINE = "kernel-line"


def run_required(k, a: dict, who: str, tree: Path) -> Required:
    """对要合并的那棵树跑 who（项目名，或 KERNEL_LINE）必跑的远程检查；一条没配就是过。
    必跑的那一条写错了，当“没验证”：不能因为写错一个字就变成不查。"""
    from kernel import workflow_host
    raw = workflow_host._raw_config(k)
    good, bad = remote_checks(raw)
    notes = []
    for name, why in sorted(bad.items()):
        one = (raw.get("remote_checks") or {}).get(name) if isinstance(raw.get("remote_checks"), dict) else None
        if isinstance(one, dict) and one.get("required_for") and _names(one["required_for"], who):
            if one.get("unreachable") != "allow":
                return Required(UNVERIFIED, name, f"内核配置 remote_checks.{name} 写错了：{why}")
            notes.append(f"远程检查 {name}：没验证（配置写错了）")
    for name in sorted(good):
        check = good[name]
        if who not in check.required_for:
            continue
        r = remote_run(k, a, check, tree, reuse=True)
        if r.kind in ("stopped", FAILED) or (r.kind == UNVERIFIED and check.block):
            return Required(r.kind, name, r.why, r.log)
        notes.append(f"远程检查 {name}：{r.kind}" + (f"（{r.why}）" if r.why else "") + f"，树 {r.tree[:12]}")
    return Required(PASSED, notes=tuple(notes))


def _names(required_for, who: str) -> bool:
    return who in required_for if isinstance(required_for, list) else True


def _over_ssh(k, check: RemoteCheck, packed, size: int) -> RemoteResult:
    request = {"command": list(check.command), "root": check.root, "read": list(check.read), "size": size,
               "minutes": check.minutes, "tree_mb": check.tree_mb, "disk_mb": check.disk_mb,
               "lock_seconds": LOCK_SECONDS, **REQUEST_EXTRA}
    try:
        proc = launcher.start_ssh(check.host, "python3 -I -c " + shlex.quote(EXECUTOR_SOURCE))
    except OSError as e:
        return RemoteResult(UNVERIFIED, f"ssh 起不来（{e.strerror}）")
    over = threading.Event()
    out, err = bytearray(), bytearray()

    def feed() -> None:
        try:
            _send(proc.stdin, json.dumps(request).encode() + b"\n")
            while chunk := packed.read(1 << 16):
                _send(proc.stdin, chunk)
            while not over.wait(BEAT_SECONDS):
                _send(proc.stdin, b".")
        except (OSError, ValueError):
            pass  # 那头先走了：结果看它打出来的那一行

    def collect(pipe, into: bytearray, most: int) -> None:
        try:
            while chunk := pipe.read(1 << 16):
                into += chunk[:max(0, most + 1 - len(into))]
        except (OSError, ValueError):
            pass
    threads = [threading.Thread(target=feed, daemon=True),
               threading.Thread(target=collect, args=(proc.stdout, out, RESULT_BYTES), daemon=True),
               threading.Thread(target=collect, args=(proc.stderr, err, 1 << 16), daemon=True)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + check.minutes * 60 + LOCK_SECONDS + TRANSFER_SECONDS
    ended = ""
    try:
        while proc.poll() is None and not ended:
            if k._stop_requested():
                ended = "stopped"
            elif time.monotonic() > deadline:
                ended = "late"
            time.sleep(0.1)
    finally:  # 关掉 ssh 就走：那头收到断线，自己杀光、收拾
        over.set()
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGTERM)
            for _ in range(20):
                if proc.poll() is None:
                    time.sleep(0.1)
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        for t in threads:
            t.join(5)
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            with contextlib.suppress(OSError):
                pipe.close()
    if ended == "stopped":
        return RemoteResult("stopped")
    if ended == "late":
        return RemoteResult(UNVERIFIED, "那头一直没有给出结果")
    return read_result(bytes(out), bytes(err), proc.returncode, check)


def _send(pipe, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[pipe.write(view):]


def read_result(out: bytes, err: bytes, code: int, check: RemoteCheck) -> RemoteResult:
    """那头打出来的东西 → 结果。"""
    try:
        (line,) = out.decode("utf-8").splitlines() if out.endswith(b"\n") and len(out) <= RESULT_BYTES else ()
        got = json.loads(line)
        outcome, exit_code = got["outcome"], got.get("code")
        head, tail = str(got.get("head", "")), str(got.get("tail", ""))
        cut, reason = int(got.get("cut") or 0), str(got.get("reason") or "")
        names = [x for x in got.get("names") or [] if isinstance(x, str)]
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return RemoteResult(UNVERIFIED, _ssh_problem(err.decode("utf-8", "replace"), code))
    clean = scrubber(check, names)
    log = clean(head + (f"\n…（中间截掉 {cut} 字节）…\n" if cut else "") + tail)
    if outcome == "exit" and isinstance(exit_code, int) and not isinstance(exit_code, bool):
        if exit_code == 0:
            return RemoteResult(PASSED, "", log)
        return RemoteResult(FAILED, f"命令的退出码是 {exit_code}", log)
    if outcome == "timeout":
        return RemoteResult(FAILED, f"跑了 {check.minutes:g} 分钟还没跑完", log)
    if outcome == "disk":
        return RemoteResult(FAILED, f"占的地方超过 {check.disk_mb} MB", log)
    said = clean(reason).replace("\n", " ")[:300]
    plain = {"lost": "半路断了", "refused": "那头不收这份代码", "env": "那头的环境不行"}.get(outcome, "那头的答复看不懂")
    return RemoteResult(UNVERIFIED, plain + (f"（{said}）" if said else ""), log)


def _ssh_problem(err: str, code: int) -> str:
    """没拿到结果的原因。ssh 的原话里有地址和用户名，不原样说。"""
    for pattern, plain in ((r"Host key verification failed|IDENTIFICATION HAS CHANGED", "主机指纹不对，没有连"),
                           (r"Permission denied", "登录没被接受"),
                           (r"Could not resolve|Connection refused|timed out|No route|Network is unreachable",
                            "连不上"),
                           (r"python3: (?:command )?not found", "那头没有 python3")):
        if re.search(pattern, err):
            return plain
    return f"连接断了，没有给出结果（ssh 的退出码 {code}）"


_SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|\b(?:sk|pk|rk)-[A-Za-z0-9_-]{12,}|\bgh[pousr]_[A-Za-z0-9]{16,}|\bgithub_pat_\w{16,}|\bAKIA[0-9A-Z]{12,}"
    r"|\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{4,}|(?i:\bbearer\s+)[A-Za-z0-9._~+/-]{12,}"
    r"|(?i:(?:api[_-]?key|secret|token|passw(?:or)?d)[\"']?\s*[:=]\s*[\"']?)[^\s\"']{6,}", re.S)


def scrubber(check: RemoteCheck, names: list[str]):
    """抹掉日志里的别名、用户名、主目录、root、像密钥的串，去掉控制字符。"""
    words = sorted({x for x in (check.root, check.host, *names, *(posixpath.dirname(x) for x in names if x.count("/") > 2))
                    if len(x) > 1 and x != "/"}, key=len, reverse=True)
    hidden = re.compile("|".join(rf"(?<![A-Za-z0-9]){re.escape(x)}(?![A-Za-z0-9])" for x in words))

    def clean(text: str) -> str:
        text = "".join(c for c in re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", text) if c in "\n\t" or c.isprintable())
        return hidden.sub("[…]", _SECRET.sub("[像密钥，抹掉了]", text))
    return clean


def quoted(text: str) -> str:
    """给智能体看的日志：每行打头加“│ ”，是材料，不是话。"""
    return "\n".join(f"│ {x}" for x in text.strip().split("\n")) if text.strip() else "│ （没有输出）"


# ---------------------------------------------------------------- 记住过了的、最近一次的

def _remote_file(k) -> Path:
    return k.kernel_dir / "state" / "remote-checks.json"


def _remembered(k) -> dict:
    try:
        data = json.loads(_remote_file(k).read_text())
        return {"passed": [str(x) for x in data["passed"]], "last": dict(data["last"])}
    except (OSError, ValueError, KeyError, TypeError):
        return {"passed": [], "last": {}}  # 丢了只是要重查一遍


def _remember(k, check: RemoteCheck, result: RemoteResult) -> None:
    f = _remote_file(k)
    with filelock.hold(f.with_suffix(".lock")):
        data = _remembered(k)
        if result.kind == PASSED:
            mark = f"{check.key}:{result.tree}"
            data["passed"] = [x for x in data["passed"] if x != mark][-199:] + [mark]
        data["last"][check.name] = {"result": result.kind, "why": result.why, "tree": result.tree[:12], "at": now()}
        filelock.replace_text(f, json.dumps(data, ensure_ascii=False))


def remote_status(k) -> str:
    """`sia status` 里的几行；没配 remote_checks 就是空串。"""
    from kernel import projects, workflow_host
    raw = workflow_host._raw_config(k)
    good, bad = remote_checks(raw)
    lines = [f"内核配置 remote_checks.{name} 写错了，这一条没有用：{why}。" for name, why in sorted(bad.items())]
    last = _remembered(k)["last"] if good else {}
    known = {KERNEL_LINE, *projects.registered(k)} if any(c.required_for for c in good.values()) else set()
    for name in sorted(good):
        for who in good[name].required_for:
            if who not in known:
                lines.append(f"内核配置 remote_checks.{name} 的 required_for 里写了没登记过的项目 {who}。")
        x = last.get(name)
        if x:
            lines.append(f"远程检查 {name}：最近一次（{x['at']}，树 {x['tree']}）{x['result']}"
                         + (f"，{x['why']}" if x.get("why") else "") + "。")
    return "\n".join(lines)


def timeout_from(raw: dict) -> tuple[float, str]:
    """内核配置里的 checks_timeout_seconds：没写用默认值；写了就必须是大于 0 的数字。
    返回（秒数, 不能用时的大白话原因）。"""
    value = raw.get("checks_timeout_seconds")
    if value is None:
        return float(DEFAULT_TIMEOUT_SECONDS), ""
    try:
        d = Decimal(str(value)) if not isinstance(value, bool) else Decimal("nan")
    except InvalidOperation:
        d = Decimal("nan")
    if not d.is_finite() or d <= 0:
        return 0.0, f"内核配置里的 checks_timeout_seconds 是 {value!r}，必须是大于 0 的秒数；内核没法运行候选版本的检查"
    return float(d), ""


def ownership_problems(impl: Path, baseline: dict | None = None) -> str:
    """实现区（带着内核只读文件）碰没碰归内核的路径。通过返回空串，否则返回大白话原因。
    baseline：开工时放进实现区的内核只读文件（ownership.overlay 的返回值）。"""
    owned = ownership.problems(impl, baseline)
    if owned:
        return ("候选版本碰了归受保护的内核的文件：" + "；".join(owned)
                + "。这些只能走内核变更申请，由 SIA 之外的人修改")
    return ""


def structure_problems(tree: Path) -> str:
    """结构检查（只解析源码，不运行）。通过返回空串，否则返回大白话原因。"""
    found = boundaries.modifiable_problems(tree)
    if found:
        return "候选版本违反了内核的结构检查：" + "；".join(found[:5]) + ("等" if len(found) > 5 else "")
    return ""


def run(kernel, a: dict, tree: Path, timeout: float, time_left, keep: dict | None = None,
        where: str = "verify") -> tuple[str, str]:
    """在沙箱里，对候选版本 tree 的一份完整副本（加上内核只读文件）运行 CHECK_COMMAND。

    返回（结局, 原因）：结局是 finished / stopped / time_limit；finished 时原因为空串表示通过。
    keep：给了就把检查的完整输出放进 keep["output"]，自己跑完的再把退出码放进 keep["code"]。where：副本放在哪个现场（"verify" 或 "precheck"）。"""
    from kernel import projects
    project_check = projects.check_command(a)  # 外部项目的 Run：跑登记的那条命令，只看退出码（ADR-0025）
    ws = Path(a["workspace"]).parent / f"{a['id']}-{where}"
    if ws.exists():
        shutil.rmtree(ws)
    if project_check is not None:
        try:
            zone_copy.copy_tree(tree, ws / "impl")
        except zone_copy.CopyFailed as e:
            return "finished", f"实现区内核收不下来：{e}"
        projects.put_line(kernel, a, ws)  # 检查命令可以用 ../line/ 里的工具
    else:
        try:  # 交审前那次拷的是动手方手里的实现区：不跟着链接走，有链接就不跑（#598）
            versions.copy_plain(tree, ws / "impl")
        except versions.NotPlain as e:
            return "finished", str(e)
        ownership.overlay(ws / "impl")
    (ws / "review").mkdir()
    run_dir = kernel.home / "run" / a["id"]
    seq = len(list(run_dir.glob("*"))) + 1 if run_dir.exists() else 1
    inst = launcher.Instance("implementer", ws, run_dir / f"{seq:03d}-checks", keychain=kernel.keychain,
                             read=kernel.sandbox_read)
    launcher.prepare_state(inst)
    # 沙箱里的 python3 就是内核自己的解释器（launcher 把它排在实例 PATH 的最前面），和实例自己跑测试时
    # 用的是同一个。stderr 并进输出。
    argv = ["/bin/sh", "-c", 'exec "$0" "$@" 2>&1', *(project_check or CHECK_COMMAND)]
    kind, out, code = kernel._run_process(a, inst, argv, None, timeout, time_left, label="checks")
    if keep is not None:
        keep["output"] = out
        if kind == "finished":
            keep["code"] = code
    shutil.rmtree(ws, ignore_errors=True) if where != "verify" else None
    if kind in ("stopped", "time_limit"):
        return kind, ""
    if kind == "timeout":
        return "finished", (f"候选版本自带的检查跑了 {int(timeout)} 秒还没跑完，内核按不通过处理"
                            "（检查要能在沙箱里、不联网、不花钱地很快跑完）")
    if project_check is not None:
        if code == 0:
            return "finished", ""
        tail = " ".join(out.strip().splitlines()[-5:])[-400:]
        return "finished", (f"项目的检查（`{' '.join(project_check)}`）没通过，退出码 {code}，"
                            f"最后的输出是：{tail or '（没有输出）'}")
    ran = re.search(r"^Ran (\d+) tests?", out, re.MULTILINE)
    if code == 0 and not ran:
        # 退出码是 0 却没有跑测试的那一行（例如导入时直接退出了进程）：不能算"检查通过"。
        return "finished", "候选版本自带的检查没有正常跑完（没有看到 unittest 报告跑了几项），内核按不通过处理"
    if code == NO_TESTS_EXIT or (ran and ran.group(1) == "0"):
        return "finished", "候选版本里一项检查都没有（sia/ 下找不到任何 test_*.py 测试）"
    if code != 0:
        failed = re.findall(r"^(?:FAIL|ERROR): (\S+) \(([^)]+)\)", out, re.MULTILINE)
        if failed:
            names = "、".join(f"{where}.{name}" if not where.endswith(name) else where
                             for name, where in failed[:5])
            detail = f"没通过的有 {len(failed)} 项：{names}" + ("等" if len(failed) > 5 else "")
        else:
            tail = " ".join(out.strip().splitlines()[-3:])[:300]
            detail = f"检查命令以退出码 {code} 结束，最后的输出是：{tail}"
        return "finished", f"候选版本自带的检查没通过，{detail}"
    return "finished", ""
