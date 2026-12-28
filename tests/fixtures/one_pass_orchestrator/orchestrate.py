"""测试夹具：任务单 #12 的占位编排方案（动手方做一遍，把关方看一遍，就结束）。

内核骨架的测试（tests/test_kernel_skeleton.py）用它，好让那些测试只看内核的约束线，
不受真正的编排方案（sia/workflow.py）怎么安排步骤的影响。内核把这个目录复制成 sia 包运行。

动手方做完后先请内核准备审查副本，再请把关方用 code-review 看：内核要求"实现区有改动，就必须
有审查副本、之后把关方在 code-review 那一轮判定通过"才认完成（任务单 #14 的底线）。把关方的判定来自假智能体的 result 行为
（tests/test_kernel_skeleton.Home.write_config 默认给它"通过"）。

由内核在沙箱里运行：从标准输入读 {"request", "history", ...}，向标准输出写一行
{"next": {"role", "prompt"}}、{"kernel": {"op": "review_copy"}} 或 {"done": {"ok", "summary"}}。
"""

import json
import sys

from sia import domain


def decide(request: str, history: list[dict]) -> dict:
    work = domain.brief(request)
    calls = [h for h in history if "kernel" not in h]
    if not calls:
        return {"next": {"role": "implementer", "prompt": work}}
    if len(calls) == 1 and len(history) == 1:
        return {"kernel": {"op": "review_copy"}}
    if len(calls) == 1:
        return {"next": {"role": "reviewer",
                         "prompt": "/mattpocock-skills:code-review " + work
                                   + "\n请检查 copy/ 里的改动，找出不该通过的理由。"}}
    return {"done": {"ok": all(h["ok"] for h in history),
                     "summary": "动手方做完了，把关方也看过了（占位编排方案，任务单 #14 会替换）。"}}


if __name__ == "__main__":
    msg = json.load(sys.stdin)
    print(json.dumps(decide(msg["request"], msg["history"]), ensure_ascii=False))
