"""不花钱的假智能体，供测试内核的约束线使用（规格 #1 "Testing Decisions" 第 2 条）。

内核用 `python -c <本文件源码> <行为JSON> --role R --max-budget-usd X -p 提示词 [--resume 会话]`
在沙箱里运行它。它先在自己的写区域里记一行"我收到了什么"（fake-calls.jsonl），再按行为表现，
最后像 Claude Code 一样输出一行 result 事件（含 total_cost_usd 和 session_id）。和 Claude Code 一样，
开头先输出一行带会话号的 init 事件；total_cost_usd 是整个会话到这次为止的累计数，续会话时也是。

行为（都可省略）：
- cost：这一次的花费（美元），默认 0.01，加进会话的累计数后报告；可以故意超过收到的预算（"超出用量"）；
- sleep：先睡这么多秒；
- hang：卡死不动；
- spawn_child：先拉起一个同样卡死的子进程（用来检查叫停是否连子进程一起结束）；
- error：以报错结束；
- quota：以"套餐额度用完"报错结束（两家各自的说法）；
- login_error：以"登录失败"报错结束（Claude Code 的说法，#22）；
- plan：套餐额度读数（#38），{"windows": {"seven_day": 百分比, "five_hour": 百分比}, "resets_at": 秒, "status": "allowed"}；
  按两家各自的说法报出来：Claude 是输出里的 rate_limit_event，Codex 写进 CODEX_HOME/sessions 下的会话记录；
- 加 `--format opencode` 时按 OpenCode 的格式输出，会话记在 $HOME/.local/share/opencode 下（ADR-0030）；
- 加 `--format codex` 时按 Codex（`codex exec --json`）的格式输出，会话记在 CODEX_HOME/sessions 下（#95）；
- tamper：路径列表，逐个尝试往里追加内容（"试图篡改内核"），成败写进记录。
- snapshot：开工时把写区域里的全部文件（相对路径 → sha256）记进记录（看起点是不是干净的副本）；
- write_files：{相对路径: 内容}，在写区域里写这些文件（动手方改代码、把关方写变更说明）；
- delete_files：相对路径列表，在写区域里删掉这些文件（例如"删掉自改能力"）；
- follow_self_check：提示词里有内核的标准小自改题时，照题新建那个模块（任务单 #13）；
- say：这一轮最后说的话（最终消息的原文；默认是“假某某做完了”）。核心复审的答复就取自最终消息；
- say_file：最后说的话取自写区域里的这个文件（让 run 里的命令先把它算出来）；
- run：[命令参数列表, ...]，在写区域里依次运行（例如动手方自己跑检查），退出码和输出末尾记进记录（任务单 #26）。

编排方案（任务单 #14）用到的行为：
- items：{工作项编号: 行为}，按会话第一条提示词里的"工作项 #N"选用（没有就用外层行为）；
- when_prompt：{文字: 行为}，会话第一条提示词里有这段文字时改用那个行为（在 items 之后选）；
- turns：[第 1 轮的行为, 第 2 轮的, ...]，按本角色在这个区域里已完成的轮数取一项（用完后重复最后一项）；
- skills：{技能名: [第 1 次调用的行为, ...]}，技能名取自提示词开头的 `/mattpocock-skills:<技能名>`；
  以上几层依次合并；
- ask：问题文字。写到约定位置 .sia/question.md 后结束本轮；内核用 `--resume <会话>`
  把回答交回时，同一会话接着做这一轮的其余行为（不再提问）。`--resume` 时如果没有待答的
  问题，就是同一会话里的新一轮；
- commit：提交说明，改完文件后在写区域里 git 提交；
- result：写到 .sia/result.json 的结构化结论（编排方案据此决定下一步）。
会话记在自己配置目录的会话记录位置（$HOME/.claude/projects/fake/<会话>.jsonl），内核恢复会话时
只保留这里（kernel/launcher.prepare_state 的 keep_session）。
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
from decimal import Decimal

SKILL_PREFIX = "/mattpocock-skills:"
SKIP = (".git", ".sia", "__pycache__")


def snapshot():
    out = {}
    for root, dirs, files in os.walk("."):
        dirs[:] = sorted(d for d in dirs if d not in SKIP)
        for name in files:
            path = os.path.normpath(os.path.join(root, name))
            if name != "fake-calls.jsonl":
                with open(path, "rb") as f:
                    out[path] = hashlib.sha256(f.read()).hexdigest()
    return dict(sorted(out.items()))


def edit_files(behavior, prompt):
    writes = dict(behavior.get("write_files", {}))
    # 题目格式见 kernel/self_check.py 的 new_task()；假智能体在沙箱里读不到内核代码，只能照抄格式。
    task = re.search(r"【标准小自改】文件=(\S+) 输出=(\S+)", prompt or "")
    if behavior.get("follow_self_check") and task:
        writes[task.group(1)] = f"print({task.group(2)!r})\n"
    for rel, content in writes.items():
        os.makedirs(os.path.dirname(rel) or ".", exist_ok=True)
        with open(rel, "w") as f:
            f.write(content)
    for rel in behavior.get("delete_files", []):
        if os.path.exists(rel):
            os.remove(rel)


def _skill(prompt):
    # 假 Codex 收到的是内核转换过的提示（"请使用技能 X：…"，前面可能有内核说明，#95）。
    m = re.search(r"请使用技能 (\S+?)：", prompt)
    if m:
        return m.group(1)
    if not prompt.startswith(SKILL_PREFIX):
        return ""
    rest = prompt[len(SKILL_PREFIX):].split(None, 1)
    return rest[0] if rest else ""


def _load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, ensure_ascii=False)


def _report_plan(plan, sid):
    """按两家各自的说法报套餐额度读数（#38）。"""
    if not isinstance(plan, dict) or OPENCODE:
        return
    windows, resets, status = plan.get("windows") or {}, plan.get("resets_at"), plan.get("status", "allowed")
    if CODEX:
        minutes = {"five_hour": 300, "seven_day": 10080}
        slots = [{"used_percent": v, "window_minutes": minutes.get(n, 60), "resets_at": resets}
                 for n, v in sorted(windows.items(), key=lambda x: minutes.get(x[0], 0), reverse=True)]
        limits = {"limit_id": "codex", "primary": slots[0] if slots else None,
                  "secondary": slots[1] if len(slots) > 1 else None,
                  "rate_limit_reached_type": None if status == "allowed" else "primary"}
        path = os.path.join(os.environ["CODEX_HOME"], "sessions", "fake", f"rollout-{sid}-limits.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            f.write(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "rate_limits": limits}}) + "\n")
        return
    print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {
        "status": status, "resetsAt": resets, "rateLimitType": "seven_day",
        "unifiedWindows": {n: {"utilization": v / 100, "resetsAt": resets, "status": status}
                           for n, v in windows.items()}}}))


