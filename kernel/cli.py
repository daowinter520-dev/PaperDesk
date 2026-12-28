"""SIA 命令行（内核部分）：开始一次尝试、叫停、续做、放弃、查看交付记录。

    sia --home <SIA 主目录> run "<改进需求>"   开始一次尝试，跑完（或停下）才返回
    sia --home <SIA 主目录> stop               叫停正在进行的尝试（另开一个终端执行）
    sia --home <SIA 主目录> resume [第几次]     续做停在半路的尝试（仍算同一次，花费合并）
    sia --home <SIA 主目录> abandon [第几次]    放弃停在半路的尝试（现场保留）
    sia --home <SIA 主目录> status             看交付记录的大白话摘要
    sia --home <SIA 主目录> approve <编号>...   决定方批准并锁定工作项（GitHub 上的 issue）
    sia --home <SIA 主目录> serve              持续运行：按依赖关系做完所有已批准的工作，然后停下报告
                                             （并行时常驻等新的批准，像任务队列；加 --until-idle 做完就停）
    sia --home <SIA 主目录> rollback <版本号>   把运行版本退回到任一旧版本（旧版本都保留）
    sia --home <SIA 主目录> claude-login       用户本人运行一次：Claude 实例的专用长期登录（令牌不显示，直接存进内核）
    sia --home <SIA 主目录> switch-kernel <版本>  换内核：新开工的用新内核，正在做的照旧做完（--back 回到上一份）
    sia --home <SIA 主目录> publish            把还没发布到 GitHub 的（PR、合并、关闭、退回记录）马上发出去
    sia --home <SIA 主目录> keeper report      看护 Agent 提议过什么、和你实际做的对照、花的用量（ADR-0026）
    sia --home <SIA 主目录> keeper read <编号>  把看护 Agent 上交的一件事记为看过（all 是全部）
    sia --home <SIA 主目录> <别的词> ...        SIA 自己的命令：由运行版本在沙箱里执行（ADR-0015）

决定方的待办（内核配置 "decision_maker": {"kind": "cli"} 时；实例提问、或要决定方批准时，
尝试停在"等决定方"，不计时长、不花钱）：
    sia --home <SIA 主目录> inbox                    看所有等你回答或批准的事项
    sia --home <SIA 主目录> answer <项> "<回答>"      回答一个问题
    sia --home <SIA 主目录> accept <项> ["<说明>"]    批准
    sia --home <SIA 主目录> reject <项> "<原因>"      不批准（写上原因，SIA 会照着改）
    答完之后用 sia resume 让尝试接着做（回答交回同一会话）。

也可以用环境变量 SIA_HOME 代替 --home。
退出状态：0 完成，1 失败，2 被拒绝（例如上限没填），3 停在半路（叫停、到上限或等决定方）。
"""

from __future__ import annotations

import argparse
import os
import sys

def _order(text: str):
    """批准的编号：541 是 SIA 的，console#3 是项目自己队列的。"""
    from kernel import desks
    try:
        name, n = desks.parse(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text} 不是工作项编号（例如 541，项目的写 console#3）") from None
    return n if name == desks.SIA else f"{name}#{n}"


def _overruled(text: str):
    """改判的编号：1 是分诊记录的编号，console#3 是项目自己队列的单。"""
    return int(text) if text.isdecimal() else _project_order(text)


def _project_order(text: str) -> str:
    order = _order(text)
    if isinstance(order, int):  # #3、sia#3：SIA 的单照旧按分诊记录的编号改判，不猜
        raise argparse.ArgumentTypeError(f"{text} 认不出：SIA 的单请写分诊记录的编号（sia inbox 末尾的一览里）")
    return order


