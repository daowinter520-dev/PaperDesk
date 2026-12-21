"""Offline regressions: real PDF and sandbox, no provider or account."""
from dataclasses import replace
import json
from pathlib import Path
from http.client import IncompleteRead
import shutil
import socket
import ssl
import sys
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from kernel import agents, paper_recovery as recovery, papers, paper_figures
from kernel.supervisor import Kernel
from paperdesk import worker, desk, task_chat
from tests import test_paperdesk as ui, test_papers_runtime as runtime


class Classification(unittest.TestCase):
    def test_structured_gateway_error(self):
        data = {'statusCode': 400, 'message': 'openai_error', 'responseBody': json.dumps({'error': {
            'type': 'upstream_error', 'code': 'bad_response_status_code'}})}
        result = agents.parse_opencode_json(json.dumps({'type':'error','error':{'data':data}}), 1)
        self.assertTrue(recovery.model_reason(result.output, result.http_status, result.upstream_error))
        self.assertNotIn('responseBody', str(result))
        self.assertTrue(recovery.model_reason('当前请求暂时无法处理，请稍后再试'))
        self.assertIn('DNS', recovery.model_reason('连不上模型网关（gaierror）', 502))
        self.assertIn('SSL', recovery.model_reason('连不上模型网关（SSLCertVerificationError）', 502))
        for status, message in [(400,'openai_error'), (401,'temporary'), (403,'temporarily unavailable'),
                                (429,'insufficient_quota'), (503,'invalid API key'), (None,'context length exceeded')]:
            self.assertFalse(recovery.model_reason(message, status))

    def test_dns_tls_safe_reads_only(self):
        for err, name in [(socket.gaierror(-3, 'temporary'), 'DNS'),
                          (IncompleteRead(b'partial', 20), '连接中断'),
                          (URLError(ssl.SSLCertVerificationError(1,'bad chain')), 'SSL'),
                          (HTTPError('https://example.org',503,'down',{},None),'503')]:
            with patch.object(worker,'_fetch',side_effect=err):
                with self.assertRaisesRegex(recovery.ReadFailure, name):
                    worker.bounded_fetch('https://example.org')
                with self.assertRaises(type(err)):
                    worker.bounded_fetch('https://example.org', b'write')
        with self.assertRaises(ValueError):
            worker.bounded_fetch('https://127.0.0.1/paper')
        self.assertFalse(recovery.network_reason(HTTPError('url',404,'missing',{},None)))

    def test_opaque_provider_error_does_not_copy_response(self):
        data = {'statusCode': 503, 'headers': {'private': 'do-not-record'}, 'responseBody': 'private'}
        result = agents.parse_opencode_json(json.dumps({'type':'error','error':{'data':data}}), 1)
        self.assertNotIn('private',str(result))
        self.assertTrue(recovery.model_reason(result.output, result.http_status))

    def test_stop_breaks_model_backoff(self):
        k = Mock(); k._stop_requested.return_value = True
        with patch.object(recovery.time,'sleep') as sleep:
            recovery.wait_for_retry(k, {'paper_retry':dict(auto=True,delay=45,due=10**12)}, lambda: 99)
            sleep.assert_not_called()


