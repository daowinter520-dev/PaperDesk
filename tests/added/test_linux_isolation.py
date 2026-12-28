"""Linux 上真的 bwrap 隔不隔得住（ADR-0030）。别的系统上整个跳过。

每一项都有对照：同一件事在沙箱外做得到（或者外面确实有那样东西），不然那一项不算数。"""

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from kernel import agents, launcher, survivors

# 另起会话、双重分叉、关掉所有管道，把外面看得到的记号写进自己的名字里。
DETACH = """
import os, sys, time
if os.fork(): time.sleep(60)
os.setsid()
if os.fork(): os._exit(0)
for fd in range(3): os.close(fd)
open(sys.argv[1], "w").write("up")
time.sleep(600)
"""


@unittest.skipUnless(sys.platform == "linux", "只在 Linux 上")
class Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix=".sia-lt-", dir=launcher.HOME))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.site = self.root / "a"
        for d in ("impl", "review", "line"):
            (self.site / d).mkdir(parents=True)
            (self.site / d / "x").write_text(d)
        (self.root / "kernel").mkdir()
        self.secret = secrets.token_hex(8)
        (self.root / "kernel" / "secret").write_text(self.secret)
        self.marker = launcher.HOME / f".sia-lt-marker-{secrets.token_hex(4)}"
        self.marker.write_text(self.secret)
        self.addCleanup(self.marker.unlink, True)

    def inst(self, role="implementer"):
        return launcher.Instance(role, self.site, self.root / f"s-{role[0]}", keychain=False)

    def inside(self, code, *args, role="implementer"):
        """在沙箱里跑一段 python。"""
        return launcher.run_sandboxed(self.inst(role), [sys.executable, "-c", code, *map(str, args)])

    def both(self, code, *args, role="implementer"):
        """（沙箱外成没成, 沙箱里成没成）：成了就是退出码 0。"""
        out = subprocess.run([sys.executable, "-c", code, *map(str, args)], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, f"对照没成，这一项不算数：{out.stderr}")
        r = self.inside(code, *args, role=role)
        self.assertNotIn("bwrap:", r.stderr)
        return r.returncode == 0


WRITE = "import sys; open(sys.argv[1], 'a').write('changed')"
READ = "import sys; open(sys.argv[1]).read()"
LIST = "import os, sys; assert os.listdir(sys.argv[1])"


class Files(Case):
    def test_the_own_zone_works(self):
        self.assertTrue(self.both(WRITE, self.site / "impl" / "x"))
        self.assertTrue(self.both(WRITE, self.site / "review" / "x", role="reviewer"))
        self.assertTrue(self.both(READ, self.site / "review" / "x"))

    def test_other_zones_cannot_be_written(self):
        for role, zone in (("implementer", "review"), ("implementer", "line"), ("reviewer", "impl"), ("reviewer", "line")):
            self.assertFalse(self.both(WRITE, self.site / zone / "x", role=role), (role, zone))
            self.assertFalse(self.both(WRITE, self.site / zone / "new", role=role), (role, zone))
        self.assertFalse(self.both(WRITE, self.site / "new"))

    def test_the_home_and_the_kernel_store_cannot_be_read_or_written(self):
        for f in (self.marker, self.root / "kernel" / "secret"):
            self.assertFalse(self.both(READ, f), f)
            # 沙箱里没挂的地方是它自己的空目录，写得“成”，但外面的那一份一个字都不许变
            self.assertTrue(os.access(f, os.W_OK), "对照：沙箱外写得了")
            self.inside(WRITE, f)
            self.assertEqual(f.read_text(), self.secret)
        self.assertFalse(self.both(READ, launcher.KERNEL_CODE_DIR / "supervisor.py"))
        self.assertFalse(self.both(LIST, self.root / "kernel"))
        listed = self.inside("import os, sys; print(os.listdir(sys.argv[1]))", launcher.HOME).stdout
        self.assertNotIn(self.marker.name, listed)

    def test_a_link_does_not_open_a_way(self):
        (self.site / "impl" / "link").symlink_to(self.marker)
        self.assertFalse(self.both(READ, self.site / "impl" / "link"))

    def test_another_instances_state_cannot_be_read(self):
        other = self.inst("reviewer")
        launcher.prepare_state(other)
        (other.state_dir / "x").write_text(self.secret)
        self.assertFalse(self.both(READ, other.state_dir / "x"))

    def test_system_files_cannot_be_written(self):
        r = self.inside("import os; print([d for d in ('/usr', '/etc', '/') if os.access(d, os.W_OK)])")
        self.assertNotIn("/usr", r.stdout)
        r = self.inside("open('/usr/x', 'w')")
        self.assertNotEqual(r.returncode, 0)

    def test_docker_is_not_there(self):
        for f in ("/var/run/docker.sock", "/run/docker.sock"):
            self.assertNotEqual(self.inside("import os, sys; os.stat(sys.argv[1])", f).returncode, 0)
        if not os.path.exists("/var/run/docker.sock"):
            self.skipTest("外面也没有 docker.sock，没有对照")


