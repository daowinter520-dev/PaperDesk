"""把每次尝试发布到 GitHub（受保护的内核，ADR-0018；任务单 #28）。

SIA 自己的版本库是准的；GitHub 上的分支和 PR 是它的对外镜像。实例拿不到推送权，发布全由内核做：

- 一次尝试过审、进入"换上前排队"时，内核把候选版本推到 `<前缀><尝试编号>` 分支，开一个 PR，
  目标是主线分支（默认 sia-live）。PR 正文是变更说明，写明对应的 issue、动手方和把关方各是哪种程序。
  把关方的结论、候选版本自带的检查、防砖化检查的结果作为评论贴上。
- 换上 = 内核把这个 PR 合进主线分支（合并提交）；主线分支的树和运行版本一一对应。
- 没换上：内核关闭 PR 并写明原因。交回动手方重做时更新同一个 PR。
- `sia rollback`：主线分支上加一个"退回到第 N 版"的提交，并在被退回的那一版的 PR 上留评论。

主线分支和 PR 分支上的每一棵树 = 内核名单上的文件（取自正在运行的内核这份代码）+ 版本的文件树
（ADR-0014）。版本树里的内核路径一律不发布：内核路径不会被发布覆盖。内核文件和主线分支上的不一样了
（内核升级过），先在主线分支上单独提交一次"内核文件对齐"，PR 里就只有这次尝试的改动。master
（内核与种子的源码，由 SIA 之外维护）发布从不写，只在第一次建主线分支时拿它当起点。

GitHub 连不上不挡干活和换版本：要发布的事按发生的顺序排进 kernel/state/publish/outbox.json，
那一刻的文件树先存进内核自己的 git 仓库（kernel/state/publish/repo.git，只在本机，不用联网），
能连上时按顺序发出去；连不上就留着，之后补发（每次有新的要发布、新尝试开工、serve 定时看一眼时，
以及 `sia publish`）。

配置（内核配置的 "github" 里）："publish": {"branch": "sia-live", "prefix": "sia/"}（不写就是这两个值），
"publish": false 是不发布。主线分支不能是 master。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from kernel import filelock, ownership
from kernel.limits import ConfigError
from kernel.records import brief

DEFAULT_BRANCH = "sia-live"
DEFAULT_PREFIX = "sia/"
RETRY_SECONDS = 300  # 发布失败（多半是连不上）之后，多久内不自动再试；`sia publish` 不受它限制
GIT_TIMEOUT_SECONDS = 120
COMMENT_LIMIT = 60000  # GitHub 评论上限 65536 个字符，留些余量

IDENTITY = {"GIT_AUTHOR_NAME": "SIA 内核", "GIT_AUTHOR_EMAIL": "sia-kernel@localhost",
            "GIT_COMMITTER_NAME": "SIA 内核", "GIT_COMMITTER_EMAIL": "sia-kernel@localhost"}

PROGRAMS = {"claude-code": "Claude Code", "codex": "Codex", "opencode": "OpenCode", "fake": "假智能体（测试用）"}

_BRANCH_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


class Settings:
    def __init__(self, branch: str, prefix: str) -> None:
        self.branch, self.prefix = branch, prefix


def settings(raw: dict) -> Settings | None:
    """内核配置里的发布设置；没有 GitHub 通道或写了 "publish": false 时是 None。写错了抛 ConfigError。"""
    gh = raw.get("github") if isinstance(raw, dict) else None
    if not isinstance(gh, dict) or gh.get("kind") not in ("fake", "gh", "local"):
        return None
    pub = gh.get("publish", {})
    if pub is False:
        return None
    if not isinstance(pub, dict):
        raise ConfigError("内核配置里 GitHub 的 \"publish\" 要写成 {\"branch\": \"sia-live\", \"prefix\": \"sia/\"}，"
                          "或者 false（不发布）。")
    branch, prefix = pub.get("branch", DEFAULT_BRANCH), pub.get("prefix", DEFAULT_PREFIX)
    for value in (branch, prefix):
        if not isinstance(value, str) or not _BRANCH_NAME.match(value) or ".." in value:
            raise ConfigError(f"内核配置里发布用的分支名 {value!r} 不能用：只能有字母、数字和 . _ / -。")
    if branch in ("master", "main"):
        raise ConfigError(f"内核配置里发布的主线分支不能是 {branch}：那是内核与种子的源码，发布只写另起的一条分支"
                          "（例如 sia-live）。")
    if branch.startswith(prefix):
        raise ConfigError(f"内核配置里发布的主线分支 {branch} 不能以尝试分支的前缀 {prefix} 开头。")
    return Settings(branch, prefix)


# ====================================================================== 记下要发布的事（不联网）


def candidate(k, a: dict, why: str, reworked: bool = False) -> None:
    """候选版本（versions/candidates/<尝试>/tree）要发到这次尝试的 PR：第一次进入换上前排队、
    交回重做之后（reworked）、合到新的运行版本上之后。why 写进 PR 的评论。"""
    from kernel import version_flow
    tree = version_flow.store(k).candidates / a["id"] / "tree"
    first = not a.get("published")
    op = {"op": "candidate", "attempt": a["id"], "title": _title(a), "body": _body(k, a), "why": why}
    if _enqueue(k, a, op, tree):
        a["published"] = True
        if first or reworked:
            review = _review_report(a)
            if review:
                note(k, a, review)


def note(k, a: dict, text: str) -> None:
    """在这次尝试的 PR 上贴一条评论（把关方的结论、检查结果、交回说明）。没发布过的尝试不贴。"""
    if a.get("published"):
        _enqueue(k, a, {"op": "comment", "attempt": a["id"], "body": text[:COMMENT_LIMIT]})


def installed(k, a: dict, number: int, send: bool = True) -> None:
    """换上了第 number 版：把 PR 更新到这一版的文件树，再合并。拿着换版本的锁时 send=False，
    离开锁之后再 flush，免得 GitHub 慢的时候挡住别的尝试换版本。"""
    from kernel import version_flow
    subject = f"第 {number} 版：{brief(a.get('change_note') or a['request'], 60)}"
    body = f"SIA 内核换上第 {number} 版（第 {a['number']} 次尝试，{a['id']}）。"
    # 开始发布之前就进了队的尝试（例如内核升级时正在检查的）没有 PR：主线分支照样跟上运行版本。
    _enqueue(k, a, {"op": "install" if a.get("published") else "live", "attempt": a["id"], "version": number,
                    "subject": subject, "body": body}, version_flow.store(k).tree(number), send=send)


def closed(k, a: dict, reason: str) -> None:
    """这次尝试没换上（被拒绝、放弃、改动已经都在运行版本里了）：关闭 PR 并写明原因。"""
    if a.get("published") and not a.get("pr_closed"):
        a["pr_closed"] = True
        _enqueue(k, a, {"op": "close", "attempt": a["id"], "reason": reason[:COMMENT_LIMIT]})


def rolled_back(k, version_from: int, version_to: int) -> None:
    from kernel import version_flow
    _enqueue(k, None, {"op": "rollback", "from": version_from, "to": version_to},
             version_flow.store(k).tree(version_to), start=version_from)  # 还没开始发布：从退回前那一版起


def _enqueue(k, a: dict | None, op: dict, tree: Path | None = None, start: int | None = None,
             send: bool = True) -> bool:
    """排进待发布的队伍，然后（send）试着发一次。发布出什么错都不挡这次尝试：记一条事件就算了。
    start：还没开始发布时，主线分支从第几版起（默认当前运行版本）。"""
    try:
        cfg = settings(_raw(k))
        if cfg is None:
            return False
        p = _Paths(k)
        with filelock.hold(p.outbox.with_suffix(".lock")):
            _init_repo(p.repo)
            if tree is not None:
                op["tree"] = _snapshot(p.repo, tree, _version_files(tree))
            ledger, outbox = _load(p.ledger, {}), _load(p.outbox, [])
            if not ledger.get("started") and not any(o["op"] == "start" for o in outbox):
                from kernel import version_flow
                st = version_flow.store(k)
                current = start or st.current()
                outbox.append({"op": "start", "version": current,
                               "tree": _snapshot(p.repo, st.tree(current), _version_files(st.tree(current)))})
            outbox.append(op)
            filelock.replace_text(p.outbox, json.dumps(outbox, ensure_ascii=False, indent=1))
    except Exception as e:  # noqa: BLE001 — 发布是镜像，出错不能挡干活和换版本
        k.record.event("publish_error", a["id"] if a else None, op=op.get("op"), error=brief(str(e), 300))
        return False
    if send:
        flush(k)
    return True


# ====================================================================== 发出去（联网）


def flush(k, force: bool = False) -> str:
    """按顺序把排着的发布发出去；返回大白话（发了几项、还剩几项、为什么停下）。
    别的进程正在发就不等它；上次失败后 RETRY_SECONDS 内不自动重试（force 不受限）。"""
    try:
        cfg = settings(_raw(k))
    except ConfigError as e:
        return str(e)
    if cfg is None:
        return "没有发布到 GitHub：内核配置里没有 GitHub 通道，或者写了不发布。"
    p = _Paths(k)
    if not _load(p.outbox, []):
        return _left_text(p, {})  # 没有要发的：不联网
    with _try_hold(p.root / "flush.lock") as mine:
        if not mine:
            return "另一个 SIA 进程正在发布，这次不重复发。"
        ledger = _load(p.ledger, {})
        if not force and time.time() < ledger.get("retry_after", 0):
            return _left_text(p, ledger)
        sent, pub = 0, None
        try:
            pub = _Publisher(k, cfg, p, ledger)
            while True:
                with filelock.hold(p.outbox.with_suffix(".lock")):
                    outbox = _load(p.outbox, [])
                if not outbox:
                    break
                op = outbox[0]
                pub.do(op)
                sent += 1
                k.record.event("published", op.get("attempt"), op=op["op"],
                               pr=pub.ledger.get("prs", {}).get(op.get("attempt") or "", {}).get("pr"))
                ledger = pub.ledger
                ledger.pop("last_error", None)
                ledger.pop("retry_after", None)
                _save(p.ledger, ledger)  # 先记下做成了什么（例如已经开始发布），再从队伍里拿掉
                with filelock.hold(p.outbox.with_suffix(".lock")):
                    outbox = _load(p.outbox, [])
                    if outbox and outbox[0] == op:
                        outbox.pop(0)
                    filelock.replace_text(p.outbox, json.dumps(outbox, ensure_ascii=False, indent=1))
        except Exception as e:  # noqa: BLE001 — 连不上、gh 出错：留着之后补发
            ledger = pub.ledger if pub else _load(p.ledger, {})  # 做了一半的（例如已开的 PR 号）也记下
            ledger.update(last_error=brief(str(e), 300), retry_after=time.time() + RETRY_SECONDS)
            _save(p.ledger, ledger)
            k.record.event("publish_pending", None, error=brief(str(e), 300))
        text = _left_text(p, _load(p.ledger, {}))
        return (f"发到 GitHub {sent} 项。" if sent else "") + text


def pending_text(k) -> str:
    """给 `sia status` 的一行：还有没发出去的就说一声；都发了返回空串。"""
    try:
        if settings(_raw(k)) is None:
            return ""
    except ConfigError as e:
        return f"没有发布到 GitHub：{e}"
    p = _Paths(k)
    left = len(_load(p.outbox, []))
    return _left_text(p, _load(p.ledger, {})) if left else ""


def _left_text(p, ledger: dict) -> str:
    left = len(_load(p.outbox, []))
    if not left:
        return "要发布到 GitHub 的都发了。"
    why = f"上次没发出去：{ledger['last_error']}" if ledger.get("last_error") else ""
    return (f"还有 {left} 项没发布到 GitHub（GitHub 上的 PR 是对外镜像，不影响干活和换版本）。{why}"
            "能连上 GitHub 时会自动补发，也可以用 `sia publish` 马上发。")


class _Publisher:
    """一轮发布：开头取一次远端的分支情况，之后按自己推上去的记着（主线分支只有内核写）。"""

    def __init__(self, k, cfg: Settings, p, ledger: dict) -> None:
        from kernel import desks
        self.k, self.cfg, self.p = k, cfg, p
        self.ledger = json.loads(json.dumps(ledger))
        _init_repo(p.repo)
        self.gh = desks.sia(k).gh
        self.url, self.auth = self.gh.git_remote()
        self.kernel_tree = _snapshot(p.repo, ownership.KERNEL_SOURCE, _kernel_files())
        self.live = self._fetch(cfg.branch)

    # ---- git
    def _git(self, *args: str, stdin: str | None = None) -> str:
        return _git(self.p.repo, *self.auth, *args, stdin=stdin)

    def _fetch(self, branch: str) -> str | None:
        """远端分支 branch 的头（取到本地）；没有这个分支是 None。"""
        heads = self._git("ls-remote", self.url, f"refs/heads/{branch}")
        if not heads.strip():
            return None
        self._git("fetch", "-q", "--no-tags", self.url, f"+refs/heads/{branch}:refs/remotes/origin/{branch}")
        return self._git("rev-parse", f"refs/remotes/origin/{branch}").strip()

    def _push(self, sha: str, branch: str) -> None:
        self._git("push", "-q", self.url, f"{sha}:refs/heads/{branch}")
        self._git("update-ref", f"refs/remotes/origin/{branch}", sha)

    def _commit(self, tree: str, parents: list[str], message: str) -> str:
        args = ["commit-tree", tree]
        for parent in parents:
            args += ["-p", parent]
        return self._git(*args, stdin=message).strip()

    def _tree_of(self, sha: str) -> str:
        return self._git("rev-parse", f"{sha}^{{tree}}").strip()

    def _full(self, version_tree: str) -> str:
        return _combine(self.p.repo, self.kernel_tree, version_tree)

    def _is_ancestor(self, a: str, b: str) -> bool:
        return subprocess.run(["git", "--git-dir", str(self.p.repo), "merge-base", "--is-ancestor", a, b]
                              ).returncode == 0

    def _set_live(self, version_tree: str, message: str) -> str:
        """主线分支上加一个提交，让它的树 = 内核文件 + version_tree；已经是这样就不加。返回分支头。"""
        tree = self._full(version_tree)
        if self.live and self._tree_of(self.live) == tree:
            return self.live
        sha = self._commit(tree, [self.live] if self.live else [], message)
        self._push(sha, self.cfg.branch)
        self.live = sha
        return sha

    def _align_kernel(self) -> None:
        """主线分支上的内核文件和正在运行的内核不一样（内核升级过）：单独提交一次，PR 里就只剩尝试的改动。"""
        if not self.live:
            return
        mutable = _combine(self.p.repo, _EMPTY_TREE, self._tree_of(self.live))
        self._set_live(mutable, "内核文件对齐到正在运行的内核\n\n内核名单上的文件来自运行 SIA 的内核这份代码"
                                "（ADR-0014）；SIA 可改部分没有变化。")

    # ---- 各种发布
    def do(self, op: dict) -> None:
        getattr(self, "_op_" + op["op"])(op)

    def _op_start(self, op: dict) -> None:
        if self.live is None:
            master = self._fetch("master")  # 只读：拿它当主线分支的起点，发布从不写 master
            self.live = master
        self._set_live(op["tree"], f"开始发布：SIA 运行版本第 {op['version']} 版\n\n"
                                   "这条分支是 SIA 运行版本的对外镜像：每个版本是一次合并的 PR。"
                                   "SIA 自己的版本库是准的。")
        self.ledger["started"] = True
        if op.get("version"):
            self.ledger.setdefault("versions", {})[str(op["version"])] = {"commit": self.live}

    def _pr(self, attempt: str) -> dict:
        return self.ledger.setdefault("prs", {}).setdefault(attempt, {})

    def _update_branch(self, attempt: str, version_tree: str, message: str) -> str:
        """把尝试分支更新成 内核文件 + version_tree，并让主线分支的头是它的祖先（PR 合得上、
        合并后的树就是这棵）。只加提交，不改写历史。返回分支头。"""
        self._align_kernel()
        branch = self.cfg.prefix + attempt
        head = self._fetch(branch)
        tree = self._full(version_tree)
        parents = [head] if head else []
        if self.live and not (head and self._is_ancestor(self.live, head)):
            parents.append(self.live)
        if head and len(parents) == 1 and self._tree_of(head) == tree:
            return head
        sha = self._commit(tree, parents, message)
        self._push(sha, branch)
        return sha

    def _open_pr(self, op: dict) -> dict:
        rec = self._pr(op["attempt"])
        branch = self.cfg.prefix + op["attempt"]
        if not rec.get("pr"):
            found = self.gh.find_pr(branch)  # 上次开了 PR 却没来得及记下：用那一个
            rec.update(pr=found or self.gh.open_pr(op["title"], op["body"], branch, self.cfg.branch),
                       branch=branch)
        return rec

    def _op_candidate(self, op: dict) -> None:
        self._align_kernel()
        if self.live is None:
            raise ConfigError(f"GitHub 上还没有主线分支 {self.cfg.branch}")
        rec = self._pr(op["attempt"])
        self._update_branch(op["attempt"], op["tree"], f"{op['title']}\n\n{op['why']}")
        new = not rec.get("pr")
        rec = self._open_pr(op)
        if not new:
            self.gh.edit_pr(rec["pr"], op["title"], op["body"])
            self.gh.pr_comment(rec["pr"], f"候选版本更新了：{op['why']}")

    def _op_comment(self, op: dict) -> None:
        rec = self._pr(op["attempt"])
        if rec.get("pr"):
            self.gh.pr_comment(rec["pr"], op["body"])

    def _op_install(self, op: dict) -> None:
        rec = self._pr(op["attempt"])
        if not rec.get("pr"):
            return
        pr = self.gh.get_pr(rec["pr"])
        state = pr["state"] if pr else "missing"
        if state == "open":
            head = self._update_branch(op["attempt"], op["tree"], f"{op['subject']}\n\n换上前的最终候选版本。")
            self.gh.merge_pr(rec["pr"], head, op["subject"], op["body"])
            self.live = self._fetch(self.cfg.branch)
        elif state != "merged":  # PR 被人在 GitHub 上关掉了（或删了）：主线分支照样要和运行版本一致
            self._align_kernel()
            self._set_live(op["tree"], f"{op['subject']}\n\n{op['body']}（PR #{rec['pr']} 在 GitHub 上已被关闭，"
                                       "内核直接提交到主线分支。）")
        else:
            self.live = self._fetch(self.cfg.branch)
        self.ledger.setdefault("versions", {})[str(op["version"])] = {"commit": self.live, "pr": rec["pr"]}
        rec["merged"] = True

    def _op_live(self, op: dict) -> None:
        self._align_kernel()
        self._set_live(op["tree"], f"{op['subject']}\n\n{op['body']}这次尝试进队时还没有开始发布，所以没有 PR。")
        self.ledger.setdefault("versions", {})[str(op["version"])] = {"commit": self.live}

    def _op_close(self, op: dict) -> None:
        rec = self._pr(op["attempt"])
        if not rec.get("pr"):
            return
        pr = self.gh.get_pr(rec["pr"])
        if pr and pr["state"] == "open":
            self.gh.close_pr(rec["pr"], f"没有换上，内核关闭这个 PR。原因：{op['reason']}")
        rec["closed"] = True

    def _op_rollback(self, op: dict) -> None:
        self._align_kernel()
        self._set_live(op["tree"], f"退回到第 {op['to']} 版（原来运行第 {op['from']} 版）\n\n"
                                   f"决定方用 `sia rollback {op['to']}` 退回。第 {op['from']} 版仍留在 SIA 的版本库里，"
                                   f"需要时可以用 `sia rollback {op['from']}` 换回去。")
        versions = self.ledger.setdefault("versions", {})
        versions.setdefault(str(op["to"]), {})["rolled_back_to"] = self.live
        old = versions.get(str(op["from"]), {}).get("pr")
        if old:
            self.gh.pr_comment(old, f"这个 PR 换上的第 {op['from']} 版已被退回：运行版本退回到第 {op['to']} 版"
                                    f"（{self.cfg.branch} 上的提交 {self.live[:12]}）。")


# ====================================================================== PR 的标题、正文


def _title(a: dict) -> str:
    title = a.get("pr_title") or (f"#{a['item']['number']} {a['item']['title']}" if a.get("item")
                                  else a["request"])
    return f"第 {a['number']} 次尝试：{brief(title, 100)}"


def _body(k, a: dict) -> str:
    agent = _raw(k).get("agent") or {}
    item = a.get("item")
    lines = [a.get("change_note") or "（没有变更说明）", "", "---", "",
             "- 对应的 issue：" + (f"#{item['number']}" if item else f"没有（`sia run` 的一句话需求：{brief(a['request'], 200)}）"),
             f"- 动手方：{_program(agent, 'implementer')}；把关方：{_program(agent, 'reviewer')}",
             f"- 第 {a['number']} 次尝试（{a['id']}），基于运行版本第 {a.get('first_base', a['base_version'])} 版",
             "- 这个 PR 由 SIA 内核发布，是 SIA 版本库的对外镜像（SIA 自己的版本库是准的）。换上新版本时内核合并它；"
             "没换上就关闭并写明原因。"]
    if a.get("pr_body"):
        lines += ["", "## 动手方写的 PR 说明", "", a["pr_body"]]
    return "\n".join(lines)[:COMMENT_LIMIT]


def _program(agent: dict, role: str) -> str:
    """动手方 / 把关方是哪种程序：按角色单独配置的优先，其次是统一的适配。"""
    own = (agent.get("roles") or {}).get(role) if isinstance(agent.get("roles"), dict) else agent.get(role)
    own = own if isinstance(own, dict) else {}
    kind = own.get("adapter") or agent.get("adapter") or "未知"
    model = own.get("model") or agent.get("model")
    name = PROGRAMS.get(kind, str(kind))
    return f"{name}（{model}）" if model else name


def _review_report(a: dict) -> str:
    """把关方最后一次用 code-review 判定通过时写的结论。"""
    for h in reversed(a.get("history") or []):
        r = h.get("result")
        if h.get("role") == "reviewer" and h.get("skill") == "code-review" and isinstance(r, dict) \
                and r.get("verdict") == "pass":
            report = str(r.get("report") or "").strip()
            return "把关方的结论：通过（code-review）" + (f"\n\n{report}" if report else "")
    return ""


# ====================================================================== 本机的 git 仓库

_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


class _Paths:
    def __init__(self, k) -> None:
        self.root = k.kernel_dir / "state" / "publish"
        self.repo = self.root / "repo.git"
        self.outbox = self.root / "outbox.json"
        self.ledger = self.root / "ledger.json"


def _raw(k) -> dict:
    from kernel import workflow_host
    return workflow_host._raw_config(k)


def _load(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return default


def _save(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    filelock.replace_text(path, json.dumps(data, ensure_ascii=False, indent=1))


@contextmanager
def _try_hold(lock_file: Path):
    """独占 lock_file；别人占着就不等，yield False。"""
    import fcntl
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _git(repo: Path, *args: str, stdin: str | None = None, index: Path | None = None,
         work_tree: Path | None = None) -> str:
    env = {**os.environ, **IDENTITY, "GIT_TERMINAL_PROMPT": "0"}
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    cmd = ["git", "--git-dir", str(repo)] + (["--work-tree", str(work_tree)] if work_tree else []) + list(args)
    try:
        p = subprocess.run(cmd, input=stdin or "", capture_output=True, text=True, env=env,
                           timeout=GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        raise ConfigError(f"git {_verb(args)} 在 {GIT_TIMEOUT_SECONDS} 秒内没有做完（多半是连不上 GitHub）。") from None
    if p.returncode != 0:
        raise ConfigError(f"git {_verb(args)} 没有成功：{p.stderr.strip()[-300:]}")
    return p.stdout


def _verb(args) -> str:
    return next((a for a in args if not a.startswith("-") and not a.startswith("credential.")), "?")


def _init_repo(repo: Path) -> None:
    if not (repo / "HEAD").exists():
        repo.mkdir(parents=True, exist_ok=True)
        _git(repo, "init", "-q", "--bare")


def _snapshot(repo: Path, root: Path, files: list[str]) -> str:
    """把 root 下的 files（相对路径）存成 repo 里的一棵树，返回树的编号。只在本机，不用联网。"""
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        if files:
            _git(repo, "add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul",
                 stdin="\0".join(files), index=index, work_tree=root)
            return _git(repo, "write-tree", index=index).strip()
        return _git(repo, "write-tree", index=index).strip()


def _combine(repo: Path, kernel_tree: str, version_tree: str) -> str:
    """内核树里归内核的条目 + 版本树里不归内核的条目，合成一棵树。"""
    entries = []
    for tree, kernel in ((kernel_tree, True), (version_tree, False)):
        out = _git(repo, "ls-tree", "-r", "-z", "--full-tree", tree)
        for entry in filter(None, out.split("\0")):
            path = entry.split("\t", 1)[1]
            if ownership.is_kernel(path) == kernel:
                entries.append(entry)
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        if entries:
            _git(repo, "update-index", "-z", "--index-info", stdin="\0".join(entries) + "\0", index=index)
        return _git(repo, "write-tree", index=index).strip()


def _version_files(tree: Path) -> list[str]:
    """版本（或候选版本）文件树里要发布的文件：不算 ownership.NOISE，也不算归内核的路径。"""
    return [rel for rel in _walk(tree) if not ownership.is_kernel(rel)]


def _kernel_files() -> list[str]:
    """正在运行的内核这份代码里，内核名单上的文件。是 git 检出就按它记着的文件，免得带上本机的杂物。"""
    root = ownership.KERNEL_SOURCE
    p = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, text=True)
    listed = [f for f in p.stdout.split("\0") if f] if p.returncode == 0 else list(_walk(root))
    return sorted(f for f in listed if ownership.is_kernel(f) and (root / f).is_file()
                  and not _noise(f))


def _walk(root: Path):
    for p in sorted(Path(root).rglob("*")):
        rel = p.relative_to(root).as_posix()
        if (p.is_file() or p.is_symlink()) and not _noise(rel):
            yield rel


def _noise(rel: str) -> bool:
    import fnmatch
    return any(fnmatch.fnmatch(part, pat) for part in rel.split("/") for pat in ownership.NOISE)
