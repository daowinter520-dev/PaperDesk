"""Offline verification only. No real VM, account, model request or delivery."""
import hashlib
import io
import os
import plistlib
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.request import ProxyHandler, build_opener
from zipfile import ZipFile

from paperdesk.__main__ import LimaServer
from paperdesk.package import COMMANDS, ROOT, build_macos

MAC = ROOT / 'macos'


class MacRelease(unittest.TestCase):
    def test_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = (Path(tmp) / name for name in ('a.zip', 'b.zip'))
            build_macos(a)
            build_macos(b)
            self.assertEqual(a.read_bytes(), b.read_bytes())
            with self.assertRaises(FileExistsError):
                build_macos(a)
            with ZipFile(a) as z:
                base = 'PaperDesk-macOS/'
                self.assertEqual(len(z.namelist()), len(COMMANDS) + 7)
                for name, action in COMMANDS.items():
                    info = z.getinfo(base + name + '.command')
                    self.assertEqual(info.external_attr >> 16, 0o100755)
                    script = z.read(info)
                    self.assertNotIn(b'\r', script)
                    self.assertTrue(script.endswith(('launcher.sh ' + action + '\n').encode()))
                    subprocess.run(['/bin/bash', '-n'], input=script, check=True)
                data = z.read(base + 'runtime/core.zip')
                self.assertEqual(z.read(base + 'runtime/core.sha256').decode(), hashlib.sha256(data).hexdigest() + '\n')
                with ZipFile(io.BytesIO(data)) as core:
                    self.assertIn('macos/paperdesk-lima.service', core.namelist())
                    self.assertIn('kernel/launcher.py', core.namelist())
                    for name in core.namelist():
                        self.assertNotIn(Path(name).name, ('config.json', 'access', 'state.json', '.env', '.DS_Store'))
                        self.assertFalse(set(Path(name).parts) & {'..', '.git', '.sia-paper', 'vault', '__pycache__'})
                    for name in ('launcher.sh', 'guest.sh', 'lima.yaml'):
                        self.assertEqual(z.read(base + 'runtime/' + name), core.read('macos/' + name))

    def test_scripts_and_launch_agent(self):
        for script in ('launcher.sh', 'guest.sh'):
            subprocess.run(['/bin/bash', '-n', MAC / script], check=True)
            self.assertNotIn(b'\r', (MAC / script).read_bytes())
        text = (MAC / 'launcher.sh').read_text()
        plist = plistlib.loads(text.split("<<'PLIST'\n")[1].split('\nPLIST')[0].encode())
        self.assertTrue(plist['RunAtLoad'])
        command = plist['ProgramArguments'][-1]
        self.assertIn('--foreground', command)
        self.assertIn('LIMA_HOME=', command)
        subprocess.run(['/bin/bash', '-n', '-c', command], check=True)