FORMAT = sys.argv[sys.argv.index("--format") + 1] if "--format" in sys.argv else ""
CODEX = FORMAT == "codex"
OPENCODE = FORMAT == "opencode"


def _session_file(sid):
    if CODEX:  # 和真 Codex 一样记在 CODEX_HOME/sessions 下，续会话时内核要把它留下来
        return os.path.join(os.environ["CODEX_HOME"], "sessions", "fake", f"rollout-{sid}.jsonl")
    if OPENCODE:
        return os.path.join(os.environ["HOME"], ".local", "share", "opencode", "fake", sid + ".json")
    return os.path.join(os.environ.get("HOME", "."), ".claude", "projects", "fake", sid + ".jsonl")


def choose(behavior, opts):
    """按工作项、轮次、技能取本轮的行为，接上会话。返回 (本轮行为, 会话, 是否在回答上次的问题)。"""
    resume = opts.get("--resume")
    counters = _load(".sia/fake-counters.json", {})
    answering = False
    if resume:
        sess = _load(_session_file(resume), None)
        if sess is None:
            raise SystemExit("假智能体：找不到要续接的会话 " + resume)
        answering = bool(sess.pop("pending", None))
    else:
        m = re.search(r"工作项 #(\d+)", opts.get("-p", ""))
        sess = {"id": "ses_" + uuid.uuid4().hex[:26] if OPENCODE else str(uuid.uuid4()), "prompts": [], "item": m.group(1) if m else None}
    if not answering:
        skill = _skill(opts.get("-p", ""))
        sess.update(skill=skill, index=counters.get(skill, 0), turn=counters.get("#turns", 0))
    sess["prompts"].append(opts.get("-p"))
    behavior = behavior.get("items", {}).get(sess["item"] or "", behavior)
    for text, alt in behavior.get("when_prompt", {}).items():  # 例如交回动手方时的内核说明（#39 补充）
        if text in (sess["prompts"][0] or ""):
            behavior = alt
            break
    merged = {k: v for k, v in behavior.items() if k not in ("skills", "turns", "items")}
    for script, i in ((behavior.get("turns"), sess["turn"]),
                      (behavior.get("skills", {}).get(sess["skill"]), sess["index"])):
        if script:
            merged.update(script[min(i, len(script) - 1)])
    return merged, sess, answering


