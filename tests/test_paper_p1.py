"""P1: offline limits, conservative review, mixed batches and targeted recovery."""
import base64
import json
import shutil
import sys
import unittest
from unittest.mock import Mock, patch

from kernel import limits, papers, paper_reading
from paperdesk import desk, report, task_chat, worker
from paperdesk.__main__ import action, view
from tests import test_paperdesk as ui


class Timeout(unittest.TestCase):
    setUp = ui.ModelSettingsTests.setUp

    def test_timeout_round_trip_and_legacy_clients(self):
        self.assertEqual(self.data['callMinutes'], 30)
        data = self.data
        for value in (None, 2.5, 75):
            data = action(self.d, '/api/model', dict(data, callMinutes=value))
            self.assertEqual(data['callMinutes'], value)
            self.assertEqual(data['minutes'], 30)
            seconds = value * 60 if value else None
            self.assertEqual(json.loads(self.d.config.read_bytes())['call_timeout_seconds'], seconds)
            self.assertEqual(limits.load(self.d.config).call_timeout_seconds, seconds or float('inf'))
            data.pop('callMinutes')
            data = action(self.d, '/api/model', data)
            self.assertEqual(data['callMinutes'], value)

    def test_invalid_values_and_other_adapters(self):
        for bad in (0, -1, 'none', True, float('inf'), float('nan')):
            with self.assertRaises(ValueError):
                action(self.d, '/api/model', dict(self.data, callMinutes=bad))
        desk.write(self.d.config, dict(self.cfg, call_timeout_seconds=None, agent={'adapter': 'fake'}))
        self.assertEqual(limits.load(self.d.config).call_timeout_seconds, 1800)


class Review(unittest.TestCase):
    def test_legacy_and_conflicts(self):
        self.assertEqual(paper_reading.review_grade({'verdict': 'pass'})['grade'], 'clear')
        for result in (None, 'pass', {}, {'verdict': 'fail', 'severity': 'minor'},
                       {'verdict': 'pass', 'severity': 'blocker'}, {'verdict': 'pass', 'severity': 'unknown'},
                       {'verdict': 'pass', 'blocking_issues': ['公式错误']}, {'verdict': 'pass', 'bad_figures': ['2:1']},
                       {'verdict': 'pass', 'blocking_issues': False}, {'verdict': 'pass', 'suggestions': [42]}):
            self.assertEqual(paper_reading.review_grade(result)['grade'], 'blocker', result)

    def test_gate_rejects_interrupted_or_conflicting_review(self):
        event = dict(role='reviewer', step='paper-review', ok=True, result=dict(verdict='pass'))
        a = dict(workspace='.', history=[dict(kernel='review_copy', ok=True, data={'digest': 'd'}), event])
        with patch('kernel.workflow_host.impl_digest', return_value='d'), patch.object(papers, 'validate_artifact', return_value=''):
            self.assertFalse(papers.done_gate(None, a))
            a['history'].append(dict(event, interruption=True))
            self.assertTrue(papers.done_gate(None, a))
            a['history'].append(dict(event, result=dict(verdict='pass', severity='minor', blocking_issues=['错引'])))
            self.assertTrue(papers.done_gate(None, a))


