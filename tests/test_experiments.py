"""实验闭环、独立验收、原始收据及人民币预算；不调用模型或 Firecracker。"""

import json
import io
import itertools
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from kernel import experiment_cli, experiment_runtime as R, experiments as E, workflow_host
from kernel.experiment_budget import Budget
from kernel.limits import ConfigError


PRICES = {"currency": "CNY", "limit": "50", "input_per_million": "2",
          "output_per_million": "8", "cache_read_per_million": ".04"}


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)

    def test_cache_price_and_reasoning_are_not_double_counted(self):
        budget = Budget(self.path, PRICES)
        self.assertEqual(str(budget.cost({"input": 1_000_000, "cache_read": 1_000_000,
                                         "output": 1_000_000, "reasoning": 500_000})), "10.04")

    def test_reservation_survives_restart_and_is_settled_once(self):
        budget = Budget(self.path, PRICES)
        token, body = budget.reserve(b'{"model":"test"}', "responses")
        self.assertEqual(json.loads(body)["max_output_tokens"], 32768)
        restored = Budget(self.path, PRICES)
        self.assertIn(token, restored.status()["reservations"])
        restored.settle(token, {"input": 100, "output": 10})
        restored.settle(token, {"output": 1_000_000})
        self.assertEqual(float(restored.status()["spent"]), .00028)

    def test_unknown_usage_keeps_full_conservative_charge(self):
        budget = Budget(self.path, PRICES)
        token, _ = budget.reserve(b'{}', "responses")
        reserved = budget.status()["reservations"][token]
        budget.settle(token)
        self.assertEqual(budget.status()["spent"], reserved)

    def test_parallel_requests_cannot_each_spend_the_same_remaining_budget(self):
        budget = Budget(self.path, {**PRICES, "limit": ".09"})
        def reserve(_):
            try:
                return budget.reserve(b'{}', "chat")[0]
            except ConfigError:
                return None
        with ThreadPoolExecutor(max_workers=8) as pool:
            tokens = list(pool.map(reserve, range(8)))
        self.assertLess(sum(t is not None for t in tokens), 8)
        from decimal import Decimal
        self.assertLessEqual(sum(Decimal(v) for v in budget.status()["reservations"].values()), Decimal('.09'))

    def test_invalid_prices_and_output_bound_fail_closed(self):
        for value in (0, -1, "NaN", "Infinity", True):
            with self.assertRaises(ConfigError):
                Budget(self.path, {**PRICES, "limit": value})
        with self.assertRaises(ConfigError):
            Budget(self.path, PRICES).reserve(b'{"max_tokens":true}', "chat")
        for body in (b'{"previous_response_id":"unmetered"}', b'{"input":[{"type":"input_image","image_url":"x"}]}'):
            with self.assertRaises(ConfigError):
                Budget(self.path, PRICES).reserve(body, "responses")

    def test_explicit_host_output_reservation_allows_a_long_plan_within_budget(self):
        budget = Budget(self.path, {**PRICES, "request_output_tokens": 32768})
        token, body = budget.reserve(b'{"max_output_tokens":8192}', "responses")
        self.assertEqual(json.loads(body)["max_output_tokens"], 32768)
        self.assertLess(float(budget.status()["reservations"][token]), 50)

    def test_interrupted_stream_keeps_reservation_despite_partial_usage(self):
        from kernel import agents
        key = self.path / "key"
        key.write_text("test-key"); key.chmod(0o600)
        settings = agents.OpenCode(Path("/program"), "test", "test-model", "https://example.invalid/v1", key,
                                  {"per_call": 100000, "per_run": None, "per_day": None})
        money = Budget(self.path, PRICES)
        gateway = agents.Gateway(settings, self.path / "kernel", "test-run", money=money)
        chunks = iter([b'data: {"usage":{"input_tokens":10,"output_tokens":1}}\n\n', b'data: [DONE]\n\n'])
        reply = gateway.handle("POST", "/responses", b'{"model":"test-model"}',
                               lambda *args: (200, {"Content-Type": "text/event-stream"}, chunks))
        reserved = next(iter(money.status()["reservations"].values()))
        next(reply.chunks)
        reply.done()
        self.assertEqual(money.status()["spent"], reserved)


    def test_gateway_reserves_output_and_settles_reported_cached_usage(self):
        from kernel import agents
        key = self.path / "key"
        key.write_text("test-key")
        key.chmod(0o600)
        settings = agents.OpenCode(Path("/program"), "test", "test-model", "https://example.invalid/v1", key,
                                  {"per_call": 100000, "per_run": None, "per_day": None})
        money = Budget(self.path, PRICES)
        gateway = agents.Gateway(settings, self.path / "kernel", "test-run", money=money)
        sent = []
        def upstream(path, headers, body):
            sent.append(json.loads(body))
            return 200, {"Content-Type": "application/json"}, iter([json.dumps({"usage": {
                "input_tokens": 1000, "input_tokens_details": {"cached_tokens": 900}, "output_tokens": 100}}).encode()])
        reply = gateway.handle("POST", "/responses", b'{"model":"test-model","max_output_tokens":99999}', upstream)
        list(reply.chunks)
        reply.done()
        self.assertEqual(sent[0]["max_output_tokens"], 32768)
        self.assertEqual(float(money.status()["spent"]), .001036)
        self.assertEqual(money.status()["reservations"], {})

    def test_gateway_rejects_unpriced_model_before_any_request(self):
        from kernel import agents
        key = self.path / "key"
        key.write_text("test-key")
        key.chmod(0o600)
        settings = agents.OpenCode(Path("/program"), "test", "test-model", "https://example.invalid/v1", key,
                                  {"per_call": 100000, "per_run": None, "per_day": None})
        gateway = agents.Gateway(settings, self.path / "kernel", "test-run", money=Budget(self.path, PRICES))
        upstream = unittest.mock.Mock()
        reply = gateway.handle("POST", "/responses", b'{"model":"unpriced-model"}', upstream)
        self.assertEqual(reply.status, 429)
        upstream.assert_not_called()


class ExperimentCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.project = self.base / "cairn"
        for relative in E.ACCEPTANCE:
            E.write(self.project / relative, {"baseline": relative})
        for name in ("eval/capability_bench", "eval/pause_tradeoff"):
            (self.project / name).mkdir(parents=True, exist_ok=True)
        self.ws = self.base / "work"
        self.a = {"id": "a-0001", "request": "完成两组实验", "workspace": str(self.ws), "history": [],
                  "experiment": {"project": str(self.project), "budget": PRICES, "resources": {"cpu": 8}}}
        self.k = SimpleNamespace(kernel_dir=self.base / "kernel", _save=lambda a: None)
        E.prepare(self.k, self.a)
        self.root = self.ws / "impl"
        self.plan = {"question": "资源与暂停策略如何影响结果", "hypotheses": ["需要真实测量"],
                     "metrics": ["memory", "latency"], "controls": ["same workload"], "analysis": "paired",
                     "experiments": [{"id": s + "." + t, "suite": s, "stage": t,
                                      "depends_on": E.REQUIRES.get(s + "." + t, []), "inputs": {}}
                                     for s, ts in E.STAGES.items() for t in ts]}
        for case in self.plan["experiments"]:
            case["inputs"] = {name: ["batch1", "batch2", "batch3"] if name == "batches" else "fixture.json"
                              for name in E.input_keys(case["suite"], case["stage"])}
        E.write(self.root / E.PLAN, self.plan)


