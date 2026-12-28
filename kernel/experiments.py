"""自主实验领域：智能体选择下一步，内核锁定验收、审查和实际运行证据。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from pathlib import Path

from kernel import filelock
from kernel.experiment_budget import Budget

KIND = "experiment"
PLAN = "experiment-plan.json"
SKIP = {".git", ".sia", "__pycache__", "node_modules", ".venv", ".venv-bench", ".pytest_cache",
        "output", "console-dist", ".tools", "dist", "bin-out", "state", "secrets"}
UNIT_TESTS = ("tests/unit/test_capability_bench.py", "tests/unit/test_remote_execution.py",
              "tests/unit/test_layers.py", "tests/unit/test_pause_tradeoff.py")
ACCEPTANCE = (
    "docs/research/capability-resource-experiment-plan.md", "docs/research/capability-resource-implementation.md",
    "eval/capability_bench/README.md", "eval/pause_tradeoff/README.md", "eval/pause_tradeoff/REFINEMENT_ZH.md",
    "tests/unit/test_capability_bench.py", "tests/unit/test_pause_tradeoff.py",
    "tests/unit/test_remote_execution.py", "tests/unit/test_layers.py",
    "eval/capability_bench/analyze.py", "eval/pause_tradeoff/analyze.py", "eval/pause_tradeoff/baseline.py",
    "eval/pause_tradeoff/plan.py",
    "eval/capability_bench/__main__.py", "eval/capability_bench/common.py",
    "eval/pause_tradeoff/common.py", "eval/pause_tradeoff/lifecycle.py",
    "docs/research/pause-tradeoff-acceptance-criteria.md",
)
STAGES = {
    "capability": ("doctor", "smoke", "pilot", "calibrate-off", "calibrate-1s", "calibrate-200ms",
                   "calibration-report", "freeze", "main", "wrapper", "analyze"),
    "pause": ("check", "observer-check", "calibrate", "baselines", "plan", "smoke", "main", "analyze"),
    "environment": ("unit-tests", "build-node", "restart-node", "inspect-node",
                    "metrics-off", "metrics-1s", "metrics-200ms"),
}
REQUIRES = {
    "capability.doctor": ["environment.unit-tests"],
    "capability.smoke": ["capability.doctor"], "capability.pilot": ["capability.smoke"],
    "capability.calibrate-off": ["environment.metrics-off"],
    "capability.calibrate-1s": ["environment.metrics-1s"],
    "capability.calibrate-200ms": ["environment.metrics-200ms"],
    "capability.calibration-report": ["capability.calibrate-" + m for m in ("off", "1s", "200ms")],
    "capability.freeze": ["capability.smoke", "capability.pilot", "capability.calibration-report"],
    "capability.main": ["capability.freeze"], "capability.wrapper": ["capability.main"],
    "capability.analyze": ["capability.main", "capability.wrapper"],
    "pause.observer-check": ["pause.check"], "pause.calibrate": ["pause.observer-check"],
    "pause.baselines": ["pause.calibrate"], "pause.plan": ["pause.baselines"],
    "pause.smoke": ["pause.plan"], "pause.main": ["pause.smoke"], "pause.analyze": ["pause.main"],
}
THRESHOLDS = {
    "capability": {"idle_before_s": 5, "idle_after_s": 15},
    "pause": {"sample_interval_s": .2, "baseline_s": 10, "hot_s": 10, "stable_s": 3,
              "noise_mib": 32, "cache_baseline_tolerance_mib": 128, "baseline_non_file_tolerance_mib": 128,
              "reserve_fraction": .15, "safety_mib": 2048, "safety_fraction": .2, "event_tolerance_s": .15},
}


def read(path, default=None):
    path = Path(path)
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else default


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    filelock.replace_text(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def local_path(root, relative):
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
        raise ValueError("需要项目内的相对路径")
    root = Path(root).resolve()
    path = root / relative
    if any(p.is_symlink() for p in (path, *path.parents) if p != root.parent):
        raise ValueError("实验输入和产物不能使用符号链接")
    if not path.resolve().is_relative_to(root):
        raise ValueError("实验路径不能离开本次工作区")
    return path


def copy_source(source, dest):
    source, dest = Path(source), Path(dest)
    for directory, dirs, files in os.walk(source, followlinks=False):
        dirs[:] = [n for n in dirs if n not in SKIP and not n.startswith(".env")
                   and not (Path(directory) / n).is_symlink()]
        relative = Path(directory).relative_to(source)
        (dest / relative).mkdir(parents=True, exist_ok=True)
        for name in files:
            p = Path(directory) / name
            if p.is_symlink() or name.startswith(".env") or name.endswith((".pyc", ".log", ".token", ".key", ".pem", ".local.sh")):
                continue
            if p.stat().st_size > 16 * 1024 * 1024 or not p.is_file():
                continue
            shutil.copy2(p, dest / relative / name)


def prepare(k, a):
    ws = Path(a["workspace"])
    settings = a["experiment"]
    (ws / "review").mkdir(parents=True)
    (ws / "evidence").mkdir()
    copy_source(settings["project"], ws / "impl")
    for suite, config in settings.get("seed_configs", {}).items():
        write(ws / "impl" / "experiment-inputs" / (suite + ".json"), config)
    locked = {}
    for relative in ACCEPTANCE:
        original = local_path(ws / "impl", relative)
        if not original.is_file():
            raise ValueError("Cairn 验收材料缺失：" + relative)
        target = ws / "source" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, target)
        locked[relative] = hashlib.sha256(original.read_bytes()).hexdigest()
    settings.update(acceptance=locked, required=[f"{s}.{t}" for s, ts in STAGES.items() if s != "environment" for t in ts],
                    jobs=[], processed=0)
    settings["thresholds"] = {suite: {key: settings.get("seed_configs", {}).get(suite, {}).get(key, default)
                                      for key, default in values.items()} for suite, values in THRESHOLDS.items()}
    settings["contract_hash"] = digest({"protocol": settings.get("protocol", "cairn-v1"),
                                        "acceptance": locked, "required": settings["required"],
                                        "goal": a["request"], "resources": settings["resources"],
                                        "thresholds": settings["thresholds"]})
    write(ws / "source" / "contract.json", {key: settings[key] for key in
          ("protocol", "acceptance", "required", "contract_hash", "resources", "budget", "thresholds")})
    if settings.get("node_health_url"):
        from kernel.experiment_runtime import probe
        write(ws / "evidence" / "environment.json", probe(settings))
    a["phase"] = "work"


def acceptance_error(a, root=None):
    root = Path(root or Path(a["workspace"]) / "impl")
    for relative, expected in a["experiment"]["acceptance"].items():
        try:
            path = local_path(root, relative)
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                return "锁定的验收定义或验收器被修改：" + relative
        except (ValueError, OSError):
            return "锁定的验收路径不可读取：" + relative
    return ""


def input_keys(suite, stage):
    if suite == "environment":
        return set()
    if stage in ("analyze", "baselines"):
        return {"batch"}
    if suite == "pause":
        if stage == "plan":
            return {"calibration"}
        if stage == "smoke":
            return {"plan"}
        if stage == "main":
            return {"plan", "acceptance"}
    return {"config", "batches"} if stage == "calibration-report" else {"config"}


def input_options(suite, stage, protocol="cairn-v1"):
    if suite == "environment" and stage == "unit-tests":
        return {"tests": list(UNIT_TESTS)}
    if stage.startswith("calibrate-"):
        return {"mode": stage.partition("-")[2]}
    if stage == "freeze":
        return {"out": None}
    if suite == "pause":
        plan = {"pairs": 20, "seed": 41001, "wait_seconds": [8, 9, 10]} if protocol == "cairn-pause-v2" else {"pairs": 10, "seed": 41001, "wait_seconds": [8, 9, 10, 11]}
        return {"observer-check": {"cycles": 20}, "calibrate": {"repeats": 5},
                "plan": plan}.get(stage, {})
    return {}


def validate_plan(a, root=None):
    root = Path(root or Path(a["workspace"]) / "impl")
    plan = read(local_path(root, PLAN))
    if not isinstance(plan, dict):
        raise ValueError("请先写 experiment-plan.json")
    for key in ("question", "hypotheses", "metrics", "controls", "analysis"):
        if not plan.get(key):
            raise ValueError("实验设计缺少 " + key)
    cases = plan.get("experiments")
    if not isinstance(cases, list) or not cases:
        raise ValueError("实验设计缺少 experiments")
    by_id = {}
    for case in cases:
        if not isinstance(case, dict) or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,79}", str(case.get("id", ""))):
            raise ValueError("实验编号无效")
        if case["id"] in by_id:
            raise ValueError("实验编号重复")
        if not isinstance(case.get("suite"), str) or not isinstance(case.get("stage"), str) or case["suite"] not in STAGES or case["stage"] not in STAGES[case["suite"]]:
            raise ValueError("实验使用了未登记的执行入口")
        if not isinstance(case.get("depends_on", []), list) or not isinstance(case.get("inputs", {}), dict):
            raise ValueError("实验依赖和输入格式无效：" + case["id"] + " 的 depends_on 必须为数组、inputs 必须为对象；实际为 "
                             + type(case.get("depends_on", [])).__name__ + "/" + type(case.get("inputs", {})).__name__)
        if any(not isinstance(d, str) for d in case.get("depends_on", [])):
            raise ValueError("依赖必须是实验编号")
        inputs = case.get("inputs", {})
        required = input_keys(case["suite"], case["stage"])
        options = input_options(case["suite"], case["stage"], a["experiment"].get("protocol", "cairn-v1"))
        if required - set(inputs) or set(inputs) - required - set(options):
            raise ValueError("实验输入字段不匹配：" + case["id"] + "，需要 " + str(sorted(input_keys(case["suite"], case["stage"]))))
        for key, value in inputs.items():
            if key in options and key != "out":
                # Existing plans retain their fingerprint; the host always runs
                # all four fixed tests, including for legacy two-test requests.
                if (case["suite"] == "environment" and case["stage"] == "unit-tests" and key == "tests"
                        and value == ["tests/unit/test_capability_bench.py", "tests/unit/test_pause_tradeoff.py"]):
                    continue
                if value != options[key]:
                    raise ValueError("请求改变了锁定的执行参数：" + key)
                continue
            if key == "batches":
                if not isinstance(value, list) or len(value) != 3 or any(not isinstance(v, str) for v in value):
                    raise ValueError("batches 必须是三个批次的路径")
            elif not isinstance(value, str) or not value.strip():
                raise ValueError("实验输入必须是非空路径字符串")
            if key == "out":
                local_path(root, value)
        by_id[case["id"]] = case
    stages = {f"{v['suite']}.{v['stage']}" for v in cases}
    if set(a["experiment"]["required"]) - stages:
        raise ValueError("实验设计遗漏必选阶段：" + ", ".join(sorted(set(a["experiment"]["required"]) - stages)))
    visiting, visited = set(), set()

    def visit(name):
        if name not in by_id or name in visiting:
            raise ValueError("实验依赖不存在或有环")
        if name in visited:
            return
        visiting.add(name)
        for dependency in by_id[name].get("depends_on", []):
            visit(dependency)
        visiting.remove(name)
        visited.add(name)
    for name in by_id:
        visit(name)
    def ancestors(name):
        result = set()
        pending = list(by_id[name].get("depends_on", []))
        while pending:
            current = pending.pop()
            if current in result:
                continue
            result.add(current)
            pending.extend(by_id[current].get("depends_on", []))
        return result
    for name, case in by_id.items():
        stage = case["suite"] + "." + case["stage"]
        previous = {by_id[v]["suite"] + "." + by_id[v]["stage"] for v in ancestors(name)}
        missing = set(REQUIRES.get(stage, [])) - previous
        if missing:
            raise ValueError("实验 " + name + " 的依赖图缺少必需前置阶段：" + ", ".join(sorted(missing)))
    return plan, by_id


def execution_commands(plan):
    commands = [{key: case.get(key, [] if key == "depends_on" else {}) for key in
                 ("id", "suite", "stage", "depends_on", "inputs")} for case in plan["experiments"]]
    for command in commands:
        if command["suite"] == "environment" and command["stage"] == "unit-tests":
            # All accepted input aliases invoke the same fixed host command.
            # Preserve the original fingerprint encoding for already measured batches.
            command["inputs"] = {"tests": ["tests/unit/test_capability_bench.py", "tests/unit/test_pause_tradeoff.py"]}
    return sorted(commands, key=lambda c: c["id"])


def measurement_commands(commands):
    """Normalize fixed host defaults and ordering between independent suites only.

    Environment and same-suite dependencies, real input paths and freeze aliases
    remain significant. Normalization never substitutes for plan validation.
    """
    suites = {c['id']: c['suite'] for c in commands}
    normalized = []
    for c in commands:
        fixed = set(input_options(c['suite'], c['stage'])) - {'out'}
        dependencies = [d for d in c['depends_on'] if not (
            c['suite'] in ('capability', 'pause') and suites.get(d) in ('capability', 'pause')
            and suites[d] != c['suite'])]
        normalized.append({**c, 'depends_on': sorted(dependencies),
                           'inputs': {k: v for k, v in c['inputs'].items() if k not in fixed}})
    return normalized


def execution_digest(a, root=None):
    from kernel import workflow_host, ownership
    root = Path(root or Path(a["workspace"]) / "impl")
    plan, _ = validate_plan(a, root)
    tree = workflow_host.tree_digest(root, lambda name: ownership.is_noise(name) or name in (PLAN, "REPORT.md"))
    commands = execution_commands(plan)
    if a.get('log_dir'):
        snapshots = Path(a['log_dir']).parents[1] / 'state/experiments' / a['id']
        for previous in dict.fromkeys(j.get('digest') for j in a['experiment']['jobs'] if j.get('digest')):
            try:
                baseline = read(snapshots / previous / 'project' / PLAN)
                prior_commands = execution_commands(baseline) if isinstance(baseline, dict) else None
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if prior_commands is not None and measurement_commands(prior_commands) == measurement_commands(commands):
                # Reuse only after proving the current complete source tree plus
                # the protected original plan reproduces the recorded fingerprint.
                # Receipts and measured data retain their original hashes.
                candidate = digest({'source': tree, 'experiments': prior_commands})
                if candidate == previous:
                    return previous
    return digest({"source": tree, "experiments": commands})


def successful_jobs(a, code_digest):
    return [j for j in a["experiment"]["jobs"] if j.get("status") == "passed"
            and j.get("digest") == code_digest and j.get("contract_hash") == a["experiment"]["contract_hash"]]


def job_feedback(job):
    """Keep the full receipt on disk; large artifact manifests do not belong in argv."""
    visible = "../evidence/" + Path(job["directory"]).name
    summary = {key: job.get(key) for key in ("case", "stage_key", "status", "seconds", "exit_code", "digest", "contract_hash")}
    summary.update(error=str(job.get("error", ""))[:4096], receipt=visible + "/receipt.json",
                   artifacts_directory=visible + "/artifacts", artifact_files=len(job.get("artifacts", {})))
    result = job.get("result", {})
    summary["result"] = result if len(json.dumps(result, ensure_ascii=False).encode()) <= 8192 else {
        "status": result.get("status"), "details": "完整结果见原始收据"}
    return summary


def prompt(a, message=""):
    task = a["experiment"]
    reusable = []
    if task.get('jobs'):
        try:
            reusable = list(dict.fromkeys(j['case'] for j in successful_jobs(a, execution_digest(a))))
        except (OSError, ValueError):
            pass
    return ("你是 SIA 的自主实验负责人。需求：" + a["request"] + "\n"
            "本次是 Cairn 两组真实实验。先阅读 ../source/contract.json 和项目实验文档，自主设计实验，"
            "优先读取 eval/capability_bench/README.md、eval/pause_tradeoff/REFINEMENT_ZH.md 和对应配置，"
            "批量读取必要材料，及时写方案；不必在设计前穷尽全仓库实现。"
            "在 experiment-plan.json 写 question、hypotheses、metrics、controls、analysis、experiments。"
            "每项实验写 id、suite(capability/pause/environment)、stage、depends_on、inputs。"
            "你决定实验设计、配置、实现、诊断与补充实验，目标和验收条件固定。"
            "宿主已核验当前源码/命令匹配的历史通过作业（运行时及上游证据仍须匹配）：" + json.dumps(reusable, ensure_ascii=False) + "。"
            "优先推进未通过项；这些已核验的有效结果无需因补全固定默认参数或跨组排序改写而重跑。"
            "启动新的暂停组实测前，校准runtime须与当前宿主匹配；WSL重启或实际节点配置变化导致不匹配时，"
            "重新校准并重做依赖该校准的基线/计划/smoke，不把旧通过标记当作当前运行时的证明。"
            "锁定的验收文件保持原样；实施修复写在其他实现文件。"
            "先调查环境与已有配置，再设计；不得假设上次通过的结果仍有效。"
            "资源范围：" + json.dumps(task["resources"], ensure_ascii=False) + "\n"
            "Windows内存短暂低于门槛时，可提交已准备好的下一项合法作业；宿主会自动短时复检，"
            "达标才启动，持续不足才提问。不要仅因模型调用期间的瞬时低内存反复要求用户维护或清缓存。"
            "本次网关按已登记的文本价格计费；用CSV/JSON/日志/DOM分析结果，图像保留为本地产物，"
            "不要通过Read等工具把PNG或其他多模态内容放进模型上下文。"
            "完成一轮后写 .sia/result.json："
            '{"experiment":{"action":"run","case":"实验编号"}} 请求运行，执行前自动独立审查；'
            '{"experiment":{"action":"review"}} 请求审查设计；'
            '{"experiment":{"action":"finish"}} 请求最终验收；'
            '{"experiment":{"action":"blocked","reason":"根本限制、证据和需要用户做的具体事"}}。'
            "可用的既有配置在 experiment-inputs/，只复用配置，不复用旧结果。"
            "执行入口的 inputs：普通阶段用 config；capability calibration-report 用 config 和 batches(3个批次路径)；"
            "freeze 生成 frozen.json；analyze/baselines 用 batch；pause plan 用 calibration；"
            "pause smoke 用 plan，pause main 用 plan 和 acceptance。"
            "运行输入路径使用项目相对路径，或 @实验编号/相对路径引用同一版本先前成功作业的 artifacts/。"
            "作业通常生成 batch/；pause plan 生成 plan.json，smoke 回执位于 batch/acceptance.json。"
            "所有必选项的 suite.stage 见 contract.json.required。输出配置的 output 使用项目相对路径。"
            "修复实现后可增加 environment.unit-tests、build-node、restart-node 操作；"
            "unit-tests 始终运行原README P1的能力/远程执行/层测试及暂停组测试，无需改写已有合法inputs；"
            "build-node 构建节点镜像，restart-node 仅重建专用 fc-node。"
            "inspect-node 返回非敏感运行配置。采样校准要用 metrics-off/metrics-1s/metrics-200ms 切换真实节点采样，"
            "每次切换后使用对应 calibrate 模式；能力组正式实验使用校准报告选定并已冻结的真实采样间隔，"
            "若选1s须按原P3重新完成匹配的smoke/pilot；暂停组开始前恢复metrics-200ms。不能只修改请求参数冒充节点已切换。"
            "这些操作同样先独立审查、核对空闲和资源，不操作其他服务。"
            "运行产生的 ../evidence/ 是只读事实，失败也保留；读原始记录、区分执行故障和方案效果，"
            "自主纠错并再次实验；所有必选验收都通过且 REPORT.md 写清结论与限制才请求 finish。"
            "finish后宿主从已取证原始记录重算数值，生成正式报告并交独立终审，再自动导出完整证据包。"
            "你的REPORT.md保留为原稿；正式报告采用有原始数据出处的重算指标，自由文本不作为已证明的数值结论。"
            "需要用户回答时写 .sia/question.md 并结束本轮。只问目标、取舍与确需用户操作的问题。\n"
            + ("最新宿主作业（完整收据和原始数据在所列路径）："
               + json.dumps(job_feedback(task["jobs"][-1]), ensure_ascii=False) + "\n" if task.get("jobs") else "")
            + message)


def call(a, role, step, message):
    if a["experiment"].get("node_health_url"):
        from kernel.experiment_runtime import probe
        environment = probe(a["experiment"])
        write(Path(a["workspace"]) / "evidence/environment.json", environment)
        message += "\n宿主本轮最新环境观察（以此替代历史快照）：" + json.dumps(environment, ensure_ascii=False)
    return {"next": {"role": role, "step": step, "prompt": message, "continue": True}}


def next_step(k, a, cfg=None, time_left=None):
    from kernel import workflow_host
    task = a["experiment"]
    if task.get('delivery_blocker'):
        blocker = task['delivery_blocker']
        workflow_host.decision_maker(k).ask(blocker['text'], '交付需要用户处理',
            a['id'] + ':delivery:' + digest(blocker), attempt=a)
        task.pop('delivery_blocker', None)
        k._save(a)
    history = a["history"]
    calls = a.get("calls", [])
    last_call = calls[-1] if calls else {}
    if task.get("agent_retry_wait"):
        answer = workflow_host.decision_maker(k).ask(task["agent_retry_wait"], "模型连接故障",
                   a["id"] + ":model-error:" + str(len(calls)), attempt=a)
        task.pop("agent_retry_wait", None)
        task["agent_errors"] = 0
        k._save(a)
        return call(a, last_call.get("role", "implementer"), last_call.get("step", "experiment-design"),
                    "模型连接问题的用户答复：" + answer + "。复用已有现场继续刚才的工作。")
    if last_call.get("outcome") == "error" and task.get("agent_errors", 0):
        return call(a, last_call.get("role", "implementer"), last_call.get("step", "experiment-design"),
                    "上一轮模型调用失败，正在自动重试。复用现有现场和材料继续原来的职责，不重置实验。")
    if (last_call.get("outcome") in ("stopped", "time_limit", "quota", "login", "checkpoint")
            and last_call.get("session") and last_call.get("state_dir") and not last_call.get("handoff_consumed")):
        zone = Path(a["workspace"]) / ("impl" if last_call["role"] == "implementer" else "review")
        raw = workflow_host._take(zone, "result.json")
        try:
            recovered = json.loads(raw or "null")
        except ValueError:
            recovered = None
        if isinstance(recovered, dict) and ("experiment" in recovered or recovered.get("verdict") in ("pass", "fail")):
            history.append({"role": last_call["role"], "step": last_call.get("step", "experiment-design"),
                            "ok": True, "result": recovered, "session": last_call["session"],
                            "state_dir": last_call["state_dir"], "output": "恢复中断前已写下的交接请求"})
            last_call["handoff_consumed"] = True
            k._save(a)
        else:
            instruction = ("尽快完成已有审查，在 .sia/result.json 写 verdict 和具体 report；不要修改实现或验收文件。"
                           if last_call["role"] == "reviewer" else "下一步优先写出实验方案和明确的 .sia/result.json 请求。")
            step = call(a, last_call["role"], last_call.get("step", "experiment-design"),
                        "资源暂停已解除。继续同一会话，复用已读材料和已有文件，不重新扫描仓库。"
                        + instruction)
            step["next"]["_resume"] = {"session": last_call["session"], "state_dir": last_call["state_dir"]}
            return step
    last = history[-1] if history else {}
    if last.get("kernel") == "review_copy":
        delivery_context = ""
        if task.get("pending", {}).get("action") == "finish":
            from kernel import experiment_delivery
            try:
                prepared = experiment_delivery.prepare(k, a)
            except OSError as exc:
                return delivery_wait(k, a, cfg, time_left, exc)
            except (ValueError, KeyError, TypeError) as exc:
                task.pop("pending", None)
                k._save(a)
                return call(a, "implementer", "experiment-analyze", prompt(a, "最终数值核验未通过：" + str(exc)))
            directory = "../evidence/finalization/" + prepared['digest']
            delivery_context = ("本轮为最终验收。宿主已从原始记录重算数值；请审查 " + directory
                + "/REPORT.md、facts.json和report-audit.json，并对照原始收据。"
                "正式报告由这些重算事实生成，原智能体自由文本报告另行保留，不视为全部数值已经核验。"
                "核对单位、百分比、均值/中位数、配对区间、失败和限制；发现不一致必须拒绝。"
                "证据包将在本次审查通过后由宿主原子发布，发布失败不得宣布完成。")
        return call(a, "reviewer", "experiment-review",
                    "独立审查 copy/ 中的实验设计、配置、实现改动，对照 ../source/contract.json 和原始验收材料。"
                    "核对实验公平性、采样/失败/清理记录、依赖、真实环境需求、原始证据和结论。"
                    "检查代码是否伪造结果、跳过阶段或弱化门槛；宿主实验操作会拥有实验部署权限，"
                    "因此也审查是否读取无关文件或操作非本批资源。不能修改实现。"
                    "copy/只读，额外核验脚本写在审查区其他位置。审查沙箱没有Docker和宿主Python依赖，"
                    "需要运行项目测试时要求动手方增加environment.unit-tests，不要反复安装或绕过隔离。"
                    + ("本轮是最终验收。" if task.get('pending', {}).get('action') == 'finish'
                       else "本轮是方案/代码审查，不是执行许可或最终验收。") +
                    "动态的Windows内存、节点占用由宿主在实际启动作业前重新硬核验；"
                    "不要仅因审查期间模型自身占用内存造成的ready=false否决结构正确且安全的方案，也不能宣布实际作业已通过。"
                    "仍须核对配置没有超出资源范围、所有验收定义完整、依赖正确；资源不满足时宿主会等待，不能绕过或降低门槛。"
                    "宿主登记入口的固定语义：unit-tests始终运行能力/远程执行/层/暂停四份原始测试，"
                    "不注入线上凭据，要求原始JUnit证明每份实际执行且无失败；合法inputs写法不改变该范围。"
                    "wrapper先调用Cairn原始freeze门控，成功后才run真实生成的冻结配置；未冻结的wrapper输入配置是合法的。"
                    "本次模型计费仅登记文本；读取JSON/CSV/JUnit/日志核验，图像作为本地文件产物保留，不上传模型。"
                    "如果请求最终验收，必须确认 REPORT.md 的发现由完整证据支持。" + delivery_context +
                    '写 .sia/result.json：{"verdict":"pass"或"fail","report":"具体核验与理由"}。'
                    "待执行请求：" + json.dumps(task.get("pending", {}), ensure_ascii=False))
    if last.get("role") == "reviewer" and task.get("processed", -1) != len(history):
        task["processed"] = len(history)
        verdict = last.get("result") or {}
        if not last.get("ok") or verdict.get("verdict") != "pass":
            task.pop("pending", None)
            k._save(a)
            return call(a, "implementer", "experiment-revise", prompt(a, "独立审查未通过：" + str(verdict)))
        copies = [h for h in history if h.get("kernel") == "review_copy" and h.get("ok")]
        seen = copies[-1]["data"]
        if seen.get("digest") != workflow_host.impl_digest(a, Path(a["workspace"]) / "impl"):
            return call(a, "implementer", "experiment-revise", prompt(a, "审查期间实现变化，请重新交审。"))
        task["reviewed_digest"] = seen["digest"]
        task["reviewed_executables"] = workflow_host.executables(Path(a["workspace"]) / "impl")
        if task.get("pending", {}).get("action") == "finish":
            task["reviewed_report_digest"] = task["delivery_prepared"]["digest"]
        k._save(a)
    pending = task.get("pending")
    if pending and pending["action"] == "blocked":
        answer = workflow_host.decision_maker(k).ask(pending["reason"], "实验需要用户处理",
                   a["id"] + ":experiment-blocked:" + digest(pending), attempt=a)
        task.pop("pending", None)
        k._save(a)
        return call(a, "implementer", "experiment-recheck", prompt(a, "用户答复：" + answer))
    if pending and task.get("reviewed_digest"):
        error = acceptance_error(a)
        if error:
            task.pop("pending", None)
            return call(a, "implementer", "experiment-revise", prompt(a, error))
        if pending["action"] == "finish":
            from kernel import experiment_delivery
            error = science_gate(k, a) or experiment_delivery.review_error(a)
            if not error:
                try:
                    delivered = experiment_delivery.publish(k, a, time_left)
                except InterruptedError as exc:
                    return {"waiting": str(exc)}
                except OSError as exc:
                    return delivery_wait(k, a, cfg, time_left, exc)
                except (ValueError, KeyError, TypeError) as exc:
                    error = '交付核验未通过：' + str(exc)
                else:
                    return {"done": {"ok": True, "summary": "两组实验和自动交付全部通过；报告：" + delivered['report']}}
            task.pop("pending", None)
            k._save(a)
            return call(a, "implementer", "experiment-analyze", prompt(a, error))
        if pending["action"] == "run":
            from kernel import experiment_runtime
            try:
                job = experiment_runtime.execute(k, a, pending["case"], time_left)
            except experiment_runtime.NeedsUser as e:
                workflow_host.decision_maker(k).ask(str(e), "实验执行阻塞", a["id"] + ":experiment:" + digest(pending), attempt=a)
                task.pop("pending", None)
                k._save(a)
                return call(a, "implementer", "experiment-recheck", prompt(a, "用户已答复，请检查阻塞是否解除。"))
            except (ValueError, OSError) as e:
                task.pop("pending", None)
                k._save(a)
                return call(a, "implementer", "experiment-debug", prompt(a, "执行请求被拒绝：" + str(e)))
            task.pop("pending", None)
            k._save(a)
            return call(a, "implementer", "experiment-analyze", prompt(a, "宿主作业已结束，请基于最新作业原始数据分析并继续。"))
        task.pop("pending", None)
        k._save(a)
        return call(a, "implementer", "experiment-design", prompt(a, "设计审查通过；选择下一项实验。"))
    if last.get("role") == "implementer" and task.get("processed", -1) != len(history):
        task["processed"] = len(history)
        request = (last.get("result") or {}).get("experiment") or {}
        if not isinstance(request, dict):
            return call(a, "implementer", "experiment-design", prompt(a, "experiment 请求需要 JSON 对象"))
        if request.get("action") not in ("run", "review", "finish", "blocked"):
            return call(a, "implementer", "experiment-handoff", prompt(a,
                        "上一轮未收到有效的 .sia/result.json 交接文件，因此没有调度新作业。"
                        "继续已有方案和证据，不重新调查仓库；先用写文件工具实际写入下一步请求，"
                        '例如 {"experiment":{"action":"run","case":"计划中已有的实验编号"}}，然后结束。'
                        "自然语言中声称已请求不构成交接。"))
        if request.get("action") == "blocked":
            task["pending"] = {"action": "blocked", "reason": str(request.get("reason") or "请说明阻塞原因"),
                               "requested_at": len(history)}
            k._save(a)
            return next_step(k, a, cfg, time_left)
        if request.get("action") in ("run", "review", "finish"):
            try:
                error = acceptance_error(a)
                if error:
                    raise ValueError(error)
                _, cases = validate_plan(a)
                if request["action"] == "run" and request.get("case") not in cases:
                    raise ValueError("请求的实验编号不在设计中")
            except (ValueError, OSError) as e:
                return call(a, "implementer", "experiment-design", prompt(a, str(e)))
            task["pending"] = {**request, "requested_at": len(history)}
            task.pop("reviewed_digest", None)
            k._save(a)
            return {"kernel": {"op": "review_copy", "step": "experiment-review-copy"}}
    return call(a, "implementer", "experiment-design", prompt(a, "请基于已有证据推进，并写明确的下一步请求。"))


def delivery_wait(k, a, cfg, time_left, error):
    task = a['experiment']
    task['delivery_failures'] = task.get('delivery_failures', 0) + 1
    task['delivery_blocker'] = {'sequence': task['delivery_failures'],
        'text': '报告或证据包读写失败，现场已保留。请检查目标磁盘空间及权限：' + str(error)}
    k._save(a)
    return next_step(k, a, cfg, time_left)


def done_gate(k, a, root=None):
    try:
        from kernel import experiment_delivery
        return (science_gate(k, a, root) or experiment_delivery.review_error(a)
                or experiment_delivery.package_error(a))
    except (OSError, ValueError, TypeError, KeyError) as e:
        return "实验验收材料无法核验：" + str(e)


def science_gate(k, a, root=None, require_review=True):
    from kernel import workflow_host
    root = Path(root or Path(a["workspace"]) / "impl")
    task = a["experiment"]
    error = acceptance_error(a, root)
    if error:
        return error
    code_digest = workflow_host.impl_digest(a, root)
    if require_review and (task.get("reviewed_digest") != code_digest or task.get("reviewed_executables") != workflow_host.executables(root)):
        return "当前实现尚未经过独立审查，或审查后又被修改"
    jobs = successful_jobs(a, execution_digest(a, root))
    passed = {j["stage_key"] for j in jobs}
    missing = set(task["required"]) - passed
    if missing:
        return "当前源码版本尚有未通过的必选实验：" + ", ".join(sorted(missing))
    _, cases = validate_plan(a, root)
    pending_cases = set(cases) - {j["case"] for j in jobs}
    if pending_cases:
        return "当前设计中尚有未完成的实验：" + ", ".join(sorted(pending_cases))
    if not any(j["stage_key"] == "environment.unit-tests" and j.get("test_paths") == list(UNIT_TESTS) for j in jobs):
        return "请重新运行 environment.unit-tests：须覆盖原始README P1的能力、远程执行、层测试及暂停组测试。"
    for job in jobs:
        receipt = read(Path(job["directory"]) / "receipt.json")
        if receipt != job or not receipt or receipt.get("status") != "passed":
            return "宿主作业收据缺失或不匹配"
        for relative, checksum in job.get("artifacts", {}).items():
            path = local_path(Path(job["directory"]) / "artifacts", relative)
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != checksum:
                return "真实实验产物在执行后发生变化"
    report = local_path(root, "REPORT.md")
    if not report.is_file() or not report.read_text(encoding="utf-8").strip():
        return "缺少实验结论 REPORT.md"
    return ""


def drive(k, a, cfg, adapter):
    from kernel import experiment_runtime, workflow_host, decision
    if a["experiment"].get("node_health_url"):
        write(Path(a["workspace"]) / "evidence/environment.json", experiment_runtime.probe(a["experiment"]))
    try:
        experiment_runtime.recover(a, k)
    except experiment_runtime.NeedsUser as e:
        try:
            workflow_host.decision_maker(k).ask(str(e), "上次作业清理", a["id"] + ":recover", attempt=a)
        except decision.Waiting:
            pass
        k._finish(a, "waiting", str(e))
        return 3, str(e)
    code, text = k._drive(a, cfg, adapter)
    if not code:
        a["phase"] = "done"
        k._finish(a, "succeeded", "自主实验与自动交付全部通过；报告：" + a['experiment']['delivery']['report'])
    return code, text
