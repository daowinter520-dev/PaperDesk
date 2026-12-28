"""一张桌子：一个工作项队列要用的东西绑在一起——GitHub 通道、批准与锁定的记录、待补做清单（ADR-0027）。

工作项在各处只是一个数字；有了第二个仓库，同一个数字就是两张单。所以凡是按编号认单的代码都先拿到桌子，
再从桌子上取通道和记录，不各拿各的：拿一个仓库的编号去动另一个仓库的单，写法上就做不到。
kernel/ 里别处不许绕过桌子（tests/test_desks.py 守着）。

SIA 有一张；登记的项目里写了 "queue": "own" 的各有一张，单提在项目自己的仓库。

没有例外的一条：**旧 Kernel 会当成 SIA 编号去读的地方，永远不放项目的编号。** 所以项目的单：
- 记在 state/projects/<名字>/queue/<所有者>/<仓库>/ 下面，不进 state/items.json；路径里带着仓库，
  登记改指到另一个仓库，原来那边的批准和待补做就都不算数（否则 #3 会变成另一张单）；
- Run 状态里写在 order，item 是 null（旧代码对没有 item 的 Run 一律不碰任何单）；
- 交付记录里写 ref: "console#3"，不写 issue: 3（ref()、tag()）。
"""

from __future__ import annotations

import re
import time
from functools import cached_property
from pathlib import Path

from kernel.limits import ConfigError

SIA = "sia"
PRIVATE_FOR_SECONDS = 60  # 项目仓库"是私有的"这个答案最多用多久
_TAGGED = {"issue": "ref", "parent": "parent_ref", "into": "into_ref", "issues": "refs"}
_private: dict[tuple[str, str], tuple[float, str]] = {}


def queue_dir(k, name: str) -> Path:
    """项目自己队列的记录放在哪（下面再分仓库）。"""
    return k.kernel_dir / "state" / "projects" / name / "queue"


class NotPrivate(ConfigError):
    """项目仓库现在是公开的、或者查不出来：内核不往它的单上写东西。"""


class Desk:
    """gh 第一次用到时才建，建不出来就抛 ConfigError；建成以后这张桌子一直用同一个。
    通道和记录都由桌子自己建，不收外面给的：要用哪个仓库，就拿那一张桌子。"""

    def __init__(self, k, *, name: str = SIA, repo: str = "", retry: bool = True) -> None:
        self.k, self.name, self.repo, self.retry = k, name, repo, retry

    @property
    def is_sia(self) -> bool:
        return self.name == SIA

    @cached_property
    def gh(self):
        from kernel import projects, workflow_host  # 避免循环导入
        if self.is_sia:
            return workflow_host.channel(self.k)
        gh = projects.channel(self.k, projects.Project(self.name, self.repo, "main", ()))
        return _PrivateOnly(gh if self.retry else getattr(gh, "inner", gh), self)

    @property
    def _dir(self) -> Path:
        state = self.k.kernel_dir / "state"
        return state if self.is_sia else queue_dir(self.k, self.name) / self.repo.lower()

    @cached_property
    def items(self):
        from kernel import workflow_host
        return workflow_host.Items(self.k.kernel_dir, None if self.is_sia else self._dir)

    @property
    def todo_file(self) -> Path:
        return self._dir / "github-todo.json"

    @property
    def down_file(self) -> Path:
        """项目的队列现在看不了，记在这里（kernel/project_queues.py）。"""
        return self._dir / "down.json"

    # ---- 编号怎么写

    def ref(self, n: int) -> dict:
        """写进记录的编号：SIA 的 {"issue": n}，项目的 {"ref": "console#n"}。"""
        return {"issue": n} if self.is_sia else {"ref": f"{self.name}#{n}"}

    def number(self, record: dict) -> int:
        """ref() 写下的，读回编号。"""
        return record["issue"] if self.is_sia else int(record["ref"].rsplit("#", 1)[1])

    def issue(self, n: int) -> int | None:
        """只认 SIA 编号的地方用：项目的单是 None。"""
        return n if self.is_sia else None

    def show(self, n) -> str:
        """给人看的编号。"""
        return f"#{n}" if self.is_sia else f"{self.name}#{n}"

    def project_of(self, labels) -> str | None:
        """这张桌子上的单属于哪个项目：SIA 的看标签，项目的就是它自己。"""
        from kernel import projects
        return projects.label_of(labels) if self.is_sia else self.name

    # ---- 项目仓库必须是私有的

    def why_not_writable(self) -> str:
        """现在不能往这个仓库的单上写东西的原因；能写是空串。"""
        if self.is_sia:
            return ""
        key = (str(self.k.kernel_dir), self.repo)
        at, why = _private.get(key, (0.0, ""))
        if at and time.monotonic() - at < PRIVATE_FOR_SECONDS:
            return why
        try:
            private = self.gh.visibility()["private"]
            why = "" if private else f"{self.repo} 是公开仓库：内核写的理由、答复等于对外发布，所以不往它的单上写"
        except (ConfigError, KeyError, ValueError) as e:
            return f"查不出 {self.repo} 是不是私有仓库（{str(e)[:150]}），先不往它的单上写"  # 不记下：下次再查
        _private[key] = (time.monotonic(), why)
        return why


