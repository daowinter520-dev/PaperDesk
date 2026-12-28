"""边界的程序检查：受保护的内核与 SIA 可改部分之间的规矩，由程序把守，不靠文字提醒
（CODING_STANDARDS.md"规矩往下沉"；ADR-0004、ADR-0006、ADR-0007）。

把守四条：
1. 内核不在自己的进程里运行 SIA 可改部分的代码。内核进程在沙箱之外，可改部分的代码一旦被它
   导入或执行，就绕过了沙箱。
2. 内核里能启动进程的文件是一份固定名单，新增要说明理由。
3. SIA 可改部分不依赖内核的内部实现；两边只通过标准输入输出上的 JSON 往来。
4. 两边都只用 Python 标准库。

只扫描源码，不运行任何东西。每条检查失败时的提示都写明该怎么改。
扫描逻辑在 kernel/boundaries.py：替换之前，内核用同一份逻辑检查候选版本（任务单 #26）。
"""

from __future__ import annotations

import ast
import unittest
import tempfile
from pathlib import Path

from kernel import boundaries
from kernel.boundaries import imported, parse

REPO = Path(__file__).resolve().parent.parent
KERNEL = REPO / "kernel"
# 内核持有的技能副本不是内核代码，由 launcher 的摘要校验把守，不在这里扫描。
VENDOR = KERNEL / "vendor"

# 这些模块和内置函数的用途就是在当前进程里加载或执行代码。
CODE_LOADING_MODULES = {"importlib", "runpy", "imp", "pkgutil", "zipimport", "code", "codeop"}
CODE_LOADING_BUILTINS = {"exec", "eval", "compile", "__import__"}

# 内核里可以启动进程的文件，以及它启动的是什么。
PROCESS_STARTERS = {
    "kernel/experiment_runtime.py": "执行固定 Cairn 实验入口；只接收独立审查通过的源码快照，加载决定方登记的宿主环境，管理时限、叫停与作业收据；不接受任意 shell 或 argv",
    "kernel/launcher.py": "在沙箱里启动实例；启动前的固定探测",
    "kernel/supervisor.py": "经 launcher 的沙箱参数启动编排方案和实例，并负责叫停",
    "kernel/own_commands.py": "经 launcher 的沙箱参数运行 SIA 自己的命令（ADR-0015）",
    "kernel/parallel.py": "并行时给每次尝试开一个内核自己的总控进程（ADR-0016），它再经 launcher 启动实例",
    "kernel/keeper.py": "给看护 Agent 的每一轮开一个内核自己的进程（ADR-0026），它再经总控的 _run_process、"
                        "launcher 的沙箱启动实例；不占工位",
    "kernel/merge.py": "只在内核自己新建的临时目录里对内核写的文件运行 git merge-file（ADR-0016）",
    "kernel/fake_agent.py": "测试用的假智能体，本身就在沙箱里运行",
    "kernel/github_channel.py": "在沙箱外运行本机已登录的 gh，只操作内核配置里写明的那一个仓库（ADR-0010）",
    "kernel/publish.py": "在内核自己的 kernel/state/publish/repo.git 里运行 git，并向配置里那一个仓库推送、取回发布用的分支"
                         "（ADR-0018）；不碰任何实例的目录",
    "kernel/projects.py": ("在内核自己的 kernel/state/projects/<名字>/mirror.git 里运行 git（候选先复制进内核的临时目录再存），"
                           "并向登记的项目仓库取回目标分支、推送 sia/<Run> 分支（ADR-0025）"),
    "kernel/workflow_host.py": "只在内核自己刚复制出来、还没有任何实例碰过的目录里运行 git（建基线、做审查副本），"
                               "不读全局配置，关掉钩子",
    "kernel/kernels.py": "在沙箱外对决定方指定的内核仓库运行 git（取出内核版本存进内核存储），"
                         "换内核时用同一条命令行从新内核重新启动派活进程（ADR-0019）",
    "kernel/roundtrip_check.py": "在一次性的主目录里轮流运行新旧两份 Kernel 的 bin/sia（假智能体、假 GitHub）；"
                                 "沙箱里起不了沙箱，所以只在候选 Kernel 被批准之后由 kernel_flow 调用（ADR-0023）",
    "kernel/kernel_flow.py": "候选 Kernel 被批准之后、换上之前，在沙箱外对它跑三项检查（走过去再走回来、bin/test）；"
                             "批准之前不运行候选的任何代码（ADR-0023）",
    "kernel/claude_login.py": "用户本人运行 `sia claude-login` 时，在伪终端里运行 claude setup-token（#22）",
    "kernel/login_check.py": "派活前的登录自检：经 launcher 的沙箱参数做一次极小的 Claude 调用，"
                             "在沙箱外对 SIA 专用登录运行 codex login status（#22）",
}
PROCESS_MODULES = {"subprocess", "multiprocessing", "pty"}
PROCESS_OS_CALLS = ("system", "popen", "fork", "exec", "spawn", "posix_spawn")


