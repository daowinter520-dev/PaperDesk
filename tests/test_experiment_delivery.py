"""Numerical corruption, immutable originals, delivery failure and restart behavior."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from kernel import experiment_delivery as D, experiment_report as N, experiments as E, workflow_host
from tests.test_experiments import ExperimentCase


def fixture_facts():
    return {'counts': {'capability_measurements': 0, 'capability_successes': 0, 'capability_warmups': 0,
                       'wrapper_measurements': 0, 'pause_measurements': 0, 'pause_pairs': 0},
            'capability': [], 'wrapper': [], 'pause': [],
            'calibration': {'modes': {'200ms/compute': {'elapsed_ratio': .01, 'cpu': .02, 'cpu_unit': 'relative_change'}},
                            'recommended_interval_s': .2}}


class NumericalReportTests(ExperimentCase):
    def test_calibration_percentage_is_recomputed_and_wrong_receipt_is_rejected(self):
        batches = {mode: [] for mode in ('off', '1s', '200ms')}
        receipt = {'paired_overhead': {}, 'paired_cpu_overhead': {}, 'recommended_interval_s': .2}
        for mode in batches:
            for capability in ('idle', 'compute'):
                for block in range(3):
                    batches[mode].append({'capability': capability, 'block': block,
                        'call_elapsed_s': 100 if mode == 'off' else 101,
                        'metrics': {'cpu_core_s': 10 if mode == 'off' else 10.2}})
            if mode != 'off':
                receipt['paired_overhead'][mode] = {'idle': .01, 'compute': .01}
                receipt['paired_cpu_overhead'][mode] = {'idle': {'median': .2}, 'compute': {'median': .02}}
        computed = N.calibration(batches, receipt)
        self.assertAlmostEqual(computed['modes']['200ms/compute']['elapsed_ratio'] * 100, 1.0)
        receipt['paired_overhead']['200ms']['compute'] = .99
        with self.assertRaisesRegex(ValueError, '不一致'):
            N.calibration(batches, receipt)

    def test_generic_draft_percentage_error_is_corrected_from_facts(self):
        facts = fixture_facts()
        text = '| 200 ms | 0% | 99.00% | 2.00% |\n200 ms compute 中位 +99.00%'
        facts['calibration']['modes']['200ms/idle'] = {'elapsed_ratio': 0, 'cpu': 0, 'cpu_unit': 'core_seconds_delta'}
        audit = N.audit_draft(text, facts)
        self.assertEqual(len(audit['corrections']), 2)
        self.assertEqual({r['verified'] for r in audit['corrections']}, {1.0})
        rendered = N.render(facts)
        self.assertNotIn('99.00%', rendered)
        self.assertIn('| 200ms | compute | 1.00 | 2.00 | % |', rendered)
        self.assertFalse(audit['unstructured_draft_prose_certified'])

    def test_pause_means_and_intervals_recomputed_from_paired_completion_times(self):
        records = []
        for block in range(3):
            for strategy, a, b in [('resident', 10, 20), ('snapshot', 11, 17)]:
                records.append({'pair_id': str(block), 'strategy': strategy, 'wait_s': 8, 'seed': block,
                                't_a_complete': a, 't_b_complete': b})
        supplied = {'wait_s': '8', 'successful_pairs': '3'}
        for metric, value in zip(N.GAINS, (3, 1, 2, 3)):
            supplied.update({metric + '_mean': str(value), metric + '_median': str(value),
                             metric + '_mean_ci95': json.dumps([value, value])})
        result = N.pause_summary(records, [supplied])
        self.assertEqual(result[0]['sum_gain_s_mean'], 2)
        supplied['sum_gain_s_mean'] = '200'
        with self.assertRaisesRegex(ValueError, '不一致'):
            N.pause_summary(records, [supplied])
        records[-1]['seed'] = 999
        with self.assertRaisesRegex(ValueError, '配对条件'):
            N.pause_summary(records, [supplied])

    def test_nonfinite_numeric_values_and_fabricated_missing_values_are_rejected(self):
        for value in ('NaN', 'inf', True):
            with self.assertRaises(ValueError):
                N.number(value)
        with self.assertRaisesRegex(ValueError, '缺失值'):
            N.equal('0', None, 'missing')


class DeliveryTests(ExperimentCase):
    def setUp(self):
        super().setUp()
        self.home = self.base / 'instance'
        self.k = SimpleNamespace(home=self.home, kernel_dir=self.home / 'kernel',
                                 runs_dir=self.home / 'kernel/runs', _save=lambda a: None,
                                 _stop_requested=lambda: False)
        self.a['history'] = [{'role': 'reviewer', 'result': {'verdict': 'pass', 'report': 'Fixture only; no performance data.'}}]
        (self.root / 'REPORT.md').write_text('200 ms compute 中位 +99.00%\nUnverified draft text.')
        digest = E.execution_digest(self.a)
        for i, case in enumerate(self.plan['experiments']):
            path = self.ws / 'evidence' / f'job-{i:04d}'
            E.write(path / 'artifacts/raw.json', {'fixture': i})
            job = {'case': case['id'], 'stage_key': case['suite'] + '.' + case['stage'],
                   'status': 'passed', 'directory': str(path), 'digest': digest,
                   'contract_hash': self.a['experiment']['contract_hash'],
                   'result': {'status': 'passed'}, 'artifacts': {'raw.json': D.sha(path / 'artifacts/raw.json')}}
            if job['stage_key'] == 'environment.unit-tests':
                job['test_paths'] = list(E.UNIT_TESTS)
            self.a['experiment']['jobs'].append(job)
            E.write(path / 'receipt.json', job)
        self.a['experiment'].update(reviewed_digest=workflow_host.impl_digest(self.a, self.root),
                                    reviewed_executables=workflow_host.executables(self.root))
        with patch('kernel.experiment_runtime.verify', return_value=''), \
             patch('kernel.experiment_report.build', return_value=fixture_facts()):
            p = D.prepare(self.k, self.a)
        self.a['experiment']['reviewed_report_digest'] = p['digest']

    def test_completion_requires_verified_export_and_original_is_preserved(self):
        self.assertIn('证据包尚未完成', E.done_gate(self.k, self.a))
        before = D.sha(self.root / 'REPORT.md')
        result = D.publish(self.k, self.a)
        self.assertEqual(E.done_gate(self.k, self.a), '')
        directory = Path(result['directory'])
        self.assertEqual(D.sha(directory / 'REPORT.original.md'), before)
        self.assertNotIn('99.00%', (directory / 'REPORT.md').read_text())
        self.assertEqual(D.sha(self.root / 'REPORT.md'), before)
        self.assertTrue(E.read(directory / 'report-audit.json')['corrections'])

    def test_interrupted_copy_resumes_without_publishing_partial_data(self):
        counter = iter([False, True])
        self.k._stop_requested = lambda: next(counter)
        with self.assertRaises(InterruptedError):
            D.publish(self.k, self.a)
        self.assertNotIn('delivery', self.a['experiment'])
        self.assertFalse((self.home / 'deliveries/a-0001').exists())
        staging = Path(self.a['experiment']['delivery_staging']['directory'])
        self.assertTrue(staging.exists())
        self.k._stop_requested = lambda: False
        result = D.publish(self.k, self.a)
        self.assertFalse(staging.exists())
        self.assertEqual(D.verify_package(result['directory'])['status'], 'complete')

    def test_restart_after_atomic_rename_adopts_identical_completed_package(self):
        first = D.publish(self.k, self.a)
        self.a['experiment'].pop('delivery')
        self.assertEqual(D.publish(self.k, self.a), first)

    def test_published_file_or_manifest_corruption_blocks_success(self):
        package = Path(D.publish(self.k, self.a)['directory'])
        (package / 'facts.json').write_text('{}')
        self.assertIn('校验失败', E.done_gate(self.k, self.a))
        with self.assertRaises(ValueError):
            D.publish(self.k, self.a)

    def test_modified_raw_evidence_is_not_silently_repaired_or_exported(self):
        job = self.a['experiment']['jobs'][0]
        (Path(job['directory']) / 'artifacts/raw.json').write_text('changed')
        with self.assertRaisesRegex(ValueError, '原始证据变化'):
            D.publish(self.k, self.a)

    def test_export_permission_failure_keeps_completion_gate_closed(self):
        with patch('kernel.experiment_delivery.shutil.copyfile', side_effect=PermissionError('fixture permission denied')):
            with self.assertRaises(PermissionError):
                D.publish(self.k, self.a)
        self.assertNotIn('delivery', self.a['experiment'])
        self.assertIn('证据包尚未完成', E.done_gate(self.k, self.a))

    def test_symlink_output_and_unlisted_export_files_are_rejected(self):
        outside = self.base / 'outside'
        outside.mkdir()
        link = self.base / 'link'
        link.symlink_to(outside, target_is_directory=True)
        self.a['experiment']['delivery_output'] = str(link / 'package')
        with self.assertRaisesRegex(ValueError, '符号链接'):
            D.publish(self.k, self.a)
        self.assertEqual(list(outside.iterdir()), [])
        self.a['experiment'].pop('delivery_output')
        package = Path(D.publish(self.k, self.a)['directory'])
        (package / 'unexpected.txt').write_text('not in manifest')
        with self.assertRaisesRegex(ValueError, '清单以外'):
            D.verify_package(package)

    def test_forged_completed_package_is_not_adopted_after_restart(self):
        package = Path(D.publish(self.k, self.a)['directory'])
        self.a['experiment'].pop('delivery')
        manifest = E.read(package / 'manifest.json')
        (package / 'REPORT.md').write_text('forged')
        manifest['files']['REPORT.md'] = D.sha(package / 'REPORT.md')
        manifest['identity'] = E.digest(manifest['files'])
        E.write(package / 'manifest.json', manifest)
        with self.assertRaisesRegex(ValueError, '当前验收版本'):
            D.publish(self.k, self.a)

    def test_invalid_manifest_is_rejected_without_crashing_the_completion_protocol(self):
        package = Path(D.publish(self.k, self.a)['directory'])
        for invalid in ([], None, {'schema': 1, 'files': []}, {'schema': 1, 'files': {'report': True}}):
            E.write(package / 'manifest.json', invalid)
            with self.assertRaisesRegex(ValueError, '格式无效'):
                D.verify_package(package)

    def test_full_package_verification_obeys_stop_without_changing_published_files(self):
        result = D.publish(self.k, self.a)
        before = D.sha(Path(result['directory']) / 'manifest.json')
        def stop():
            raise InterruptedError('fixture verification stop')
        with self.assertRaises(InterruptedError):
            D.verify_package(result['directory'], check=stop)
        self.assertEqual(D.sha(Path(result['directory']) / 'manifest.json'), before)
        self.assertEqual(D.verify_package(result['directory'])['status'], 'complete')

    def test_unsettled_budget_prevents_export(self):
        E.write(self.k.runs_dir / self.a['id'] / 'money.json', {'spent': '1', 'reservations': {'active': '1'}})
        with self.assertRaisesRegex(ValueError, '未结算'):
            D.publish(self.k, self.a)

    def test_unsafe_paths_and_changed_reviewed_report_are_rejected(self):
        for name in ('../outside', '/absolute', 'C:/outside', 'dir\\outside'):
            with self.assertRaises(ValueError):
                D.safe(self.base, name)
        p = self.a['experiment']['delivery_prepared']
        (Path(p['directory']) / 'REPORT.md').write_text('changed')
        self.assertIn('发生变化', D.review_error(self.a))
