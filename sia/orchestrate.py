"""编排方案的入口：由内核在沙箱里运行（任务单 #12 的协议，#14 扩充）。

从标准输入读内核给的 {"mode", "request", "item", "history"}，向标准输出写一行下一步：
{"next": {...}}、{"kernel": {...}} 或 {"done": {...}}。怎么决定见 sia/workflow.py。
"""

import json
import sys

from sia import workflow

if __name__ == "__main__":
    print(json.dumps(workflow.decide(json.load(sys.stdin)), ensure_ascii=False))
