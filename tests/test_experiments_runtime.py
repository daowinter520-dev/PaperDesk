"""真实 SIA 沙箱与假智能体走闭环；实验执行替身不生成或冒充真实性能数据。"""

import json
import shutil
import signal
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from kernel import experiments as E
from kernel.supervisor import Kernel
from tests.test_experiments import ExperimentCase, PRICES


@unittest.skipUnless(sys.platform == "linux", "需要 SIA Linux 沙箱")
class ExperimentRuntime(ExperimentCase):
    def setUp(self):
        super().setUp()
        for name in (signal.SIGINT, signal.SIGTERM):
            handler = signal.getsignal(name)
            self.addCleanup(signal.signal, name, handler)
        if not shutil.which("bwrap"):
            self.skipTest("需要 bwrap")
        self.home = self.base / "sia"
        self.config = {"limits": {"per_attempt_usd": 10, "per_attempt_minutes": 5},
                       "decision_maker": {"kind": "cli"}, "agent": {"adapter": "fake", "behaviors": {
                           "implementer": {"turns": []}, "reviewer": {"result": {"verdict": "pass", "report": "fixture review"}}}}}
        self.settings = {"project": str(self.project), "budget": PRICES, "resources": {"cpu": 8}}

    def kernel(self):
        E.write(self.home / "kernel/config.json", self.config)
        k = Kernel(self.home)
        cfg, adapter = k._config()
        return k, cfg, adapter

    def test_design_run_failure_analyze_repair_review_finish(self):
        turns = [{"write_files": {E.PLAN: json.dumps(self.plan)}, "result": {"experiment": {"action": "review"}}}]
        cases = {case['id']: case for case in self.plan['experiments']}
        order = []
        def visit(name):
            if name in order:
                return
            for dependency in cases[name].get('depends_on', []):
                visit(dependency)
            order.append(name)
        for name in cases:
            visit(name)
        # Repair after a real prerequisite order must invalidate and rerun the
        # earlier unit-test receipt before doctor can be retried on the new code.
        sequence = ['environment.unit-tests', 'capability.doctor', *order]
        for name in sequence:
            turns.append({"result": {"experiment": {"action": "run", "case": name}}})
        turns[3]["write_files"] = {"repair.py": "# fixture implementation repair\n"}
        turns.append({"write_files": {"REPORT.md": "Fixture report; no real measurements."},
                      "result": {"experiment": {"action": "finish"}}})
        self.config["agent"]["behaviors"]["implementer"]["turns"] = turns
        k, cfg, adapter = self.kernel()
        a = k._new_attempt("测试自主实验闭环", cfg, experiment=self.settings)
        seen = []

        def execute(kernel, attempt, case_id, time_left):
            task = attempt["experiment"]
            self.assertEqual(task["reviewed_digest"], __import__('kernel.workflow_host', fromlist=['impl_digest']).impl_digest(attempt, Path(attempt["workspace"]) / "impl"))
            done = E.successful_jobs(attempt, E.execution_digest(attempt))
            self.assertFalse(set(cases[case_id].get('depends_on', [])) - {j['case'] for j in done})
            self.assertFalse(set(E.REQUIRES.get(case_id, [])) - {j['stage_key'] for j in done})
            directory = Path(attempt["workspace"]) / "evidence" / f"job-{len(seen)}"
            directory.mkdir()
            job = {"case": case_id, "stage_key": case_id, "status": "failed" if len(seen) == 1 else "passed",
                   "digest": E.execution_digest(attempt), "contract_hash": task["contract_hash"],
                   "directory": str(directory), "artifacts": {}, "result": {"status": "passed"}}
            if case_id == 'environment.unit-tests':
                job['test_paths'] = list(E.UNIT_TESTS)
            seen.append(case_id)
            task["jobs"].append(job)
            E.write(directory / "receipt.json", job)
            return job

        from tests.test_experiment_delivery import fixture_facts
        from kernel import experiment_delivery
        original_publish = experiment_delivery.publish
        exported = []
        def publish(*args, **kwargs):
            exported.append(True)
            if len(exported) <= 2:
                raise PermissionError(13, 'fixture export permission')
            return original_publish(*args, **kwargs)
        with patch("kernel.experiment_runtime.execute", side_effect=execute), \
             patch('kernel.experiment_runtime.verify', return_value=''), \
             patch('kernel.experiment_report.build', return_value=fixture_facts()), \
             patch('kernel.experiment_delivery.publish', side_effect=publish):
            code, text = E.drive(k, a, cfg, adapter)
            self.assertEqual(code, 3, text)
            self.assertEqual(a['status'], 'waiting')
            self.assertNotIn('delivery', a['experiment'])
            from kernel import workflow_host
            questions = workflow_host.decision_maker(k).open_items(a['id'])
            self.assertEqual(len(questions), 1)
            count = len(a['calls'])
            self.assertEqual(k.reply(questions[0]['number'], 'answer', '已恢复导出权限')[0], 0)
            k._lock_file.close()
            code, text = k.resume(a['number'])
            k._lock_file.close()
            self.assertEqual(code, 3, text)
            remaining = workflow_host.decision_maker(k).open_items(a['id'])
            self.assertEqual(len(remaining), 1)
            self.assertNotEqual(remaining[0]['number'], questions[0]['number'])
            self.assertEqual(k.reply(remaining[0]['number'], 'answer', '导出权限确已恢复')[0], 0)
            k._lock_file.close()
            code, text = k.resume(a['number'])
            k._lock_file.close()
            self.assertEqual(len(k._attempt(a['id'])['calls']), count)
            a = k._attempt(a['id'])
        self.assertEqual(code, 0, text)
        self.assertEqual(seen, sequence)
        self.assertEqual(a["phase"], "done")
        self.assertEqual(a["status"], "succeeded")
        self.assertTrue((Path(a["workspace"]) / "evidence/delivery.json").is_file())
        self.assertTrue(Path(a['experiment']['delivery']['report']).is_file())
        self.assertTrue((Path(a['experiment']['delivery']['directory']) / 'manifest.json').is_file())
        self.assertFalse((self.home / "kernel/versions/current").exists())

    def test_question_is_persisted_and_answer_resumes_same_task(self):
        self.config["agent"]["behaviors"]["implementer"]["turns"] = [
            {"write_files": {E.PLAN: json.dumps(self.plan)}, "ask": "请确认本次可用的部署节点",
             "result": {"experiment": {"action": "blocked", "reason": "fixture blocked"}}}]
        k, cfg, adapter = self.kernel()
        a = k._new_attempt("测试提问", cfg, experiment=self.settings)
        code, text = E.drive(k, a, cfg, adapter)
        self.assertEqual(code, 3, text)
        self.assertEqual(a["status"], "waiting")
        from kernel import workflow_host
        items = workflow_host.decision_maker(k).open_items(a["id"])
        self.assertEqual(len(items), 1)
        self.assertIn("部署节点", items[0]["question"])
        self.assertEqual(len(a["calls"]), 1)

    def test_model_failures_retry_then_wait_without_losing_the_task(self):
        self.config["agent"]["behaviors"]["implementer"] = {"error": True}
        k, cfg, adapter = self.kernel()
        a = k._new_attempt("测试模型故障", cfg, experiment=self.settings)
        code, text = E.drive(k, a, cfg, adapter)
        self.assertEqual(code, 3, text)
        self.assertEqual(a["status"], "waiting")
        self.assertEqual(len(a["calls"]), 3)
        self.assertIn("连续3次", a["experiment"]["agent_retry_wait"])

    def test_output_length_checkpoint_recovers_handoff_instead_of_api_failure(self):
        self.config["agent"]["adapter"] = "fake-opencode"
        self.config["agent"]["behaviors"]["implementer"]["turns"] = [
            {"write_files": {E.PLAN: json.dumps(self.plan)}, "finish_reason": "length",
             "result": {"experiment": {"action": "review"}}},
            {"ask": "测试暂停，等待用户", "result": {"experiment": {"action": "blocked", "reason": "fixture"}}}]
        k, cfg, adapter = self.kernel()
        a = k._new_attempt("测试输出分段", cfg, experiment=self.settings)
        code, text = E.drive(k, a, cfg, adapter)
        self.assertEqual(code, 3, text)
        self.assertEqual(a["calls"][0]["outcome"], "checkpoint")
        self.assertTrue(a["calls"][0]["handoff_consumed"])
        self.assertEqual(a["experiment"].get("agent_errors", 0), 0)


if __name__ == "__main__":
    unittest.main()
