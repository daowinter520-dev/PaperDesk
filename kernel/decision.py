"""与决定方之间的通道（受保护的内核，规格 #1"内核包括……与决定方之间的通道"）。

内核经这里把实例的问题转给决定方、请决定方批准规格与任务单、向决定方报告。决定方的
输入只从 SIA 写不到的位置进入（内核存储或内核配置）。

两种实现，在内核配置里选：
- {"kind": "cli"}：真实决定方，经命令行。要问或要批准时，内核把事项用大白话记进
  待办（kernel/channel/inbox.json），抛出 Waiting；总控把这次尝试停在"等决定方"，进程退出，
  不计时长、不花钱。决定方用 `sia inbox` 看待办，用 `sia answer`、`sia accept`、`sia reject` 逐项
  答复，再用 `sia resume` 让尝试接着做：内核在同一处重新问，这次拿到答复，回答交回同一会话。
- {"kind": "fake", ...}：假决定方，按内核配置里写好的剧本立即回答和批准，不需要人；测试与演练用。
    "decision_maker": {"kind": "fake",
                       "answers": ["第 1 个问题的回答", ...],   # 用完后用 default_answer
                       "default_answer": "...",
                       "approvals": [true, false, {"approve": false, "note": "..."}, ...]}  # 用完后都批准

每次问和批准都带一个 key（由调用方按尝试和步骤给出，续做时不变），同一个 key 只记一项待办。
所有往来都写进 kernel/channel/decision-log.jsonl（内核存储），报告追加到 kernel/channel/reports.md。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from kernel import filelock

from kernel.limits import ConfigError
from kernel.records import brief, now

DEFAULT_ANSWER = "按你的判断，选最简单、最容易退回的做法。"
REPLY_KINDS = {"answer": "question", "accept": "approval", "reject": "approval"}


class Waiting(Exception):
    """要等决定方答复；str() 是给人看的大白话说明。"""


class _Channel:
    def __init__(self, kernel_dir: Path) -> None:
        self.channel = kernel_dir / "channel"

    def _log(self, **entry) -> None:
        self.channel.mkdir(parents=True, exist_ok=True)
        with open(self.channel / "decision-log.jsonl", "a") as f:
            f.write(json.dumps({"time": now(), **entry}, ensure_ascii=False) + "\n")

    def report(self, text: str) -> None:
        self.channel.mkdir(parents=True, exist_ok=True)
        with open(self.channel / "reports.md", "a") as f:
            f.write(f"\n## {now()}\n\n{text}\n")
        self._log(kind="report", text=text)


class FakeDecisionMaker(_Channel):
    def __init__(self, spec: dict, kernel_dir: Path) -> None:
        super().__init__(kernel_dir)
        self.spec = spec
        self.state = kernel_dir / "state" / "fake-decision.json"

    def _next(self, key: str):
        used = json.loads(self.state.read_text()) if self.state.exists() else {}
        i = used.get(key, 0)
        script = self.spec.get(key) or []
        used[key] = i + 1
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps(used))
        return script[i] if i < len(script) else None

    def ask(self, question: str, context: str, key: str, **_) -> str:
        answer = self._next("answers")
        if answer is None:
            answer = self.spec.get("default_answer", DEFAULT_ANSWER)
        self._log(kind="question", context=context, question=question, answer=answer)
        return str(answer)

    def approve(self, what: str, content: str, key: str, **_) -> tuple[bool, str]:
        verdict = self._next("approvals")
        if isinstance(verdict, dict):
            ok, note = bool(verdict.get("approve")), str(verdict.get("note", ""))
        else:
            ok, note = (True if verdict is None else bool(verdict)), ""
        self._log(kind="approval", what=what, content=content, approved=ok, note=note)
        return ok, note

    def decided_by(self, key: str) -> str | None:
        return None  # 假决定方按剧本答，不留痕

    def open_items(self, attempt: str | None = None) -> list[dict]:
        return []

    def withdraw(self, attempt: str) -> None:
        pass  # 假决定方当场作答，没有待办可撤

    def inbox_text(self) -> str:
        return "现在用的是假决定方（内核配置 \"decision_maker\": {\"kind\": \"fake\"}），它当场作答，没有待办。"

    def reply(self, number: int, kind: str, text: str) -> str:
        raise ConfigError("现在用的是假决定方，它当场作答，没有可以回答的待办。")


class CommandLineDecisionMaker(_Channel):
    """真实决定方：待办存在 kernel/channel/inbox.json（只有内核写），决定方经 `sia` 命令答复。"""

    def __init__(self, kernel_dir: Path) -> None:
        super().__init__(kernel_dir)
        self.file = self.channel / "inbox.json"
        self.lock_file = self.channel / "inbox.lock"

    def _load(self) -> dict:
        return json.loads(self.file.read_text()) if self.file.exists() else {"next": 1, "items": []}

    def _write(self, data: dict) -> None:
        self.channel.mkdir(parents=True, exist_ok=True)
        filelock.replace_text(self.file, json.dumps(data, ensure_ascii=False, indent=1))

    def _settled(self, key: str, kind: str, fields: dict) -> dict | None:
        """key 对应的待办已经答复就返回它；还没有就记一项（已有就不重复记），然后抛 Waiting。"""
        with filelock.hold(self.lock_file):  # 几次尝试同时提问、决定方同时答复
            return self._settled_locked(key, kind, fields)

    def _settled_locked(self, key: str, kind: str, fields: dict) -> dict | None:
        data = self._load()
        item = next((i for i in data["items"] if i["key"] == key), None)
        if item and item["status"] == "answered":
            return item
        if item is None:
            item = {"number": data["next"], "key": key, "kind": kind, "status": "open", "asked_at": now(),
                    **fields}
            data["next"] += 1
            data["items"].append(item)
            self._write(data)
            self._log(kind=f"{kind}_waiting", number=item["number"], **fields)
        verb = "回答" if kind == "question" else "批准"
        raise Waiting(f"SIA 在等决定方{verb}第 {item['number']} 项：{brief(_headline(item), 120)}")

    def ask(self, question: str, context: str, key: str, **_) -> str:
        item = self._settled(key, "question", {"question": question, "context": context,
                                                "attempt": key.split(":")[0]})
        return item["answer"]

    def approve(self, what: str, content: str, key: str, issue: int | None = None, **_) -> tuple[bool, str]:
        item = self._settled(key, "approval", {"what": what, "content": content, "attempt": key.split(":")[0],
                                               "issue": issue})
        return bool(item["approved"]), item.get("note", "")

    def decided_by(self, key: str) -> str | None:
        """这件事是决定方在待办里答的："human"；还没答：None。"""
        item = next((i for i in self._load()["items"] if i["key"] == key), None)
        return "human" if item and item["status"] == "answered" else None

    def open_items(self, attempt: str | None = None) -> list[dict]:
        return [i for i in self._load()["items"]
                if i["status"] == "open" and (attempt is None or i.get("attempt") == attempt)]

    def withdraw(self, attempt: str) -> None:
        """尝试被放弃：它还没答复的待办撤下，不再显示、也不能再答。"""
        with filelock.hold(self.lock_file):
            self._withdraw(attempt)

    def _withdraw(self, attempt: str) -> None:
        data = self._load()
        gone = [i for i in data["items"] if i["status"] == "open" and i.get("attempt") == attempt]
        if not gone:
            return
        for i in gone:
            i.update(status="withdrawn", withdrawn_at=now())
        self._write(data)
        self._log(kind="withdrawn", attempt=attempt, numbers=[i["number"] for i in gone])

    def inbox_text(self) -> str:
        items = self.open_items()
        if not items:
            return "没有等你回答或批准的事。"
        lines = [f"有 {len(items)} 项等你处理：", ""]
        for i in items:
            if i["kind"] == "question":
                lines += [f"【第 {i['number']} 项】问题（{i.get('context', '')}；尝试 {i.get('attempt')}）",
                          i["question"], f"回答：sia answer {i['number']} \"你的回答\"", ""]
            else:
                lines += [f"【第 {i['number']} 项】请批准：{i['what']}（尝试 {i.get('attempt')}）",
                          i["content"],
                          f"批准：sia accept {i['number']} [\"说明\"]；不批准：sia reject {i['number']} \"原因\"", ""]
        return "\n".join(lines).rstrip()

    def reply(self, number: int, kind: str, text: str) -> str:
        """决定方的答复。kind：answer（回答问题）、accept / reject（批准 / 不批准）。"""
        if kind not in REPLY_KINDS:
            raise ConfigError(f"不认识的答复：{kind!r}")
        text = (text or "").strip()
        if kind in ("answer", "reject") and not text:
            raise ConfigError("没有记下：回答和不批准都要写上内容（不批准时写原因，SIA 会照着改）。")
        with filelock.hold(self.lock_file):
            return self._reply(number, kind, text)

    def _reply(self, number: int, kind: str, text: str) -> str:
        data = self._load()
        item = next((i for i in data["items"] if i["number"] == number), None)
        if item is None or item["status"] != "open":
            raise ConfigError(f"没有记下：没有等你处理的第 {number} 项（`sia inbox` 查看待办）。")
        if item["kind"] != REPLY_KINDS[kind]:
            right = "sia answer" if item["kind"] == "question" else "sia accept 或 sia reject"
            raise ConfigError(f"没有记下：第 {number} 项是{'问题' if item['kind'] == 'question' else '批准请求'}，"
                              f"请用 {right}。")
        item.update(status="answered", answered_at=now())
        if kind == "answer":
            item["answer"] = text
        else:
            item.update(approved=kind == "accept", note=text)
        self._write(data)
        self._log(kind=f"{item['kind']}_answered", number=number, reply=kind, text=text)
        if kind == "answer":
            return f"第 {number} 项已回答。"
        return f"第 {number} 项已{'批准' if kind == 'accept' else '不批准'}。"


def _headline(item: dict) -> str:
    return item.get("question") or f"{item.get('what')}：{item.get('content', '')}"


DecisionMaker = FakeDecisionMaker | CommandLineDecisionMaker


def from_config(raw: dict, kernel_dir: Path) -> DecisionMaker:
    spec = raw.get("decision_maker") if isinstance(raw, dict) else None
    kind = spec.get("kind") if isinstance(spec, dict) else None
    if kind == "cli":
        from kernel import triage
        if any(m not in triage.MODES for m in triage.modes(spec).values()):
            raise ConfigError(f"内核配置 decision_maker.triage 写的是 {spec.get('triage')!r}。"
                              "按两类事各写一档：{\"labels\": 档, \"questions\": 档}（labels 是批不批后续单，questions 是 "
                              "Run 中途提问；外部项目的后续单另写 \"projects\": 档，不写就是 off）；档只能是 \"off\"（不用分诊 Agent）、\"shadow\"（只给建议，由你拍板）或 "
                              "\"on\"（它的决定直接生效，上交类除外）。")
        return CommandLineDecisionMaker(kernel_dir)
    if kind == "fake":
        return FakeDecisionMaker(spec, kernel_dir)
    raise ConfigError("内核配置里没有可用的决定方通道：请写 \"decision_maker\": {\"kind\": \"cli\"}"
                      "（真实决定方，经 `sia inbox` 等命令答复），测试时可用 {\"kind\": \"fake\", ...}。")