def main(argv: list[str]) -> int:
    # Collection and status commands also work on machines without the agent runtime.
    head = argparse.ArgumentParser(add_help=False)
    head.add_argument("--home")
    _, rest = head.parse_known_args(argv)
    if rest and rest[0] == "experiment":
        if sys.platform == "win32":
            from kernel import launcher
            return launcher.experiment_via_wsl(argv)
        from kernel import experiment_cli
        return experiment_cli.main(argv)
    if rest and rest[0] == "paper":
        from kernel import paper_cli
        return paper_cli.main(argv)
    from kernel import claude_login, keeper, kernel_flow, kernels, launcher, own_commands, publish, version_flow
    from kernel.supervisor import Kernel
    kernels.hand_over(argv)  # 入口不是当前内核时，整条命令交给当前内核执行（不返回）
    p = argparse.ArgumentParser(prog="sia", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--home", default=os.environ.get("SIA_HOME"), required="SIA_HOME" not in os.environ,
                   help="SIA 主目录（内核配置、交付记录和工作区都在这里）")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("paper", help="论文收集、精读和知识库问答（sia paper --help）")
    sub.add_parser("experiment", help="自主实验设计、执行、分析与纠错（sia experiment --help）")
    sub.add_parser("run", help="开始一次尝试").add_argument("request", help="一句话的改进需求")
    for name in ("stop", "status", "publish"):
        sub.add_parser(name)
    # 并行时 serve 像任务队列一样常驻：队列空了也留着等新的批准（#39）；--until-idle 照旧做完就停。
    sub.add_parser("serve").add_argument("--until-idle", action="store_true",
                                         help="没有可做的、也没有在做的就停下（并行数为 1 时总是这样）")
    # 并行时（内核配置 parallel_attempts 大于 1，ADR-0016）可能同时停着好几次：写明第几次；
    # 续做不写就是续做所有能续做的。
    for name in ("resume", "abandon"):
        sub.add_parser(name).add_argument("number", nargs="?", type=int, help="第几次尝试")
    sub.add_parser("approve", help="决定方批准并锁定工作项").add_argument(
        "numbers", nargs="+", type=_order, help="SIA 的编号，例如 541；项目自己队列的写 console#3")
    sub.add_parser("rollback", help="退回到任一旧版本").add_argument("version", help="版本号，例如 1")
    sub.add_parser("inbox", help="看等你回答或批准的事项")
    sub.add_parser("unpause", help="连续没做成而暂停派活的程序，看过原因后恢复派活")
    sub.add_parser("triage", help="分诊 Agent 和你的累计一致率、分歧清单")
    sp = sub.add_parser("project", help="登记外部项目（ADR-0025）：add 登记，list 列出，"
                                          "queue <名字> own 让它的单提在自己的仓库（ADR-0027），"
                                          "goal <名字> \"目标\" 写它要做成什么样，分诊 Agent 读")
    sp.add_argument("action", choices=("add", "list", "queue", "goal"))
    sp.add_argument("name", nargs="?", help="项目名（小写字母、数字和连字符）；工作项标签写 project:<名字>")
    sp.add_argument("repo", nargs="?", help="GitHub 上的 所有者/仓库；goal 时是目标的文字")
    sp.add_argument("--check", default="", help="检查命令，例如 \"npm test\"（内核只跑这一条，不从仓库里读）")
    sp.add_argument("--branch", default="main", help="交付的目标分支（默认 main）")
    ln = sub.add_parser("line", help="Line 包（ADR-0030）：install <目录> 装上，list 列出，back <名字> 回到上一份")
    ln.add_argument("action", choices=("install", "list", "back"))
    ln.add_argument("name", nargs="?", help="install 写目录（里面有 line/），back 写 Line 的名字")
    od = sub.add_parser("order", help="本地队列（内核配置 github.kind 是 local）：add 开单，list 看单")
    od.add_argument("action", choices=("add", "list"))
    od.add_argument("--project", help="给哪个登记的项目；不写就是 SIA 自己")
    od.add_argument("--title", default="")
    od.add_argument("--body-file", help="正文在哪个文件里")
    kp = sub.add_parser("keeper", help="看护 Agent：report 看它提议过什么、和你实际做的对照、花的用量；"
                                       "read 把它上交的事记为看过")
    kp.add_argument("what", choices=("report", "read"))
    kp.add_argument("number", nargs="?", help="read 时：上交的编号（sia inbox 里的【看护 N】），或 all")
    st = sub.add_parser("triage-note", help="更正某一件的对照结果（以更正为准，标明更正过）")
    st.add_argument("number", type=int, help="分诊记录的编号（sia triage 里的【分诊 N】）")
    st.add_argument("verdict", choices=("agree", "disagree"), help="改记为一致 / 不一致")
    st.add_argument("text", nargs="?", default="", help="更正的原因")
    so = sub.add_parser("overrule", help="改判分诊 Agent 直接定了的一件")
    so.add_argument("number", type=_overruled, help="分诊 Agent 的编号（sia inbox 末尾的一览里）；项目的单可以写 console#3")
    so.add_argument("text", nargs="?", default="", help="改判的原因")
    sub.add_parser("claude-login", help="用户本人运行一次：给 SIA 的 Claude 实例存一个专用长期登录")
    sk = sub.add_parser("switch-kernel", help="换内核（决定方用；能滚动就不停工，否则排空）")
    sk.add_argument("version", nargs="?", help="内核仓库里的版本（标签或提交），例如 seed-launch-7")
    sk.add_argument("--back", action="store_true", help="回到上一份内核")
    sk.add_argument("--good", action="store_true", help="回到看护程序记下的最近一份好的内核")
    sk.add_argument("--repo", help="从哪个 git 仓库取内核（第一次之后记住）")
    for name, text_help in (("answer", "回答"), ("accept", "说明（可以不写）"), ("reject", "不批准的原因")):
        sp = sub.add_parser(name)
        sp.add_argument("number", type=int, help="待办的项号（sia inbox 里的）")
        # 文字在内核里核对（回答和不批准必须写），这样漏写时给的是大白话，不是用法提示。
        sp.add_argument("text", nargs="?", default="", help=text_help)
    # Kernel Line（ADR-0023）：批准人按指纹批准或否掉 SIA 对自己 Kernel 的改动。指纹要亲手写上。
    sub.add_parser("kernel-pending", help="看等批准的 Kernel 改动和它们的摘要")
    sub.add_parser("reopen-kernel-line", help="看护程序退回过 Kernel 之后，人处理完了，把 Kernel Line 重新打开")
    for name, note_help in (("approve-kernel", "说明（可以不写）"), ("reject-kernel", "否掉的原因")):
        sp = sub.add_parser(name, help=(
            "批准一个等着的 Kernel 改动。批之前请把 `sia kernel-pending` 里的完整差异当任意代码来读："
            "静态把关只是粗筛；新加的测试批准之后会在这台机器上运行" if name == "approve-kernel" else "否掉一个等着的 Kernel 改动"))
        sp.add_argument("run", help="Run 的编号，例如 a-0137")
        sp.add_argument("fingerprint", help="摘要里的指纹（至少前 12 位）")
        sp.add_argument("text", nargs="?", default="", help=note_help)
    handed = own_commands.handoff(argv, sub.choices)  # 内核自带的命令先认，其余交给 SIA
    if handed is not None:
        return handed
    args = p.parse_args(argv)
    kernels.ARGV[:] = argv  # 换内核时派活进程用同一条命令行从新内核重新启动（#88）
    kernel = Kernel(args.home)
    if args.cmd == "run":
        code, report = kernel.run(args.request)
    elif args.cmd == "serve":
        code, report = kernel.serve(until_idle=args.until_idle)
    elif args.cmd == "approve":
        code, report = kernel.approve(args.numbers)
    elif args.cmd == "claude-login":
        env = dict(os.environ)
        for name in ("HTTPS_PROXY", "HTTP_PROXY"):  # 和实例一样经本机代理上网（不经代理时会被拒）
            env.setdefault(name, env.get(name.lower()) or launcher.PROXY_URL)
        code, report = claude_login.run(kernel.kernel_dir, str(launcher.claude_binary()), env)
    elif args.cmd == "switch-kernel":
        code, report = kernels.switch(kernel, args.version, args.back, args.repo, good=args.good)
    elif args.cmd in ("kernel-pending", "reopen-kernel-line"):
        code, report = kernel_flow.command(kernel, args.cmd, None, None, "")
    elif args.cmd in ("approve-kernel", "reject-kernel"):
        code, report = kernel_flow.command(kernel, args.cmd, args.run, args.fingerprint, args.text)
    elif args.cmd == "rollback":
        code, report = version_flow.rollback(kernel, args.version)
    elif args.cmd == "publish":
        report = publish.flush(kernel, force=True)
        code = 0 if not publish.pending_text(kernel) else 3
    elif args.cmd in ("resume", "abandon"):
        code, report = getattr(kernel, args.cmd)(args.number)
    elif args.cmd == "triage-note":
        code, report = kernel.triage_note(args.number, args.verdict == "agree", args.text)
    elif args.cmd == "project":
        code, report = kernel.project(args.action, args.name, args.repo, args.check, args.branch)
    elif args.cmd == "line":
        code, report = kernel.line(args.action, args.name)
    elif args.cmd == "order":
        code, report = kernel.order(args.action, args.project, args.title, args.body_file)
    elif args.cmd == "keeper":
        code, report = keeper.command(kernel, args.what, args.number)
    elif args.cmd == "overrule":
        code, report = kernel.overrule(args.number, args.text)
    elif args.cmd in ("answer", "accept", "reject"):
        code, report = kernel.reply(args.number, args.cmd, args.text)
    else:
        # `sia stop`：看护程序装着的话，先留下“已停”标记再停，免得它在中间把叫停当成崩溃去退回、重启。
        # 这个顺序偏保守：stop 没成功，标记也留着。那时要明说。
        marked, note = kernels.guard_mark_stopped(kernel) if args.cmd == "stop" else (False, "")
        failed = "注意：这次 stop 没有成功，但“已停”标记已经留下：看护不会重启派活；恢复看护要运行上面那条 resume。"
        try:
            code, report = getattr(kernel, args.cmd)()
        except BaseException:  # stop 抛了异常（或被打断）也要把话说出来，再照原样往上抛
            if marked:
                print(note + "\n" + failed, flush=True)
            raise
        if marked and code != 0:
            note += "\n" + failed
        report = report + ("\n" + note if note else "")
    print(report, flush=True)
    return code
