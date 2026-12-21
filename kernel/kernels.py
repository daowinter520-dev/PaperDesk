"""内核按版本存放，换内核不停工（受保护的内核；任务单 #88；ADR-0019）。

- 内核副本放在内核存储里：<主目录>/kernel/kernels/<编号>/，是一整份仓库文件树（内核代码、bin/sia、
  内核持有的文档和技能副本）。SIA 的实例读不到、改不了（内核存储在沙箱外）。
- 每次 Run 开工时记下它用哪一份内核（尝试状态的 kernel）。它的总控进程从开工到结束、包括续做，
  都从那一份启动：编排协议、沙箱与启动参数、记账方式、换版本那一段的合并与检查，全跟着 Run 走。
- `sia switch-kernel <版本>`（决定方在终端运行）：
  - 状态格式相同：滚动切换。新开工的 Run 用新内核，正在做的照旧做完；派活进程在下一轮自己换到
    新内核（重新启动成新内核的派活进程，接管还在跑的工位），不停工。
  - 状态格式不同：排空。不再派新的 Run，等正在跑的都结束或停在半路，换上，再接着派。
  - `sia switch-kernel --back`：回到上一份。
- 状态格式（STATE_FORMAT）是内核存储里状态文件的格式版本。新内核改了旧内核读不懂的格式时，必须把它加一，
  这样切换会自动走排空，而不是让新旧两份内核同时读写同一份状态。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from kernel import filelock

# 状态文件格式版本。只增加旧内核会忽略的字段时不用改；改了旧内核读不懂的写法就加一。
STATE_FORMAT = 1
RUNNING_ROOT = Path(os.path.realpath(Path(__file__).parent.parent))  # 这个进程的代码来自哪份树
FORMAT_RE = re.compile(r"^STATE_FORMAT = (\d+)$", re.M)
# 派活进程换成新内核时用原来的命令行重新启动自己（kernel/cli.py 启动时记下）。
ARGV: list[str] = []


class SwitchRefused(Exception):
    pass


def store(k) -> Path:
    return k.kernel_dir / "kernels"


def _state_file(k) -> Path:
    return store(k) / "current.json"


def state(k) -> dict:
    try:
        return json.loads(_state_file(k).read_text())
    except (OSError, ValueError):
        return {}


def _save_state(k, st: dict) -> None:
    filelock.replace_text(_state_file(k), json.dumps(st, ensure_ascii=False, indent=1))


def path_of(k, kernel_id: str | None) -> Path | None:
    if not kernel_id:
        return None
    p = store(k) / kernel_id
    return p if (p / "kernel" / "supervisor.py").is_file() else None


def running_id(k) -> str | None:
    """这个进程跑的是内核存储里的哪一份（不是从存储里启动的就是 None）。"""
    root = store(k)
    if RUNNING_ROOT.parent == Path(os.path.realpath(root)):
        return RUNNING_ROOT.name
    return None


def current(k) -> str | None:
    return state(k).get("current")


def code_root(k, a: dict) -> Path:
    """这次 Run 的总控进程从哪份代码启动：开工时记下的那份；没有记的（早于 #88 的）用这个进程自己的。"""
    return path_of(k, a.get("kernel")) or RUNNING_ROOT


def stamp(k, a: dict) -> None:
    """新开工的 Run 记下它用哪份内核：派活进程按当前那份派（滚动切换时可能比派活进程自己的新）。"""
    kid = current(k) if path_of(k, current(k)) else running_id(k)
    if kid:
        a["kernel"] = kid
        k._save(a)


def format_of(tree: Path) -> int:
    """一份内核的状态格式：读它源码里的 STATE_FORMAT（不运行它）。早于 #88 的内核没有这个文件，算 1。"""
    try:
        m = FORMAT_RE.search((tree / "kernel" / "kernels.py").read_text())
    except OSError:
        return 1
    return int(m.group(1)) if m else 1


# ---------------------------------------------------------------- 存一份内核

def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise SwitchRefused(f"读不到内核仓库里的 {args[-1]}：{(r.stderr or r.stdout).strip()[:200]}")
    return r.stdout.strip()


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.")[:60] or "kernel"


