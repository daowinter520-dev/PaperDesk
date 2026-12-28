"""编排方案：把两个 Claude Code 实例当作可信的同事（任务单 #14；ADR-0008；用户本人的方向：
"编排不要太死板，就是把claude当作人来的这种信任"）。属于 SIA 可改部分。

这里不规定先用哪个技能、后用哪个，也不替实例判断任务大小。给实例的是角色说明（ROLE_BRIEF）：
角色、目标、可用的技能、"已有项目"那张指引、能找谁问、什么时候交给把关方。由实例自己决定怎么做。

编排方案只做三件实例自己做不了的事：
1. 替人按按钮：标有"只允许人手动调用"的技能，模型自己调用不了（ADR-0008 实测），只能由 SIA 在
   提示词开头写斜杠命令发起。所以实例每轮结束时在 .sia/result.json 里写一个请求，例如
   {"skill": "to-spec", "args": "..."}，编排方案把 `/mattpocock-skills:to-spec ...` 送进同一会话。
2. 把请求转成内核操作：提交规格或任务单给决定方批准、修改已锁定的任务单、开 PR、交把关方审查、
   提新 issue、给分诊建议。
3. 在两个实例之间传话：动手方说"可以审了"，就请把关方在审查副本上审；审查不通过，把结论原文
   交回动手方。

底线由内核守，不在这里（kernel/workflow_host.py 和 kernel/supervisor.py）：资源上限和叫停；
实现区有改动时，必须经把关方在审查副本上审查通过才能算完成；把关方写不了实现区；要问人走
提问通道；锁定的任务单改动要附理由并经决定方重新批准；标 ready-for-agent 要决定方批准；全程留记录。
"""

from __future__ import annotations

import json

from sia import domain

PLUGIN = "mattpocock-skills"
IMPLEMENTER, REVIEWER = "implementer", "reviewer"

# ADR-0008 的分工表：哪一方可以请求按哪个技能的按钮。内核（kernel/workflow_host.SKILL_ROLES）也有一份
# 并强制执行；这里的一份用来写角色说明、在请求不合分工时先告诉实例，不必等内核拒绝。
SKILL_ROLES = {
    "grill-with-docs": IMPLEMENTER,
    "to-spec": IMPLEMENTER,
    "to-tickets": IMPLEMENTER,
    "implement": IMPLEMENTER,
    "tdd": IMPLEMENTER,
    "diagnosing-bugs": IMPLEMENTER,
    "pr": IMPLEMENTER,
    "code-review": REVIEWER,
    "triage": REVIEWER,
    "retro": REVIEWER,
}

MAX_RETURNS = 2      # 审查不通过时最多退回动手方修复几次
MAX_IDLE_TURNS = 2   # 实例连续几轮没说下一步就收尾，免得空转烧钱
REVIEW_COPY = "copy"

PROTOCOL = """\
每一轮结束时，在 .sia/result.json 里写下你要的下一件事（一个 JSON 对象）。可以写：
- {"skill": "技能名", "args": "..."}：请 SIA 用斜杠命令替你启动一个技能，在同一会话里接着做；
- {"handoff": "review"}：实现区可以审了，交给把关方；
- {"submit_spec": {"title": "...", "body": "..."}}：规格交决定方批准（批准后锁定）；
- {"submit_tickets": {"parent": 规格编号, "tickets": [{"key", "title", "body", "blocked_by": [前面的 key]}]}}：
  任务单交决定方批准（批准后锁定，之后由 SIA 按依赖关系一张张交给你）；
- {"amend": {"body": "...", "reason": "..."}}：修改当前已锁定的任务单（必须写理由，决定方要重新批准）；
- {"open_pr": {"title": "...", "body": "..."}}：开 PR；
- {"done": "一段话的结论"} 或 {"give_up": "原因"}：这一项到此为止。
要问决定方时，把问题写进 .sia/question.md 然后结束本轮，回答会在同一会话里交回给你；只问"要什么"和"取舍"，
技术事实自己查。"""

