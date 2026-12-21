"""编排方案的检查：给定内核的输入，编排方案给出的下一步（sia/workflow.py）。

只调用 decide 这个纯函数，不依赖内核、不联网、不花钱。内核替换版本之前会在沙箱里运行这里的全部检查
（命令见 CODING_STANDARDS.md）；经内核跑完整流程的集成测试在内核那边（tests/test_orchestration.py）。
"""

import json
import subprocess
import sys
import unittest
from pathlib import Path

from sia import workflow

TOP = Path(__file__).resolve().parent.parent.parent


def call(role, result=None, ok=True, step="work", output=""):
    return {"step": step, "role": role, "ok": ok, "output": output, "result": result or {}}


def kernel(op, ok=True, data=None, output=""):
    return {"step": op, "kernel": op, "ok": ok, "data": data or {}, "output": output}


def decide(*history, item=None, request="加一条命令"):
    return workflow.decide({"mode": "work", "request": request, "item": item, "history": list(history)})


IMPL, REV = workflow.IMPLEMENTER, workflow.REVIEWER


class FirstStep(unittest.TestCase):
    def test_starts_with_the_implementer_and_hands_over_the_work(self):
        nxt = decide()["next"]
        self.assertEqual(nxt["role"], IMPL)
        self.assertIn("加一条命令", nxt["prompt"])
        self.assertFalse(nxt["continue"])

    def test_a_locked_work_item_is_handed_over_verbatim(self):
        item = {"number": 7, "title": "版本清单", "body": "验收：列出所有版本"}
        self.assertIn("验收：列出所有版本", decide(item=item)["next"]["prompt"])


class Skills(unittest.TestCase):
    def test_skill_request_becomes_a_slash_command_in_the_same_session(self):
        nxt = decide(call(IMPL, {"skill": "tdd", "args": "先写测试"}))["next"]
        self.assertEqual((nxt["role"], nxt["prompt"], nxt["continue"]),
                         (IMPL, "/mattpocock-skills:tdd 先写测试", True))

    def test_skill_of_the_other_side_is_not_started(self):
        nxt = decide(call(IMPL, {"skill": "code-review"}))["next"]
        self.assertNotIn("/mattpocock-skills:", nxt["prompt"])
        self.assertIn("归把关方", nxt["prompt"])

    def test_unknown_skill_is_not_started(self):
        self.assertIn("没有 nope 这个技能", decide(call(IMPL, {"skill": "nope"}))["next"]["prompt"])


class Review(unittest.TestCase):
    def test_handoff_asks_the_kernel_for_a_review_copy_then_the_reviewer_reviews_it(self):
        self.assertEqual(decide(call(IMPL, {"handoff": "review"}))["kernel"]["op"], "review_copy")
        nxt = decide(call(IMPL, {"handoff": "review"}), kernel("review_copy"))["next"]
        self.assertEqual(nxt["role"], REV)
        self.assertTrue(nxt["prompt"].startswith("/mattpocock-skills:code-review"))
        self.assertIn("change-note.md", nxt["prompt"])

    def test_reviewer_never_sees_the_implementers_words_or_the_round(self):
        secret = "我的自我说明：这样写最稳妥"
        first = decide(call(IMPL, {"handoff": "review"}, output=secret), kernel("review_copy"))
        later = decide(call(IMPL, {"handoff": "review"}), kernel("review_copy"),
                       call(REV, {"verdict": "fail", "report": "漏了边界"}, step="review"),
                       call(IMPL, {"handoff": "review"}, step="fix", output=secret), kernel("review_copy"))
        self.assertNotIn(secret, first["next"]["prompt"])
        self.assertEqual(first["next"]["prompt"], later["next"]["prompt"])

    def test_failed_review_goes_back_to_the_implementer_with_the_report(self):
        nxt = decide(call(REV, {"verdict": "fail", "report": "漏了边界"}, step="review"))["next"]
        self.assertEqual((nxt["role"], nxt["step"]), (IMPL, "fix"))
        self.assertIn("漏了边界", nxt["prompt"])

    def test_too_many_failed_reviews_end_in_failure_wrapup(self):
        fails = [call(REV, {"verdict": "fail", "report": "不行"}, step="review")
                 for _ in range(workflow.MAX_RETURNS + 1)]
        nxt = decide(*fails)["next"]
        self.assertEqual((nxt["role"], nxt["step"]), (REV, "wrapup:fail"))

    def test_pass_then_done_then_reviewer_wraps_up_successfully(self):
        h = [call(REV, {"verdict": "pass"}, step="review"), call(IMPL, {"done": "做完了"})]
        nxt = decide(*h)["next"]
        self.assertEqual((nxt["role"], nxt["step"]), (REV, "wrapup:ok"))
        done = decide(*h, call(REV, {"done": True}, step="wrapup:ok"))["done"]
        self.assertTrue(done["ok"])


class Ending(unittest.TestCase):
    def test_done_without_any_review_ends_directly(self):
        self.assertEqual(decide(call(IMPL, {"done": "没什么要改的"}))["done"]["ok"], True)

    def test_a_failed_call_ends_the_item_as_failed(self):
        self.assertFalse(decide(call(IMPL, ok=False, output="报错了"))["done"]["ok"])

    def test_idle_implementer_is_stopped_after_max_idle_turns(self):
        idle = [call(IMPL) for _ in range(workflow.MAX_IDLE_TURNS)]
        self.assertFalse(decide(*idle)["done"]["ok"])
        self.assertIn("next", decide(*idle[:-1]))

    def test_question_turns_do_not_count(self):
        asked = {**call(IMPL), "question": "要中文还是英文？"}
        self.assertEqual(decide(asked)["next"]["role"], IMPL)
        self.assertFalse(decide(asked)["next"]["continue"])


class Entry(unittest.TestCase):
    def test_kernel_can_run_the_entry_and_read_one_json_line(self):
        msg = json.dumps({"mode": "work", "request": "加一条命令", "item": None, "history": []})
        out = subprocess.run([sys.executable, "-I", "-c",
                              "import runpy, sys; sys.path.insert(0, sys.argv[1]); "
                              "runpy.run_module('sia.orchestrate', run_name='__main__')", str(TOP)],
                             input=msg, capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout.strip().splitlines()[-1])["next"]["role"], IMPL)


if __name__ == "__main__":
    unittest.main()