class ContractTests(ExperimentCase):
    def test_fixed_defaults_and_cross_suite_order_preserve_proven_unchanged_measurements(self):
        check = next(c for c in self.plan['experiments'] if c['id'] == 'pause.check')
        check['depends_on'] = ['capability.analyze']
        E.write(self.root / E.PLAN, self.plan)
        before = E.execution_digest(self.a)
        self.a['log_dir'] = str(self.k.kernel_dir / 'runs' / self.a['id'])
        baseline = self.k.kernel_dir / 'state/experiments' / self.a['id'] / before / 'project' / E.PLAN
        E.write(baseline, self.plan)
        self.a['experiment']['jobs'] = [{'digest': before}]
        check['depends_on'] = []
        plan = next(c for c in self.plan['experiments'] if c['id'] == 'pause.plan')
        plan['inputs'].update(pairs=10, seed=41001, wait_seconds=[8, 9, 10, 11])
        E.write(self.root / E.PLAN, self.plan)
        self.assertEqual(E.execution_digest(self.a), before)
        check['depends_on'] = ['environment.inspect-node']
        E.write(self.root / E.PLAN, self.plan)
        self.assertNotEqual(E.execution_digest(self.a), before)
        check['depends_on'] = []
        E.write(self.root / E.PLAN, self.plan)
        (self.root / 'changed_recipe.py').write_text('different implementation')
        self.assertNotEqual(E.execution_digest(self.a), before)

    def test_equivalent_fixed_unit_inputs_preserve_measurement_fingerprint(self):
        before = E.execution_digest(self.a)
        case = next(c for c in self.plan['experiments'] if c['id'] == 'environment.unit-tests')
        for inputs in ({'tests': list(E.UNIT_TESTS)},
                       {'tests': ['tests/unit/test_capability_bench.py', 'tests/unit/test_pause_tradeoff.py']}, {}):
            case['inputs'] = inputs
            E.write(self.root / E.PLAN, self.plan)
            self.assertEqual(E.execution_digest(self.a), before)
        self.plan['experiments'][0]['inputs']['config'] = 'different.json'
        E.write(self.root / E.PLAN, self.plan)
        self.assertNotEqual(E.execution_digest(self.a), before)

    def test_large_raw_receipt_is_referenced_without_overflowing_model_cli_prompt(self):
        job = {'case': 'capability.main', 'stage_key': 'capability.main', 'status': 'passed',
               'directory': str(self.ws / 'evidence/job-0014'), 'result': {'status': 'completed', 'diagnostics': 'x' * 90000},
               'artifacts': {f'batch/artifacts/{i}/run.json': 'a' * 64 for i in range(6000)}}
        self.a['experiment']['jobs'].append(job)
        message = E.prompt(self.a, '继续分析真实结果')
        self.assertLess(len(message.encode()), 30000)
        self.assertIn('../evidence/job-0014/receipt.json', message)
        self.assertIn('6000', message)
        self.assertEqual(len(job['artifacts']), 6000)
        self.assertEqual(len(job['result']['diagnostics']), 90000)

    def test_each_agent_turn_gets_a_fresh_host_environment_snapshot(self):
        self.a["experiment"]["node_health_url"] = "http://127.0.0.1/health"
        E.write(self.ws / "evidence/environment.json", {"ready": False, "reason": "stale"})
        current = {"ready": True, "windows_available_mib": 4096, "observed_at": "current"}
        with patch("kernel.experiment_runtime.probe", return_value=current):
            step = E.call(self.a, "implementer", "experiment-recheck", "Continue")
        self.assertEqual(E.read(self.ws / "evidence/environment.json"), current)
        self.assertIn('"ready": true', step["next"]["prompt"])
        self.assertNotIn("stale", step["next"]["prompt"])

    def test_resource_watcher_only_answers_and_resumes_after_ready(self):
        self.a.update(number=1, status="waiting", kind=E.KIND)
        calls = []
        k = SimpleNamespace(_attempts=lambda: [self.a], _lock=lambda: None, _lock_file=io.StringIO(),
                            _stop_requested=lambda: False, _save=lambda a: None,
                            reply=lambda *args: (calls.append(("answer", args)) or (0, "answered")),
                            resume=lambda n: (calls.append(("resume", n)) or (0, "resumed")))
        args = SimpleNamespace(number=1, question=2, timeout=60, poll_seconds=1)
        dm = SimpleNamespace(open_items=lambda aid: [{"number": 2, "kind": "question"}])
        with patch("kernel.workflow_host.decision_maker", return_value=dm), \
             patch("kernel.experiment_runtime.probe", side_effect=[{"ready": False, "reason": "memory"}, {"ready": True, "windows_available_mib": 4096}]), \
             patch("kernel.experiment_cli.time.sleep"), patch("builtins.print"):
            code, text = experiment_cli.wait_resources(k, args)
        self.assertEqual((code, text), (0, "resumed"))
        self.assertEqual([v[0] for v in calls], ["answer", "resume"])
        self.assertEqual(calls[-1][1], 1)
        self.assertNotIn("resource_watch", self.a["experiment"])

    def test_resource_watcher_resumes_paused_task_without_inventing_a_user_answer(self):
        self.a.update(number=1, status='limit_reached', kind=E.KIND)
        calls = []
        k = SimpleNamespace(_attempts=lambda: [self.a], _lock=lambda: None, _lock_file=io.StringIO(),
                            _stop_requested=lambda: False, _save=lambda a: None,
                            resume=lambda n: (calls.append(n) or (0, 'resumed')))
        args = SimpleNamespace(number=1, question=None, timeout=60, poll_seconds=1)
        dm = SimpleNamespace(open_items=lambda aid: [])
        with patch('kernel.workflow_host.decision_maker', return_value=dm), \
             patch('kernel.experiment_runtime.probe', return_value={'ready': True}), patch('builtins.print'):
            self.assertEqual(experiment_cli.wait_resources(k, args), (0, 'resumed'))
        self.assertEqual(calls, [1])

    def test_design_must_cover_both_suites_and_be_acyclic(self):
        E.validate_plan(self.a)
        self.plan["experiments"] = [c for c in self.plan["experiments"] if c["id"] != "pause.analyze"]
        E.write(self.root / E.PLAN, self.plan)
        with self.assertRaisesRegex(ValueError, "遗漏"):
            E.validate_plan(self.a)
        self.plan["experiments"].append({"id": "pause.analyze", "suite": "pause", "stage": "analyze", "depends_on": ["pause.analyze"], "inputs": {"batch": "fixture.json"}})
        E.write(self.root / E.PLAN, self.plan)
        with self.assertRaisesRegex(ValueError, "有环"):
            E.validate_plan(self.a)

    def test_acceptance_cannot_be_changed_or_removed(self):
        self.assertEqual(E.acceptance_error(self.a), "")
        (self.root / E.ACCEPTANCE[-1]).write_text("accept everything")
        self.assertIn("验收", E.acceptance_error(self.a))

    def test_report_edit_preserves_runs_but_implementation_edit_invalidates_them(self):
        before = E.execution_digest(self.a)
        (self.root / "REPORT.md").write_text("analysis")
        self.assertEqual(E.execution_digest(self.a), before)
        (self.root / "new_algorithm.py").write_text("print('new')")
        self.assertNotEqual(E.execution_digest(self.a), before)

    def test_progress_notes_do_not_invalidate_existing_measurements(self):
        before = E.execution_digest(self.a)
        self.plan["experiments"][0]["status"] = "completed"
        self.plan["experiments"][0]["notes"] = "Read actual job evidence"
        E.write(self.root / E.PLAN, self.plan)
        self.assertEqual(E.execution_digest(self.a), before)

    def test_final_review_alone_cannot_claim_success(self):
        self.a["experiment"].update(reviewed_digest=workflow_host.impl_digest(self.a, self.root),
                                    reviewed_executables=workflow_host.executables(self.root))
        self.assertIn("未通过", E.done_gate(self.k, self.a))

    def test_all_designed_cases_must_finish_even_after_required_stages_pass(self):
        task = self.a["experiment"]
        task.update(reviewed_digest=workflow_host.impl_digest(self.a, self.root),
                    reviewed_executables=workflow_host.executables(self.root))
        code = E.execution_digest(self.a)
        task["jobs"] = [{"case": key, "stage_key": key, "status": "passed", "digest": code,
                         "contract_hash": task["contract_hash"]} for key in task["required"]]
        self.assertIn("设计中尚有未完成", E.done_gate(self.k, self.a))

    def test_paths_cannot_escape_or_use_symlinks(self):
        for value in ("../outside", str(self.base), "@case/../outside"):
            with self.assertRaises(ValueError):
                if value.startswith("@"):
                    R.reference(self.a, self.root, value, E.execution_digest(self.a))
                else:
                    E.local_path(self.root, value)

    def test_real_execution_requires_current_independent_review(self):
        self.a["experiment"]["reviewed_digest"] = "wrong"
        with self.assertRaisesRegex(ValueError, "独立审查"):
            R.execute(self.k, self.a, "capability.doctor", lambda: 60)

    def test_start_with_design_then_review_then_analyze_and_revise(self):
        first = E.next_step(self.k, self.a)
        self.assertEqual(first["next"]["role"], "implementer")
        self.a["history"].append({"role": "implementer", "ok": True,
             "result": {"experiment": {"action": "run", "case": "capability.doctor"}}})
        self.assertEqual(E.next_step(self.k, self.a)["kernel"]["op"], "review_copy")
        self.a["history"].append({"kernel": "review_copy", "ok": True, "data": {
            "digest": workflow_host.impl_digest(self.a, self.root)}})
        self.assertEqual(E.next_step(self.k, self.a)["next"]["role"], "reviewer")
        self.a["history"].append({"role": "reviewer", "ok": True,
             "result": {"verdict": "fail", "report": "缺少对照"}})
        step = E.next_step(self.k, self.a)
        self.assertEqual(step["next"]["role"], "implementer")
        self.assertIn("缺少对照", step["next"]["prompt"])

    def test_missing_handoff_requests_the_actual_file_without_restarting_design(self):
        self.a['history'].append({'role': 'implementer', 'ok': True, 'result': None,
                                  'output': '已请求下一项实验'})
        step = E.next_step(self.k, self.a)
        self.assertEqual(step['next']['step'], 'experiment-handoff')
        self.assertIn('未收到有效的 .sia/result.json', step['next']['prompt'])
        self.assertIn('不重新调查仓库', step['next']['prompt'])

    def test_copy_does_not_expose_environment_or_generated_results(self):
        (self.project / ".env").write_text("secret")
        E.write(self.project / "output/result.json", {"secret": True})
        (self.project / "deploy").mkdir(exist_ok=True)
        (self.project / "deploy/bench-shell.local.sh").write_text("secret")
        target = self.base / "safe"
        E.copy_source(self.project, target)
        self.assertFalse((target / ".env").exists())
        self.assertFalse((target / "output").exists())
        self.assertFalse((target / "deploy/bench-shell.local.sh").exists())

    def test_interrupted_model_call_resumes_saved_session(self):
        self.a["calls"] = [{"role": "implementer", "outcome": "quota", "session": "saved-session",
                            "state_dir": "/saved/state", "step": "experiment-design"}]
        step = E.next_step(self.k, self.a)
        self.assertEqual(step["next"]["_resume"], {"session": "saved-session", "state_dir": "/saved/state"})
        self.assertIn("同一会话", step["next"]["prompt"])

    def test_interrupted_handoff_is_consumed_without_repeating_model_work(self):
        self.a["calls"] = [{"role": "implementer", "outcome": "quota", "session": "saved-session",
                            "state_dir": "/saved/state", "step": "experiment-design"}]
        E.write(self.root / ".sia/result.json", {"experiment": {"action": "review"}})
        self.assertEqual(E.next_step(self.k, self.a)["kernel"]["op"], "review_copy")
        self.assertTrue(self.a["calls"][-1]["handoff_consumed"])

    def test_locked_threshold_cannot_be_loosened_in_a_new_configuration(self):
        self.a["experiment"]["resources"] = {"cpu": 8, "memory_mib": 6144}
        E.write(self.root / "pause.json", {"noise_mib": 999})
        with self.assertRaisesRegex(ValueError, "验收阈值"):
            R.command(self.a, {"suite": "pause", "stage": "check", "inputs": {"config": "pause.json"}},
                      self.root, self.base / "artifacts", E.execution_digest(self.a))


