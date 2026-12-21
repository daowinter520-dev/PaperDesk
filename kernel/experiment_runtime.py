"""受控宿主实验执行器：只执行登记入口和独立审查过的源码快照。

Docker/CP 属于宿主实验操作权限，不给智能体。宿主入口有副作用，禁止任意 shell/argv，
只能在专用节点空闲时启动；每次执行使用新的输出目录，中断结果永不算成功。
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from kernel import experiments as E, workflow_host, zone_copy


class NeedsUser(Exception):
    pass


# Cairn's interactive helper wraps Docker in sudo. The experiment account already
# has Docker access; run only that exact wrapper without an interactive password.
# Never delegate arbitrary sudo commands or inherit an authentication prompt.
DOCKER_SHELL = ('sudo() { if [[ "${1:-}" == --preserve-env=METRICS_ENABLED,METRICS_EVERY_S ]]; '
                'then shift; fi; [[ "${1:-}" == docker ]] || return 126; "$@"; }; ')


def windows_memory():
    """Compile the kernel-owned probe once, then query Windows without WMI or a shell."""
    source = Path(__file__).with_name("windows_memory.cs")
    fingerprint = hashlib.sha256(source.read_bytes()).hexdigest()[:16]
    cache = source.parent.parent / ".sia" / "probes"
    cache.mkdir(parents=True, exist_ok=True)
    binary = cache / ("windows-memory-" + fingerprint + ".exe")
    if not binary.exists():
        compiler = next((p for p in ("/mnt/c/Windows/Microsoft.NET/Framework64/v4.0.30319/csc.exe",
                                    "/mnt/c/Windows/Microsoft.NET/Framework/v4.0.30319/csc.exe") if Path(p).is_file()), None)
        if compiler is None:
            raise OSError("Windows .NET compiler is unavailable for the read-only memory probe")
        def native_path(path):
            result = subprocess.run(["wslpath", "-w", str(path)], capture_output=True, text=True, timeout=5, check=True)
            return result.stdout.strip()
        temporary = binary.with_name(binary.stem + "." + str(os.getpid()) + ".exe")
        compiled = subprocess.run([compiler, "/nologo", "/target:exe", "/out:" + native_path(temporary), native_path(source)],
                                  capture_output=True, text=True, errors="replace", timeout=30)
        if compiled.returncode or not temporary.is_file():
            raise OSError("Windows memory probe compilation failed")
        temporary.replace(binary)
    measured = subprocess.run([str(binary)], capture_output=True, text=True, timeout=10, check=True)
    result = json.loads(measured.stdout)
    if (type(result.get("available_bytes")) is not int or type(result.get("total_bytes")) is not int
            or not 0 <= result["available_bytes"] <= result["total_bytes"] or not result["total_bytes"]):
        raise ValueError("Invalid Windows memory measurement")
    return result


def probe(settings):
    result = {"platform": sys.platform, "cpu_count": os.cpu_count(), "observed_at": datetime.now(timezone.utc).isoformat()}
    if sys.platform != "linux":
        result.update(ready=False, reason="真实 Cairn 实验需要进入已有 Linux/WSL 执行环境")
        return result
    values = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        name, number = line.split(":", 1)
        if name in ("MemAvailable", "MemTotal", "SwapFree", "SwapTotal"):
            values[name] = int(number.split()[0]) * 1024
    result["memory"] = values
    result["kvm_present"] = Path("/dev/kvm").exists()
    try:
        opener = build_opener(ProxyHandler({}))
        with opener.open(settings["node_health_url"], timeout=5) as response:
            health = json.load(response)
        result["node"] = {k: health.get(k) for k in ("ok", "vms_total", "fenced", "jail")}
    except Exception as e:
        result.update(ready=False, reason="无法读取节点健康状态：" + type(e).__name__)
        return result
    minimum = settings["resources"]["min_available_mib"] * 1024 ** 2
    reasons = []
    if "microsoft" in os.uname().release.lower():
        try:
            measured = windows_memory()
            result["windows_available_mib"] = measured["available_bytes"] / 1024 ** 2
            result["windows_memory_source"] = measured["source"]
            result["windows_observed_at"] = measured["observed_at"]
            if result["windows_available_mib"] < settings["resources"].get("windows_min_available_mib", 3072):
                reasons.append("Windows 可用内存不足3 GiB；请释放内存后续做")
        except (OSError, ValueError, subprocess.SubprocessError):
            result["windows_memory_check"] = "unavailable"
            reasons.append("无法核验 Windows 内存余量，请检查 WSL 互操作或从 Windows 执行资源检查")
    if values["MemAvailable"] < minimum:
        reasons.append("WSL 可用内存低于本次预留要求")
    if health.get("ok") is not True or health.get("fenced") is not False or health.get("jail") is not True:
        reasons.append("节点必须健康、未 fenced 且启用 JAIL")
    if health.get("vms_total") != 0:
        reasons.append("专用节点仍有其他 VM；等待原任务完成，不能删除或重启它")
    result.update(ready=not reasons, reason="；".join(reasons))
    return result


def base_environment():
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR")}
    env.update(PYTHONUNBUFFERED="1", PYTHONNOUSERSITE="1", OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")
    return env


def host_environment(settings):
    env = base_environment()
    helper = settings.get("environment_file")
    if helper:
        path = Path(helper)
        if hashlib.sha256(path.read_bytes()).hexdigest() != settings["environment_hash"]:
            raise NeedsUser("宿主环境配置文件已变化，请重新登记配置后继续，避免使用未知凭据或部署")
        script = ('set -e; ' + DOCKER_SHELL + 'source "$1/deploy/cluster-shell.sh" center "$2" >/dev/null; '
                  'set -a; source "$3" >/dev/null; '
                  '/usr/bin/python3 -c \'import os,json; print(json.dumps(dict(os.environ)))\'')
        try:
            p = subprocess.run(["/bin/bash", "--noprofile", "--norc", "-c", script, "sia",
                                settings["project"], settings["compose_project"], str(path)],
                               cwd=settings["project"], env=env, stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            raise NeedsUser("宿主环境配置加载超过60秒，未启动实验；请检查现有Docker/认证服务响应（未显示凭据）。") from None
        if p.returncode:
            raise NeedsUser("原有实验环境脚本加载失败；请检查部署配置（未显示凭据或原始脚本输出）")
        try:
            loaded = json.loads(p.stdout.splitlines()[-1])
        except (ValueError, IndexError):
            raise NeedsUser("宿主环境脚本没有返回有效配置") from None
        env.update({k: v for k, v in loaded.items() if k.startswith("CAIRN_") or k in
                    ("CP_TOKEN", "CP_TOKEN_FILE", "NODE_TOKEN", "NODE_TOKEN_FILE")})
    return env


def reference(a, snapshot, value, code_digest):
    if not isinstance(value, str):
        raise ValueError("实验输入路径必须是字符串")
    if value.startswith("@"):
        case, sep, relative = value[1:].partition("/")
        if not sep:
            raise ValueError("作业引用格式为 @实验编号/产物相对路径")
        jobs = [j for j in E.successful_jobs(a, code_digest) if j["case"] == case]
        if not jobs:
            raise ValueError("引用的作业尚未在当前版本通过：" + case)
        return E.local_path(Path(jobs[-1]["directory"]) / "artifacts", relative)
    return E.local_path(snapshot, value)


def command(a, case, snapshot, artifacts, code_digest):
    suite, stage, inputs = case["suite"], case["stage"], case.get("inputs", {})
    if suite == "environment":
        if stage == "unit-tests":
            return [a["experiment"]["python"], "-m", "pytest", "-q", *E.UNIT_TESTS,
                    "--junitxml", str(artifacts / "unit-tests.xml")]
        if stage == "build-node":
            return ["docker", "build", "-t", "fc-node:dev", "-f", "node/Dockerfile", "."]
        if stage == "inspect-node" or stage.startswith("metrics-"):
            script = ("import os,json; print(json.dumps({k:os.environ.get(k) for k in "
                      "('METRICS_ENABLED','METRICS_EVERY_S','METRICS_POINTS','JAIL','MAX_VMS','MAX_MEM_MIB')}))")
            inspect = ["docker", "exec", a["experiment"].get("node_container", "cairn-bench-fc-node-1"), "python3", "-c", script]
            if stage == "inspect-node":
                return inspect
            try:
                actual = subprocess.run(inspect, capture_output=True, text=True, timeout=10, check=True)
                values = json.loads(actual.stdout)
                enabled, interval = {"metrics-off": ("0", .2), "metrics-1s": ("1", 1),
                                     "metrics-200ms": ("1", .2)}[stage]
                if (values.get('METRICS_ENABLED') == enabled and float(values.get('METRICS_EVERY_S', 'nan')) == interval
                        and values.get('METRICS_POINTS') == '6000'):
                    return inspect
            except (OSError, ValueError, TypeError, subprocess.SubprocessError):
                raise ValueError('无法核验专用节点实际采样配置，保留现场而不盲目重建节点') from None
        if stage == "restart-node" or stage.startswith("metrics-"):
            sampling = {"metrics-off": "export METRICS_ENABLED=0 METRICS_EVERY_S=0.2 METRICS_POINTS=6000; ",
                        "metrics-1s": "export METRICS_ENABLED=1 METRICS_EVERY_S=1 METRICS_POINTS=6000; ",
                        "metrics-200ms": "export METRICS_ENABLED=1 METRICS_EVERY_S=0.2 METRICS_POINTS=6000; "}.get(stage, "")
            return ["/bin/bash", "--noprofile", "--norc", "-c",
                    'set -e; ' + DOCKER_SHELL + 'source "$1/deploy/cluster-shell.sh" center "$2" >/dev/null; '
                    + sampling + 'cpc up -d --no-deps --force-recreate fc-node',
                    "sia", a["experiment"]["project"], a["experiment"]["compose_project"]]
        raise ValueError("未登记的宿主操作")
    module = "eval.capability_bench" if suite == "capability" else "eval.pause_tradeoff"
    ref = lambda name: str(reference(a, snapshot, inputs[name], code_digest))
    output = lambda name: str(artifacts / name)
    if "config" in inputs:
        config = E.read(Path(ref("config")))
        if not isinstance(config, dict):
            raise ValueError("实验配置必须是 JSON 对象")
        if "output" in config:
            E.local_path(snapshot, config["output"])
        for name, threshold in a["experiment"].get("thresholds", {}).get(suite, {}).items():
            if name in config and config[name] != threshold:
                raise ValueError("配置改变了锁定的验收阈值：" + name)
        resource = a["experiment"]["resources"]
        memory = (config.get("work_mem_mib", 2048) + 512 if suite == "capability"
                  else config.get("a_mem_mib", 2048) + config.get("b_mem_mib", 512))
        cpus = (config.get("work_vcpu", 2) + 1 if suite == "capability" else 2 * config.get("vcpu", 2))
        if memory > resource["memory_mib"] or cpus > resource["cpu"]:
            raise ValueError("实验 VM 配置超过本次资源范围")
    if suite == "capability":
        if stage in ("doctor", "freeze"):
            args = [stage, "--config", ref("config")]
            if stage == "freeze":
                args += ["--out", output("frozen.json")]
        elif stage == "calibration-report":
            args = [stage, "--config", ref("config"), "--inputs"] + [
                str(reference(a, snapshot, v, code_digest)) for v in inputs["batches"]]
            if len(inputs["batches"]) != 3:
                raise ValueError("采样校准需要三个模式的原始批次")
        elif stage == "analyze":
            shutil.copytree(ref("batch"), artifacts / "analysis-input")
            args = [stage, "--input", output("analysis-input")]
        else:
            # Cairn's --batch-dir selects an existing batch and requires --resume; new runs choose fresh IDs.
            args = ["calibrate" if stage.startswith("calibrate-") else "run", "--config", ref("config")]
            if stage.startswith("calibrate-"):
                args += ["--mode", stage.partition("-")[2]]
            else:
                config = E.read(Path(ref("config")))
                if config.get("stage") != stage:
                    raise ValueError("配置 stage 必须与请求的实验阶段一致")
    else:
        if stage in ("check", "observer-check", "calibrate"):
            args = [stage, "--config", ref("config"), "--out", output("result.json" if stage == "check" else "batch")]
            if stage == "observer-check":
                args += ["--cycles", "20"]
            if stage == "calibrate":
                args += ["--repeats", "5"]
        elif stage in ("baselines", "analyze"):
            shutil.copytree(ref("batch"), artifacts / "analysis-input")
            args = [stage, "--input", output("analysis-input")]
        elif stage == "plan":
            protocol = a["experiment"].get("protocol", "cairn-v1")
            pairs, waits = ((20, ("8", "9", "10")) if protocol == "cairn-pause-v2"
                            else (10, ("8", "9", "10", "11")))
            args = ["plan", "--calibration", ref("calibration"), "--pairs", str(pairs), "--seed", "41001",
                    "--wait-seconds", *waits, "--out", output("plan.json")]
        else:
            args = ["run" if stage == "main" else stage, "--plan", ref("plan"), "--out", output("batch")]
            if stage == "main":
                args += ["--acceptance", ref("acceptance")]
    if suite == "capability" and stage == "wrapper":
        # The documented wrapper protocol freezes its own matrix using the real
        # smoke/pilot/calibration receipts, then runs that generated configuration.
        boot = ("import importlib,sys; sys.path.insert(0,sys.argv.pop(1)); "
                "cli=importlib.import_module(sys.argv.pop(1)); config,out=sys.argv[1:]; "
                "rc=cli.main(['freeze','--config',config,'--out',out]); "
                "raise SystemExit(rc or cli.main(['run','--config',out]))")
        return [a["experiment"]["python"], "-I", "-c", boot, str(snapshot), module + ".__main__",
                ref("config"), output("frozen-wrapper.json")]
    boot = "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module(sys.argv.pop(1),run_name='__main__')"
    return [a["experiment"]["python"], "-I", "-c", boot, str(snapshot), module, *args]


def parse_result(path):
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    decoder = json.JSONDecoder()
    found = None
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, end = decoder.raw_decode(text[index:])
            if isinstance(value, dict) and not text[index + end:].strip():
                found = value
                break
        except ValueError:
            continue
    return found or {"status": "invalid", "error": "执行器没有返回最终 JSON 结果"}


def verify(case, result, artifacts):
    """退出码和程序自报不足以放行；核对磁盘上的完整批次与原始记录。"""
    suite, stage = case["suite"], case["stage"]
    if result.get("status") not in ("passed", "completed"):
        return "实验入口没有通过：" + str(result.get("error") or result.get("status"))
    if suite == "environment" and stage == "unit-tests":
        try:
            tests = ET.parse(Path(artifacts) / "unit-tests.xml").findall(".//testcase")
        except (OSError, ET.ParseError):
            return "单元测试缺少可读取的原始JUnit记录"
        executed = [t for t in tests if t.find("skipped") is None]
        if any(t.find("failure") is not None or t.find("error") is not None for t in tests):
            return "原始JUnit记录仍有测试失败"
        if any(not any(Path(p).stem in t.get("classname", "").split(".") for t in executed) for p in E.UNIT_TESTS):
            return "四份原始测试没有各自的实际执行记录，不能用空收集或全部跳过代替通过"
    batch = Path(artifacts) / "batch"
    if suite == "capability" and stage == "doctor":
        checks = result.get("checks", [])
        if not checks or any(c.get("passed") is not True for c in checks):
            return "doctor的真实环境检查未全部通过"
        if not any(c.get("name") == "real_dual_vm_probe" and c.get("passed") is True for c in checks):
            return "缺少真实双沙箱探针验收"
        manifest = E.read(batch / "manifest.json", {})
        rows = [E.read(p) for p in batch.glob("artifacts/*/run.json")]
        if (manifest.get("status") != "probe_completed" or manifest.get("measurement_kind") != "probe"
                or len(rows) != 1 or rows[0].get("status") != "success" or rows[0].get("verified") is not True
                or rows[0].get("cleanup_complete") is not True):
            return "doctor缺少完整的真实探针原始记录和清理证据"
    if stage in ("smoke", "pilot", "main", "wrapper") or stage.startswith("calibrate-") or (suite == "pause" and stage == "calibrate"):
        manifest = E.read(batch / "manifest.json", {})
        if manifest.get("status") not in ("passed", "completed"):
            return "实际批次尚未完整通过"
        expected = ({"smoke": 12, "pilot": 18, "main": 180, "wrapper": 20}.get(stage, 6)
                    if suite == "capability" else {"smoke": 9, "main": 120, "calibrate": 10}[stage])
        rows = (manifest.get("records", []) if suite == "pause" else
                [E.read(p) for p in batch.glob("artifacts/*/run.json")])
        measured = [r for r in rows if r and r.get("measurement_kind", "measurement") == "measurement"]
        if len(measured) != expected:
            return f"原始测量数量不完整：{len(measured)}/{expected}"
        identities = [r.get("run_id") or (str(r.get("block")) if stage == "calibrate" else str(r.get("pair_id")))
                      + ":" + str(r.get("strategy")) for r in measured]
        if len(set(identities)) != expected:
            return "原始测量包含重复编号"
        terminal = {"success"}
        # Original capability P4 explicitly retains terminal negative measurements.
        # Prerequisite stages and pause's 40 valid pairs still require success.
        if suite == "capability" and stage == "main":
            terminal |= {"command_failed", "timeout", "guest_oom", "host_oom", "validation_failed"}
        if any(r.get("status") not in terminal or r.get("cleanup_complete") is not True for r in measured):
            return "原始测量没有满足本阶段的终态要求，或未完成清理"
        if suite == "capability" and any(r.get("status") == "success" and r.get("verified") is not True for r in measured):
            return "工作负载的独立输出校验尚未全部通过"
        if suite == "capability":
            capabilities = ("file_search", "dataframe", "compute", "build_test", "browser", "api_client")
            sizes, sessions, wrappers, repeats = ("small",), ("fresh_session", "warm_session"), ("cli",), 1
            if stage == "pilot":
                sizes, sessions = ("small", "medium", "large"), ("fresh_session",)
            elif stage == "main":
                sizes, repeats = ("small", "medium", "large"), 5
            elif stage == "wrapper":
                capabilities, sizes, sessions, wrappers, repeats = ("dataframe", "build_test"), ("medium",), ("fresh_session",), ("cli", "skill"), 5
            elif stage.startswith("calibrate-"):
                capabilities, sizes, sessions, repeats = ("idle", "compute"), ("medium",), ("fresh_session",), 3
            expected_cells = set(itertools.product(capabilities, sizes, sessions, wrappers, range(repeats)))
            actual_cells = {(r.get("capability"), r.get("size"), r.get("session"), r.get("wrapper"), r.get("block")) for r in measured}
            if actual_cells != expected_cells:
                return "实际能力、规模、会话、封装和重复次数未完整覆盖锁定矩阵"
            for path in batch.glob("artifacts/*/run.json"):
                record = E.read(path)
                if record.get("session") == "warm_session":
                    warmup = E.read(path.with_name("warmup.json"), {})
                    if warmup.get("call", {}).get("result", {}).get("returncode") != 0 or warmup.get("validation", {}).get("exit") != 0:
                        return "warm_session 缺少通过真实输出校验的独立预热记录"
        if suite == "pause" and stage == "main":
            research_protocol = E.read(batch / "plan.json", {}).get("research_protocol", "cairn-v1")
            waits, pairs = ((8.0, 9.0, 10.0), 20) if research_protocol == "cairn-pause-v2" else ((8.0, 9.0, 10.0, 11.0), 10)
            expected_cells = set(itertools.product(waits, range(pairs), ("resident", "snapshot", "parallel")))
            if {(r.get("wait_s"), r.get("block"), r.get("strategy")) for r in measured} != expected_cells:
                return "暂停细扫没有完整覆盖登记协议要求的等待、配对区组和策略矩阵"
        if suite == "pause" and stage == "smoke" and manifest.get("coverage") != {"short": True, "medium": True, "long": True}:
            return "三种实际时序区域没有全部验收通过"
    if stage == "observer-check" and result.get("cycles_complete") != 20:
        return "采集器生命周期专项验收不足20次"
    if suite == "pause" and stage == "analyze":
        protocol = result.get("acceptance", {}).get("protocol", "cairn-v1")
        expected_pairs = 60 if protocol == "cairn-pause-v2" else 40
        if (result.get("status") != "passed" or result.get("batch_status") != "passed"
                or result.get("successful_pairs") != expected_pairs or result.get("baseline_quality") != "passed"):
            return f"分析成功但正式批次、{expected_pairs}个有效配对、协议门槛或基线验收未通过"
    if suite == "pause" and stage == "plan":
        expected = 180 if result.get("research_protocol") == "cairn-pause-v2" else 120
        if result.get("measurements") != expected:
            return f"正式计划必须保持{expected}次测量"
    if stage == "freeze" and E.read(Path(artifacts) / "frozen.json", {}).get("frozen") is not True:
        return "没有生成真实的冻结配置"
    return ""


def execute(k, a, case_id, time_left):
    task = a["experiment"]
    root = Path(a["workspace"]) / "impl"
    if workflow_host.impl_digest(a, root) != task.get("reviewed_digest") or workflow_host.executables(root) != task.get("reviewed_executables"):
        raise ValueError("执行前源码指纹与独立审查不一致")
    _, cases = E.validate_plan(a)
    case = cases[case_id]
    code_digest = E.execution_digest(a)
    done = E.successful_jobs(a, code_digest)
    passed_ids, passed_stages = {j["case"] for j in done}, {j["stage_key"] for j in done}
    key = case["suite"] + "." + case["stage"]
    if set(case.get("depends_on", [])) - passed_ids or set(E.REQUIRES.get(key, [])) - passed_stages:
        raise ValueError("当前源码版本的前置实验尚未全部通过")
    health = probe(task)
    settling = time.monotonic() + min(120, max(0, time_left()))
    while (not health["ready"] and health.get("node", {}).get("vms_total") == 0
           and "Windows 可用内存不足" in health.get("reason", "")
           and time.monotonic() < settling and not k._stop_requested()):
        time.sleep(min(2, max(0, settling - time.monotonic())))
        health = probe(task)
    E.write(Path(a["workspace"]) / "evidence" / "environment.json", health)
    if not health["ready"]:
        raise NeedsUser(health["reason"])
    if shutil.disk_usage(k.home).free < task["resources"]["disk_gib"] * 1024 ** 3:
        raise NeedsUser("当前实验磁盘余量不足本次登记范围，请释放空间或调整资源范围")
    env = base_environment() if key == "environment.unit-tests" else host_environment(task)
    directory = Path(a["workspace"]) / "evidence" / f"job-{len(task['jobs']) + 1:04d}"
    directory.mkdir(exist_ok=False)
    artifacts = directory / "artifacts"
    artifacts.mkdir()
    snapshot = k.kernel_dir / "state" / "experiments" / a["id"] / code_digest / "project"
    if not snapshot.exists():
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        temporary = Path(tempfile.mkdtemp(prefix="project-building-", dir=snapshot.parent))
        try:
            zone_copy.copy_tree(root, temporary, skip=lambda n: n in E.SKIP)
            temporary.replace(snapshot)
        except zone_copy.CopyFailed as e:
            raise ValueError("候选源码快照未完整保存：" + str(e)) from None
    # All intermediate project receipts live in this version's private runtime tree.
    job = {"case": case_id, "stage_key": key, "status": "incomplete", "directory": str(directory),
           "digest": code_digest, "contract_hash": task["contract_hash"], "artifacts": {}}
    task["jobs"].append(job)
    k._save(a)
    E.write(directory / "receipt.json", job)
    try:
        argv = command(a, case, snapshot, artifacts, code_digest)
    except (OSError, ValueError, TypeError, KeyError) as e:
        job.update(status="failed", error="执行前输入检查失败：" + str(e))
        E.write(directory / "receipt.json", job)
        k._save(a)
        return job
    job["argv"] = argv
    if key == "environment.unit-tests":
        job["test_paths"] = list(E.UNIT_TESTS)
    batch_root = None
    before = set()
    if case["suite"] == "capability" and case["stage"] not in ("analyze", "freeze", "calibration-report"):
        config_path = reference(a, snapshot, case["inputs"]["config"], code_digest)
        batch_root = E.local_path(snapshot, E.read(config_path).get("output", "output/capability-resource"))
        if batch_root.exists():
            before = {p.resolve() for p in batch_root.iterdir() if p.is_dir()}
    max_seconds = min(task["resources"]["job_minutes"] * 60, max(0, time_left()))
    if max_seconds <= 0:
        return job
    started = time.monotonic()
    with (directory / "stdout.log").open("wb") as out, (directory / "stderr.log").open("wb") as err:
        def limit_worker():
            import ctypes
            import resource
            # Crash of the supervisor interrupts the runner so its finally/heartbeat cleanup can run.
            ctypes.CDLL(None).prctl(1, signal.SIGINT, 0, 0, 0)
            cpus = sorted(os.sched_getaffinity(0))[:task["resources"]["cpu"]]
            os.sched_setaffinity(0, cpus)
            maximum = task["resources"]["memory_mib"] * 1024 ** 2
            resource.setrlimit(resource.RLIMIT_AS, (maximum, maximum))
        try:
            proc = subprocess.Popen(argv, cwd=snapshot, env=env, stdout=out, stderr=err,
                                    start_new_session=True, preexec_fn=limit_worker)
        except OSError as e:
            job.update(status="failed", error="启动实验运行器失败：" + str(e))
            E.write(directory / "receipt.json", job)
            k._save(a)
            return job
        job["pid"] = proc.pid
        job["process_start"] = process_start(proc.pid)
        E.write(directory / "receipt.json", job)
        k._save(a)
        try:
            while proc.poll() is None:
                if k._stop_requested() or time_left() <= 0 or time.monotonic() - started >= max_seconds:
                    try:
                        os.killpg(proc.pid, signal.SIGINT)
                    except ProcessLookupError:
                        pass
                    try:
                        proc.wait(timeout=45)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait()
                    job["error"] = "执行中断或到达时长上限；原始现场保留，重新检查清理后创建新作业"
                    break
                time.sleep(.25)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGINT)
                try:
                    proc.wait(timeout=45)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
    result = ({"status": "passed" if proc.returncode == 0 else "failed", "operation": case["stage"]}
              if case["suite"] == "environment" else parse_result(directory / "stdout.log"))
    capture_error = ""
    try:
        capture_batch(case, result, snapshot, artifacts, batch_root, before)
        for name in ("stdout.log", "stderr.log"):
            shutil.copy2(directory / name, artifacts / name)
    except (OSError, ValueError) as e:
        capture_error = "原始实验取证失败：" + str(e)
    if case["suite"] == "environment" and (case["stage"] == "restart-node" or case["stage"].startswith("metrics-")) and proc.returncode == 0:
        deadline = time.monotonic() + min(90, max(0, time_left()))
        while time.monotonic() < deadline and not k._stop_requested():
            try:
                with build_opener(ProxyHandler({})).open(task["node_health_url"], timeout=3) as response:
                    if json.load(response).get("ok") is True:
                        break
            except OSError:
                pass
            time.sleep(1)
        else:
            result = {"status": "failed", "error": "节点重建后未在时限内恢复健康"}
    error = job.get("error") or capture_error or ("执行入口退出失败" if proc.returncode else verify(case, result, artifacts))
    if not error and case["stage"] == "freeze" and case.get("inputs", {}).get("out"):
        alias = E.local_path(snapshot, case["inputs"]["out"])
        if E.local_path(root, case["inputs"]["out"]).exists():
            error = "冻结输出不能覆盖候选源码或候选配置"
        else:
            alias.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(artifacts / "frozen.json", alias)
    job.update(status="failed" if error else "passed", error=error, result=result,
               seconds=round(time.monotonic() - started, 3), exit_code=proc.returncode)
    job.pop("pid", None)
    job["artifacts"] = {p.relative_to(artifacts).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                        for p in artifacts.rglob("*") if p.is_file() and not p.is_symlink()}
    E.write(directory / "receipt.json", job)
    k._save(a)
    k.record.event("experiment_job", a["id"], case=case_id, status=job["status"], directory=str(directory))
    return job


def capture_batch(case, result, snapshot, artifacts, batch_root, before):
    if batch_root is None:
        return
    hint = result.get("batch")
    if case["stage"] == "doctor":
        for check in result.get("checks", []):
            detail = check.get("detail")
            if check.get("name") == "real_dual_vm_probe" and isinstance(detail, dict):
                hint = detail.get("evidence")
    candidates = [p for p in batch_root.iterdir() if p.is_dir() and p.resolve() not in before
                  and (p / "manifest.json").is_file()] if batch_root.exists() else []
    source = Path(hint) if isinstance(hint, str) else candidates[0] if len(candidates) == 1 else None
    if source is None:
        if result.get("status") in ("passed", "completed"):
            raise ValueError("没有找到本次新建的原始批次")
        return
    if (not source.resolve().is_relative_to(Path(snapshot).resolve()) or source.resolve() in before
            or not source.is_dir() or source.is_symlink()):
        raise ValueError("批次路径不属于本次新建的候选运行")
    if any(p.is_symlink() for p in source.rglob("*")):
        raise ValueError("原始批次存在符号链接，不作为可信证据")
    shutil.copytree(source, Path(artifacts) / "batch")


def process_start(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def recover(a, k):
    for job in a["experiment"]["jobs"]:
        if job.get("status") != "incomplete" or not job.get("pid"):
            continue
        pid = job["pid"]
        if job.get("process_start") and process_start(pid) == job["process_start"]:
            try:
                os.killpg(pid, signal.SIGINT)
            except ProcessLookupError:
                pass
            deadline = time.monotonic() + 45
            while process_start(pid) == job["process_start"] and time.monotonic() < deadline:
                time.sleep(.1)
            if process_start(pid) == job["process_start"]:
                raise NeedsUser("前次实验作业仍在退出，现场保留；请检查其清理状态后再续做")
        job.update(status="incomplete", error="宿主进程曾中断；旧记录保留，须重新检查环境并创建新作业")
        job.pop("pid", None)
        E.write(Path(job["directory"]) / "receipt.json", job)
        k._save(a)