class Queue(unittest.TestCase):
    setUp = ui.DeskTests.setUp

    def test_pause_does_not_reset_network_catch_up(self):
        job = dict(state='paused',tries=2)
        task_chat.queue(job)
        self.assertTrue(job['resuming'])
        self.assertEqual(job['tries'], 2)

    def test_durable_search_retry_and_bound(self):
        self.d.health = ''
        self.d.enqueue(dict(kind='topic', text='test', count=1), ui.NOW)
        folder = self.d.base/self.d.state['jobs'][0]['id']
        def offline(*args, **kwargs):
            req = papers.read_json(folder/'request.json')
            papers.write_json(folder/'result.json', dict(run=req['run'], code=1, network_error=True, message=recovery.TLS))
            return Mock(returncode=1)
        for i in range(4):
            j = self.d.state['jobs'][0]; j['next'] = 0
            with patch.object(desk.subprocess,'run',side_effect=offline):
                self.d.run_one()
            self.assertEqual(j['state'], 'queued' if i<3 else 'failed')
            self.assertIn('SSL',j['message'])
            self.assertEqual(papers.read_json(folder/'request.json')['network_only'], i>0)
            self.d = desk.Desk(self.home); self.d.health = ''

    def test_mixed_batch_only_retries_transport(self):
        batch = papers.new_batch(self.home, 'read','x',[dict(status='failed',input='not-network',attempt='a-0099'),
            dict(status='pending',input='https://example.org/1.pdf'),dict(status='published',note='existing')])
        with patch.object(papers.sources,'resolve',side_effect=recovery.ReadFailure(recovery.DNS)) as resolve:
            papers.run_batch(self.home,batch,download_only=True,network_only=True)
            self.assertEqual(resolve.call_count,1)
        self.assertTrue(batch['items'][1]['network_error'])
        with patch.object(papers.sources,'resolve',return_value={'id':'one','sha256':'x'}) as resolve:
            papers.run_batch(self.home,batch,download_only=True,network_only=True)
            self.assertEqual(resolve.call_count,1)
        self.assertNotIn('network_error',batch['items'][1])
        self.assertEqual([i['status'] for i in batch['items']],['failed','downloaded','published'])