def _install_tree(k, kid: str, fill, meta: dict, verify=None) -> str:
    """把一份内核放进存储：先放在临时目录里，检查完整后一次改名（中途崩溃只留下临时目录，下次清掉）。

    verify（可选）：给一个目录，返回空串或一句问题。给了的话，已经存着的同名那份要过它才认（否则拒绝，不覆盖）；
    新放进来的那份在改名之前也要过它。Kernel Line 用它核对批准的指纹。"""
    root = store(k)
    root.mkdir(parents=True, exist_ok=True)
    for stale in root.glob(".tmp-*"):
        shutil.rmtree(stale, ignore_errors=True)
    if path_of(k, kid):
        problem = verify(path_of(k, kid)) if verify else ""
        if problem:
            raise SwitchRefused(f"Kernel 存储里已经有一份叫 {kid} 的，但{problem}")
        return kid
    tmp = root / f".tmp-{os.getpid()}-{kid}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    fill(tmp)
    problem = verify(tmp) if verify else ""
    if problem:
        shutil.rmtree(tmp, ignore_errors=True)
        raise SwitchRefused(problem)
    if not (tmp / "kernel" / "supervisor.py").is_file() or not (tmp / "bin" / "sia").is_file():
        shutil.rmtree(tmp, ignore_errors=True)
        raise SwitchRefused(f"{meta.get('ref', kid)} 不像一份 SIA 内核（没有 kernel/supervisor.py 或 bin/sia）。")
    meta = {**meta, "id": kid, "format": format_of(tmp), "stored_at": time.time()}
    (tmp / ".sia-kernel.json").write_text(json.dumps(meta, ensure_ascii=False))
    os.replace(tmp, root / kid)
    k.record.event("kernel_stored", None, kernel=kid, ref=meta.get("ref"), format=meta["format"])
    return kid


def _git_root(path: Path) -> Path | None:
    r = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return Path(os.path.realpath(r.stdout.strip())) if r.returncode == 0 else None


def _store_running(k) -> str:
    """第一次切换时，先把正在跑的这份存进来（它就是"上一份"，早于 #88 开工的 Run 也算它的）。"""
    repo = _git_root(RUNNING_ROOT)
    if repo is None:
        raise SwitchRefused("正在跑的内核不是从 git 仓库启动的，也不在内核存储里，内核认不出它是哪一份。")
    sha = _git(repo, "rev-parse", "HEAD")
    dirty = bool(_git(repo, "status", "--porcelain", "--untracked-files=no"))
    name = _git(repo, "describe", "--tags", "--always", "HEAD")
    kid = f"{_safe(name)}-{sha[:8]}" + ("-dirty" if dirty else "")

    def fill(tmp: Path) -> None:
        ignore = shutil.ignore_patterns(".git", "__pycache__", "*.pyc")
        for p in RUNNING_ROOT.iterdir():
            if p.name in (".git",):
                continue
            (shutil.copytree(p, tmp / p.name, ignore=ignore, symlinks=True) if p.is_dir()
             else shutil.copy2(p, tmp / p.name))
    return _install_tree(k, kid, fill, {"ref": name, "commit": sha, "dirty": dirty, "repo": str(repo)})


def _store_ref(k, repo: Path, ref: str) -> str:
    sha = _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    kid = f"{_safe(ref)}-{sha[:8]}"

    def fill(tmp: Path) -> None:
        archive = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar", sha],
                                 capture_output=True)
        if archive.returncode != 0:
            raise SwitchRefused(f"取不出 {ref}：{archive.stderr.decode(errors='replace')[:200]}")
        subprocess.run(["tar", "-x", "-C", str(tmp)], input=archive.stdout, check=True)
    return _install_tree(k, kid, fill, {"ref": ref, "commit": sha, "repo": str(repo)})


# ---------------------------------------------------------------- 切换

def _running_runs(k) -> list[dict]:
    from kernel.supervisor import _pid_alive
    return [a for a in k._attempts() if a["status"] == "running" and _pid_alive(a.get("supervisor_pid"))]


def _dispatcher_alive(k) -> bool:
    """有没有派活进程拿着运行锁。"""
    import fcntl
    f = k.kernel_dir / "supervisor.lock"
    if not f.exists():
        return False
    with open(f, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh, fcntl.LOCK_UN)
    return False


def _runs_text(runs: list[dict]) -> str:
    return "、".join(f"第 {a['number']} 次（{a['request'][:30]}）" for a in runs)


def guard_state(k) -> dict | None:
    """看护程序（guard/，ADR-0023）最近在不在：在就返回它记下的状态，不在返回 None。只读它的状态文件。"""
    f = k.kernel_dir / "guard" / "state.json"
    try:
        if time.time() - f.stat().st_mtime > 300:
            return None
        st = json.loads(f.read_text())
    except (OSError, ValueError):
        return None
    return st if isinstance(st, dict) else None