class GuestServer(unittest.TestCase):
    def test_stop_only_when_idle(self):
        srv = object.__new__(LimaServer)
        d = srv.desk = SimpleNamespace(lock=threading.Lock(), stopping=False,
                                       state={'jobs': [{'state': 'reading'}], 'issues': {}})
        srv.request_stop()
        srv.service_actions()
        d.state['jobs'][0]['state'] = 'queued'
        d.state['issues']['today'] = {'state': 'writing'}
        srv.request_stop()
        srv.service_actions()
        d.state['issues'].clear()
        with d.lock:
            srv.request_stop()
            srv.service_actions()
        srv.service_actions()  # No deferred shutdown after a refused stop.
        self.assertFalse(d.stopping)
        srv.request_stop()
        with self.assertRaises(SystemExit) as cm:
            srv.service_actions()
        self.assertEqual(cm.exception.code, 0)
        self.assertTrue(d.stopping)

    def test_real_loopback_link_and_idle_signal(self):
        with tempfile.TemporaryDirectory() as home, socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            sock.close()
            url = f'http://127.0.0.1:{port}/'
            cmd = [sys.executable, '-B', '-m', 'paperdesk', '--home', home, '--port', str(port)]
            proc = subprocess.Popen(cmd + ['--lima'], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                client = build_opener(ProxyHandler({}))
                for _ in range(100):
                    try:
                        with client.open(url, timeout=1) as res:
                            nonce = res.headers['X-PaperDesk-Instance']
                            self.assertRegex(nonce, '^[a-f0-9]{32}$')
                            break
                    except OSError:
                        time.sleep(0.1)
                else:
                    self.fail('Guest failed to start')
                link = subprocess.check_output(cmd + ['--link'], cwd=ROOT, text=True, timeout=10).strip()
                key = (Path(home) / 'kernel/paperdesk/access').read_text()
                self.assertEqual(link, url + '#' + key)
                self.assertNotIn(nonce, key)
                proc.send_signal(signal.SIGUSR1)
                output = proc.communicate(timeout=5)[0]
                self.assertEqual(proc.returncode, 0, output)
                self.assertNotIn(key.encode(), output)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    proc.communicate(timeout=5)


# Keep real filesystem operations and state transitions, stub only the platform, VM and browser.
MOCK = r'''
uname() { if [[ $1 == -s ]]; then echo Darwin; else echo x86_64; fi; }
sw_vers() { echo 14.0; }
sysctl() { if [[ $2 == kern.hv_support ]]; then echo 1; else echo "${ARM:-1}"; fi; }
sleep() { :; }
install_lima() { mkdir -p "$runtime/bin"; touch "$ctl"; chmod 700 "$ctl"; }
lima() {
    echo "lima:$1" >> "$HOME/events"
    case "$1" in
        list) if [[ -e $HOME/state ]]; then echo "paperdesk $(cat "$HOME/state")"; fi ;;
        create) mkdir "$LIMA_HOME/$vm"; touch "$LIMA_HOME/$vm/lima.yaml" ;;
        start) echo Running > "$HOME/state" ;;
        stop) echo Stopped > "$HOME/state" ;;
        shell) echo /tmp/pd.12345678 ;;
        copy) [[ $2 == --backend=scp && -f $3 && $4 == paperdesk:/tmp/pd.12345678/core.zip ]] ;;
        *) exit 7 ;;
    esac
}
guest() {
    echo "guest:$1" >> "$HOME/events"
    case "$1" in
        identity) printf '%032d\n' 1 ;;
        link) printf 'http://127.0.0.1:8768/#%064d\n' 9 ;;
        stop) [[ ${BUSY:-0} == 0 ]] ;;
        restart) [[ $2 == "$digest" && ${BUSY:-0} == 0 ]] ;;
        install) [[ $2 == "$digest" && $3 == /tmp/pd.12345678/core.zip ]] ;;
        start|check) : ;;
        *) exit 9 ;;
    esac
}
curl() { printf 'X-PaperDesk-Instance: %032d\r\n' "${ID:-1}"; }
osascript() { [[ $1 == - ]]; grep -q '^open location "http://127.0.0.1:8768/#' && echo browser >> "$HOME/events"; }
main "$@"
'''


class MacLauncher(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='Mac 测试 ')
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / 'guest.sh').touch()
        (self.home / 'lima.yaml').touch()
        self.script = self.home / 'launcher.sh'
        source = (MAC / 'launcher.sh').read_text().rsplit('\nmain "$@"', 1)[0]
        self.script.write_text(source.replace('[[ $EUID != 0 ]]', 'true') + '\n' + MOCK)
        (self.home / 'core.zip').write_bytes(b'fake core')
        (self.home / 'core.sha256').write_text(hashlib.sha256(b'fake core').hexdigest())

    def launch(self, action='start', ok=True, **env):
        res = subprocess.run(['/bin/bash', self.script, action], text=True, capture_output=True, timeout=15,
                             env=dict(HOME=str(self.home), TMPDIR=str(self.home), **env))
        self.assertEqual(res.returncode == 0, ok, res.stdout + res.stderr)
        self.assertNotIn('0' * 63 + '9', res.stdout + res.stderr)
        return res.stdout + res.stderr

    def test_restart_reopens_only_after_idle_success(self):
        self.launch('restart', ok=False)
        self.launch()
        self.launch('restart', ok=False, BUSY='1')
        self.launch('restart')
        events = (self.home / 'events').read_text().splitlines()
        self.assertEqual(events.count('guest:restart'), 2)
        self.assertEqual(events.count('browser'), 2)
        self.assertNotIn('lima:stop', events)
        self.launch('stop')
        self.launch('restart')
        events = (self.home / 'events').read_text().splitlines()
        self.assertEqual(events.count('guest:restart'), 2)
        self.assertEqual(events.count('browser'), 3)
        self.assertEqual(events.count('guest:install'), 1)

    def test_reopen_stop_and_resume(self):
        self.assertIn('arm64', self.launch())
        self.assertIn('x86_64', self.launch(ARM='0'))
        self.launch('check')
        self.launch('stop', ok=False, BUSY='1')
        self.assertEqual((self.home / 'state').read_text().strip(), 'Running')
        self.launch('stop')
        self.launch('stop')
        self.launch()
        events = (self.home / 'events').read_text().splitlines()
        self.assertEqual(events.count('lima:create'), 1)
        self.assertEqual(events.count('guest:install'), 1)
        self.assertEqual(events.count('browser'), 3)
        self.assertEqual(events.count('lima:stop'), 1)

    def test_port_collision_does_not_request_private_link(self):
        self.assertIn('8768', self.launch(ok=False, ID='2'))
        self.assertNotIn('guest:link', (self.home / 'events').read_text())

    def test_no_overwrite_or_repair_on_mismatch(self):
        vault = self.home / 'PaperDesk-Vault'
        vault.mkdir()
        (vault / 'existing.md').write_text('mine')
        self.assertIn('未覆盖', self.launch(ok=False))
        self.assertEqual((vault / 'existing.md').read_text(), 'mine')
        self.assertFalse((self.home / 'events').exists())
        (self.home / 'core.zip').write_bytes(b'corrupt')
        self.assertIn('受损', self.launch(ok=False))

    def test_version_and_concurrency(self):
        self.launch()
        ready = self.home / '.pd-lima/_runtime/installed'
        ready.write_text('another release')
        self.assertIn('其他版本', self.launch(ok=False))
        self.assertEqual(ready.read_text(), 'another release')
        (self.home / f'paperdesk-v4-{os.getuid()}.lock').mkdir()
        self.assertIn('另一个操作', self.launch(ok=False))
