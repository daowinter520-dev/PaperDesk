"""自主实验入口；配置、状态与问答不触发模型调用。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from pathlib import Path

from kernel import experiments as E
from kernel.experiment_budget import validate as validate_budget
from kernel.limits import ConfigError


def parser():
    root = argparse.ArgumentParser(prog="sia", description="自主实验设计、运行、分析和纠错")
    root.add_argument("--home", default=os.environ.get("SIA_HOME"), required="SIA_HOME" not in os.environ)
    outer = root.add_subparsers(dest="cmd", required=True)
    experiment = outer.add_parser("experiment")
    commands = experiment.add_subparsers(dest="action", required=True)
    init = commands.add_parser("init", help="登记 Cairn 实验环境与资源范围")
    init.add_argument("--project", required=True)
    init.add_argument("--model-home", help="复用已有 SIA 的模型连接，不复制 API 密钥")
    init.add_argument("--python", help="已有 Cairn 宿主虚拟环境的 Python")
    init.add_argument("--environment-file", help="已有 bench-shell.local.sh")
    init.add_argument("--compose-project", default="cairn-bench")
    init.add_argument("--node-health-url", default="http://127.0.0.1:18800/health")
    init.add_argument("--delivery-dir", help="自动交付的父目录；默认实例主目录下deliveries/")
    init.add_argument("--capability-config", help="只导入已有配置，不导入旧批次通过记录")
    init.add_argument("--pause-config", help="只导入已有配置，不导入旧批次通过记录")
    init.add_argument("--cpu", type=int, default=8)
    init.add_argument("--memory-mib", type=int, default=6144)
    init.add_argument("--min-available-mib", type=int, default=2048)
    init.add_argument("--disk-gib", type=int, default=80)
    init.add_argument("--minutes", type=int, default=480)
    init.add_argument("--job-minutes", type=int, default=240)
    init.add_argument("--budget-cny", required=True)
    init.add_argument("--input-price", required=True, help="每百万未缓存输入词元的人民币价格")
    init.add_argument("--output-price", required=True)
    init.add_argument("--cache-read-price", required=True)
    init.add_argument("--output-tokens", type=int, default=32768, help="每条模型请求的输出预留词元，费用仍受人民币总预算限制")
    commands.add_parser("probe", help="只读检查现有环境，不调用模型或创建 VM")
    start = commands.add_parser("start", help="接收目标后自主设计、运行、分析和纠错")
    start.add_argument("request")
    for name in ("resume", "status", "events"):
        commands.add_parser(name).add_argument("number", type=int, nargs="?")
    deliver = commands.add_parser("deliver", help="为历史已完成任务补做内置数值核验、独立终审和证据导出；费用沿用原任务")
    deliver.add_argument("number", type=int)
    deliver.add_argument("--output", help="本次完整证据包的最终目录；不覆盖已有目录")
    wait = commands.add_parser("wait-resources", help="保持WSL运行，资源满足后回答指定资源问题并续做原任务")
    wait.add_argument("number", type=int)
    wait.add_argument("--answer-question", dest="question", type=int, help="需要回答的已有资源问题编号；无待答问题时可省略")
    wait.add_argument("--timeout", type=int, default=1800, help="最多等待的秒数，不计模型费用")
    wait.add_argument("--poll-seconds", type=int, default=5)
    answer = commands.add_parser("answer", help="聊天桥接：按问题编号写回回答并自动续做")
    answer.add_argument("question", type=int)
    answer.add_argument("text")
    answer.add_argument("--no-resume", action="store_true")
    return root


def wait_resources(k, args):
    from kernel import workflow_host
    from kernel.experiment_runtime import probe
    if args.timeout <= 0 or not 1 <= args.poll_seconds <= 60:
        raise ValueError("等待时长须为正数，复检间隔须在1至60秒之间")
    found = [a for a in k._attempts() if a["number"] == args.number and a.get("kind") == E.KIND]
    if not found or found[0]["status"] not in ("waiting", "stopped", "limit_reached"):
        raise ValueError("资源等待只能接续一个等待答复、已暂停或达到上限的原实验任务")
    a = found[0]
    items = workflow_host.decision_maker(k).open_items(a["id"])
    if args.question is not None and not any(i["number"] == args.question and i["kind"] == "question" for i in items):
        raise ValueError("指定问题不属于这个任务的待答问题")
    if args.question is None and items:
        raise ValueError("原任务仍有待答问题；请显式指定资源问题，或先回答其他问题")
    deadline = time.monotonic() + args.timeout
    previous = None
    ready = None
    k._lock()
    try:
        while time.monotonic() < deadline:
            if k._stop_requested():
                return 3, "资源复检已叫停，任务和费用记录保留"
            environment = probe(a["experiment"])
            E.write(Path(a["workspace"]) / "evidence/environment.json", environment)
            a["experiment"]["resource_watch"] = {"pid": os.getpid(), "environment": environment}
            k._save(a)
            state = environment["ready"], environment.get("reason")
            if state != previous:
                print(json.dumps({"event": "resource_check", **environment}, ensure_ascii=False), flush=True)
                previous = state
            if environment["ready"]:
                ready = environment
                break
            time.sleep(min(args.poll_seconds, max(0, deadline - time.monotonic())))
    finally:
        a["experiment"].pop("resource_watch", None)
        k._save(a)
        k._lock_file.close()
    if ready is None:
        return 3, "本次资源等待已到时，未启动实验；任务和费用记录保留"
    if args.question is not None:
        code, text = k.reply(args.question, "answer", "根据用户授权自动复检，完整运行环境已实测满足条件："
                             + json.dumps(ready, ensure_ascii=False) + "。继续同一个任务，验收标准和50元累计预算不变。")
        k._lock_file.close()
        if code:
            return code, text
    return k.resume(args.number)


def configure(args):
    home = Path(args.home).expanduser().resolve()
    path = home / "kernel/config.json"
    raw = E.read(path, {})
    if args.model_home:
        model = E.read(Path(args.model_home).expanduser() / "kernel/config.json")
        if not model:
            raise ValueError("已有 SIA 模型配置不存在")
        for name in ("agent", "opencode", "sandbox_read", "plan_limits", "call_timeout_seconds"):
            if name in model:
                raw[name] = model[name]
    budget = validate_budget({"currency": "CNY", "limit": args.budget_cny,
                  "input_per_million": args.input_price, "output_per_million": args.output_price,
                  "cache_read_per_million": args.cache_read_price, "request_output_tokens": args.output_tokens})
    project = Path(args.project).expanduser().resolve()
    if not (project / "eval/capability_bench").is_dir() or not (project / "eval/pause_tradeoff").is_dir():
        raise ValueError("项目必须包含 Cairn 的两组实验")
    resources = {"cpu": args.cpu, "memory_mib": args.memory_mib, "min_available_mib": args.min_available_mib,
                 "disk_gib": args.disk_gib, "minutes": args.minutes, "job_minutes": args.job_minutes}
    if any(type(v) is not int or v <= 0 for v in resources.values()):
        raise ValueError("资源范围必须是正整数")
    settings = {"profile": "cairn", "project": str(project), "resources": resources, "budget": budget,
                "python": str(Path(args.python).expanduser().resolve()) if args.python else str(project / ".venv-bench/bin/python"),
                "compose_project": args.compose_project, "node_health_url": args.node_health_url}
    if getattr(args, 'delivery_dir', None):
        settings['delivery_dir'] = str(Path(args.delivery_dir).expanduser().absolute())
    helper = Path(args.environment_file).expanduser().resolve() if args.environment_file else project / "deploy/bench-shell.local.sh"
    if helper.is_file():
        settings.update(environment_file=str(helper), environment_hash=hashlib.sha256(helper.read_bytes()).hexdigest())
    settings["seed_configs"] = {}
    for suite, supplied, pattern in (("capability", args.capability_config, "output/capability-resource/**/main.json"),
                                      ("pause", args.pause_config, "output/pause-tradeoff/session*/config.json")):
        choices = [Path(supplied).expanduser().resolve()] if supplied else sorted(project.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
        if choices:
            config = E.read(choices[0])
            if not isinstance(config, dict) or any("token" in key.lower() or "password" in key.lower() for key in config):
                raise ValueError("导入的实验配置无效或包含凭据；请使用不含凭据的配置")
            settings["seed_configs"][suite] = config
    # Dollar compatibility field is not the experiment budget; the gateway enforces native CNY.
    raw["limits"] = {**raw.get("limits", {}), "per_attempt_usd": raw.get("limits", {}).get("per_attempt_usd", 1),
                     "per_attempt_minutes": args.minutes}
    raw.setdefault("decision_maker", {"kind": "cli"})
    raw["experiment"] = settings
    if isinstance(raw.get("opencode"), dict):
        caps = raw["opencode"]["limits"]
        if caps["per_call"] is not None:
            caps["per_call"] = max(caps["per_call"], 16_000_000)
        raw.setdefault("plan_limits", {}).setdefault("opencode", {}).setdefault("per_attempt_calls", 512)
    E.write(path, raw)
    return 0, "实验配置已保存；预算人民币 " + str(args.budget_cny) + " 元。模型凭据沿用原受保护文件。"


def execute(args):
    if args.action == "init":
        return configure(args)
    home = Path(args.home).expanduser().resolve()
    settings = E.read(home / "kernel/config.json", {}).get("experiment")
    if not settings:
        raise ValueError("请先用 sia experiment init 登记实验环境")
    if args.action == "probe":
        from kernel.experiment_runtime import probe
        result = probe(settings)
        E.write(home / "kernel/experiments/environment.json", result)
        return (0 if result["ready"] else 3), json.dumps(result, ensure_ascii=False, indent=2)
    from kernel.supervisor import Kernel, Refused
    from kernel import workflow_host
    k = Kernel(home)
    if args.action == 'deliver':
        from kernel import workflow_host
        k._lock()
        try:
            attempts = [a for a in k._attempts() if a['number'] == args.number and a.get('kind') == E.KIND]
            if not attempts or attempts[0]['status'] != 'succeeded':
                raise ValueError('补做交付只能接续历史已完成任务；未完成任务请用resume续做')
            a = attempts[0]
            if a['experiment'].get('delivery'):
                error = E.done_gate(k, a)
                if error:
                    raise ValueError(error)
                if args.output and Path(args.output).expanduser().absolute() != Path(a['experiment']['delivery']['directory']):
                    raise ValueError('任务已交付；原证据包保持原路径，不覆盖或搬移')
                return 0, '自动交付已经完成并重新核验：' + a['experiment']['delivery']['report']
            error = E.science_gate(k, a)
            if error:
                raise ValueError(error)
            if args.output:
                output = Path(args.output).expanduser().absolute()
                if output.exists():
                    raise ValueError('交付目标已经存在，请指定新的完整目录')
                a['experiment']['delivery_output'] = str(output)
            a['experiment']['pending'] = {'action': 'finish', 'requested_at': len(a['history'])}
            a['experiment']['processed'] = len(a['history'])
            a['experiment'].pop('reviewed_digest', None)
            a['experiment'].pop('reviewed_report_digest', None)
            a['history'].append(workflow_host.kernel_op(k, a, {'op': 'review_copy', 'step': 'experiment-review-copy'}))
            a['phase'] = 'work'
            k._finish(a, 'stopped', '补做自动数值核验、独立最终审查与证据导出；原任务、验收和累计费用保留')
        finally:
            k._lock_file.close()
        return k.resume(args.number)
    if args.action == "wait-resources":
        return wait_resources(k, args)
    if args.action == "answer":
        code, text = k.reply(args.question, "answer", args.text)
        if getattr(k, '_lock_file', None):
            k._lock_file.close()
        if code or args.no_resume:
            return code, text
        return k.resume()
    if args.action in ("status", "events"):
        from kernel.experiment_budget import Budget
        runs = [a for a in k._attempts() if a.get("kind") == E.KIND and
                (args.number is None or a["number"] == args.number)]
        if args.action == "events":
            return 0, json.dumps({"runs": [{"number": a["number"], "status": a["status"], "reason": a["reason"],
                  "jobs": a["experiment"]["jobs"], "workspace": a["workspace"],
                  "money": Budget(k.runs_dir / a["id"], a["experiment"]["budget"]).status(),
                  "delivery": a['experiment'].get('delivery')} for a in runs],
                  "questions": workflow_host.decision_maker(k).open_items()}, ensure_ascii=False, indent=2)
        lines = []
        for a in runs:
            money = Budget(k.runs_dir / a["id"], a["experiment"]["budget"]).status()
            lines.append(f"{a['number']} [{a['status']}] {a['request']}\n{a['reason']}\n"
                         f"费用记账：人民币 {money['spent']} / {money['limit']} 元；未结算预留 {money['reservations']}\n现场：{a['workspace']}")
            if a['experiment'].get('delivery'):
                lines.append('正式报告：' + a['experiment']['delivery']['report'])
        return 0, "\n".join(lines) or "还没有实验任务"
    if args.action == "resume":
        return k.resume(args.number)
    cfg, adapter = k._config()
    if adapter.programs - {"opencode", "fake", "fake-opencode"}:
        raise ConfigError("人民币预算目前只接入 OpenCode 网关；请沿用已配置的 OpenCode 模型连接")
    k._lock()
    try:
        k._preflight(cfg)
        if not Path(settings["python"]).is_file():
            raise Refused("Cairn 宿主 Python 环境不存在，请先配置实际 Linux/WSL Python 路径")
        validate_budget(settings["budget"])
        a = k._new_attempt(args.request, cfg, experiment=json.loads(json.dumps(settings)))
        return E.drive(k, a, cfg, adapter)
    finally:
        k._lock_file.close()


def main(argv):
    args = parser().parse_args(argv)
    from kernel.supervisor import Refused
    try:
        code, text = execute(args)
    except (OSError, ValueError, ConfigError, Refused) as e:
        code, text = 2, str(e)
    print(text)
    return code