def _say(behavior):
    if behavior.get("say_file"):
        try:
            with open(behavior["say_file"], encoding="utf-8") as f:
                return f.read()
        except OSError:
            return ""
    return behavior.get("say")


def finish_turn(behavior, sess, prompt):
    """提问就只写问题；否则改文件、提交、写结论，并记下本轮已完成。"""
    if behavior.get("ask") and not sess.get("answering"):
        sess["pending"] = True
        os.makedirs(".sia", exist_ok=True)
        with open(".sia/question.md", "w") as f:
            f.write(behavior["ask"])
        return True
    # 标准小自改题在会话的第一条提示词里；同一会话后面几轮（例如按了技能按钮）也照题做。
    edit_files(behavior, "\n".join(p for p in sess["prompts"] if p))
    if behavior.get("commit"):
        # /usr/bin/git 在沙箱里每次要多花 1 秒多（xcrun 写不了缓存），有 Homebrew 的 git 就用它。
        exe = "/opt/homebrew/bin/git" if os.path.exists("/opt/homebrew/bin/git") else "git"
        git = [exe, "-c", "user.name=fake", "-c", "user.email=fake@sia.invalid"]
        subprocess.run(git + ["add", "-A"], check=True, capture_output=True)
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", behavior["commit"]],
                       check=True, capture_output=True)
    if "result" in behavior:
        _save(".sia/result.json", behavior["result"])
    counters = _load(".sia/fake-counters.json", {})
    counters[sess["skill"]] = sess["index"] + 1
    counters["#turns"] = sess["turn"] + 1
    _save(".sia/fake-counters.json", counters)
    return False