class Refill(unittest.TestCase):
    setUp = ui.DeskTests.setUp

    def fixture(self):
        self.d.health = ''
        key = self.d.enqueue(dict(kind='topic', text='test', count=3), ui.NOW)
        self.folder = self.d.base / key
        self.batch = papers.new_batch(self.home, 'collect', 'test', [dict(status='duplicate'),
            dict(status='failed', input='one', error='bad'),
            dict(status='failed', input='two', network_error=True, error='network')])
        desk.write(self.folder / 'batch.json', {'id': self.batch['id']})
        j, = self.d.state['jobs']
        j.update(state='failed', tries=3)
        task_chat.thread(self.d, j)['instructions'] = '验证公式'
        self.d.save()
        self.d = desk.Desk(self.home)
        self.d.health = ''
        self.job, = self.d.state['jobs']
        self.assertEqual(self.job['state'], 'partial')
        return dict(id=key, state='partial', version=0, batch=self.batch['id'], indices=[1])

    def test_reject_stale_wrong_scope_and_duplicate_requests(self):
        payload = self.fixture()
        for change in [dict(indices=i) for i in ([], [True], [0], [1, 1], [-1], [3], '1')] + [
                dict(version=1), dict(version=False), dict(batch='different'), dict(state='failed')]:
            with self.assertRaises(ValueError):
                action(self.d, '/api/task/refill', payload | change)
        self.assertEqual(action(self.d, '/api/task/refill', payload | {'indices': [1, 2]})['queued'], 2)
        with self.assertRaises(ValueError):
            action(self.d, '/api/task/refill', payload)
        self.assertEqual(self.job['tries'], 0)
        self.assertIsNone(task_chat.details(self.d, self.job)['source'])
        self.job['state'] = 'paused'
        self.d.retry(self.job['id'])
        self.assertEqual(self.job['refill']['indices'], [1, 2])

    def test_selective_worker_restart_and_no_unrelated_network_retry(self):
        payload = self.fixture()
        action(self.d, '/api/task/refill', payload)
        self.job['state'] = 'reading'
        self.d.save()
        d = desk.Desk(self.home)
        d.health = ''
        def stub(*args, **kwargs):
            return Mock(returncode=worker.run(self.home, self.folder))
        with patch.object(worker.sources, 'fetch'), patch.object(desk.subprocess, 'run', side_effect=stub), \
             patch.object(papers, 'run_batch', return_value=(1, 'failed')) as run:
            d.run_one()
        self.assertEqual(run.call_args.kwargs['only_indices'], [1])
        self.assertEqual(run.call_args.kwargs['desk_instructions'], '验证公式')
        job, = d.state['jobs']
        self.assertEqual(job['state'], 'partial')
        self.assertNotIn('refill', job)
        with patch.object(papers.sources, 'resolve', side_effect=ValueError('test')) as resolve:
            papers.run_batch(self.home, self.batch, download_only=True, only_indices=[1])
        self.assertEqual(resolve.call_count, 1)
        self.assertEqual(resolve.call_args.args[0], 'one')
        self.assertEqual(self.batch['items'][2]['error'], 'network')

    def test_stale_pointer_never_restarts_search(self):
        payload = self.fixture()
        action(self.d, '/api/task/refill', payload)
        with patch.object(worker.sources, 'fetch'), patch.object(worker.sources, 'arxiv_query') as query, \
             patch.object(papers, 'run_batch') as run:
            with self.assertRaises(ValueError):
                worker.run(self.home, self.folder, {'refill': dict(batch='stale', indices=[1])})
            query.assert_not_called()
            run.assert_not_called()

    def test_mixed_review_and_no_false_partial(self):
        j = dict(state='failed')
        for items in ([], ['published'], ['failed'], ['failed', 'failed']):
            task_chat.mark_partial(j, dict(items=[dict(status=s) for s in items]))
            self.assertEqual(j['state'], 'failed')
        for state in ('paused', 'queued', 'reading'):
            j.update(state=state)
            task_chat.mark_partial(j, dict(items=[dict(status='published'), dict(status='failed')]))
            self.assertEqual(j['state'], state)

    @unittest.skipUnless(sys.platform == 'linux' and shutil.which('bwrap') and shutil.which('pdftotext'), 'requires sandbox')
    def test_pdf_to_partial_to_done_without_rebilling_first_paper(self):
        reviewer = self.config['agent']['behaviors']['reviewer']
        reviewer['result'] = dict(verdict='pass', severity='minor', suggestions=['建议统一标点'])
        reviewer['when_prompt'] = {'upload-2': {'result': dict(verdict='pass', severity='minor', blocking_issues=['公式有误'])}}
        impl = self.config['agent']['behaviors']['implementer']
        impl['result'].pop('metadata')
        desk.write(self.d.config, self.config)
        files = [dict(name=f'{i}.pdf', data=base64.b64encode(ui.text_pdf(b' ' * i)).decode()) for i in (1, 2)]
        key = self.d.enqueue(dict(kind='pdf', text='', files=files), ui.NOW)
        self.d.run_one()
        j, = view(self.d)['jobs']
        self.assertEqual(j['state'], 'partial', j)
        self.assertEqual(j['counts'], dict(total=2, published=1, duplicate=0, failed=1))
        self.assertEqual([x['review']['grade'] for x in j['items']], ['minor', 'blocker'])
        self.assertNotIn('建议统一标点', str(self.d.state['cards']))
        self.assertIn('公式有误', str(action(self.d, '/api/task', {'id': key})))
        self.d.tick(ui.NOW)
        self.assertFalse(self.d.state['issues'])
        self.assertEqual(view(self.d)['waiting'][0]['jobs'], [key])
        first, second = self.d.batch(j)['items']
        def ledger(item):
            return papers.read_json(self.home / 'kernel/state/attempts' / (item['attempt'] + '.json'))
        original = ledger(first)
        self.assertEqual(len(original['calls']), 2)
        turns = len(ledger(second)['calls'])
        reviewer.pop('when_prompt')
        desk.write(self.d.config, self.config)
        action(self.d, '/api/task/refill', dict(id=key, state='partial', version=j['chatVersion'], batch=j['batch'], indices=[1]))
        with patch.object(report, 'reviewed_card', wraps=report.reviewed_card) as cards:
            self.d.run_one()
            self.assertEqual(cards.call_count, 1)
        self.assertEqual(self.d.state['jobs'][0]['state'], 'done')
        self.assertEqual(ledger(first), original)
        self.assertEqual([c['step'] for c in ledger(second)['calls'][turns:]], ['paper-fix', 'paper-review'])
        self.assertEqual(len(self.d.state['cards']), 2)
        self.d.tick(ui.NOW)
        issue, = self.d.state['issues'].values()
        self.assertEqual(len(issue['slugs']), 2)
        self.assertIn('第 1 页', issue['html'])
        self.assertFalse(view(self.d)['waiting'])