class _PrivateOnly:
    """项目仓库的通道：往单上写之前先确认仓库是私有的。"""

    WRITES = ("create_issue", "edit_body", "add_label", "remove_label", "comment", "close")

    def __init__(self, inner, desk: Desk) -> None:
        self.inner, self.desk = inner, desk

    def __getattr__(self, name):
        attr = getattr(self.inner, name)
        if name not in self.WRITES:
            return attr

        def write(*args, **kwargs):
            why = self.desk.why_not_writable()
            if why:
                raise NotPrivate(why + "。")
            return attr(*args, **kwargs)
        return write


# ====================================================================== 拿桌子

def sia(k) -> Desk:
    """SIA 自己的桌子。"""
    return Desk(k)


def own_queues(k) -> list[Desk]:
    """有自己队列的项目（"queue": "own"），按名字。登记写错了就一张也没有。"""
    from kernel import projects
    return [Desk(k, name=p.name, repo=p.repo) for _, p in sorted(projects.registered(k).items()) if p.own_queue]


def every(k) -> list[Desk]:
    """全部桌子：SIA 在前，项目按名字。"""
    return [sia(k), *own_queues(k)]


def for_dispatch(k, name: str, repo: str) -> Desk:
    """派活进程看单用：连不上不反复重试，免得一个项目仓库拖住整个派活（过一会儿会再看）。"""
    return Desk(k, name=name, repo=repo, retry=False)


def of_run(k, a: dict) -> Desk:
    """这次 Run 的工作项在哪张桌子上。按开工时记下的，之后改配置、删登记都不影响它收尾。"""
    order = a.get("order")
    return Desk(k, name=order["desk"], repo=order["repo"]) if order else sia(k)


TARGET = re.compile(r"(?:([a-z0-9][a-z0-9-]{0,39})[#:]|#)?([1-9][0-9]*)")


def parse(text: str) -> tuple[str, int]:
    """决定方写的编号：541 是 SIA 的，console#3（或 console:3）是项目的。没写队列名的永远是 SIA 的，不猜。"""
    m = TARGET.fullmatch(str(text))
    if not m:
        raise ValueError(text)
    return m.group(1) or SIA, int(m.group(2))


def named(k, name: str) -> Desk:
    if name == SIA:
        return sia(k)
    desk = next((d for d in own_queues(k) if d.name == name), None)
    if desk is None:
        raise ConfigError(f"没有叫 {name} 的队列：要先登记这个项目（`sia project add`），再用 `sia project queue {name} own` 打开。")
    return desk


# ====================================================================== 一次 Run 做的是哪张单

def order_of(a: dict) -> dict | None:
    """这次 Run 做的工作项（SIA 的在 item，项目自己队列的在 order）；没有是 None。"""
    return a.get("order") or a.get("item")


def where(a: dict) -> tuple[str, int] | None:
    """这次 Run 做的工作项：（桌子的名字, 编号）。两次 Run 做的是不是同一张，比这个，不比编号。"""
    if a.get("order"):
        return a["order"]["desk"], a["order"]["number"]
    return (SIA, a["item"]["number"]) if a.get("item") else None


def show(a: dict) -> str:
    """给人看：这次 Run 做的是哪张单；没有是空串。"""
    at = where(a)
    return Desk(None, name=at[0]).show(at[1]) if at else ""


def on(desk: Desk, attempts) -> set[int]:
    """这些 Run 里，做这张桌子上的单的：各自的编号。"""
    return {at[1] for at in map(where, attempts) if at and at[0] == desk.name}


OLD_KERNEL = "这次 Run 的单在 {} 仓库，要用 ADR-0027 之后的 Kernel 接着做"


def old_kernel_mark(a: dict) -> str:
    """写在 Run 的 project_refused 里：旧 Kernel 看到它就不接着做（它认不得 order，会当成没有工作项）。新的认得，不当拒绝。"""
    return OLD_KERNEL.format(a["order"]["desk"])


def tag(a: dict, data):
    """要存进 Run 状态、交付记录的一份数据：项目 Run 的编号换成 ref 的写法。SIA 的原样。"""
    if not a.get("order") or not isinstance(data, dict):
        return data
    name, out = a["order"]["desk"], {}
    for key, v in data.items():
        if key == "issues" and isinstance(v, dict):
            out["refs"] = {x: f"{name}#{n}" for x, n in v.items()}
        elif key in _TAGGED and isinstance(v, int):
            out[_TAGGED[key]] = f"{name}#{v}"
        else:
            out[key] = v
    return out


def untag(a: dict, data):
    """tag 的反面：交给编排方案、或拿回来重做时，编号又是数字。"""
    if not a.get("order") or not isinstance(data, dict):
        return data
    back, out = {v: key for key, v in _TAGGED.items()}, {}
    for key, v in data.items():
        if key == "refs" and isinstance(v, dict):
            out["issues"] = {x: int(str(n).rsplit("#", 1)[1]) for x, n in v.items()}
        elif key in back:
            out[back[key]] = int(str(v).rsplit("#", 1)[1])
        else:
            out[key] = v
    return out
