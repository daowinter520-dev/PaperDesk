"""派活循环的心跳（ADR-0023 第 6 条，接入清单第 1 项）。

看护程序（guard/）靠 `<主目录>/kernel/state/dispatcher-heartbeat` 的修改时间判断派活进程是不是卡住了。
规矩：派活循环每转一圈碰一下它；正常停下（`sia stop`、做完）就删掉，人让它停不算出事；
被杀掉或崩掉时文件留着，看护程序才看得出来。一条命令重跑：
    python3 -m unittest tests.test_heartbeat -v
"""

from __future__ import annotations

import os
import signal
import time
import unittest

from tests.test_parallel import Case, impl_writes


class Heartbeat(Case):
    def beat(self):
        return self.home.kernel / "state" / "dispatcher-heartbeat"

    def start(self):
        self.home.setup({1: impl_writes({"sia/a.py": "A = 1\n"})})
        proc = self.home.background("serve")
        self.addCleanup(proc.kill)
        self.home.wait_for(self.beat().exists)
        return proc

    def test_it_keeps_beating_while_serving_and_is_gone_after_a_stop(self):
        proc = self.start()
        first = self.beat().stat().st_mtime_ns
        self.home.wait_for(lambda: self.beat().stat().st_mtime_ns > first)
        self.assertEqual(self.home.sia("stop").returncode, 0)
        proc.communicate(timeout=60)
        self.assertFalse(self.beat().exists())  # 人让它停的：不留心跳，看护程序不会当成出事

    def test_it_is_gone_after_serve_runs_out_of_work(self):
        self.home.setup({1: impl_writes({"sia/a.py": "A = 1\n"})})
        self.approve(1)
        self.serve()
        self.assertFalse(self.beat().exists())

    def test_it_stays_when_the_dispatcher_is_killed(self):
        proc = self.start()
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=30)
        self.assertTrue(self.beat().exists())  # 不是正常停下：留着，过一阵没更新，看护程序就知道
        last = self.beat().stat().st_mtime_ns
        time.sleep(1)
        self.assertEqual(self.beat().stat().st_mtime_ns, last)


if __name__ == "__main__":
    unittest.main()