GUARD_LOCK_WAIT_SECONDS = 10


def guard_mark_stopped(k) -> tuple[bool, str]:
    """`sia stop` 动手之前调用：看护程序装着的话，留下它认的“已停”标记（和 `guard stop` 留的是同一个）。
    不然试用期里看护会把“人叫停了”当成“新 Kernel 崩了”，退回并把派活重新启动。没装看护什么也不做。
    返回（标记留下了没有，要告诉人的一句话）；没装是（False, 空串）。标记只有人运行 `guard resume` 才撤。

    和 `guard stop` 一样：先写标记，再等看护自己的锁最多约 10 秒（让正在进行的那一次检查做完），等不到就明说。
    看护的检查在退回、重启之前会再看一次标记，所以等不到锁也不会被它重启。"""
    import fcntl
    d = k.kernel_dir / "guard"
    if not d.is_dir():
        return False, ""
    try:
        filelock.replace_text(d / "stopped", json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "by": "sia stop"}))
    except OSError as e:
        return False, (f"注意：看护程序装着，但“已停”标记没写成（{e.__class__.__name__}），"
                       "它可能把这次叫停当成崩溃去退回、重启。")
    waited = True
    try:
        with open(d / "guard.lock", "a") as own:
            deadline = time.monotonic() + GUARD_LOCK_WAIT_SECONDS
            while True:
                try:
                    fcntl.flock(own, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        waited = False
                        break
                    time.sleep(0.2)
    except OSError:
        waited = False
    return True, (f"看护程序装着：已经留下“已停”标记，它不会把这次叫停当成崩溃去退回或重启。"
                  f"停过之后看护不再自动回退：要恢复看护，由人运行 `python3 {d} resume --home {k.home}`。"
                  + ("" if waited else "（没等到看护自己的锁，没有等正在进行的那一次检查做完就往下停了。）"))


def switch(k, ref: str | None, back: bool = False, repo: str | None = None, good: bool = False) -> tuple[int, str]:
    """`sia switch-kernel`。返回（退出状态，大白话）。"""
    with filelock.hold(store(k).parent / "kernels.lock"):
        try:
            return _switch(k, ref, back, repo, good)
        except SwitchRefused as e:
            k.record.event("kernel_switch_refused", None, ref=ref, reason=str(e))
            return 2, f"没有换内核：{e}"


def _switch(k, ref, back, repo, good=False) -> tuple[int, str]:
    store(k).mkdir(parents=True, exist_ok=True)
    st = state(k)
    if not st.get("current"):
        base = _store_running(k)
        st = {"current": base, "previous": None, "base": base, "repo": state_repo(k, repo, base)}
        _save_state(k, st)
    old = st["current"]
    if good:
        try:
            target = json.loads((k.kernel_dir / "guard" / "state.json").read_text()).get("good")
        except (OSError, ValueError, AttributeError):
            target = None
        if not target or not path_of(k, target):
            raise SwitchRefused("看护程序还没有记下“最近一份好的”内核（它没装、没跑过，或者那一份已经不在内核存储里）。"
                                "回上一份用 `sia switch-kernel --back`。")
    elif back:
        target = st.get("previous")
        if not target or not path_of(k, target):
            raise SwitchRefused("没有上一份内核可以回去。")
    else:
        if not ref:
            raise SwitchRefused("要写明换成哪个版本，例如 `sia switch-kernel seed-launch-7`。")
        source = Path(os.path.realpath(repo or st.get("repo") or ""))
        if not repo and not st.get("repo"):
            raise SwitchRefused("不知道从哪个仓库取内核：请加 --repo <内核仓库的路径>。")
        target = _store_ref(k, source, ref)
        st["repo"] = str(source)
    if target == old and not st.get("pending"):
        return 0, f"运行的已经是这一份内核（{old}），没有要换的。"
    old_format, new_format = format_of(store(k) / old), format_of(store(k) / target)
    runs = _running_runs(k)
    if old_format == new_format or not runs:
        st.update(previous=old, current=target, pending=None, switched_at=time.time())
        _save_state(k, st)
        k.record.event("kernel_switched", None, kernel=target, previous=old, mode="rolling" if runs else "idle")
        lines = [f"已换内核：{old} → {target}。新开工的 Run 用新内核。"]
        if runs:
            lines.append(f"正在做的 {len(runs)} 个照旧用各自开工时的内核做完：{_runs_text(runs)}。")
        if _dispatcher_alive(k):
            lines.append("派活进程会在下一轮自己换成新内核（接管正在跑的工位），不用停工。")
        if old_format != new_format:
            lines.append(f"（两份内核的状态格式不同：{old_format} → {new_format}；现在没有在跑的 Run，所以直接换了。）")
        lines.append("要回到上一份：`sia switch-kernel --back`。")
        lines.append("看护程序在位：新内核进入试用期，起不来或心跳停了会被自动换回最近一份好的；头几次 Run 全失败只告警，不换回。"
                     if guard_state(k) is not None else
                     "看护程序不在位：新内核出问题不会自动换回，要你自己看着（装法见 ADR-0023）。")
        return 0, "\n".join(lines)
    st.update(pending={"target": target, "from": old, "since": time.time()})
    _save_state(k, st)
    k.record.event("kernel_drain_started", None, kernel=target, previous=old, waiting=[a["id"] for a in runs])
    return 3, (f"两份内核的状态格式不同（{old} 是 {old_format}，{target} 是 {new_format}），不能边跑边换，改走排空："
               f"不再派新的 Run，等正在做的 {len(runs)} 个做完或停在半路：{_runs_text(runs)}。"
               "等它们都停下，派活进程自己换上新内核再接着派。不想等可以用 `sia stop` 让它们停在半路"
               "（换上后用 `sia resume` 接着做，仍用它们开工时的内核）。")


def state_repo(k, repo: str | None, base: str) -> str | None:
    if repo:
        return str(Path(os.path.realpath(repo)))
    try:
        return json.loads((store(k) / base / ".sia-kernel.json").read_text()).get("repo")
    except (OSError, ValueError):
        return None


def apply_pending(k) -> str | None:
    """排空到底了（没有在跑的 Run）：换上等着的那一份。返回换上的编号。"""
    with filelock.hold(store(k).parent / "kernels.lock"):
        st = state(k)
        pending = st.get("pending")
        if not pending or _running_runs(k):
            return None
        st.update(previous=st.get("current"), current=pending["target"], pending=None, switched_at=time.time())
        _save_state(k, st)
    k.record.event("kernel_switched", None, kernel=pending["target"], previous=pending["from"], mode="drained")
    return pending["target"]


def draining(k) -> bool:
    return bool(state(k).get("pending"))


def should_reexec(k) -> Path | None:
    """派活进程该不该换成当前那份内核：当前那份在存储里、和自己跑的不是同一份时，返回它的位置。"""
    cur = current(k)
    target = path_of(k, cur)
    if target is None or draining(k):
        return None
    if Path(os.path.realpath(target)) == RUNNING_ROOT:
        return None
    return target


def hand_over(argv: list[str]) -> None:
    """一次性的命令（status、inbox、accept ……）也用当前那份内核的代码执行：从入口 bin/sia 进来、
    而入口不是当前内核时，换成当前内核的 bin/sia 重新执行同一条命令。以前只有 serve 会换（正式运行里
    sia-run 停在 seed-launch-7，换到 seed-launch-10 之后 `sia status` 仍是旧代码，见不到新内核的提示）。
    switch-kernel 不换：新内核坏了也要能从入口换回去。排空中（pending）不换，和派活进程一致。"""
    import argparse
    import sys
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--home", default=os.environ.get("SIA_HOME"))
    pre.add_argument("cmd", nargs="?")
    known, _ = pre.parse_known_args(argv)
    if not known.home or known.cmd in (None, "switch-kernel", "-h", "--help"):
        return
    home = Path(known.home)
    kdir = home / "kernel"
    try:
        st = json.loads((kdir / "kernels" / "current.json").read_text())
    except (OSError, ValueError):
        return
    cur, pending = st.get("current"), st.get("pending")
    target = kdir / "kernels" / cur if isinstance(cur, str) and cur else None
    if pending or target is None or not (target / "kernel" / "supervisor.py").is_file() \
            or not (target / "bin" / "sia").is_file():
        return
    if Path(os.path.realpath(target)) == RUNNING_ROOT:
        return
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(sys.executable, [sys.executable, str(target / "bin" / "sia"), *argv])


def reexec(k, target: Path, why: str) -> None:
    """用原来的命令行、从新内核重新启动这个派活进程（进程号不变，正在跑的工位由新进程接管）。"""
    import sys
    k.record.event("dispatcher_reexec", None, kernel=target.name, why=why)
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(sys.executable, [sys.executable, str(target / "bin" / "sia"), *ARGV])