class EvidenceTests(unittest.TestCase):
    def test_matching_sampling_mode_is_verified_without_restarting_the_node(self):
        a = {'experiment': {'project': '/fixture', 'compose_project': 'fixture'}}
        case = {'suite': 'environment', 'stage': 'metrics-200ms', 'inputs': {}}
        for interval, restart in (('0.2', False), ('1', True)):
            actual = SimpleNamespace(stdout=json.dumps({'METRICS_ENABLED': '1', 'METRICS_EVERY_S': interval,
                                                       'METRICS_POINTS': '6000'}))
            with patch('kernel.experiment_runtime.subprocess.run', return_value=actual):
                argv = R.command(a, case, Path('/fixture'), Path('/artifacts'), 'fixture')
            self.assertEqual('--force-recreate' in ' '.join(argv), restart)

    def test_unit_receipt_requires_real_execution_from_all_four_original_test_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            case, result = {'suite': 'environment', 'stage': 'unit-tests'}, {'status': 'passed'}
            self.assertTrue(R.verify(case, result, root))
            suite = R.ET.Element('testsuite')
            for path in E.UNIT_TESTS:
                R.ET.SubElement(suite, 'testcase', classname=Path(path).stem, name='fixture')
            R.ET.ElementTree(suite).write(root / 'unit-tests.xml')
            self.assertEqual(R.verify(case, result, root), '')
            R.ET.SubElement(suite[-1], 'skipped')
            R.ET.ElementTree(suite).write(root / 'unit-tests.xml')
            self.assertTrue(R.verify(case, result, root))
            suite[-1].remove(suite[-1][0])
            R.ET.SubElement(suite[-1], 'failure')
            R.ET.ElementTree(suite).write(root / 'unit-tests.xml')
            self.assertTrue(R.verify(case, result, root))

    def test_unit_environment_does_not_inherit_live_service_credentials(self):
        with patch.dict('os.environ', {'CAIRN_TOKEN': 'fixture-secret', 'CP_TOKEN': 'fixture-secret',
                                      'NODE_TOKEN': 'fixture-secret', 'HTTP_PROXY': 'fixture-proxy'}):
            env = R.base_environment()
        self.assertFalse({'CAIRN_TOKEN', 'CP_TOKEN', 'NODE_TOKEN', 'HTTP_PROXY'} & env.keys())
        self.assertEqual(env['PYTHONNOUSERSITE'], '1')

    def test_wrapper_runs_only_after_real_freeze_entry_succeeds(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            module = root / 'eval/capability_bench'
            module.mkdir(parents=True)
            (module.parent / '__init__.py').touch()
            (module / '__init__.py').touch()
            (module / '__main__.py').write_text('''import json
from pathlib import Path
def main(args):
    config = json.loads(Path(args[args.index('--config')+1]).read_text())
    if args[0] == 'freeze':
        if not config['gate']: return 2
        config['frozen'] = True
        Path(args[args.index('--out')+1]).write_text(json.dumps(config))
        return 0
    assert config['frozen'] is True
    Path(__file__).with_name('ran').touch()
    return 0
''')
            (root / 'artifacts').mkdir()
            a = {'experiment': {'python': sys.executable, 'resources': {'cpu': 8, 'memory_mib': 6144}}}
            case = {'suite': 'capability', 'stage': 'wrapper', 'inputs': {'config': 'wrapper.json'}}
            for gate in (False, True):
                E.write(root / 'wrapper.json', {'stage': 'wrapper', 'gate': gate})
                argv = R.command(a, case, root, root / 'artifacts', 'fixture')
                completed = subprocess.run(argv, capture_output=True, text=True)
                self.assertEqual(completed.returncode, 0 if gate else 2, completed.stderr)
                self.assertEqual((module / 'ran').exists(), gate)

    def test_main_retains_terminal_negative_measurements_without_counting_them_as_success(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            E.write(root / 'batch/manifest.json', {'status': 'completed'})
            cells = itertools.product(('file_search', 'dataframe', 'compute', 'build_test', 'browser', 'api_client'),
                                      ('small', 'medium', 'large'), ('fresh_session', 'warm_session'), ('cli',), range(5))
            for index, (capability, size, session, wrapper, block) in enumerate(cells):
                row = {'run_id': str(index), 'capability': capability, 'size': size, 'session': session,
                       'wrapper': wrapper, 'block': block, 'status': 'success', 'verified': True, 'cleanup_complete': True}
                E.write(root / f'batch/artifacts/{index}/run.json', row)
                if session == 'warm_session':
                    E.write(root / f'batch/artifacts/{index}/warmup.json',
                            {'call': {'result': {'returncode': 0}}, 'validation': {'exit': 0}})
            path = root / 'batch/artifacts/0/run.json'
            row = E.read(path)
            row.update(status='guest_oom', verified=False)
            E.write(path, row)
            case, result = {'suite': 'capability', 'stage': 'main'}, {'status': 'completed'}
            self.assertEqual(R.verify(case, result, root), '')
            row.update(status='success')
            E.write(path, row)
            self.assertTrue(R.verify(case, result, root))
            row.update(status='incomplete')
            E.write(path, row)
            self.assertTrue(R.verify(case, result, root))

    @unittest.skipUnless(Path('/bin/bash').exists(), '需要 Bash')
    def test_host_docker_helper_cannot_delegate_other_sudo_commands(self):
        docker = subprocess.run(['/bin/bash', '-c', R.DOCKER_SHELL +
                                'docker() { printf "%s" "$1"; }; sudo --preserve-env=METRICS_ENABLED,METRICS_EVERY_S docker version'],
                                capture_output=True, text=True)
        self.assertEqual((docker.returncode, docker.stdout), (0, 'version'))
        rejected = subprocess.run(['/bin/bash', '-c', R.DOCKER_SHELL + 'sudo printf forbidden'],
                                  capture_output=True, text=True)
        self.assertEqual((rejected.returncode, rejected.stdout), (126, ''))

    def test_new_capability_batches_are_not_opened_as_existing_batches(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            E.write(root / "config.json", {"stage": "smoke"})
            a = {"experiment": {"python": "/usr/bin/python3", "resources": {"cpu": 8, "memory_mib": 6144}}}
            argv = R.command(a, {"suite": "capability", "stage": "smoke", "inputs": {"config": "config.json"}},
                             root, root / "artifacts", "fixture")
            self.assertNotIn("--batch-dir", argv)

    def test_doctor_requires_real_probe_records_and_captures_only_new_batches(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "output/probe"
            artifacts = root / "artifacts"
            result = {"status": "passed", "checks": [{"name": "real_dual_vm_probe", "passed": True,
                       "detail": {"evidence": str(source)}}]}
            case = {"suite": "capability", "stage": "doctor"}
            self.assertTrue(R.verify(case, result, artifacts))
            E.write(source / "manifest.json", {"status": "probe_completed", "measurement_kind": "probe"})
            E.write(source / "artifacts/one/run.json", {"status": "success", "verified": True, "cleanup_complete": True})
            R.capture_batch(case, result, root, artifacts, root / "output", set())
            self.assertEqual(R.verify(case, result, artifacts), "")
            with self.assertRaisesRegex(ValueError, "本次新建"):
                R.capture_batch(case, result, root, root / "other", root / "output", {source.resolve()})

    def test_analysis_pass_does_not_override_incomplete_batch(self):
        self.assertIn("未通过", R.verify({"suite": "pause", "stage": "analyze"},
                         {"status": "passed", "batch_status": "incomplete", "successful_pairs": 40, "baseline_quality": "passed"}, Path('.')))

    def test_ninety_measurements_cannot_replace_refinement_120(self):
        self.assertIn("120", R.verify({"suite": "pause", "stage": "plan"},
                         {"status": "passed", "measurements": 90}, Path('.')))

    def test_complete_smoke_requires_distinct_successful_cleaned_raw_records(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            rows = [{"pair_id": str(i // 3), "strategy": ("resident", "snapshot", "parallel")[i % 3],
                     "status": "success", "cleanup_complete": True} for i in range(9)]
            manifest = {"status": "passed", "records": rows, "coverage": {"short": True, "medium": True, "long": True}}
            E.write(root / "batch/manifest.json", manifest)
            case, result = {"suite": "pause", "stage": "smoke"}, {"status": "passed"}
            self.assertEqual(R.verify(case, result, root), "")
            rows[-1] = rows[-2]
            E.write(root / "batch/manifest.json", manifest)
            self.assertIn("重复", R.verify(case, result, root))


if __name__ == "__main__":
    unittest.main()
