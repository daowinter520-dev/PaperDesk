"""No live installation, model, WeChat, login item or system service required."""
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from unittest.mock import patch

from paperdesk.__main__ import Handler
from paperdesk.desk import Desk
from paperdesk.service import DeskServer

ROOT = Path(__file__).resolve().parents[1]


def post(port, key, data, path='/api/service', **headers):
    client = HTTPConnection('127.0.0.1', port, timeout=3)
    try:
        client.request('POST', path, json.dumps(data), {'Content-Type': 'application/json',
                       'X-Desk-Key': key, **headers})
        response = client.getresponse()
        return response.status, json.load(response)
    finally:
        client.close()


class IdleGate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        server = DeskServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        self.d = server.desk = Desk(Path(tmp.name))
        self.port = server.server_port
        self.key = server.key = 'test-only'
        self.stop = {'instance': server.instance_id, 'op': 'stop', 'confirm': True}
        threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True).start()
        self.addCleanup(server.shutdown)

    def test_protected_and_never_deferred(self):
        send = lambda **kw: post(self.port, self.key, {**self.stop, **kw})[0]
        self.assertEqual(post(self.port, '', self.stop)[0], 403)
        self.assertEqual(post(self.port, '', self.stop, **{'X-Desk-Control': 'wrong'})[0], 403)
        self.assertEqual(post(self.port, self.key, self.stop, Origin='https://outside.invalid')[0], 403)
        self.assertEqual(send(confirm=1), 400)
        self.assertEqual(send(instance='stale'), 400)
        self.assertEqual(send(op='kill'), 400)
        d = self.d
        with d.lock:
            self.assertEqual(send(), 409)
        d.wx_busy = True
        self.assertEqual(send(op='restart'), 409)
        d.wx_busy = False
        d.state['jobs'].append({'state': 'reading'})
        self.assertEqual(send(), 409)
        d.state['jobs'].clear()
        d.state['issues']['sample'] = {'state': 'writing'}
        self.assertEqual(send(op='restart'), 409)
        d.state['issues'].clear()
        time.sleep(0.15)
        self.assertEqual(post(self.port, self.key, {}, '/api/state')[0], 200)

    def test_active_network_probe(self):
        entered, leave = threading.Event(), threading.Event()

        def probe(*args):
            entered.set()
            leave.wait(4)
            return {'ok': True}

        with patch('paperdesk.model_config.probe', probe):
            worker = threading.Thread(target=post, args=(self.port, self.key, {}, '/api/model-test'))
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(post(self.port, self.key, self.stop)[0], 409)
            finally:
                leave.set()
                worker.join(4)
        self.assertEqual(post(self.port, self.key, {}, '/api/state')[0], 200)


class ServiceProcess(unittest.TestCase):
    def run_service(self, lima):
        with tempfile.TemporaryDirectory() as home:
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                port = sock.getsockname()[1]
            cmd = [sys.executable, '-B', '-m', 'paperdesk', '--home', home, '--port', str(port)]

            def cli(*args):
                return subprocess.run(cmd + list(args), cwd=ROOT, text=True, capture_output=True, timeout=25)

            self.assertEqual(cli('--stop').returncode, 0)
            self.assertEqual(cli('--restart').returncode, 3)
            proc = subprocess.Popen(cmd + (['--lima'] if lima else []), cwd=ROOT,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                base = Path(home) / 'kernel/paperdesk'
                def ready(old=None):
                    for _ in range(150):
                        if proc.poll() is not None:
                            self.fail('service unexpectedly stopped')
                        try:
                            key = (base / 'access').read_text()
                            status, result = post(port, key, {}, '/api/state')
                            if status == 200 and result['service']['instance'] != old:
                                self.assertEqual(result['service']['lima'], lima)
                                return key, result['service']['instance']
                        except (OSError, HTTPException):
                            pass
                        time.sleep(0.1)
                    self.fail('timed out waiting for service')

                key, instance = ready()
                self.assertNotEqual(cli('--stop', '--port', '1').returncode, 0)
                self.assertNotEqual(cli().returncode, 0)
                marker = base / 'saved-note.md'
                marker.write_text('preserve')
                restart = {'op': 'restart', 'instance': instance, 'confirm': True}
                self.assertEqual(post(port, key, restart), (200, {'accepted': 'restart'}))
                key2, second = ready(instance)
                self.assertEqual(key2, key)
                self.assertEqual(post(port, key, restart)[0], 400)
                result = cli('--restart')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(key, result.stdout + result.stderr)
                key3, third = ready(second)
                self.assertEqual(key3, key)
                self.assertEqual(cli('--link').stdout.strip(), f'http://127.0.0.1:{port}/#{key}')
                if lima:
                    self.assertEqual(post(port, key, dict(restart, op='stop', instance=third))[0], 200)
                else:
                    self.assertEqual(cli('--stop').returncode, 0)
                log = proc.communicate(timeout=6)[0]
                self.assertEqual(proc.returncode, 0, log)
                self.assertNotIn(key.encode(), log)
                self.assertEqual(cli('--stop').returncode, 0)
                self.assertNotEqual(cli('--link').returncode, 0)
                self.assertEqual(marker.read_text(), 'preserve')
                with self.assertRaises(OSError):
                    socket.create_connection(('127.0.0.1', port), timeout=1)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.communicate(timeout=6)

    def test_wsl(self):
        self.run_service(False)

    def test_lima_guest(self):
        self.run_service(True)