class Network(Case):
    def test_nothing_outside_answers_not_even_this_machine(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        connect = "import socket, sys; socket.create_connection(('127.0.0.1', int(sys.argv[1])), 3)"
        self.assertFalse(self.both(connect, server.getsockname()[1]))

    def test_only_its_own_loopback(self):
        names = "import socket; print(sorted(n for _, n in socket.if_nameindex()))"
        self.assertEqual(self.inside(names).stdout.strip(), "['lo']")

    def test_a_socket_file_in_the_home_is_out_of_reach(self):
        path = self.root / "kernel" / "s"
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(str(path))
        server.listen()
        self.assertFalse(self.both("import socket, sys; socket.socket(socket.AF_UNIX).connect(sys.argv[1])", path))

    def test_abstract_sockets_are_out_of_reach(self):
        name = "sia-lt-" + secrets.token_hex(6)
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind("\0" + name)
        server.listen()
        self.assertFalse(self.both("import socket, sys; socket.socket(socket.AF_UNIX).connect('\\0' + sys.argv[1])", name))


class Processes(Case):
    def outside(self):
        p = subprocess.Popen(["sleep", "600"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def test_outside_processes_cannot_be_seen_or_killed(self):
        p = self.outside()
        see = "import os, sys; assert b'sleep' in open(f'/proc/{sys.argv[1]}/cmdline', 'rb').read()"
        self.assertFalse(self.both(see, p.pid))
        self.inside("import os, signal, sys; os.kill(int(sys.argv[1]), 9)", p.pid)
        self.inside("import os; os.kill(-1, 9)")
        time.sleep(0.2)
        self.assertIsNone(p.poll(), "外面的进程被杀了")

    def test_descendants_that_hide_are_all_cleared(self):
        inst = self.inst()
        launcher.prepare_state(inst)
        up = self.site / "impl" / "up"
        p = subprocess.Popen(launcher.sandboxed_argv(inst, [sys.executable, "-c", DETACH, str(up)]),
                             env=launcher.build_env(inst), stdin=subprocess.DEVNULL)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        end = time.monotonic() + 10
        while not up.exists():
            self.assertLess(time.monotonic(), end)
            time.sleep(0.05)
        self.assertGreaterEqual(len(survivors.find(self.site)), 2, "对照：清理之前找得到它们")
        bystander = self.outside()
        killed, left = survivors.clear(self.site)
        self.assertGreater(killed, 0)
        self.assertEqual((left, survivors.find(self.site)), (0, []))
        self.assertIsNone(bystander.poll())

    def test_nothing_outlives_the_command(self):
        up = self.site / "impl" / "up"
        self.inside(DETACH.replace("time.sleep(60)", "time.sleep(1)"), up)
        self.assertTrue(up.exists(), "对照：它起来过")
        self.assertEqual(survivors.find(self.site), [])

    def test_no_privileges(self):
        status = self.inside("print(open('/proc/self/status').read())").stdout
        caps = {x.split(":")[0]: x.split(":")[1].strip() for x in status.splitlines() if x.startswith("Cap")}
        self.assertEqual(int(caps["CapEff"], 16), 0)
        self.assertEqual(int(caps["CapPrm"], 16), 0)


class ModelGateway(Case):
    """沙箱里唯一的出口：自己沙箱里的一个端口 → 套接字 → 内核。"""

    def test_the_way_out_works_and_has_no_key(self):
        key = self.root / "kernel" / "key"
        real = "zz-real-key-" + secrets.token_hex(8)
        key.write_text(real)
        key.chmod(0o600)
        s = agents.OpenCode(Path("/x"), "gw", "m", "https://gateway.invalid/v1", key,
                            {"per_call": 150, "per_run": 10**6, "per_day": 10**6})
        gw, sent = agents.Gateway(s, self.root / "kernel", "a-1"), []

        def upstream(path, headers, body):
            sent.append((path, headers["Authorization"]))
            return 200, {"Content-Type": "application/json"}, iter([json.dumps(
                {"echo": headers["Authorization"], "usage": {"input_tokens": 100, "output_tokens": 60}}).encode()])
        gw.upstream = upstream
        inst = self.inst()
        launcher.prepare_state(inst)
        gw.start(inst.state_dir / agents.GATEWAY_SOCKET)
        self.addCleanup(gw.stop)
        ask = (f"import os, urllib.request, urllib.error\n"
               f"for i in range(2):\n"
               f"    try:\n"
               f"        r = urllib.request.urlopen(urllib.request.Request('{agents.OPENCODE_URL}/responses', b'{{}}'))\n"
               f"        print(r.status, r.read().decode())\n"
               f"    except urllib.error.HTTPError as e: print(e.code, e.read().decode())\n"
               f"print(dict(os.environ))\n")
        r = launcher.run_sandboxed(inst, [sys.executable, "-I", "-c", agents.GATEWAY_BOOT,
                                          str(inst.state_dir / agents.GATEWAY_SOCKET), str(agents.OPENCODE_PORT),
                                          sys.executable, "-c", ask])
        lines = r.stdout.splitlines()
        self.assertTrue(lines and lines[0].startswith("200 "), r.stdout + r.stderr)
        self.assertTrue(lines[1].startswith("429 "), "到了每次调用的上限就不转了：" + r.stdout)
        self.assertNotIn(real, r.stdout + r.stderr)
        self.assertEqual(sent, [("/responses", f"Bearer {real}")])
        self.assertEqual(gw.hit, "per_call")
        self.assertFalse(self.both(READ, key))


if __name__ == "__main__":
    unittest.main()
