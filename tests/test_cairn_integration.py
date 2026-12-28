"""Project handoff rejects wrong sources and never bills a model during dry-run."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from integrations.cairn import sia_research as client


class CairnHandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / 'cairn project'
        self.root.mkdir()
        self.home, self.sia = self.base / 'instance', self.base / 'sia'
        (self.home / 'kernel').mkdir(parents=True)
        (self.sia / 'bin').mkdir(parents=True)
        (self.sia / 'bin/sia').write_text('fixture')
        self.binding = {'schema': 1, 'project': 'cairnsandbox-main', 'protocol': 'cairn-v1',
            'source_root': str(self.root), 'sia_root': str(self.sia), 'sia_home': str(self.home)}
        self.config = {'agent': {'adapter': 'opencode'}, 'opencode': {'model': 'fixture', 'api_key': 'do-not-print'},
            'experiment': {'profile': 'cairn', 'project': str(self.root), 'resources': {'cpu': 8}, 'budget': {'limit': '50'}}}
        self.request = self.root / 'request.md'
        self.request.write_text('协议：cairn-v1\n任务名称：测试\n研究目标：核验收益\n')
        self.save()

    def save(self):
        (self.root / '.sia-research.json').write_text(json.dumps(self.binding))
        (self.home / 'kernel/config.json').write_text(json.dumps(self.config))

    def invoke(self, args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = client.main(args, root=self.root)
        return code, out.getvalue(), err.getvalue()

    def test_info_and_dry_run_do_not_start_process_or_expose_credentials(self):
        with patch('integrations.cairn.sia_research.subprocess.run') as run:
            code, out, err = self.invoke(['info'])
            self.assertEqual(code, 0, err)
            self.assertNotIn('do-not-print', out)
            code, out, err = self.invoke(['submit', str(self.request), '--dry-run'])
            self.assertEqual(code, 0, err)
            self.assertFalse(json.loads(out)['submitted'])
            run.assert_not_called()

    def test_source_or_model_adapter_mismatch_blocks_submission(self):
        for key, value in [('source', str(self.base / 'other')), ('adapter', 'codex')]:
            self.config['experiment']['project'] = value if key == 'source' else str(self.root)
            self.config['agent']['adapter'] = value if key == 'adapter' else 'opencode'
            self.save()
            with patch('integrations.cairn.sia_research.subprocess.run') as run:
                self.assertEqual(self.invoke(['submit', str(self.request)])[0], 2)
                run.assert_not_called()

    def test_sia_task_copy_cannot_recursively_submit_another_task(self):
        clone = self.base / 'task-copy'
        clone.mkdir()
        (clone / '.sia-research.json').write_text(json.dumps(self.binding))
        with patch('integrations.cairn.sia_research.subprocess.run') as run, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(client.main(['submit', str(self.request)], root=clone), 2)
            run.assert_not_called()

    def test_unfilled_or_unsupported_request_cannot_start_a_paid_task(self):
        for text in ('', '协议：cairn-v1\n研究目标：【填写目标】', '协议：gpu-new\n研究目标：test'):
            self.request.write_text(text)
            with patch('integrations.cairn.sia_research.subprocess.run') as run:
                self.assertEqual(self.invoke(['submit', str(self.request)])[0], 2)
                run.assert_not_called()

    def test_request_is_one_literal_argument_and_process_exit_is_preserved(self):
        text = '协议：cairn-v1\n研究目标：literal $(touch x); `command` "quoted"'
        self.request.write_text(text)
        with patch('integrations.cairn.sia_research.subprocess.run', return_value=SimpleNamespace(returncode=3)) as run:
            self.assertEqual(self.invoke(['submit', str(self.request)])[0], 3)
        argv = run.call_args.args[0]
        self.assertEqual(argv[-3:], ['experiment', 'start', text])
        self.assertNotIn('shell', run.call_args.kwargs)

    def test_new_request_is_created_once_without_overwriting_existing_work(self):
        template = self.root / 'docs/research/sia-request-template.md'
        template.parent.mkdir(parents=True)
        template.write_text('协议：cairn-v1\n研究目标：【填写目标】')
        self.assertEqual(self.invoke(['new-request'])[0], 0)
        created = self.root / '.sia/requests/new-research.md'
        created.write_text('user-edited')
        self.assertEqual(self.invoke(['new-request'])[0], 2)
        self.assertEqual(created.read_text(), 'user-edited')

    def test_status_resume_answer_and_stop_use_the_registered_instance(self):
        for args, tail in [(['status', '2'], ['experiment', 'status', '2']),
                           (['resume', '2'], ['experiment', 'resume', '2']),
                           (['answer', '7', '已恢复', '--no-resume'], ['experiment', 'answer', '7', '已恢复', '--no-resume']),
                           (['stop'], ['stop'])]:
            with self.subTest(args=args), patch('integrations.cairn.sia_research.subprocess.run', return_value=SimpleNamespace(returncode=0)) as run:
                self.assertEqual(self.invoke(args)[0], 0)
                self.assertEqual(run.call_args.args[0][4:], tail)