ROLE_BRIEF = {
    IMPLEMENTER: f"""\
你是 SIA 的动手方，SIA 正在改进它自己的仓库（实现区就是这份仓库，git 已经建好，起点提交叫"基线"）。
把下面这项工作做成。怎么做由你判断：任务算大算小、要不要先问清楚、用哪些技能、按什么顺序。
你可以请求的技能：{", ".join(s for s, r in SKILL_ROLES.items() if r == IMPLEMENTER)}。
mattpocock-skills 的"已有项目"指引供参考：新功能先 grill-with-docs，小的直接 implement，大的 to-spec →
to-tickets → implement；明确的小改动 tdd；疑难故障 diagnosing-bugs；PR 描述用 pr。
几件事互不相干时，你可以用 Agent 工具派出子智能体分头做，最后合成实现区里的同一份改动，
再统一交给把关方；分不分、分几路，由你判断。
你的计划、笔记和自我说明只写在 .sia/ 目录里，不要写进仓库文件。改动要提交到实现区的 git。
实现区有改动时，只有把关方审查通过才算完成：做好了就交给把关方；审查不通过，你会收到结论原文。
{PROTOCOL}""",
    REVIEWER: f"""\
你是 SIA 的把关方。你的任务是找出不该通过的理由。你不修改实现，也看不到动手方的说明。
可以请求的技能：{", ".join(s for s, r in SKILL_ROLES.items() if r == REVIEWER)}。""",
}


def slash(skill: str, text: str) -> str:
    return f"/{PLUGIN}:{skill} {text}".rstrip()


def _next(role: str, step: str, prompt: str, cont: bool) -> dict:
    return {"next": {"role": role, "step": step, "prompt": prompt, "continue": cont}}


def _kernel(op: str, step: str, **fields) -> dict:
    return {"kernel": {"op": op, "step": step, **fields}}


def _done(ok: bool, summary: str) -> dict:
    return {"done": {"ok": ok, "summary": summary}}


def _work(request: str, item: dict | None) -> str:
    if item:
        return domain.brief(f"工作项 #{item['number']}《{item['title']}》（已经决定方批准并锁定）\n{item['body']}")
    return domain.brief(request)


def _review_prompt(item: dict | None, work: str) -> str:
    # 同一项工作每一轮审查的提示词完全相同：不提第几轮、第几次尝试，也不带动手方的任何说明。
    criteria = (f"工作项 #{item['number']} 的锁定内容（Spec 轴对照其中的验收条件）：\n{item['body']}"
                if item else f"需求：\n{work}")
    return slash("code-review",
                 f"审查 {REVIEW_COPY}/ 目录里的仓库：从提交\"基线\"到 HEAD 的改动。\n{criteria}\n"
                 f"{ROLE_BRIEF[REVIEWER]}\n把结论写进 .sia/result.json："
                 "{\"verdict\": \"pass\" 或 \"fail\", \"report\": \"审查结论全文\"}。"
                 "判定通过时，在把关区根目录写 change-note.md：给决定方看的大白话变更说明"
                 "（改了什么、为什么改、证据是什么）；没有它，内核不会换上新版本。")


WRAPUP = """\
判定已经做出：{verdict}。这一项到此收尾。是否复盘、要不要把改进提成新 issue、怎么分诊，由你判断。
每轮在 .sia/result.json 写一个请求：{{"skill": "retro" 或 "triage", "args": "..."}}、
{{"file_issue": {{"title": "...", "body": "..."}}}}、{{"suggest_label": {{"issue": 编号, "label": "...", "note": "..."}}}}；
没有要做的了就写 {{"done": true}}。分诊只给建议；标成 ready-for-agent 要决定方批准。"""


def decide(msg: dict) -> dict:
    item, request = msg.get("item"), msg.get("request", "")
    # 以提问结束的那一轮不算；回答交回后同一会话的那一轮才算。
    h = [e for e in (msg.get("history") or []) if "question" not in e]
    work = _work(request, item)
    if not h:
        return _next(IMPLEMENTER, "work", f"{ROLE_BRIEF[IMPLEMENTER]}\n\n要做的工作：\n{work}", False)
    last = h[-1]
    if not last.get("ok") and not last.get("kernel"):
        return _done(False, f"\"{last.get('step')}\"这一步没有完成：{last.get('output', '')}")
    # 内核没有照办的请求（例如修改锁定内容没写理由、决定方没批准）交回给提出的一方，由它决定怎么办。
    wrapping = _wrapup(h)
    if last.get("kernel"):
        if last["kernel"] == "review_copy":
            return _next(REVIEWER, "review", _review_prompt(item, work), False)
        role = REVIEWER if wrapping else IMPLEMENTER
        return _next(role, "work", f"内核的答复：{last.get('output', '')}\n"
                                   f"{json.dumps(last.get('data') or {}, ensure_ascii=False)}", True)
    r = last.get("result") if isinstance(last.get("result"), dict) else {}
    if wrapping:
        return _reviewer_wrapup(h, r, wrapping)
    if last.get("role") == REVIEWER:
        return _verdict(h, r, item, work)
    return _implementer(h, r, item)


