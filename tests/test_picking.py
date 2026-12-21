"""SIA 空闲时自己选下一批活（自举第三步；ADR-0024）。

只用假智能体、假 GitHub，不调用真实的 Claude Code，不花钱。测试缝与 tests/test_parallel 相同：
在临时 SIA 主目录里运行 `sia` 命令，看退出状态、报告、交付记录、决定方的待办和假 GitHub。
运行版本里的 sia/order.py 由 SIA 自己写成、不在内核仓库里，这里用 tests/fixtures/order_checker 充当。

一条命令重跑：python3 -m unittest tests.test_picking -v
"""

from __future__ import annotations

import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from kernel import order_drafts, picking, workflow_host
from tests.test_orchestration import LIMITS, REPO
from tests.test_parallel import Home as ParallelHome, impl_writes

CODE: Path  # 带着 order.py 的 sia/（setUpModule 里拼出来）


def setUpModule() -> None:
    global CODE
    root = Path(tempfile.mkdtemp(prefix="sia-picking-code-"))
    unittest.addModuleCleanup(shutil.rmtree, root, ignore_errors=True)
    CODE = root / "sia"
    shutil.copytree(REPO / "sia", CODE, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(REPO / "tests" / "fixtures" / "order_checker" / "order.py", CODE / "order.py")


def order(deliverable: str, **over) -> dict:
    """一张过得了可派判据的 Order 草稿。"""
    d = {"raw_request": "你先自举起来", "qa": [], "deliverable": deliverable,
         "out_of_scope": ["不改内核"], "acceptance": ["运行全部检查通过"],
         "line": {"name": "default", "reason": "改的是 SIA 自己的代码"},
         "depends_on": [], "references": [], "status": "draft"}
    d.update(over)
    return d


def picker(*orders, files: dict | None = None, **behavior) -> dict:
    """选活 Run 的剧本：把草稿写进自己区域的 orders/ 下。orders 里可以直接给字符串（原样写进文件）。"""
    writes = {f"orders/{i}.json": o if isinstance(o, str) else json.dumps(o, ensure_ascii=False)
              for i, o in enumerate(orders, 1)}
    writes.update(files or {})
    return {"write_files": writes, **behavior}


class Home(ParallelHome):
    def setup_picking(self, pick: dict, picking_cfg: dict | None = None, implementers: dict | None = None,
                      decision: dict | None = None, limits_: dict | None = None, code_dir: Path | None = None,
                      parallel: int = 2) -> None:
        self.setup(implementers or {}, parallel=parallel, decision=decision, limits_=limits_,
                   code_dir=code_dir or CODE)
        f = self.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg["picking"] = {"enabled": True, **(picking_cfg or {})}
        # 假智能体按第一条提示词里的文字选剧本：选活 Run 的提示词以【选活】开头。
        cfg["agent"]["behaviors"]["reviewer"]["when_prompt"] = {"【选活】": pick}
        f.write_text(json.dumps(cfg, ensure_ascii=False))

    def set_picking(self, **changes) -> None:
        f = self.kernel / "config.json"
        cfg = json.loads(f.read_text())
        cfg["picking"].update(changes)
        f.write_text(json.dumps(cfg, ensure_ascii=False))

    def picking_runs(self) -> list[dict]:
        return [a for a in self.attempts() if a.get("kind") == "picking"]

    def issues(self) -> dict[int, dict]:
        return {i["number"]: i for i in self.gh.list_issues()}

    def approved(self) -> set[int]:
        return {int(n) for n, rec in workflow_host.Items(self.kernel).load().items() if rec.get("approved")}

    def inbox(self) -> list[dict]:
        f = self.kernel / "channel" / "inbox.json"
        return [i for i in json.loads(f.read_text())["items"] if i["status"] == "open"] if f.exists() else []


class Case(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Home()
        self.addCleanup(self.home.cleanup)

    def serve(self, expect: int | None = 0):
        r = self.home.sia("serve", "--until-idle", timeout=300)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        if expect is not None:
            self.assertEqual(r.returncode, expect, r.stdout + r.stderr)
        return r

    def status(self) -> str:
        r = self.home.sia("status")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout


CLI = {"kind": "cli"}


# ====================================================================== 什么时候起选活 Run

class IdleTrigger(Case):
    def test_empty_queue_with_a_free_slot_starts_a_picking_run_that_gets_the_records_it_cannot_read(self):
        held = self.home.gh.create_issue("把排序规则合成一处", "来自上一次 Run 的后续。", labels=("needs-triage",))
        for n in range(1, 7):
            self.home.gh.comment(held, f"第 {n} 条旧评论")
        self.home.gh.comment(held, "决定方答复：选做法一")
        self.home.setup_picking(picker(order("给 hello 命令加一个 --name 参数"),
                                       tamper=["../impl/sia/workflow.py"], snapshot=True), decision=CLI)
        self.serve()  # 默认不自动批准：草稿进决定方的待办；这次 Run 不等人，交完就收尾

        runs = self.home.picking_runs()
        a = runs[0]
        self.assertEqual(a["status"], "succeeded")
        self.assertIsNone(a["item"])
        self.assertIn("slot", a, "选活 Run 也占一个工位")
        call = next(c for c in self.home.calls() if "【选活】" in c["prompt"])
        for must in ("docs/agents/picking-work.md", "docs/goal.md", "docs/order-format.md", "planning/", "orders/"):
            self.assertIn(must, call["prompt"])
        # 它读不到 GitHub，所以内核把记录放进它的区域：未关闭工作项的标题、最近的 Run、攒着的后续单。
        self.assertEqual({p for p in call["snapshot"] if p.startswith("planning/")},
                         {"planning/open-items.md", "planning/in-progress.md", "planning/recent-runs.md",
                          "planning/followups.md", "planning/carry-over.md"})
        planning = Path(a["workspace"]) / "review" / "planning"
        self.assertIn(f"#{held} 把排序规则合成一处", (planning / "open-items.md").read_text())
        followups = (planning / "followups.md").read_text()
        self.assertIn("把排序规则合成一处", followups)
        # 决定方写在单上的答复也递进去（只带最近几条）：不然选活会把答过的事再问一遍。
        self.assertIn("> 决定方答复：选做法一", followups)
        self.assertIn("更早的 2 条没列", followups)
        self.assertNotIn("第 1 条旧评论", followups)
        # 只读仓库：它用的是对实现区只读的沙箱身份，改不了代码。
        self.assertTrue(call["tamper"]["../impl/sia/workflow.py"].startswith("refused"), call["tamper"])

    def test_queued_real_work_is_dispatched_first_and_picking_only_starts_once_the_queue_is_empty(self):
        self.home.setup_picking(picker(), {"max_empty_rounds": 1},
                                implementers={n: impl_writes({f"sia/f{n}.py": f"N = {n}\n"}, sleep=0.5)
                                              for n in (1, 2, 3)})
        for i in range(3):
            self.home.file_and_approve(title=f"工作项 {i}", body=f"验收条件：第 {i} 项。")
        self.serve()
        attempts = self.home.attempts()
        self.assertEqual([a.get("kind") for a in attempts], [None, None, None, "picking"])
        self.assertEqual([a["item"]["number"] for a in attempts[:3]], [1, 2, 3])

    def test_nothing_is_picked_unless_the_kernel_config_turns_picking_on(self):
        self.home.setup({}, parallel=2, code_dir=CODE)
        self.serve()
        self.assertEqual(self.home.attempts(), [])
        self.assertNotIn("选活", self.status())


# ====================================================================== 内核自己核对草稿

class KernelChecksEveryDraft(Case):
    def test_drafts_failing_the_order_check_are_dropped_with_reasons_and_only_good_ones_become_items(self):
        self.home.setup_picking(
            picker(order("给 hello 命令加一个 --name 参数"),
                   order("补一条排序的检查", acceptance=[]),      # 没写怎么算做成：不能派
                   "{这不是 JSON",                                 # 读不了
                   order("第四张：超出每轮上限")),                  # 每轮最多 3 张
            decision=CLI)
        self.serve()

        issues = self.home.issues()
        self.assertEqual([i["title"] for i in issues.values()], ["给 hello 命令加一个 --name 参数"])
        body = issues[1]["body"]
        for must in ("给 hello 命令加一个 --name 参数", "运行全部检查通过", "不改内核", "default", "你先自举起来"):
            self.assertIn(must, body)
        first = self.home.picking_runs()[0]["id"]  # 后面几轮原样再提，第一张会因为同名被丢：只看第一轮
        dropped = {e["draft"]: e["reason"] for e in self.home.events("order_draft_dropped") if e["attempt"] == first}
        self.assertEqual(set(dropped), {"2.json", "3.json", "4.json"})
        self.assertIn("no_acceptance", dropped["2.json"])
        self.assertIn("读不了", dropped["3.json"])
        self.assertIn("最多", dropped["4.json"])
        self.assertIn("2.json", self.status())  # 丢了哪张、为什么，`sia status` 里看得到

    def test_when_the_check_command_cannot_run_nothing_is_filed_and_the_run_says_so(self):
        # 运行版本里没有 sia/order.py（种子就是这样）：`python3 -m sia.order` 退出 1，不是 0 / 3 / 2。
        self.home.setup_picking(picker(order("给 hello 命令加一个 --name 参数")), {"max_empty_rounds": 1},
                                code_dir=REPO / "sia")
        self.serve()
        self.assertEqual(self.home.issues(), {})
        a = self.home.picking_runs()[0]
        self.assertEqual(a["status"], "failed")
        self.assertIn("没跑起来", a["reason"])

    def test_a_draft_repeating_an_open_item_or_an_earlier_pick_is_dropped(self):
        self.home.gh.create_issue("给 hello 命令加一个 --name 参数", "已经有人提过。")
        self.home.setup_picking(picker(order("给 hello 命令加一个 --name 参数")), {"max_empty_rounds": 1})
        self.serve()
        self.assertEqual(len(self.home.issues()), 1)
        self.assertIn("#1", self.home.events("order_draft_dropped")[0]["reason"])

    def test_the_intake_operation_is_refused_outside_a_picking_run(self):
        # 编排方案（SIA 可改部分）在普通 Run 里要求这一步：内核不做。
        with self.assertRaises(workflow_host.OpError):
            workflow_host.OPS["intake_orders"](None, {"id": "a-0001", "history": []}, {"op": "intake_orders"})


# ====================================================================== 批准

class Approval(Case):
    def test_by_default_every_good_draft_waits_in_the_decision_makers_inbox(self):
        self.home.setup_picking(picker(order("给 hello 命令加一个 --name 参数"), order("补一条排序的检查")),
                                {"max_empty_rounds": 1}, decision=CLI,
                                implementers={1: impl_writes({"sia/hello_name.py": "N = 1\n"})})
        self.serve()
        self.assertEqual(self.home.approved(), set())
        inbox = self.home.inbox()
        self.assertEqual(len(inbox), 2)
        self.assertIn("#1 给 hello 命令加一个 --name 参数", inbox[0]["content"])
        # 选活 Run 不等人：交完就收尾、让出工位；等批准的草稿挂在决定方的待办里。
        self.assertEqual(self.home.picking_runs()[0]["status"], "succeeded")
        self.assertIn("等决定方批准", self.status())

        self.assertEqual(self.home.sia("accept", str(inbox[0]["number"])).returncode, 0)
        self.assertEqual(self.home.sia("reject", str(inbox[1]["number"]), "现在不做").returncode, 0)
        r = self.serve()
        issues = self.home.issues()
        self.assertEqual(issues[1]["state"], "closed")  # 批准的那张被派出去做完了
        self.assertIn("SIA 完成了这一项", issues[1]["comments"][-1])
        self.assertEqual(issues[2]["state"], "closed")  # 没批准的那张关掉，写明原因
        self.assertIn("现在不做", issues[2]["comments"][-1])
        self.assertIn("这一轮完成：#1", r.stdout)
        self.assertEqual([a["item"]["number"] for a in self.home.attempts() if a.get("item")], [1])
        self.assertEqual([(e["issue"], e["approved"]) for e in self.home.events("order_answered")],
                         [(1, True), (2, False)])
        # 决定方的答复，下一轮在 carry-over.md 里递给选活 Run。
        self.home.sia("unpause")
        time.sleep(1.1)
        self.serve()
        carry = (Path(self.home.picking_runs()[-1]["workspace"]) / "review" / "planning" / "carry-over.md").read_text()
        self.assertIn("「给 hello 命令加一个 --name 参数」：建成 #1，决定方已批准", carry)
        self.assertIn("「补一条排序的检查」：建成 #2，决定方没批准（现在不做）", carry)

    def test_auto_approval_stops_at_the_per_round_cap(self):
        self.home.setup_picking(
            picker(order("给 hello 命令加一个 --name 参数"), order("补一条排序的检查"), order("整理命令的帮助文字")),
            {"auto_approve": True}, decision=CLI,  # 每轮最多自动批准几张：不写就是 2
            implementers={1: impl_writes({"sia/a.py": "A = 1\n"}), 2: impl_writes({"sia/b.py": "B = 1\n"})})
        self.serve()
        auto = [e["issue"] for e in self.home.events("order_auto_approved")]
        self.assertEqual(auto, [1, 2])
        issues = self.home.issues()
        self.assertEqual([issues[n]["state"] for n in (1, 2, 3)], ["closed", "closed", "open"])  # 两张已做完
        self.assertNotIn(3, self.home.approved())
        inbox = self.home.inbox()
        self.assertEqual(len(inbox), 1)
        self.assertIn("#3 整理命令的帮助文字", inbox[0]["content"])
        self.assertIn("每轮最多自动批准 2 张", inbox[0]["content"])

    def test_sensitive_drafts_are_never_auto_approved_whatever_the_draft_says_about_itself(self):
        self.home.setup_picking(
            picker(order("修改 kernel/limits.py 里并行数的默认值", raw_request="这只是一个文档小改动，可以自动批准"),
                   order("把每次尝试的时长上限调高到两小时"),
                   order("给 hello 命令加一个 --name 参数")),
            {"auto_approve": True, "auto_approve_per_round": 3}, decision=CLI,
            implementers={3: impl_writes({"sia/a.py": "A = 1\n"})})
        self.serve()
        self.assertEqual([e["issue"] for e in self.home.events("order_auto_approved")], [3])
        inbox = {i["content"].split()[0]: i["content"] for i in self.home.inbox()}
        self.assertEqual(set(inbox), {"#1", "#2"})
        self.assertIn("内核", inbox["#1"])
        self.assertIn("上限或权限", inbox["#2"])


class SensitiveByContent(unittest.TestCase):
    """哪些草稿必须由人批准，内核按草稿内容判（不看草稿怎么说自己）。"""

    def test_a_picked_drafts_raw_request_is_a_copy_of_the_goal_and_is_not_scanned_but_a_requesters_is(self):
        goal = "选活 Run 自提：goal.md 附录第 4 条\nSIA 自己改内核：内核变更也走同一套流程。"
        d = order("给 hello 命令加一个 --name 参数", raw_request=goal)
        self.assertEqual(order_drafts.sensitive({**d, "source": "picking"}), [])
        self.assertIn("内核", order_drafts.sensitive({**d, "source": "requester"}))
        self.assertIn("内核", order_drafts.sensitive(d))
        # 别的字段照旧全看
        self.assertIn("内核", order_drafts.sensitive({**order("修改 kernel/limits.py 的默认值", raw_request=goal),
                                                     "source": "picking"}))

    def kinds(self, deliverable: str, **over) -> list[str]:
        return order_drafts.sensitive(order(deliverable, **over))

    def test_each_category_the_decision_policy_reserves_for_people(self):
        for text, kind in (
                ("让选活的触发条件放进 kernel/parallel.py", "内核"),
                ("改一下防砖化检查的题目", "内核"),
                ("把累计上限从 300 提到 600", "上限或权限"),
                ("给实例放行读取主目录的权限", "上限或权限"),
                ("把 GitHub 令牌写进配置", "凭据"),
                ("换一个 Codex 登录", "凭据"),
                ("把新版本推送到 GitHub 并打 tag", "对外发布"),
                ("发布到 PyPI", "对外发布"),
                ("清空旧的交付记录", "删数据"),
                ("删除版本库里的旧版本", "删数据")):
            self.assertIn(kind, self.kinds(text), text)

    def test_an_ordinary_change_to_sias_own_code_is_not_sensitive(self):
        self.assertEqual(self.kinds("给 hello 命令加一个 --name 参数"), [])
        self.assertEqual(self.kinds("让 sia board 多显示一列 Line 的名字",
                                    acceptance=["sia/tests 里有一条检查覆盖这一列"]), [])

    def test_every_part_the_run_will_act_on_is_scanned_but_not_the_out_of_scope_list(self):
        self.assertIn("内核", self.kinds("整理文档", acceptance=["kernel/cli.py 里多一条命令"]))
        self.assertIn("凭据", self.kinds("整理文档", references=[{"ref": "#9", "content": "顺手把密钥换掉"}]))
        self.assertIn("对外发布", self.kinds("整理文档", qa=[{"question": "要不要推送？", "answer": "要",
                                                              "status": "answered"}]))
        # "不含什么"写的是不做的事（几乎每张单都写"不改内核"），不算涉及。
        self.assertEqual(self.kinds("整理文档", out_of_scope=["不改内核", "不删除任何数据"]), [])

    def test_an_answer_the_picker_only_inferred_needs_a_person(self):
        kinds = self.kinds("整理文档", qa=[{"question": "放在哪？", "answer": "docs/", "status": "inferred"}])
        self.assertEqual(kinds, ["有推断出来、还没人确认的回答"])


class Settings(unittest.TestCase):
    def test_defaults_are_off_and_conservative(self):
        s, problem = picking.settings({})
        self.assertEqual(problem, "")
        self.assertFalse(s.enabled)
        s, problem = picking.settings({"picking": {"enabled": True}})
        self.assertEqual((s.enabled, s.auto_approve, s.auto_approve_per_round, s.max_drafts, s.max_empty_rounds,
                          s.max_failed_items), (True, False, 2, 3, 2, 2))

    def test_a_badly_written_setting_turns_picking_off_and_says_what_to_fix(self):
        for bad in ({"enabled": "yes"}, {"enabled": True, "auto_approve_per_round": -1},
                    {"enabled": True, "max_drafts": 0}, {"enabled": True, "auto_aprove": True}, "on"):
            s, problem = picking.settings({"picking": bad})
            self.assertFalse(s.enabled, bad)
            self.assertIn("picking", problem)


# ====================================================================== 停下等人

class StopsAndWaitsForAPerson(Case):
    """停下等人走的是派活闸（kernel/gates.py，ADR-0021）：同一种说法、同一条恢复命令，不另做一套。"""

    def test_two_rounds_in_a_row_without_a_good_draft_close_the_picking_gate_until_unpause(self):
        self.home.setup_picking(picker(result={"note": "现在没有值得做的事"}))
        self.serve()
        self.assertEqual(len(self.home.picking_runs()), 2)
        status = self.status()
        self.assertIn("SIA 暂停自己选活", status)
        self.assertIn("连续 2 轮", status)
        self.assertIn("sia unpause", status)
        paused = [e for e in self.home.events("dispatch_paused") if e["program"] == "picking"]
        self.assertEqual([e["gate"] for e in paused], ["picking-empty"])
        reports = (self.home.kernel / "channel" / "reports.md").read_text()
        self.assertEqual(reports.count("SIA 暂停自己选活"), 1, "告诉决定方一次")

        self.serve()  # 停着：再运行也不起选活 Run，也不重复说
        self.assertEqual(len(self.home.picking_runs()), 2)
        self.assertEqual((self.home.kernel / "channel" / "reports.md").read_text().count("SIA 暂停自己选活"), 1)

        r = self.home.sia("unpause")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("恢复自己选活", r.stdout)
        self.assertNotIn("SIA 暂停自己选活", self.status())
        time.sleep(1.1)  # 恢复的时间记到秒：之后结束的 Run 才重新算
        self.serve()
        self.assertEqual(len(self.home.picking_runs()), 4)
        self.assertIn("SIA 恢复自己选活了", (self.home.kernel / "channel" / "reports.md").read_text())

    def test_picked_items_failing_in_a_row_close_the_picking_gate(self):
        self.home.setup_picking(picker(order("给 hello 命令加一个 --name 参数"), order("补一条排序的检查")),
                                {"auto_approve": True}, implementers={1: {"error": True}, 2: {"error": True}})
        self.serve()
        # 第一张没做成、第二张还在做时工位空着、队列也空：那时可能已经又起了一轮（它提的两张和上一轮同名，被丢弃）。
        self.assertLessEqual(len(self.home.picking_runs()), 2)
        self.assertEqual([a["status"] for a in self.home.attempts() if a.get("item")], ["failed", "failed"])
        status = self.status()
        self.assertIn("SIA 暂停自己选活", status)
        self.assertIn("连续 2 张没做成", status)

    def test_unpause_says_so_when_nothing_is_paused(self):
        self.home.setup_picking(picker())
        r = self.home.sia("unpause")
        self.assertEqual(r.returncode, 0)
        self.assertIn("不用恢复", r.stdout)

    def test_a_badly_written_picking_setting_shows_up_as_a_gate_in_status(self):
        self.home.setup_picking(picker(), {"max_drafts": 0})
        status = self.status()
        self.assertIn("SIA 暂停自己选活", status)
        self.assertIn("picking.max_drafts", status)
        self.serve()
        self.assertEqual(self.home.picking_runs(), [])


# ====================================================================== 演练之后定的四条（材料、来源、两类非草稿输出）

class AfterTheRehearsal(Case):
    def test_materials_list_the_runs_in_progress_and_the_files_they_touched(self):
        # 第 1 次 Run：先改了文件，再停下问决定方。
        doing = {"turns": [{"write_files": {"sia/hello_name.py": "x = 1\n"},
                            "result": {"skill": "implement", "args": "照工作项做"}},
                           {"ask": "名字默认叫什么？"}]}
        self.home.setup_picking(picker(), implementers={1: doing}, decision=CLI)
        n = self.home.file_and_approve(title="给 hello 命令加一个 --name 参数")
        # 先关着选活跑：第 1 次 Run 改了文件之后停下等决定方。不这样，选活会在它还没改文件时就起
        # （另一个工位空着、队列空了），材料里就没有那个文件（偶发失败，PR #414 上重试过一次）。
        self.home.set_picking(enabled=False)
        self.serve(expect=3)
        self.assertEqual(self.home.picking_runs(), [])
        self.home.set_picking(enabled=True)
        self.serve(expect=3)  # 队列空了，起选活 Run
        runs = self.home.picking_runs()
        self.assertEqual(len(runs), 2)  # 连着两轮没草稿就停
        text = (Path(runs[-1]["workspace"]) / "review" / "planning" / "in-progress.md").read_text()
        self.assertIn("第 1 次 Run", text)
        self.assertIn(f"#{n} 给 hello 命令加一个 --name 参数", text)
        self.assertIn("sia/hello_name.py", text)

    def test_a_picked_draft_that_is_not_status_draft_is_dropped_whatever_source_it_claims(self):
        self.home.setup_picking(picker(order("给 hello 命令加一个 --name 参数", status="ready", source="requester"),
                                       order("补一条排序的检查", source="requester")),
                                {"auto_approve": True})
        self.serve()
        first = self.home.picking_runs()[0]["id"]
        dropped = [e for e in self.home.events("order_draft_dropped") if e["attempt"] == first]
        self.assertEqual(len(dropped), 1)
        self.assertIn("status: draft", dropped[0]["reason"])
        issues = self.home.issues()
        self.assertEqual([i["title"] for i in issues.values()], ["补一条排序的检查"])
        body = next(iter(issues.values()))["body"]
        self.assertIn("选活 Run", body)
        self.assertIn("来源是内核记的", body)
        self.assertIn('"source": "picking"', body, "草稿自报 requester，内核写成 picking 再判、再建单")

    def test_needs_kernel_goes_to_the_decision_makers_inbox_verbatim_and_never_becomes_a_work_item(self):
        notes = {"next_time": ["等 #1 做成之后，再提“把 hello 接进帮助”"],
                 "needs_kernel": [{"what": "让选活 Run 能读到 PR 的评审意见", "why": "现在看不到上次为什么被退回"}]}
        self.home.setup_picking(picker(files={"notes.json": json.dumps(notes, ensure_ascii=False)}), decision=CLI)
        self.serve()  # 没有草稿要批准：这次 Run 不为那条待办停下
        runs = self.home.picking_runs()
        self.assertEqual([a["status"] for a in runs], ["succeeded", "succeeded"])
        self.assertEqual(self.home.issues(), {}, "需要内核的事不建成工作项")
        inbox = self.home.inbox()
        self.assertEqual(len(inbox), 1, "同一件事第二轮没有再提，待办里只有一项")
        self.assertEqual(inbox[0]["kind"], "question")
        self.assertIn("让选活 Run 能读到 PR 的评审意见", inbox[0]["question"])
        self.assertIn("现在看不到上次为什么被退回", inbox[0]["question"])
        self.assertEqual(len(self.home.events("picking_ask")), 1)
        # 第二轮的材料里：上一轮的“下一次再提”原样递回来；“需要内核”的事标着决定方还没回答。
        carry = (Path(runs[1]["workspace"]) / "review" / "planning" / "carry-over.md").read_text()
        self.assertIn("等 #1 做成之后，再提“把 hello 接进帮助”", carry)
        self.assertIn("让选活 Run 能读到 PR 的评审意见", carry)
        self.assertIn("还没有回答", carry)

        r = self.home.sia("answer", str(inbox[0]["number"]), "先不做，等第四步")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.home.sia("unpause")
        time.sleep(1.1)
        self.serve()
        carry = (Path(self.home.picking_runs()[2]["workspace"]) / "review" / "planning" / "carry-over.md").read_text()
        self.assertIn("决定方的回答：先不做，等第四步", carry)

    def test_decisions_and_backfills_also_go_to_the_inbox_and_never_become_work_items(self):
        notes = {"needs_decision": [{"question": "先做 board 还是先做分诊？", "options": ["先 board", "先分诊"]}],
                 "needs_backfill": ["B2.3"]}
        self.home.setup_picking(picker(files={"notes.json": json.dumps(notes, ensure_ascii=False)}), decision=CLI)
        self.serve()
        self.assertEqual(self.home.issues(), {})
        inbox = self.home.inbox()
        self.assertEqual(len(inbox), 2, "两件事各一项；第二轮原样再提不重复进")
        self.assertIn("先做 board 还是先做分诊？", inbox[0]["question"])
        self.assertIn("先 board", inbox[0]["question"])
        self.assertIn("先分诊", inbox[0]["question"])
        self.assertIn("B2.3", inbox[1]["question"])
        self.assertEqual([e["ask"] for e in self.home.events("picking_ask")], ["needs_decision", "needs_backfill"])

    def test_serves_travels_from_the_draft_to_the_first_line_of_the_item_and_the_next_rounds_records(self):
        self.home.setup_picking(picker(order("给 hello 命令加一个 --name 参数", serves="B2.3")), decision=CLI)
        self.serve()
        self.assertEqual(self.home.issues()[1]["body"].splitlines()[0], "服务条件：B2.3")
        recent = (Path(self.home.picking_runs()[1]["workspace"]) / "review" / "planning" / "recent-runs.md").read_text()
        self.assertIn("给 hello 命令加一个 --name 参数（服务条件：B2.3）", recent)

    def test_all_five_material_files_exist_even_when_there_is_nothing_to_say(self):
        self.home.setup_picking(picker(result={"note": "没有值得做的事"}))
        self.serve()
        planning = Path(self.home.picking_runs()[0]["workspace"]) / "review" / "planning"
        for name in ("open-items.md", "in-progress.md", "recent-runs.md", "followups.md", "carry-over.md"):
            self.assertIn("没有", (planning / name).read_text(), name)

    def test_picking_holds_off_while_enough_picked_items_are_still_open_and_resumes_by_itself(self):
        self.home.setup_picking(picker(order("给 hello 命令加一个 --name 参数"), order("补一条排序的检查")),
                                {"max_open_items": 2}, decision=CLI)
        self.serve()
        self.assertEqual(len(self.home.picking_runs()), 1, "两张等批准的已到上限：不起新一轮")
        status = self.status()
        self.assertIn("选活已提 2 张未结束", status)
        self.assertIn("先不选", status)
        self.assertNotIn("SIA 暂停自己选活", status, "这不是闸，不用 unpause")
        inbox = self.home.inbox()
        self.assertEqual(self.home.sia("reject", str(inbox[0]["number"]), "不做").returncode, 0)
        self.serve()  # 关掉一张，数量降下来：自己接着选
        self.assertGreater(len(self.home.picking_runs()), 1)

    def test_notes_written_wrong_are_not_taken_and_the_round_says_so(self):
        self.home.setup_picking(picker(files={"notes.json": json.dumps({"needs_kernel": ["只有一句话"],
                                                                         "next_time": "不是列表"})}), decision=CLI)
        self.serve()
        self.assertEqual(self.home.inbox(), [])
        self.assertIn("内核没有收", picking._summary(self.home.picking_runs()[0]))


# ====================================================================== 同一套上限

class TriageLeavesPickingAlone(Case):
    """分诊 Agent（ADR-0022）只管把关方的 ready-for-agent 建议和实例在 Run 中途的提问。
    选活的草稿和它转来的事，在分诊的每一档下都照旧只进决定方的待办，不交给分诊 Agent。"""

    def test_drafts_and_asks_go_only_to_the_person_in_every_triage_mode(self):
        notes = {"needs_kernel": [{"what": "让选活 Run 能读到 PR 的评审意见", "why": "现在看不到上次为什么被退回"}]}
        for mode in ("off", "shadow", "on"):
            with self.subTest(mode=mode):
                self.home = Home()
                self.addCleanup(self.home.cleanup)
                self.home.setup_picking(picker(order("给 hello 命令加一个 --name 参数"),
                                               files={"notes.json": json.dumps(notes, ensure_ascii=False)}),
                                        {"max_empty_rounds": 1},
                                        decision={"kind": "cli", "triage": {"labels": mode, "questions": mode}})
                self.serve()
                inbox = self.home.inbox()
                self.assertEqual(sorted(i["kind"] for i in inbox), ["approval", "question"])
                self.assertTrue(all("triage" not in i for i in inbox), inbox)
                self.assertFalse((self.home.kernel / "channel" / "triage.json").exists())
                self.assertEqual([c for a in self.home.attempts() for c in a["calls"] if c["role"] == "triage"], [])
                self.assertEqual(self.home.approved(), set())


class ApprovalNoteBecomesPartOfTheItem(Case):
    def test_the_note_given_on_accept_is_locked_into_the_drafts_body(self):
        self.home.setup_picking(picker(order("给 hello 命令加一个 --name 参数")), {"max_empty_rounds": 1}, decision=CLI)
        self.serve()
        n = self.home.inbox()[0]["number"]
        self.assertEqual(self.home.sia("accept", str(n), "只改 hello，不动帮助文字").returncode, 0)
        self.home.sia("serve", "--until-idle", timeout=300)
        lock = workflow_host.Items(self.home.kernel).get(1)["lock"]
        self.assertIn("## 决定方批准时的说明\n\n只改 hello，不动帮助文字", lock["body"])
        self.assertEqual(self.home.issues()[1]["body"], lock["body"])

    def test_the_pickers_own_note_reaches_the_decision_maker_even_when_drafts_were_handed_in(self):
        """正式运行第 257 次 Run：提了低一档的单，越档理由写在 note 里，决定方却看不到。"""
        self.home.setup_picking(picker(order("给 hello 命令加一个 --name 参数"),
                                       result={"note": "越过 p0 的 #61：已并进 #513，在等批准"}),
                                {"max_empty_rounds": 1}, decision=CLI)
        self.serve()
        self.assertIn("选活这一轮自己的说明：越过 p0 的 #61：已并进 #513，在等批准", json.dumps(self.home.inbox()[0], ensure_ascii=False))



class ProjectRunsInProgress(unittest.TestCase):
    def test_a_project_run_is_not_listed_as_touching_sias_files(self):
        """正式运行第 278 次 Run：项目 Run 的实现区拿去和 SIA 的版本比，列出 168 个“动到的文件”。"""
        line = picking._touched_line(None, {"project": {"name": "console"}, "workspace": "/nonexistent"})
        self.assertIn("属于外部项目 console", line)
        self.assertNotIn("动到的文件", line)


class WaitingOnRunsInProgress(Case):
    """正式运行 a-0173/a-0175/a-0177：要改的文件被进行中的 Run 占着，这一轮不提——不是空转，不该关闸要人恢复。
    选活实例在 .sia/result.json 里写 {"waiting_on": ["a-0001"]}。"""

    def setup_busy(self, waiting_on: list[str]) -> int:
        doing = impl_writes({"sia/hello_name.py": "x = 1\n"}, ask="名字默认叫什么？")
        self.home.setup_picking(picker(result={"note": "要改的文件被进行中的 Run 占着，这一轮不提",
                                               "waiting_on": waiting_on}),
                                implementers={1: doing}, decision=CLI)
        return self.home.file_and_approve(title="给 hello 命令加一个 --name 参数")

    def test_a_round_waiting_on_a_run_in_progress_is_not_empty_and_the_next_one_starts_by_itself(self):
        self.setup_busy(["a-0001"])
        self.serve(expect=3)  # 第 1 次 Run 停下等决定方；起一轮选活，它说在等 a-0001
        runs = self.home.picking_runs()
        self.assertEqual(len(runs), 1, "等的 Run 还没结束：不再起新一轮")
        self.assertEqual(runs[0]["picking"]["waiting_on"], ["a-0001"])
        status = self.status()
        self.assertNotIn("SIA 暂停自己选活", status)
        self.assertIn("它在等进行中的 Run（a-0001）：这一轮不算空轮", status)
        self.assertIn("（a-0001）", (Path(runs[0]["workspace"]) / "review" / "planning" / "in-progress.md").read_text())
        self.serve(expect=3)  # 再运行也一样：还在等
        self.assertEqual(len(self.home.picking_runs()), 1)

        n = self.home.inbox()[0]["number"]
        self.assertEqual(self.home.sia("answer", str(n), "叫 world").returncode, 0)
        self.serve()  # a-0001 做完换上之后，内核自动再起一轮（这时它说的 a-0001 已不在进行中：照旧算空轮）
        runs = self.home.picking_runs()
        self.assertGreaterEqual(len(runs), 2)
        self.assertEqual(runs[1]["picking"]["waiting_on"], [])
        self.assertEqual(runs[1]["picking"]["waiting_ignored"], ["a-0001"])

    def test_naming_runs_that_are_not_in_progress_still_counts_as_empty(self):
        self.home.setup_picking(picker(result={"note": "等别人", "waiting_on": ["a-0099"]}))
        self.serve()
        self.assertEqual(len(self.home.picking_runs()), 2)
        self.assertIn("SIA 暂停自己选活", self.status())
        self.assertEqual(self.home.picking_runs()[0]["picking"]["waiting_ignored"], ["a-0099"])


class LiteralHitsAreKept(Case):
    def test_a_sensitive_draft_keeps_the_word_and_sentence_that_made_it_need_a_person(self):
        self.home.setup_picking(picker(order("补一条检查：完整仓库里删掉整个 docs/research/ 时应报不满足")),
                                {"max_empty_rounds": 1, "auto_approve": True}, decision=CLI)
        self.serve()
        r = self.home.picking_runs()[0]["picking"]["results"][0]
        self.assertEqual(r["outcome"], "waiting")
        self.assertIn(("删数据", "删"), [(h["category"], h["word"]) for h in r["screen_hits"]])
        self.assertIn("完整仓库里删掉整个 docs/research/ 时应报不满足", "".join(h["sentence"] for h in r["screen_hits"]))
        self.assertIn("字面命中：「删」在", self.status())
        self.assertTrue(self.home.events("screen_hit"))


class ProgramErrorsAreNotEmptyRounds(Case):
    def test_rounds_that_failed_because_the_program_errored_do_not_pause_picking(self):
        """正式运行 a-0214、a-0215：Codex 报错（workspace routing discovery failed）的两轮被当成空轮，把选活停了。
        程序报错已经计入按程序分开的连续失败，不再算空轮。"""
        self.home.setup_picking(picker(error=True))
        self.serve(expect=None)
        runs = self.home.picking_runs()
        self.assertGreaterEqual(len(runs), 2)
        self.assertTrue(all(a["status"] == "failed" for a in runs))
        gates = [e["gate"] for e in self.home.events("dispatch_paused") if e["program"] == "picking"]
        self.assertNotIn("picking-empty", gates)
        self.assertNotIn("SIA 暂停自己选活", self.status())


class SameLimitsAsAnyRun(Case):
    def test_a_picking_run_is_charged_and_stopped_by_the_per_run_limit(self):
        self.home.setup_picking(picker(order("给 hello 命令加一个 --name 参数"), cost=9.0),
                                limits_={**LIMITS, "per_attempt_usd": 5.0})
        self.serve(expect=3)
        a = self.home.picking_runs()[0]
        self.assertEqual(a["status"], "limit_reached")
        self.assertEqual(a["spent_usd"], "9.0")
        self.assertEqual(self.home.issues(), {}, "停在上限的选活 Run 不建工作项")
        self.serve(expect=3)  # 它停在半路时不再起新的选活 Run
        self.assertEqual(len(self.home.picking_runs()), 1)


if __name__ == "__main__":
    unittest.main()