def sources(root: Path) -> list[Path]:
    return boundaries.sources(root, skip=(VENDOR,))


def where(path: Path, line: int) -> str:
    return boundaries.where(path, line, REPO)


def imports_of(root: Path, banned: set[str]) -> list[str]:
    return boundaries.imports_of(root, banned, REPO, skip=(VENDOR,))


def starts_processes(tree: ast.AST) -> bool:
    if any(name in PROCESS_MODULES for name, _ in imported(tree)):
        return True
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "os"
                and node.func.attr.startswith(PROCESS_OS_CALLS)):
            return True
    return False


class KernelBoundary(unittest.TestCase):
    def test_kernel_never_imports_modifiable_code(self):
        found = imports_of(KERNEL, {"sia"})
        self.assertEqual(found, [], "\n内核不能导入 SIA 可改部分的代码：内核进程在沙箱之外。"
                                    "要运行可改部分的代码，照 kernel/self_check.py 的做法，"
                                    "用总控的 _run_process 在沙箱里另起进程。")

    def test_kernel_never_loads_code_into_its_own_process(self):
        found = imports_of(KERNEL, CODE_LOADING_MODULES)
        for p in sources(KERNEL):
            found += [f"{where(p, n.lineno)} 调用了 {n.func.id}()" for n in ast.walk(parse(p))
                      if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                      and n.func.id in CODE_LOADING_BUILTINS]
        self.assertEqual(found, [], "\n内核不在自己的进程里加载或执行代码。要运行别处的代码，"
                                    "把启动语句作为参数交给沙箱里的子进程（见 kernel/self_check.py）。")

    def test_only_listed_kernel_files_start_processes(self):
        starters = {str(p.relative_to(REPO)) for p in sources(KERNEL) if starts_processes(parse(p))}
        unlisted = sorted(starters - set(PROCESS_STARTERS))
        self.assertEqual(unlisted, [], "\n这些内核文件启动了进程，却不在名单里。实例和可改部分的代码"
                                       "只能经 kernel/launcher.py 的沙箱启动；如果这里启动的是别的东西，"
                                       "把文件和它启动的是什么加进本文件的 PROCESS_STARTERS。")
        stale = sorted(set(PROCESS_STARTERS) - starters)
        self.assertEqual(stale, [], "\n名单里的这些文件已经不启动进程了（或已不存在），"
                                    "请从 PROCESS_STARTERS 里删掉。")


class ModifiablePartBoundary(unittest.TestCase):
    def test_generated_noise_is_not_version_source_but_real_source_still_is_checked(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            exported = root / '.sia/evidence/foreign.py'
            exported.parent.mkdir(parents=True)
            exported.write_text('import matplotlib\n')
            self.assertEqual(boundaries.modifiable_problems(root), [])
            code = root / 'application.py'
            code.write_text('import matplotlib\n')
            self.assertTrue(any('matplotlib' in error for error in boundaries.modifiable_problems(root)))

    def test_modifiable_code_never_imports_the_kernel_and_uses_only_the_standard_library(self):
        # 与替换之前内核对候选版本做的检查是同一个函数。
        found = boundaries.modifiable_problems(REPO)
        self.assertEqual(found, [], "\n上面每一条都写明了该怎么改：可改部分不导入内核（需要内核做的事经编排协议的 "
                                    "JSON 提出），只用 Python 标准库（需要第三方包先向决定方提出）。")


class StandardLibraryOnly(unittest.TestCase):
    def test_kernel_uses_only_the_standard_library(self):
        found = boundaries.non_stdlib_imports(KERNEL, {"kernel"}, REPO, skip=(VENDOR,))
        self.assertEqual(found, [], "\n内核和 SIA 可改部分只用 Python 标准库。"
                                    "确实需要第三方包时，先向决定方提出，不要直接导入。")


if __name__ == "__main__":
    unittest.main()
