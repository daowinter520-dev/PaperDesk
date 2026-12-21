"""Idle-only lifecycle for the local web UI and same-user launchers."""
import fcntl
import hmac
import json
import os
import re
import secrets
import sys
import time
from http.client import HTTPConnection, HTTPException
from http.server import ThreadingHTTPServer

BUSY = '正在精读、投递、测试连接或处理其他操作。未执行，也不会稍后自动执行，请空闲后重试。'


class DeskServer(ThreadingHTTPServer):
    stop_requested = False
    transition = None
    network_tasks = 0
    lima = False

    def __init__(self, *args, **kwargs):
        self.instance_id = secrets.token_hex(16)
        super().__init__(*args, **kwargs)

    def request_stop(self, *_):
        self.stop_requested = True

    def reserve_idle(self):
        d = self.desk
        # Delivery holds this lock across the entire write. Never queue a stop behind it.
        if not d.lock.acquire(blocking=False):
            return False
        try:
            if (d.stopping or self.network_tasks or getattr(d, 'wx_busy', False) or
                    (hasattr(d, 'editions') and d.editions.lock.locked()) or
                    any(j['state'] == 'reading' for j in d.state['jobs']) or
                    any(r['state'] == 'writing' for r in d.state['issues'].values())):
                return False
            d.stopping = True
            return True
        finally:
            d.lock.release()

    def service_actions(self):
        if self.stop_requested:
            self.stop_requested = False
            if self.reserve_idle():
                self.transition = 'stop'
        if self.transition:
            # This runs on the serving thread. Calling shutdown() here would deadlock.
            raise SystemExit(0)


def restart(lock):
    # Retain both the supervisor's PID and the single-instance lock across exec.
    os.set_inheritable(lock.fileno(), True)
    os.environ['PAPERDESK_LOCK_FD'] = str(lock.fileno())
    os.execv(sys.executable, [sys.executable, '-B', '-m', 'paperdesk', *sys.argv[1:]])


def acquire(path):
    inherited = os.environ.pop('PAPERDESK_LOCK_FD', None)
    if inherited is not None:
        fd = int(inherited)
        if fd < 3 or not os.path.samestat(os.fstat(fd), path.stat()):
            raise SystemExit('工作台锁不匹配。')
        os.set_inheritable(fd, False)
        lock = os.fdopen(fd, 'r+')
    else:
        lock = os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT, 0o600), 'r+')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit('该工作台已经启动。')
    return lock


def identify(lock, server):
    lock.seek(0)
    lock.write(f'{server.server_port}:{server.instance_id}\n')
    lock.flush()
    lock.truncate()


def current(path, port):
    if not path.exists():
        return None
    with path.open('r') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            match = re.fullmatch(rf'{port}:([a-f0-9]{{32}})', lock.readline(100).strip())
            if not match:
                raise SystemExit('无法确认工作台版本或端口，请用原启动包核对。未强制停止。')
            return match[1]
    return None


def proof(key, instance, op):
    # A launcher never sends the long-lived browser key to a loopback port.
    return hmac.digest(key.encode(), f'paperdesk:{instance}:{op}'.encode(), 'sha256').hex()


def request(port, data=None, key=None):
    conn = HTTPConnection('127.0.0.1', port, timeout=2)
    try:
        if data is None:
            conn.request('GET', '/')
        else:
            conn.request('POST', '/api/service', json.dumps(data), {'Content-Type': 'application/json',
                         'X-Desk-Control': proof(key, data['instance'], data['op'])})
        res = conn.getresponse()
        if res.status == 409:
            raise SystemExit(BUSY)
        if res.status != 200:
            raise OSError('unexpected response')
        return res.getheader('X-PaperDesk-Instance')
    finally:
        conn.close()


def control(base, port, op):
    path = base / 'server.lock'
    instance = current(path, port)
    if not instance:
        if op == 'stop':
            print('工作台已停止。')
            return
        # Windows Restart can fall back to its regular hidden startup path.
        raise SystemExit(3 if op == 'restart' else 1)
    try:
        key = (base / 'access').read_text()
        if not re.fullmatch('[0-9a-f]{64}', key) or request(port) != instance:
            raise OSError('identity mismatch')
        if op == 'link':
            print(f'http://127.0.0.1:{port}/#{key}')
            return
        request(port, {'op': op, 'instance': instance, 'confirm': True}, key)
    except (OSError, HTTPException):
        raise SystemExit('无法确认本机工作台，请核对端口和启动状态。')
    for _ in range(100):
        time.sleep(0.15)
        try:
            active = current(path, port)
            if op == 'stop' and not active:
                print('工作台已停止，配置、笔记和队列均已保留。')
                return
            if op == 'restart' and active and active != instance and request(port) == active:
                print('工作台已重启。')
                return
        except (OSError, HTTPException):
            pass
    raise SystemExit('未能确认服务状态，请重新打开工作台检查。未强制结束进程。')
