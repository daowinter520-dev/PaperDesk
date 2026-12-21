"""Conversation and retry integration with temporary homes and sandboxed fake agents."""
import base64
import json
import shutil
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

from kernel import decision, papers
from paperdesk import desk, task_chat, worker
from paperdesk.__main__ import action, view
from tests import test_paperdesk as fixtures


class TaskChat(unittest.TestCase):
    setUp = fixtures.DeskTests.setUp

    def submit(self, **data):
        self.d.health = ''
        self.d.enqueue(data, fixtures.NOW)
        return self.d.state['jobs'][-1]

    def info(self, j):
        return action(self.d, '/api/task', {'id': j['id']})

    def send(self, info, **kwargs):
        return action(self.d, '/api/task/send', {k: info[k] for k in ('id', 'state', 'version')} | kwargs)

    def test_legacy_search_revision_persists_and_reaches_worker(self):
        j = self.submit(kind='topic', text='旧主题', count=2)
        j.update(state='failed', message='arXiv 未返回论文', tries=2)
        self.d.settings['topic'] = '定时计划'
        old = self.info(j)
        for count in [0, 11, True]:
            with self.assertRaises(ValueError):
                self.send(old, source=dict(kind='topic', count=count, text='new'))
        self.send(old, source=dict(kind='topic', count=5, text='cat:cs.IR'), instructions='比较检索性能', mode='publish')
        with self.assertRaises(ValueError):
            self.send(old, instructions='stale')
        self.d = desk.Desk(self.home)
        j, = self.d.state['jobs']
        self.assertEqual((j['label'], j['mode'], j['state'], j['tries']), ('cat:cs.IR', 'local', 'queued', 0))
        self.assertEqual(self.d.settings['topic'], '定时计划')
        self.assertIn('未返回论文', self.info(j)['messages'][1]['text'])
        self.assertNotIn('比较检索性能', json.dumps(view(self.d), ensure_ascii=False))
        self.assertEqual(papers.read_json(self.d.base / j['id'] / 'input.json')['text'], '旧主题')
        def stub(*args, **kwargs):
            worker.run(self.home, task_chat.folder(self.d, j))
            return fixtures.Mock(returncode=0)
        with patch.object(worker.sources, 'fetch'), patch.object(worker.sources, 'arxiv_query', return_value=[{'url':'https://arxiv.org/abs/2005.11401'}]) as query, patch.object(papers, 'run_batch', return_value=(0, 'ok')) as batch, patch.object(desk.subprocess, 'run', side_effect=stub):
            self.d.run_one()
        args = parse_qs(query.call_args.args[0])
        self.assertEqual(args['search_query'], ['cat:cs.IR'])
        self.assertEqual(args['max_results'], ['5'])
        self.assertEqual(batch.call_args.kwargs['desk_instructions'], '比较检索性能')
        self.assertEqual(j['state'], 'done')

    def test_worker_progress_is_added_to_task_conversation(self):
        j = self.submit(kind='links', text='2005.11401')

        def fake_batch(*args, **kwargs):
            kwargs['progress']({'stage': 'test_progress', 'message': '已进入精读阶段。'})
            return 0, 'ok'

        def stub(*args, **kwargs):
            worker.run(self.home, task_chat.folder(self.d, j))
            return fixtures.Mock(returncode=0)

        with patch.object(papers, 'run_batch', side_effect=fake_batch), \
             patch.object(desk.subprocess, 'run', side_effect=stub):
            self.d.run_one()

        messages = self.info(j)['messages']
        progress = [m['text'] for m in messages if m['role'] == 'progress']
        self.assertIn('任务已启动，正在准备论文原文和精读流程。', progress)
        self.assertIn('正在解析任务输入。', progress)
        self.assertIn('已收到 1 个论文来源。', progress)
        self.assertIn('已进入精读阶段。', progress)

    def test_isolation_validation_and_existing_batch(self):
        j = self.submit(kind='links', text='2005.11401')
        other = self.submit(kind='topic', text='B', count=2)
        with self.assertRaises(ValueError):
            self.info({'id': '../config'})
        info = self.info(j)
        with self.assertRaises(ValueError):
            self.send(info, source=dict(kind='links', text='/etc/passwd'))
        with self.assertRaises(ValueError):
            self.send(info, instructions='x'*3001)
        self.send(info, instructions='只发给任务 A')
        self.assertNotIn('只发给任务 A', str(self.info(other)))
        with self.assertRaises(ValueError):
            self.send(info, instructions='stale')
        j['state'] = 'reading'
        with self.assertRaises(ValueError):
            self.send(self.info(j), instructions='不能覆盖')
        batch = papers.new_batch(self.home, 'read', 't', [dict(status='published'), dict(status='failed')])
        desk.write(self.d.base / j['id'] / 'batch.json', {'id': batch['id']})
        j['state'] = 'failed'
        self.assertIsNone(self.info(j)['source'])
        with self.assertRaises(ValueError):
            self.send(self.info(j), source=dict(kind='links', text='2005.11402'))
        self.send(self.info(j), instructions='纠正数字')
        self.assertEqual(self.d.batch(j), batch)

    def test_inbox_scope_and_no_approval(self):
        j = self.submit(kind='topic', text='t', count=2)
        batch = papers.new_batch(self.home, 'collect', 't', [dict(status='waiting', attempt='a-0002')])
        desk.write(self.d.base / j['id'] / 'batch.json', {'id': batch['id']})
        j.update(state='paused')
        dm = decision.CommandLineDecisionMaker(self.home / 'kernel')
        with self.assertRaises(decision.Waiting):
            dm.ask('另一个任务', 'C', 'a-0001:work:0:question')
        with self.assertRaises(decision.Waiting):
            dm.approve('批准', 'C', 'a-0002:work:1:approval')
        self.assertFalse(self.info(j)['questions'])
        for number in (1, 2):
            with self.assertRaises(ValueError):
                self.send(self.info(j), number=number, answer='X')
        self.assertEqual(len(dm.open_items()), 2)

    @unittest.skipUnless(sys.platform == 'linux' and shutil.which('bwrap') and shutil.which('pdftotext'), 'requires sandbox')
    def test_real_question_resume_then_local_followup(self):
        impl = self.config['agent']['behaviors']['implementer']
        good = impl.copy()
        impl.clear()
        impl.update(when_prompt={'聚焦实验': dict(good, ask='要比较哪一组？')}, result={'give_up': '没有收到要求'})
        desk.write(self.d.config, self.config)
        j = self.submit(kind='pdf', text='', files=[dict(name='demo.pdf', data=base64.b64encode(fixtures.text_pdf()).decode())])
        self.assertNotIn(str(self.home), str(self.info(j)))
        self.d.run_one()
        self.assertEqual(j['state'], 'failed', j)
        self.send(self.info(j), instructions='聚焦实验')
        self.d.run_one()
        self.assertEqual(j['state'], 'paused', (j, (self.d.base/j['id']/'worker.log').read_text()[-600:]))
        q, = self.info(j)['questions']
        self.assertEqual(q['text'], '要比较哪一组？')
        other = self.submit(kind='pdf', text='', files=[dict(name='second.pdf', data=base64.b64encode(fixtures.text_pdf()).decode())])
        self.d.run_one()
        self.assertEqual(other['state'], 'queued')
        # Simulate an older job whose automatic retry has just become due.
        self.d.state['jobs'].reverse()
        attempt = self.d.batch(j)['items'][0]['attempt']
        with self.assertRaises(ValueError):
            self.d.retry(j['id'])
        with self.assertRaises(ValueError):
            self.send(self.info(j), number=q['number']+1, answer='bad')
        self.send(self.info(j), number=q['number'], answer='第一组', instructions='聚焦实验')
        self.d.run_one()
        self.assertEqual(j['state'], 'done', j)
        self.assertEqual(self.d.batch(j)['items'][0]['attempt'], attempt)
        a = papers.read_json(self.home/'kernel/state/attempts'/f'{attempt}.json')
        self.assertEqual(other['state'], 'queued')
        other['next'] = 9999999999
        self.assertEqual(a['answers'][0]['answer'], '第一组')
        self.assertEqual(a['calls'][0]['session'], a['calls'][1]['session'])
        slug, = papers.catalog(self.home)
        impl.clear()
        impl.update(good)
        evidence = json.loads(impl['write_files']['evidence.json'])
        evidence[0]['paper'] = slug
        impl['write_files']['evidence.json'] = json.dumps(evidence)
        desk.write(self.d.config, self.config)
        j['mode'] = 'publish'
        cards = self.d.state['cards'].copy()
        batch = self.d.batch(j)
        self.send(self.info(j), instructions='结果是多少？')
        self.d.run_one()
        self.assertEqual(j['state'], 'done', j)
        self.assertIn('42', self.info(j)['messages'][-1]['text'])
        self.assertEqual(self.d.state['cards'], cards)
        self.assertEqual(self.d.batch(j), batch)
        self.assertFalse(self.d.state['issues'])