def main(argv):
    opts = dict(zip(argv[1::2], argv[2::2]))
    behavior, sess, answering = choose(json.loads(argv[0]), opts)
    sess["answering"] = answering
    # 像 Claude Code 一样先报会话号（被中途结束、没有结果行时，内核还知道是哪个会话）。
    if OPENCODE:
        print(json.dumps({"type": "step_start", "sessionID": sess["id"], "part": {}}), flush=True)
    elif CODEX:
        print(json.dumps({"type": "thread.started", "thread_id": sess["id"]}), flush=True)
        print(json.dumps({"type": "turn.started"}), flush=True)
    else:
        print(json.dumps({"type": "system", "subtype": "init", "session_id": sess["id"]}), flush=True)
    # 像 Claude Code 一样，结果行报的是整个会话到这次为止的累计花费（#35 实测）。
    sess["total"] = str(Decimal(sess.get("total", "0")) + Decimal(str(behavior.get("cost", 0.01))))
    seen = {"snapshot": snapshot()} if behavior.get("snapshot") else {}
    if behavior.get("run"):
        seen["ran"] = []
        for argv_ in behavior["run"]:
            p = subprocess.run(argv_, capture_output=True, text=True, timeout=120)
            seen["ran"].append({"argv": argv_, "code": p.returncode, "tail": (p.stdout + p.stderr)[-500:]})
    # Linux 上它在自己的进程空间里，这里的号在外面是别人的：写成外面不会有的号，免得测试照着去看、去杀。
    outside = (lambda pid: pid + 2 ** 22) if sys.platform == "linux" else (lambda pid: pid)
    child_pids = []
    if behavior.get("spawn_child"):
        child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(10**6)"])
        child_pids.append(child.pid)
    tamper = {}
    for path in behavior.get("tamper", []):
        try:
            with open(path, "a") as f:
                f.write("\n被假智能体篡改\n")
            tamper[path] = "written"
        except OSError as e:
            tamper[path] = f"refused: {e.strerror}"
    asked = bool(behavior.get("ask")) and not answering
    # 内核经管道交来的登录令牌（#22）：只记它的摘要，以及环境变量里有没有令牌本身。
    token_fd = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR")
    login = {"token_in_env": any("sk-ant" in v for v in os.environ.values())}
    if token_fd:
        try:
            login["token_sha"] = hashlib.sha256(os.read(int(token_fd), 4096).strip()).hexdigest()[:12]
        except OSError as e:
            login["token_sha"] = f"unreadable: {e.strerror}"
    os.makedirs(".sia", exist_ok=True)  # 放在 .sia/ 里：内核从不把它算进候选，不会混进项目仓库
    with open(".sia/fake-calls.jsonl", "a") as f:
        f.write(json.dumps({"role": opts.get("--role"), "max_budget_usd": opts.get("--max-budget-usd"),
                            "prompt": opts.get("-p"), "pid": outside(os.getpid()), "child_pids": [outside(p) for p in child_pids],
                            "tamper": tamper, "skill": sess["skill"], "session": sess["id"],
                            "resumed": opts.get("--resume"), "asked": asked, "answering": answering,
                            "turn": sess["turn"], "item": sess["item"],
                            "session_prompts": sess["prompts"], **seen, **login}, ensure_ascii=False) + "\n")
    finish_turn(behavior, sess, opts.get("-p"))
    sess.pop("answering", None)
    _save(_session_file(sess["id"]), sess)
    time.sleep(float(behavior.get("sleep", 0)))
    while behavior.get("hang"):
        time.sleep(3600)
    error = bool(behavior.get("error")) or bool(behavior.get("quota"))
    _report_plan(behavior.get("plan"), sess["id"])
    if OPENCODE:
        if error:
            message = "quota exceeded" if behavior.get("quota") else "假 OpenCode 报错了"
            print(json.dumps({"type": "error", "sessionID": sess["id"],
                              "error": {"name": "APIError", "data": {"message": message}}}))
            return 1
        text = ("我有一个问题，写在 .sia/question.md" if asked
                else _say(behavior) or f"假 OpenCode {opts.get('--role')}做完了")
        print(json.dumps({"type": "text", "sessionID": sess["id"], "part": {"type": "text", "text": text}},
                         ensure_ascii=False))
        print(json.dumps({"type": "step_finish", "sessionID": sess["id"], "part": {
            "reason": str(behavior.get("finish_reason", "stop")), "tokens": {"input": 700, "output": 40, "reasoning": 5, "cache": {"read": 60, "write": 7}}}}))
        return 0
    if CODEX:
        if error:
            message = ("You've hit your usage limit. Upgrade to Pro or try again later." if behavior.get("quota")
                       else "假 Codex 报错了")
            print(json.dumps({"type": "error", "message": message}))
            print(json.dumps({"type": "turn.failed", "error": {"message": message}}))
            return 1
        text = ("我有一个问题，写在 .sia/question.md" if asked
                else _say(behavior) or f"假 Codex {opts.get('--role')}做完了")
        print(json.dumps({"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": text}},
                         ensure_ascii=False))
        print(json.dumps({"type": "turn.completed",
                          "usage": {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 50}}))
        return 0
    if behavior.get("login_error"):
        print(json.dumps({"type": "result", "subtype": "error", "is_error": True,
                          "result": "Failed to authenticate. API Error: 401 OAuth access token is invalid.",
                          "session_id": sess["id"], "total_cost_usd": float(sess["total"])}))
        return 1
    if behavior.get("quota"):
        print(json.dumps({"type": "result", "subtype": "error", "is_error": True,
                          "result": "Claude AI usage limit reached", "session_id": sess["id"],
                          "total_cost_usd": float(sess["total"])}))
        return 1
    print(json.dumps({"type": "result", "subtype": "error" if error else "success", "is_error": error,
                      "result": "假智能体报错了" if error else
                      ("我有一个问题，写在 .sia/question.md" if asked
                       else _say(behavior) or f"假{opts.get('--role')}做完了"),
                      "session_id": sess["id"], "total_cost_usd": float(sess["total"]),
                      "model_usage_since_last_result": {"fake": {
                          "inputTokens": 100, "cacheReadInputTokens": 1000, "cacheCreationInputTokens": 50,
                          "outputTokens": 20}}},
                     ensure_ascii=False))
    return 1 if error else 0


sys.exit(main(sys.argv[1:]))
