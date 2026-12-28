"""桌子（ADR-0027）：kernel/ 里要用工作项的 GitHub 通道和批准记录，一律从 kernel/desks.py 拿。

workflow_host 里的 channel、Items、next_item、_approve_and_lock、source_waiting 是 SIA 那张桌子的旧入口，
只为现有测试留着；内核自己再用，就可能把一个仓库的编号用到另一个仓库上。
"""

import ast
import re
import unittest
from pathlib import Path

from kernel import boundaries, desks

REPO = Path(__file__).resolve().parent.parent
KERNEL = REPO / "kernel"
# 建通道的几样：只有通道自己那个文件、项目仓库的通道（kernel/projects.py）、一次性主目录里的假通道用得着。
MAKERS = {"GhGitHub", "FakeGitHub", "Retrying", "from_config"}
MAY_MAKE = {"kernel/github_channel.py", "kernel/projects.py", "kernel/roundtrip_check.py"}
FILES = re.compile(r"(^|/)(items|github-todo)\.json$")
OLD = {"channel", "Items", "next_item", "_approve_and_lock", "source_waiting"}
HOST = "workflow_host"
DESKS = KERNEL / "desks.py"


def bare_uses(source: str, rel: str) -> list[int]:
    """绕过桌子的行号。rel：这是哪个文件（有几处本来就该有）。"""
    tree = ast.parse(source)
    in_host = rel == f"kernel/{HOST}.py"
    hosts, makers, found = {HOST}, {"github_channel"}, []
    names = set()  # 从 github_channel 直接导进来的建通道的名字
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            hosts |= {n.asname for n in node.names if n.asname and n.name.split(".")[-1] == HOST}
            makers |= {n.asname for n in node.names if n.asname and n.name.split(".")[-1] == "github_channel"}
            last = (getattr(node, "module", "") or "").split(".")[-1]
            if last == HOST:
                found += [node.lineno for n in node.names if n.name in OLD or n.name == "*"]
            if last == "github_channel":
                names |= {n.asname or n.name for n in node.names if n.name in MAKERS}
                if rel not in MAY_MAKE:
                    found += [node.lineno for n in node.names if n.name in MAKERS or n.name == "*"]
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and isinstance(node.value, ast.Name):
            # h = workflow_host：之后的 h.channel 也算（只认一层直接改名）
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for known in (hosts, makers):
                if node.value.id in known:
                    known |= {x.id for x in targets if isinstance(x, ast.Name)}
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr" \
                and node.args and isinstance(node.args[0], ast.Name) and node.args[0].id in (HOST, "github_channel"):
            found.append(node.lineno)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            v = node.value
            owner = v.id if isinstance(v, ast.Name) else v.attr if isinstance(v, ast.Attribute) else ""
            if node.attr in OLD and owner in hosts:
                found.append(node.lineno)
            elif node.attr in MAKERS and owner in makers and rel not in MAY_MAKE and not (
                    in_host and node.attr == "from_config"):
                found.append(node.lineno)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if (in_host and node.id in OLD) or (node.id in names and rel not in MAY_MAKE):
                found.append(node.lineno)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and FILES.search(node.value):
            if not (in_host and node.value == "items.json"):
                found.append(node.lineno)
    return sorted(set(found))


class OnlyThroughADesk(unittest.TestCase):
    def test_kernel_code_takes_channels_and_items_from_a_desk(self):
        found = [f"{p.relative_to(REPO)}:{n}" for p in boundaries.sources(KERNEL, skip=(KERNEL / "vendor",))
                 if p != DESKS for n in bare_uses(p.read_text(), p.relative_to(REPO).as_posix())]
        self.assertEqual(found, [], "\n这些地方绕过了桌子。某次 Run 的单用 desks.of_run(k, a)，SIA 自己的用 "
                                    "desks.sia(k)，再取 .gh、.items（ADR-0027）。")

    def test_the_check_notices_every_way_around_a_desk(self):
        here = "kernel/picking.py"
        for bad in ("workflow_host.channel(k)", "f = workflow_host.Items", "kernel.workflow_host.next_item(k, g)",
                    "from kernel.workflow_host import Items", "from kernel import workflow_host as w\nw.channel(k)",
                    "w = workflow_host\nw.channel(k)", "getattr(workflow_host, 'chan' + 'nel')(k)",
                    "github_channel.from_config(raw, d)", "github_channel.GhGitHub(repo)",
                    "from kernel.github_channel import FakeGitHub as F", "g = github_channel\ng.Retrying(x)",
                    "p = d / 'items.json'", "p = d / 'state/github-todo.json'", "p = f'{d}/items.json'"):
            self.assertTrue(bare_uses(bad, here), bad)
        self.assertTrue(bare_uses("gh = channel(k)", "kernel/workflow_host.py"))
        self.assertTrue(bare_uses("github_channel.GhGitHub(r)", "kernel/workflow_host.py"))
        for fine in ("projects.channel(k, p)\nchannel(k, p)", "desks.sia(k).items.get(1)",
                     "agents.from_config(a)", "'说明：items.json 里记着'"):
            self.assertEqual(bare_uses(fine, here), [], fine)

    def test_a_desk_takes_no_channel_or_records_from_outside(self):
        for make in (desks.Desk, desks.sia):
            with self.assertRaises(TypeError):
                make(None, object())


if __name__ == "__main__":
    unittest.main()