@unittest.skipUnless(sys.platform=='linux' and shutil.which('bwrap'), 'requires Linux sandbox')
class RecoveryRuntime(unittest.TestCase):
    setUp = runtime.PaperRuntime.setUp
    write_config = runtime.PaperRuntime.write_config

    def batch(self):
        return papers.new_batch(self.home,'read','offline',[dict(status='pending',input=str(self.pdf))])

    def state(self, batch):
        return papers.read_json(self.home/'kernel/state/attempts'/(batch['items'][0]['attempt']+'.json'))

    def fail_calls(self,batch,roles,reason='当前请求暂时无法处理',ending='error'):
        call = Kernel._call_agent
        def fault(k,a,team,role,*args,**kw):
            outcome, result, seconds, folder = call(k,a,team,role,*args,**kw)
            if roles and role == roles[0]:
                roles.pop(0)
                return ending,replace(result,ok=False,output=reason),seconds,folder
            return outcome,result,seconds,folder
        with patch.object(Kernel,'_call_agent',fault),patch.object(recovery,'MODEL_DELAYS',(0,0,0)):
            return papers.run_batch(self.home,batch,desk_instructions='')

    def test_reviewer_interruption_does_not_accept_written_pass(self):
        b=self.batch(); code,message=self.fail_calls(b,['reviewer'])
        self.assertEqual(code,0,message)
        a=self.state(b)
        self.assertEqual([x['step'] for x in a['calls']],['paper-read','paper-review','paper-review'])
        self.assertTrue(a['history'][-2]['interruption'])
        self.assertEqual(a['history'][-2]['result']['verdict'],'pass')
        self.assertTrue(a['history'][-1]['ok'])
        self.assertEqual(a['spent_usd'],'0.03')

    def test_retry_bound_and_manual_continuation(self):
        b=self.batch(); code,message=self.fail_calls(b,['implementer']+['reviewer']*4)
        self.assertEqual(code,1,message)
        self.assertIn('重试 3 次',message)
        before=self.state(b)
        self.assertEqual(len(before['calls']),6)
        self.assertFalse(papers.catalog(self.home))
        b=papers.read_json(papers.batch_file(self.home,b['id']))
        code,message=papers.run_batch(self.home,b,resume=True,desk_instructions='')
        self.assertEqual(code,0,message)
        after=self.state(b)
        self.assertEqual(after['id'],before['id'])
        self.assertEqual(len(after['calls']),7)
        self.assertEqual(after['calls'][-1]['step'],'paper-review')

    def test_timeout_changed_note_blocked(self):
        b=self.batch(); code,message=self.fail_calls(b,['reviewer'],ending='timeout')
        self.assertEqual(code,1,message)
        before=self.state(b)
        self.assertEqual(len(before['calls']),2)
        (Path(before['workspace'])/'impl/note.md').write_text('changed')
        code,message=papers.run_batch(self.home,b,resume=True)
        self.assertEqual(code,1,message)
        self.assertIn('不一致',message)
        self.assertFalse(papers.catalog(self.home))

    def test_manual_resume_of_rejected_review_only_fixes(self):
        review=self.config['agent']['behaviors']['reviewer']
        review['result']={'verdict':'fail','report':'修正公式'}
        self.write_config(); b=self.batch()
        self.assertEqual(papers.run_batch(self.home,b)[0],1)
        before=self.state(b)
        review['result']={'verdict':'pass'}; self.write_config()
        code,message=papers.run_batch(self.home,b,resume=True)
        self.assertEqual(code,0,message)
        a=self.state(b)
        self.assertEqual(a['id'],before['id'])
        self.assertEqual([c['step'] for c in a['calls'][len(before['calls']):]],['paper-fix','paper-review'])

    def test_bad_crop_archived_and_page_link_rechecked(self):
        self.pdf.write_bytes(runtime.text_pdf(b'100 540 320 98 re S\nBT /F1 12 Tf 100 520 Td (Figure 1: diagram.) Tj ET'))
        roles=self.config['agent']['behaviors']
        roles['implementer']['write_files']['note.md']+='\n![diagram](figure:1:1)\n'
        roles['reviewer']['turns']=[{'result':dict(verdict='fail',bad_figures=['1:1','../../file'],figures_only=True)},
                                    {'result':dict(verdict='pass')}]
        self.write_config(); b=self.batch(); code,message=papers.run_batch(self.home,b)
        self.assertEqual(code,0,message)
        a=self.state(b)
        self.assertEqual([c['step'] for c in a['calls']],['paper-read','paper-review','paper-review'])
        note=(self.vault/a['paper_published']).read_text()
        self.assertIn('#page=1',note)
        self.assertNotIn('![',note)
        self.assertEqual(len(list((self.home/'kernel/papers/retired-figures').rglob('*.png'))),1)
        self.assertEqual(set(a['figure_fallbacks']),{'1:1'})

    def test_network_error_during_content_fix_retries_only_fix(self):
        review = self.config['agent']['behaviors']['reviewer']
        review['turns'] = [{'result':dict(verdict='fail',report='核对公式')}, {'result':dict(verdict='pass')}]
        self.write_config()
        b = self.batch()
        call = Kernel._call_agent
        count = 0
        def fault(k,a,team,role,*args,**kw):
            nonlocal count
            outcome,result,seconds,folder = call(k,a,team,role,*args,**kw)
            if role == 'implementer':
                count += 1
                if count == 2:
                    return 'error',replace(result,ok=False,output='HTTP 503'),seconds,folder
            return outcome,result,seconds,folder
        with patch.object(Kernel,'_call_agent',fault),patch.object(recovery,'MODEL_DELAYS',(0,0,0)):
            code,message = papers.run_batch(self.home,b)
        self.assertEqual(code,0,message)
        self.assertEqual([c['step'] for c in self.state(b)['calls']],
                         ['paper-read','paper-review','paper-fix','paper-fix','paper-review'])

    def test_hard_failure_does_not_trigger_model_retries(self):
        b = self.batch()
        code,message = self.fail_calls(b,['implementer'],reason='invalid API key')
        self.assertEqual(code,1,message)
        self.assertEqual(len(self.state(b)['calls']),1)
        self.assertFalse(papers.catalog(self.home))

    def test_trim_rule_without_losing_graphic(self):
        graphic = b'100 540 320 98 re S\nBT /F1 12 Tf 100 520 Td (Figure 1: example.) Tj ET'
        self.pdf.write_bytes(runtime.text_pdf(graphic))
        clean = paper_figures.crop(str(self.pdf),1,'1')
        self.pdf.write_bytes(runtime.text_pdf(b'45 652 m 565 652 l S\n'+graphic))
        self.assertEqual(paper_figures.crop(str(self.pdf),1,'1'),clean)

    def test_legend_only_rejected(self):
        self.pdf.write_bytes(runtime.text_pdf(b'100 540 320 38 re S\nBT /F1 12 Tf 100 520 Td (Figure 1: example.) Tj ET'))
        with self.assertRaisesRegex(ValueError,'图例'):
            paper_figures.crop(str(self.pdf),1,'1')
