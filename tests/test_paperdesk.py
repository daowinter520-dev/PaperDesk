"""Local-only integration checks: real SIA subprocess, Poppler, sandbox and stub agents."""
import base64
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.request import Request, ProxyHandler, build_opener
from urllib.error import HTTPError
from http.server import ThreadingHTTPServer

from paperdesk import desk, outbox, wechat, report, worker
from paperdesk.__main__ import Handler, action, view
from tests.test_papers_runtime import text_pdf

NOW = datetime(2026, 12, 17, 20, 0, tzinfo=desk.CST)


class Delivery(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.api.cover.return_value = 'cover-id'
        self.api.draft.return_value = 'draft-id'
        self.api.submit.return_value = 'task-id'
        self.api.status.side_effect = [{'publish_status': 1}, {'publish_status': 0,
                                       'article_detail': {'item': [{'article_url': 'https://mp.weixin.qq.com/s/test'}]}}]
        self.row = {'owner': 'wx', 'mode': 'publish', 'state': 'ready'}
        self.acc = {'appid': 'wx', 'mode': 'publish', 'media': ''}
        self.writes = []

    def step(self, t=100):
        outbox.advance(self.row, self.acc, self.api, lambda: self.writes.append(self.row.copy()), lambda: b'cover', now=t)

    def test_submit_is_not_success(self):
        for _ in range(3):
            self.step()
        self.assertEqual(self.row['state'], 'checking')
        self.step(120)
        self.assertEqual(self.row['state'], 'checking')
        self.step(200)
        self.step(300)
        self.assertEqual(self.row['state'], 'published')
        self.assertEqual(self.row['url'], 'https://mp.weixin.qq.com/s/test')
        self.api.submit.assert_called_once_with('draft-id')
        self.assertEqual([e['operation'] for e in self.writes if e['state'] == 'writing'], ['cover', 'draft', 'submit'])

    def test_no_upgrade_or_switch(self):
        self.acc['appid'] = 'other'
        self.step()
        self.api.auth.assert_not_called()
        self.acc['appid'] = 'wx'
        self.row.update(mode='draft')
        for _ in range(5):
            self.step()
        self.assertEqual(self.row['state'], 'drafted')
        self.api.submit.assert_not_called()

    def test_uncertain_write_and_crash(self):
        self.step()
        self.api.draft.side_effect = wechat.Unknown()
        self.step()
        self.step(600)
        self.assertEqual(self.row['state'], 'uncertain')
        self.row.update(state='writing')
        self.step(700)
        self.assertEqual(self.api.draft.call_count, 1)
        self.assertEqual(self.row['state'], 'uncertain')

    def test_explicit_error_does_not_resubmit_draft(self):
        self.api.submit.side_effect = wechat.Refused('微信 48001')
        for _ in range(4):
            self.step()
        self.assertEqual(self.row['state'], 'blocked')
        self.assertEqual(self.row['draft_id'], 'draft-id')
        self.assertEqual(self.api.draft.call_count, 1)

    def test_wire_format(self):
        with patch('paperdesk.wechat.build_opener') as opener:
            sender = opener.return_value.open
            sender.return_value.__enter__.return_value.read.side_effect = [
                b'{"access_token":"tok"}', b'{"media_id":"cover"}', b'{"media_id":"draft"}',
                b'{"publish_id":123}', b'{"publish_status":0}', b'{"errcode":48001,"errmsg":"do not echo"}']
            wx = wechat.WeChat('wx', 'secret')
            self.assertEqual(wx.cover(b'png'), 'cover')
            wx.draft({'title': '中文', 'html': '<p>正文</p>'}, 'cover')
            wx.submit('draft')
            wx.status(123)
            with self.assertRaises(wechat.Refused) as err:
                wx.submit('draft')
            self.assertNotIn('do not echo', str(err.exception))
            requests = [c.args[0] for c in sender.call_args_list]
            self.assertTrue(all(x.full_url.startswith('https://api.weixin.qq.com/cgi-bin/') for x in requests))
            self.assertIn(b'name="media"', requests[1].data)
            self.assertEqual(json.loads(requests[2].data)['articles'][0]['thumb_media_id'], 'cover')
            self.assertEqual(json.loads(requests[3].data), {'media_id': 'draft'})
            self.assertEqual(json.loads(requests[4].data), {'publish_id': 123})


class DeskTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / 'home'
        self.config = {'limits': {'per_attempt_usd': 5, 'per_attempt_minutes': 5},
                       'paper': {'vault': str(self.root / 'vault')},
                       'agent': {'adapter': 'fake', 'behaviors': {
                           'implementer': {'write_files': {
                               'note.md': '# 论文\n\n## 一句话理解\n\n这篇模拟论文报告的测试结果为 42（第1页）。',
                               'evidence.json': json.dumps([{'claim': '结果是42', 'page': 1, 'quote': 'The result is 42.'}])},
                               'result': {'handoff': 'review', 'metadata': {'title': '模拟论文', 'authors': ['A']}}},
                           'reviewer': {'result': {'verdict': 'pass', 'report': '已对照第 1 页'}}}}}
        desk.write(self.home / 'kernel/config.json', self.config)
        self.d = desk.Desk(self.home)

    def test_input(self):
        for bad in ('/etc/passwd', 'file:///test', 'http://example.org', 'https://name:pwd@example.org', 'try something'):
            with self.assertRaises(ValueError):
                desk.parse_input(bad)
        for url in ('https://localhost/', 'https://127.0.0.1/', 'https://[::1]', 'file:///etc'):
            with self.assertRaises(ValueError):
                worker.validate_url(url)
        self.assertEqual(desk.parse_input('2005.11401v4\nhttps://arxiv.org/abs/2005.11401v4'), ['https://arxiv.org/abs/2005.11401v4'])
        self.assertEqual(desk.parse_input('10.1234/Paper'), ['https://doi.org/10.1234/paper'])

    def test_clock_and_restart(self):
        d = self.d
        d.health = ''
        d.settings.update(daily=True, topic='retrieval')
        d.tick(NOW.replace(hour=7))
        self.assertFalse(d.state['jobs'])
        d.tick(NOW)
        d = desk.Desk(self.home)
        d.health = ''
        d.tick(NOW)
        self.assertEqual(len(d.state['jobs']), 1)
        self.assertFalse(d.state['issues'])
        d.state['jobs'][0].update(state='done')  # Simulate the worker completing before cutoff.
        for slug in ('a', 'b'):
            d.state['cards'][slug] = {'mode': 'local', 'slug': slug, 'title': '<img>', 'ref': '', 'lines': [('摘要', 'A & B')]}
            d.tick(NOW)
        self.assertEqual(len(d.state['issues']), 1)
        self.assertEqual(len(d.pending('local')), 1)
        d.tick(NOW + timedelta(days=1))
        self.assertEqual(len(d.pending('local')), 1)  # The next scheduled job is still queued.
        d.state['jobs'][-1].update(state='done')
        d.tick(NOW + timedelta(days=1))
        self.assertFalse(d.pending('local'))
        self.assertEqual(len(d.state['issues']), 2)
        self.assertEqual(len(d.state['jobs']), 2)
        self.assertIn('&lt;img&gt;', next((d.base / 'reports').glob('*.html')).read_text())

    def test_no_secret_or_historical_content(self):
        d = self.d
        d.settings.update(secret='never-return-this', cover='nope')
        self.assertNotIn('never-return-this', json.dumps(view(d)))
        with self.assertRaises(ValueError):
            d.setup({})
        with self.assertRaises(ValueError):
            d.configure(dict(d.settings, mode='publish', agree=True))
        with self.assertRaises(ValueError):
            action(d, '/api/note', {'slug': '../config'})

    def test_http_boundary(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.key = 'test-access'
        server.desk = self.d
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}'
        urlopen = build_opener(ProxyHandler({})).open
        self.assertIn('论文工作台', urlopen(url).read().decode())
        for headers in ({}, {'X-Desk-Key': server.key, 'Origin': 'https://outside.invalid'}, {'X-Desk-Key': server.key, 'Host': 'untrusted.test'}):
            with self.assertRaises(HTTPError) as exc:
                urlopen(Request(url+'/api/state', b'{}', {'Content-Type': 'application/json', **headers}))
            self.assertEqual(exc.exception.code, 403)
        result = urlopen(Request(url+'/api/state', b'{}', {'Content-Type':'application/json', 'X-Desk-Key':server.key}))
        self.assertEqual(json.load(result)['settings']['mode'], 'local')

    @unittest.skipUnless(sys.platform == 'linux' and shutil.which('bwrap') and shutil.which('pdftotext'), 'requires Linux sandbox')
    def test_real_pdf_queue_to_report(self):
        d = self.d
        self.assertEqual(d.health, '')
        data = {'kind': 'pdf', 'text': '', 'files': [{'name': '../../file.pdf', 'data': base64.b64encode(text_pdf()).decode()}]}
        action(d, '/api/submit', data)
        d.run_one()
        job = d.state['jobs'][0]
        self.assertEqual(job['state'], 'done', (job, (d.base / job['id'] / 'worker.log').read_text()[-700:]))
        self.assertEqual(len(d.pending('local')), 1)
        d.tick(NOW)
        slug = view(d)['library'][0]['slug']
        single = (d.base / 'covers' / (slug + '.png')).read_bytes()
        self.assertEqual(base64.b64decode(action(d, '/api/issue', {'sample':slug})['cover']), single)
        issue = action(d, '/api/issue', {'id':'2026-12-17-local'})
        self.assertIn('42', issue['html'])
        daily = (d.base / 'reports/2026-12-17-local.png').read_bytes()
        self.assertEqual(base64.b64decode(issue['cover']), daily)
        self.assertNotEqual(single, daily)
        self.assertIn('42', action(d, '/api/note', {'slug':view(d)['library'][0]['slug']})['text'])
        self.assertEqual(len(list((d.base / 'reports').glob('*.html'))), 1)
        action(d, '/api/submit', data)
        d.run_one()
        self.assertEqual(view(d)['jobs'][0]['items'][0]['state'], 'duplicate')
        self.assertFalse(d.pending('local'))


class AutomationTests(unittest.TestCase):
    def test_subsections_and_plain_text(self):
        lines = dict(report.excerpts('''# 某篇论文
## 方法与关键公式
### 总体架构
![图](assets/file.png)

检索器首先选出相关的候选文档，再由生成器回答问题。
## 实验设置与主要结果
### 问答
测试结果显示，准确率达到 70%，高于基线三个百分点。
## 贡献与局限
### 作者声明的贡献
发明了很多非常有意思的新技术，取得了不错的结果。
### 需要限定的地方
只在英语环境下做了实验，尚未验证跨语言效果。
'''))
        self.assertIn('检索器', lines['方法'])
        self.assertIn('70%', lines['实验'])
        self.assertIn('尚未', lines['边界'])
        self.assertNotIn('assets', str(lines))

    def test_cross_host_redirect(self):
        req = Request('https://api.zotero.org/test', headers={'Zotero-API-Key':'fake'})
        with patch('paperdesk.worker.validate_url') as validate:
            redirected = worker.Redirect().redirect_request(req, None, 302, 'found', {}, 'https://example.org/paper')
        self.assertFalse(redirected.has_header('Zotero-api-key'))
        validate.assert_called_once_with('https://example.org/paper')

    def test_expired_token_retries_once(self):
        api = Mock()
        api.draft.side_effect = wechat.Expired('微信 42001')
        row = {'owner':'wx', 'mode':'draft', 'state':'ready'}
        for now in [100, 105, 131, 200]:
            outbox.advance(row, {'appid':'wx','mode':'draft','media':'c'}, api, lambda: None, lambda: b'', now=now)
        self.assertEqual(row['state'], 'blocked')
        self.assertEqual(api.draft.call_count, 2)

    @unittest.skipUnless(sys.platform == 'linux' and shutil.which('opencode'), 'requires OpenCode')
    def test_first_run_setup_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = desk.Desk(Path(tmp))
            self.assertTrue(view(d)['new'])
            d.setup(dict(key='dummy-key-not-valid',model='demo',api='chat',gateway='https://demo.invalid/v1',
                         minutes=20,usd=2,call=1234,run=5000,day=50000))
            self.assertEqual(d.health, '')
            self.assertNotIn('dummy-key', json.dumps(view(d)))
            self.assertFalse(d.settings['daily'])
            self.assertEqual(d.settings['mode'], 'local')
            with self.assertRaises(ValueError):
                d.setup({})

    def test_scheduled_draft_from_settings_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            desk.write(home / 'kernel/config.json', {'agent':{'adapter':'opencode'}})
            d = desk.Desk(home)
            d.health = ''
            d.configure(dict(d.settings, topic='cat:cs.IR', daily=True, appid='wx'+'a'*16, secret='x'*32,
                             cover=base64.b64encode(b'\xff\xd8\xfftest').decode(), mode='draft', agree=True))
            d.tick(NOW)
            self.assertEqual(d.state['jobs'][0]['mode'], 'draft')
            d.state['jobs'][0].update(state='done')
            d.state['cards']['a'] = dict(mode='draft',slug='a',title='Article',ref='',lines=[('摘要','测试')])
            api = Mock()
            api.cover.return_value = 'cover'
            api.draft.return_value = 'draft'
            d.client = api
            d.tick(NOW)
            self.assertEqual(len(d.state['issues']), 1)
            d = desk.Desk(home)
            d.client = api
            d.tick(NOW)
            d.tick(NOW)
            self.assertEqual(view(d)['reports'][0]['state'], 'drafted')
            api.cover.assert_called_once()
            api.draft.assert_called_once()
            api.submit.assert_not_called()


class ModelSettingsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.key = self.home / 'kernel/key'
        desk.store(self.key, b'synthetic-key-only')
        self.cfg = {'agent': {'adapter': 'opencode'}, 'paper': {'vault': str(self.home / 'custom-vault'),
                    'extra': 'keep'}, 'limits': {'per_attempt_minutes': 30, 'per_attempt_usd': 5},
                    'opencode': {'model': 'before', 'key_file': str(self.key), 'provider': 'paper',
                    'binary': '/usr/bin/true', 'base_url': 'https://models.invalid/v1/', 'api': 'chat',
                    'limits': {'per_call': 300000, 'per_run': None, 'per_day': None}}}
        desk.write(self.home / 'kernel/config.json', self.cfg)
        self.d = desk.Desk(self.home)
        self.data = view(self.d)['modelConfig']

    def test_existing_profile_changes_worker_and_retains_vault(self):
        from kernel.supervisor import Kernel
        d = self.d
        snapshot = d.config.read_bytes()
        self.assertTrue(self.data['hasKey'])
        self.assertNotIn('key_file', self.data)
        self.assertNotIn('synthetic-key-only', json.dumps(view(d)))
        result = action(d, '/api/model', dict(self.data, model='after', api='responses', key='', usd=0.75))
        self.assertNotEqual(result['revision'], self.data['revision'])
        self.assertEqual(result['model'], 'after')
        self.assertIsNone(result['day'])
        self.assertIsNone(result['run'])
        cfg, team = Kernel(self.home)._config()
        actual = team.adapters['opencode'].settings
        self.assertEqual((actual.model, actual.api, actual.provider), ('after', 'responses', 'paper'))
        self.assertEqual(actual.key_file, self.key)
        self.assertEqual(json.loads(d.config.read_bytes())['paper'], self.cfg['paper'])
        self.assertEqual(next(d.base.glob('before-model-*.json')).read_bytes(), snapshot)
        self.assertEqual(d.config.stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(ValueError, '其他窗口'):
            action(d, '/api/model', self.data)
        self.assertEqual(view(desk.Desk(self.home))['modelConfig'], result)

    def test_blank_limits_round_trip_independently_and_can_be_restored(self):
        from kernel.supervisor import Kernel
        data = self.data
        for minutes, usd, call in [(None, 2, 400), (10, None, 500), (15, 3, None),
                                   (None, None, None), (30, 5, 300000)]:
            with self.subTest(minutes=minutes, usd=usd, call=call):
                data = action(self.d, '/api/model', dict(data, minutes=minutes, usd=usd, call=call,
                                                          run=1000000, day=2000000))
                self.assertEqual(view(desk.Desk(self.home))['modelConfig'], data)
                self.assertEqual((data['minutes'], data['usd'], data['call']), (minutes, usd, call))
                cfg, team = Kernel(self.home)._config()
                self.assertEqual(cfg.limits.per_attempt_seconds, minutes * 60 if minutes else float('inf'))
                self.assertEqual(cfg.limits.per_attempt_usd, usd if usd else float('inf'))
                self.assertEqual(team.adapters['opencode'].settings.limits,
                                 dict(per_call=call, per_run=1000000, per_day=2000000))

    def test_missing_limits_do_not_cancel_existing_caps(self):
        from kernel import limits
        for name in ('minutes', 'usd', 'call', 'run', 'day'):
            with self.subTest(field=name), self.assertRaises(ValueError):
                action(self.d, '/api/model', {k: v for k, v in self.data.items() if k != name})
        self.assertEqual(json.loads(self.d.config.read_bytes()), self.cfg)
        path = self.home / 'candidate.json'
        for values in [dict(per_attempt_minutes=None), dict(per_attempt_usd=None),
                       dict(per_attempt_minutes=0, per_attempt_usd=None),
                       dict(per_attempt_minutes=None, per_attempt_usd='Infinity')]:
            desk.write(path, dict(self.cfg, limits=values))
            with self.subTest(values=values), self.assertRaises(limits.ConfigError):
                limits.load(path)
        for agent in [dict(adapter='claude-code'), dict(adapter='opencode', slots=[])]:
            desk.write(path, dict(self.cfg, agent=agent, limits=dict(per_attempt_minutes=None, per_attempt_usd=None)))
            with self.subTest(agent=agent), self.assertRaises(limits.ConfigError):
                limits.load(path)

    def test_change_gateway_requires_fresh_key_and_preserves_original(self):
        data = dict(self.data, gateway='https://another.invalid/v2')
        for route in ('/api/model', '/api/model-test'):
            with self.assertRaisesRegex(ValueError, '重新填写'):
                action(self.d, route, dict(data, confirm=True))
        saved = action(self.d, '/api/model', dict(data, key='replacement-dummy'))
        self.assertEqual(saved['gateway'], data['gateway'])
        file = Path(json.loads(self.d.config.read_bytes())['opencode']['key_file'])
        self.assertEqual(file.read_bytes(), b'replacement-dummy')
        self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.key.read_bytes(), b'synthetic-key-only')
        self.assertNotIn('replacement-dummy', json.dumps(view(self.d)) + self.d.config.read_text())

    def test_invalid_draft_or_busy_never_replaces_working_profile(self):
        import fcntl
        raw = self.d.config.read_bytes()
        for bad in [dict(model='has spaces'), dict(api='bad'), dict(day=0), dict(call=0), dict(usd=True),
                    dict(call=1.5), dict(call=False), dict(minutes=-1), dict(usd=0), dict(usd=''),
                    dict(key='bad'), dict(gateway='https://user:key@invalid/v1'), dict(gateway='http://demo.invalid'),
                    dict(gateway='https://demo.invalid/v1?key=private'), dict(gateway='https://demo.invalid/v1/chat/completions')]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                action(self.d, '/api/model', dict(self.data, **bad))
        with (self.home / 'kernel/supervisor.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ValueError, '正在运行'):
                action(self.d, '/api/model', self.data)
        self.d.state['jobs'].append({'state':'reading'})
        with self.assertRaisesRegex(ValueError, '精读正在运行'):
            action(self.d, '/api/model', self.data)
        self.assertEqual(self.d.config.read_bytes(), raw)

    def test_optional_probe_uses_only_synthetic_prompt_and_no_redirects(self):
        before = self.d.config.read_bytes()
        with patch('paperdesk.model_config.http.client.HTTPSConnection') as client:
            with self.assertRaisesRegex(ValueError, '确认'):
                action(self.d, '/api/model-test', self.data)
            client.assert_not_called()
            conn = client.return_value
            response = conn.getresponse.return_value
            response.status = 200
            for api, path, answer in [('chat','/v1/chat/completions',b'{"choices":[{"message":{"content":"OK"}}]}'),
                                       ('responses','/v1/responses',b'{"object":"response","output":[{"type":"message"}]}')]:
                response.read.return_value = answer
                self.assertEqual(action(self.d, '/api/model-test', dict(self.data, api=api, confirm=True)), {'ok': True})
                method, url, payload, headers = conn.request.call_args.args
                self.assertEqual((method, url), ('POST', path))
                self.assertEqual(headers['Authorization'], 'Bearer synthetic-key-only')
                self.assertEqual(json.loads(payload)['model'], 'before')
                self.assertNotIn(b'vault', payload)
            response.read.return_value = b'{"error":"private"}'
            for code in [200, 302, 401, 429]:
                response.status = code
                with self.assertRaises(ValueError) as err:
                    action(self.d, '/api/model-test', dict(self.data, confirm=True))
                self.assertNotIn('private', str(err.exception))
            self.assertEqual(conn.request.call_count, 6)
        self.assertEqual(self.d.config.read_bytes(), before)
