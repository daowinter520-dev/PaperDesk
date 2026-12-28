"""派活时看项目自己的队列（受保护的内核，ADR-0027）：项目仓库的任何毛病都不许拖住 SIA 派活。

看一个项目（补做收尾、取下一张单）要连它的 GitHub，慢起来一次能卡几分钟，所以并行时每个项目另开一个线程去看，
派活循环最多等 WAIT_SECONDS，没看完就先干别的，看完了再用。线程里只取数据，Run 都由派活循环开。
连不上、出了别的错：只停这一个项目，隔一会儿再看；连着坏够 TELL_AFTER_SECONDS 告诉决定方一次，好了再说一次。
现在坏没坏记在那张桌子的 down.json 里，`sia status` 照它写，派活进程重启也不重复说。
"""

from __future__ import annotations

import json
import threading
import time

from kernel import desks, filelock, workflow_host
from kernel.records import brief

WAIT_SECONDS = 2        # 派活循环为项目的队列最多等这么久
RETRY_SECONDS = 30      # 刚坏过的，隔这么久再看
FRESH_SECONDS = 60      # 看到的单只在这段时间里算数，过了重新看
TELL_AFTER_SECONDS = 60  # 坏了这么久还没好才告诉决定方：GitHub 偶尔断一下很常见


# ====================================================================== 坏了没有

def trouble(desk: desks.Desk) -> dict | None:
    """{"since", "why", "told"}：这个项目的队列现在看不了；好着就是 None。"""
    try:
        seen = json.loads(desk.down_file.read_text())
    except (OSError, ValueError):
        return None
    return seen if isinstance(seen, dict) and isinstance(seen.get("since"), (int, float)) else None


def trouble_text(desk: desks.Desk) -> str:
    """`sia status` 里的一句。"""
    seen = trouble(desk)
    if seen is None:
        return ""
    at = time.strftime("%m-%d %H:%M", time.localtime(seen["since"]))
    return f"{desk.name} 的队列从 {at} 起看不了（{desk.repo}），它的单先不派，SIA 会自己再试：{seen.get('why')}"


def _bad(desk: desks.Desk, e: Exception) -> None:
    k, why = desk.k, brief(str(e) or type(e).__name__, 300)
    seen = trouble(desk)
    if seen is None:
        seen = {"since": time.time(), "told": False}
        k.record.event("github_unavailable", None, project=desk.name, error=why)
    seen["why"] = why
    if not seen.get("told") and time.time() - seen["since"] >= TELL_AFTER_SECONDS:
        seen["told"] = True
        workflow_host.decision_maker(k).report(
            f"{desk.name} 的队列看不了了（{desk.repo}）：它的单先不派，SIA 和别的项目照常，SIA 会一直自己再试。原因：{why}")
    desk.down_file.parent.mkdir(parents=True, exist_ok=True)
    filelock.replace_text(desk.down_file, json.dumps(seen, ensure_ascii=False))


def _good(desk: desks.Desk) -> None:
    seen = trouble(desk)
    if seen is None:
        return
    desk.down_file.unlink(missing_ok=True)
    desk.k.record.event("project_queue_back", None, project=desk.name)
    if seen.get("told"):
        workflow_host.decision_maker(desk.k).report(f"{desk.name} 的队列又看得了（{desk.repo}），它的单接着派。")


def look(desk: desks.Desk, taken=(), want: bool = True) -> tuple[dict | None, bool]:
    """看一个项目：补做收尾，want 时再取下一张可做的单。返回（单, 看成了没有），什么错都不往外抛。"""
    try:
        workflow_host.catch_up(desk)
        if not want:
            return None, True
        item = workflow_host.take_next(desk, taken)
        _good(desk)
        return item, True
    except Exception as e:  # noqa: BLE001 —— 项目那边的任何毛病都不许影响 SIA 派活
        try:
            _bad(desk, e)
        except Exception:  # noqa: BLE001 —— 连记都记不下（盘满）：照样不许影响
            pass
        return None, False


# ====================================================================== 派活循环用的

class _Look:
    def __init__(self, desk: desks.Desk, taken: set[int], want: bool) -> None:
        self.desk, self.item, self.ok = desk, None, False
        self.thread = threading.Thread(target=self._run, args=(set(taken), want), daemon=True)
        self.thread.start()

    def _run(self, taken: set[int], want: bool) -> None:
        self.item, self.ok = look(self.desk, taken, want)


class Queues:
    """派活进程手里的全部项目队列。"""

    def __init__(self, k) -> None:
        self.k = k
        self.desks: dict[str, desks.Desk] = {}
        self._looking: dict[str, _Look] = {}
        self._found: dict[str, tuple[float, dict]] = {}
        self._after: dict[str, float] = {}  # 刚坏过的：到这个时刻才再看

    def refresh(self) -> None:
        """照现在的登记来；登记没变的桌子接着用。"""
        here, had = desks.own_queues(self.k), self.desks
        self.desks = {d.name: had[d.name] if d.name in had and had[d.name].repo == d.repo
                      else desks.for_dispatch(self.k, d.name, d.repo) for d in here}

    @property
    def pending(self) -> bool:
        """还有没看完的，或看完了派活循环还没拿的。"""
        return bool(self._looking)

    def collect(self) -> bool:
        """收下看完了的。返回有没有新看到的单。"""
        new = False
        for name, x in list(self._looking.items()):
            if x.thread.is_alive():
                continue
            del self._looking[name]
            if self.desks.get(name) is not x.desk:
                continue  # 看的这会儿登记改了：不算
            if not x.ok:
                self._after[name] = time.monotonic() + RETRY_SECONDS
            if x.item is not None:
                self._found[name] = (time.monotonic(), x.item)
                new = True
        return new

    def _start(self, desk: desks.Desk, taken: set[int], want: bool) -> bool:
        if desk.name in self._looking or time.monotonic() < self._after.get(desk.name, 0):
            return False
        self._looking[desk.name] = _Look(desk, taken, want)
        return True

    def next(self, doing: list[dict], seated=None) -> dict | None:
        """项目的下一张单，按项目名字的先后。doing：还没结束的 Run；seated(项目名)：它现在有没有空席位。"""
        mine = [d for d in self.desks.values() if seated is None or seated(d.name)]
        deadline = time.monotonic() + WAIT_SECONDS
        for x in [self._looking[d.name] for d in mine
                  if not self._fresh(d) and self._start(d, desks.on(d, doing), True)]:
            x.thread.join(max(0.0, deadline - time.monotonic()))
        self.collect()
        for d in mine:
            item = self._found.pop(d.name)[1] if self._fresh(d) else None
            if item is not None and self._still(d, item, doing):
                return item
        return None

    def _fresh(self, desk: desks.Desk) -> bool:
        return time.monotonic() - self._found.get(desk.name, (-1e9, None))[0] < FRESH_SECONDS

    def _still(self, desk: desks.Desk, item: dict, doing: list[dict]) -> bool:
        """看完到现在这一会儿里有没有变：有人在做了、批准撤了、重新锁定过、登记改到别的仓库了。"""
        if item["number"] in desks.on(desk, doing) or item["repo"] != desk.repo:
            return False
        try:
            rec = desk.items.get(item["number"])
        except (OSError, ValueError) as e:
            _bad(desk, e)
            return False
        lock = rec.get("lock") or {}
        return bool(rec.get("approved")) and (lock.get("title"), lock.get("body")) == (item["title"], item["body"])

    def chores(self) -> None:
        """有收尾没补成的，在后台补。"""
        for d in self.desks.values():
            if workflow_host.todo_list(d):
                self._start(d, set(), False)