def _wrapup(h: list[dict]) -> str:
    """进入收尾阶段后返回判定（"ok"/"fail"），否则返回空串。"""
    for e in h:
        if e.get("step", "").startswith("wrapup:"):
            return e["step"].split(":", 1)[1]
    return ""


def _skill_request(role: str, r: dict) -> dict | None:
    skill = r.get("skill")
    if not isinstance(skill, str):
        return None
    if SKILL_ROLES.get(skill) != role:
        owner = {IMPLEMENTER: "动手方", REVIEWER: "把关方"}.get(SKILL_ROLES.get(skill), "")
        why = f"技能 {skill} 归{owner}，不由你启动。" if owner else f"没有 {skill} 这个技能。"
        return _next(role, "work", f"SIA 没有启动它：{why}请换一个请求。", True)
    args = r.get("args") if isinstance(r.get("args"), str) else ""
    return _next(role, f"skill:{skill}", slash(skill, args), True)


def _implementer(h: list[dict], r: dict, item: dict | None) -> dict:
    req = _skill_request(IMPLEMENTER, r)
    if req:
        return req
    if isinstance(r.get("submit_spec"), dict):
        return _kernel("submit_spec", "submit-spec", spec=r["submit_spec"])
    if isinstance(r.get("submit_tickets"), dict):
        t = r["submit_tickets"]
        return _kernel("submit_tickets", "submit-tickets", parent=t.get("parent"), tickets=t.get("tickets"))
    if isinstance(r.get("amend"), dict) and item:
        return _kernel("amend", "amend", issue=item["number"], body=r["amend"].get("body"),
                       reason=r["amend"].get("reason"))
    if isinstance(r.get("open_pr"), dict):
        return _kernel("open_pr", "open-pr", title=r["open_pr"].get("title"), body=r["open_pr"].get("body"))
    if r.get("handoff") == "review":
        return _kernel("review_copy", "review-copy")
    if "done" in r or "give_up" in r:
        ok = "done" in r
        summary = str(r.get("done") if ok else r.get("give_up"))
        if any(e.get("role") == REVIEWER for e in h):
            return _next(REVIEWER, "wrapup:" + ("ok" if ok else "fail"),
                         WRAPUP.format(verdict="通过，动手方已收尾" if ok else "动手方放弃了"), True)
        return _done(ok, summary)
    idle = 0
    for e in reversed(h):
        if e.get("role") != IMPLEMENTER or (e.get("result") or {}):
            break
        idle += 1
    if idle >= MAX_IDLE_TURNS:
        return _done(False, f"动手方连续 {idle} 轮没有说明下一步，这一项按失败收尾。")
    return _next(IMPLEMENTER, "work", f"你这一轮没有在 .sia/result.json 里写下一步。\n{PROTOCOL}", True)


def _verdict(h: list[dict], r: dict, item: dict | None, work: str) -> dict:
    if r.get("verdict") == "pass":
        return _next(IMPLEMENTER, "work", "把关方审查通过。怎么收尾由你决定（例如用 pr 技能写 PR 描述、开 PR），"
                                          "完成后写 {\"done\": \"结论\"}。", True)
    fails = sum(1 for e in h if e.get("step") == "review" and (e.get("result") or {}).get("verdict") != "pass")
    if fails > MAX_RETURNS:
        return _next(REVIEWER, "wrapup:fail",
                     WRAPUP.format(verdict=f"不通过，已到退回上限（{MAX_RETURNS} 次）"), True)
    report = r.get("report") or h[-1].get("output", "")
    return _next(IMPLEMENTER, "fix", f"把关方的审查没有通过，结论原文如下：\n{report}\n"
                                     "请修复并提交，然后再交给把关方。", True)


def _reviewer_wrapup(h: list[dict], r: dict, verdict: str) -> dict:
    req = _skill_request(REVIEWER, r)
    if req:
        return req
    if isinstance(r.get("file_issue"), dict):
        return _kernel("file_issue", "wrapup-op", title=r["file_issue"].get("title"),
                       body=r["file_issue"].get("body"))
    if isinstance(r.get("suggest_label"), dict):
        s = r["suggest_label"]
        return _kernel("suggest_label", "wrapup-op", issue=s.get("issue"), label=s.get("label"),
                       note=s.get("note", ""))
    if verdict == "ok":
        return _done(True, "把关方审查通过，动手方已收尾。")
    return _done(False, "把关方审查没有通过（或动手方放弃），这一项按失败收尾。")
