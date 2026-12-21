"""Kernel Line 的名单与静态把关（受保护的内核，ADR-0023）。

SIA 的实例经 Kernel Line 改 Kernel 时，候选由**正在运行的那份 Kernel** 把关，候选不检查自己：

- 名单在这个文件里：FROZEN（核心清单：独立复审接通之前不可经这条 Line 改）、PINNED（现有的测试、夹具和假件：逐字节不变）、
  ALLOW_ROOTS（这几个目录下面，不在前两份名单里的现有文件可以改；目录之外一律拒绝）、
  ALLOW_NEW（允许新建的，白名单）、ALLOW_EDIT（ALLOW_ROOTS 之前就许改的那一个）。
  放开的只有整个文件：没有“一个文件只放开其中几个定义”这种写法（试过，独立审查找到了五条绕法，ADR-0023）。
- `gate(base, candidate)`：base 是正在运行的那份 Kernel 的存储副本（<主目录>/kernel/kernels/<编号>/），
  名单默认取自 base 里的这个文件。候选里的那份不读；base 的那份也只按字面解析，不运行。
- 只读文件、解析源码，不运行候选的任何代码。全部是纯函数：不写任何东西。

这个文件自己在 FROZEN（核心清单）里。用户 2026-12-10 定：核心也可以经 Kernel Line 改，条件是多过一道独立复审，
不看是谁写的；那道复审接通之前，核心清单里的东西这条 Line 一概不收（ADR-0023“两档”一节）。

还没有接进换版本流程（kernel/version_flow.py）。接入时要守的一条：冻结进 Kernel 存储的候选只能含
`files()` 列出的文件（它跳过的缓存、工作笔记不许带进去），否则把关看的和换上的不是同一棵树。
"""

from __future__ import annotations

import ast
import unicodedata
import tokenize
import io
import codecs
import builtins
import fnmatch
import re
import hashlib
import os
import stat
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from kernel import ownership

# ---------------------------------------------------------------- 名单（只写字面量：别的 Kernel 按字面读它）

# 允许改的现有文件（写全路径）。
# 放宽之前（2026-12-10）就允许改的现有文件（写全路径）。留着是为了让摘要分得出“原来就许改的”和“新放开的”。
ALLOW_EDIT = (
    "kernel/query.py",
)

# 这几个目录下面的现有文件，只要不在 FROZEN、PINNED 里就可以改（用户 2026-12-10 定：“放宽到安全核心以外的
# 全部 Kernel 文件”）。目录之外的一律拒绝；新的顶层目录、新文件不归这一条管（新建只看 ALLOW_NEW）。
# bin/ 整个在 FROZEN 里、tests/ 整个在 PINNED 里，所以不列。
ALLOW_ROOTS = (
    "kernel/",
    "docs/",
)

# 允许新建的文件（可以用 * 通配一段文件名，不跨目录）。
# 只许新建 tests/added/ 下面的测试：这个目录不是包（没有 __init__.py），平常的发现不会导入它；
# 里面的测试永远只在外层沙箱里跑（bin/test --added，kernel_flow）。经 Kernel Line 加进来的代码因此不在沙箱外运行。
ALLOW_NEW = (
    "tests/added/test_*.py",
)

# 核心清单：独立复审接通之前，不可经 Kernel Line 改、删、新建。以 / 结尾的是整个目录。
FROZEN = (
    # 这条 Line 自己的关口和名单；GitHub 上的代码所有者与工作流
    "kernel/kernel_line.py",
    "kernel/kernel_approval.py",
    "kernel/kernel_summary.py",
    "kernel/kernel_flow.py",
    "kernel/core_review.py",
    ".github/",
    # 什么算 Kernel 文件
    "kernel/ownership.py",
    "kernel/boundaries.py",
    # 沙箱与写隔离
    "kernel/launcher.py",
    "kernel/survivors.py",  # 一次调用结束后，留下的进程一个不剩
    "kernel/zone_copy.py",  # 把实现区复制到内核手里
    "kernel/agents.py",
    "kernel/own_commands.py",
    "kernel/workflow_host.py",
    "kernel/desks.py",
    "kernel/project_queues.py",
    "kernel/seats.py",
    "kernel/vendor/",
    # 每 Run 上限与计费、停机开关、派活
    "kernel/limits.py",
    "kernel/plan_usage.py",
    "kernel/supervisor.py",
    "kernel/parallel.py",
    "kernel/gates.py",
    "kernel/picking.py",
    "kernel/order_drafts.py",
    # 看护 Agent 和它的规矩（ADR-0026）：SIA 的 Run 不能改自己的看护能做什么
    "kernel/keeper.py",
    "kernel/keeper_policy.md",
    # 换版本与回滚
    "kernel/versions.py",
    "kernel/version_flow.py",
    "kernel/candidate_checks.py",
    "kernel/self_check.py",
    "kernel/merge.py",
    # 换 Kernel、回退、看护
    "kernel/kernels.py",
    "kernel/roundtrip_check.py",
    "guard/",
    # 凭据、GitHub 与对外发布
    "kernel/claude_login.py",
    "kernel/login_check.py",
    "kernel/github_channel.py",
    "kernel/publish.py",
    "kernel/projects.py",  # 外部项目的推送、开 PR、合并（ADR-0025）
    # 决定方通道、入口、交付记录、文件锁
    "kernel/decision.py",
    "kernel/triage.py",
    "kernel/cli.py",
    "kernel/__main__.py",
    "kernel/__init__.py",
    "kernel/records.py",
    "kernel/filelock.py",
    "bin/",
    # 决定方的决策记录
    "docs/adr/",
)

# 核心清单里分出来的三类（用户 2026-12-10 定：都进核心档）。它们各自还要多一道专门的保护
# （关口：新旧两个关口一起判；凭据：假令牌去向检查；看护：旧看护看着新看护试用），那三样接通之前，
# 就算核心档开着，这三类也不收。写在这里的必须都在 FROZEN 里。
# 关口一类按“够不够得着把关”定，不按文件名猜：把关、核心复审、批准记录、摘要、流程（kernel_line、kernel_flow、
# kernel_approval、kernel_summary、core_review）导入得到的每一个文件都在这里——被导入的模块最外层的代码
# 在把关的进程里运行，改它就能改把关本身（候选一放松它，候选二就没人管了）。tests/test_core_review.py 的
# TrustedBase 从导入关系重新算一遍：多出一条边、让一个不在这里的文件进了底座，测试就红。
# 现在的大小：kernel/ 下 45 个 .py 里有 42 个在底座里（含下面凭据一类的 5 个）；不在的只有 query.py（放开档）、
# own_commands.py（其他核心）、fake_agent.py（现有测试的一部分，不许动）。
CORE_GATE = (
    "kernel/kernel_line.py", "kernel/kernel_approval.py", "kernel/kernel_summary.py", "kernel/kernel_flow.py",
    "kernel/core_review.py", "kernel/ownership.py", "kernel/boundaries.py", "kernel/cli.py", "kernel/__main__.py",
    "kernel/__init__.py", "bin/", ".github/",
    # 经导入够得着的：
    "kernel/agents.py", "kernel/candidate_checks.py", "kernel/decision.py", "kernel/desks.py", "kernel/filelock.py",
    "kernel/gates.py", "kernel/keeper.py", "kernel/kernels.py", "kernel/launcher.py", "kernel/limits.py",
    "kernel/merge.py", "kernel/order_drafts.py", "kernel/parallel.py", "kernel/picking.py", "kernel/plan_usage.py",
    "kernel/project_queues.py", "kernel/records.py", "kernel/seats.py", "kernel/self_check.py",
    "kernel/supervisor.py", "kernel/triage.py", "kernel/version_flow.py", "kernel/versions.py",
    "kernel/survivors.py", "kernel/zone_copy.py",  # 2026-12-10 随 #602 进来：kernel_flow / workflow_host 导入它们
    "kernel/workflow_host.py",
    # 不经导入、但把关靠它的：批准之后当子进程跑的往返检查
    "kernel/roundtrip_check.py",
)
# 凭据一类：碰登录、令牌的，和拿着令牌往外推、合并的。它们也都在把关的底座里（经导入够得着）。
CORE_CREDENTIALS = (
    "kernel/claude_login.py", "kernel/login_check.py", "kernel/github_channel.py",
    "kernel/publish.py", "kernel/projects.py",
)
CORE_GUARD = (
    "guard/",
)
KIND_PLAIN = {"gate": "关口", "credentials": "凭据", "guard": "看护", "core": "其他核心"}
# 回得去的那条路：全范围（kernel_line.scope: all）开着也不经 Kernel Line 改的几样。改坏了别的，靠它们回来；它们坏了就回不来了。
# 看护程序和它的安装、Kernel 的存储和回退（已知好的那一份）、换上之前的往返检查、每个 Run 的上限、登录凭据的读取、入口脚本。
# 停机开关的代码散在 supervisor.py、parallel.py 里，拆不出单独的文件，没法列在这里（ADR-0023 写了）。
WAY_BACK = (
    "guard/", "kernel/kernels.py", "kernel/roundtrip_check.py", "kernel/limits.py",
    "kernel/claude_login.py", "kernel/login_check.py", "bin/", ".github/",
)
WAY_BACK_WHY = ("这一样留给决定方来改：它是出了问题之后回得去的那条路（看护、回退、换上前的往返检查、上限、登录、入口）。"
                "别的 Kernel 文件 SIA 都可以自己改、自己换上；这几样坏了就回不来，所以不经 Kernel Line")

# 现有的必须逐字节不变（按指纹比），不许删：全部现有测试和夹具、测试用的假件。
PINNED = (
    "tests/",
    "kernel/fake_agent.py",
)

EXECUTABLE = "+x"  # files() 里带可执行位的文件，哈希后面跟这个

MAX_CORE_REVIEW_LINES = 900   # 核心档：差异、每个动了的定义改前改后的全文、动了哪些定义的清单，加起来最多这么多行
MAX_REVIEW_LINES = 600        # 给批准人读的差异（改的文件按行差异 + 新文件全文）最多这么多行；超了就拒，不截
MAX_REVIEW_LINE_CHARS = 160   # 其中任何一行最多这么多字（按给人看时的样子算）；超了就拒
MAX_LEADING_SPACES = 40       # 新写的行（续行也一样）开头最多这么多个空格
MAX_INNER_SPACES = 4          # 新写的行里，缩进之外连着的空格最多这么多个（再多，后面的东西就被推到看不见的地方）

# 候选的 .py 里许可的字符（白名单，字符串和注释里也一样）：ASCII 可打印字符、换行（制表符不许：.py 用空格）、
# 中文字（CJK 统一表意文字 U+4E00–U+9FFF）和下面这些常用中文标点。别的一律拒：隐形的、仿冒的字符堵不完。
ALLOWED_PUNCTUATION = "\u3001\u3002\uff0c\uff1a\uff1b\uff08\uff09\u201c\u201d\u2018\u2019\u2014\u2026\u300a\u300b"


def _allowed(c: str) -> bool:
    return " " <= c <= "~" or c == "\n" or "\u4e00" <= c <= "\u9fff" or c in ALLOWED_PUNCTUATION
MAX_CHANGED_FILES = 20
MAX_FILE_BYTES = 200_000

# 新增一处就拒绝的名字（读到这个名字就算，不只是调用：`e = eval` 也拦）。
DANGEROUS_NAMES = frozenset({
    "exec", "eval", "compile", "__import__", "open", "setattr", "delattr", "getattr", "globals", "locals",
    "vars", "breakpoint", "input", "exit", "quit",
})
# 新增一处就拒绝的属性名：执行命令、动进程、写删改文件、联网、退出进程、改模块表和环境变量。
# 内核分不清 `路径.replace(…)`（挪文件）和 `字符串.replace(…)`，一律按前者算。
DANGEROUS_ATTRS = frozenset({
    "system", "popen", "Popen", "fork", "forkpty", "kill", "killpg", "check_call", "check_output",
    "remove", "unlink", "rmdir", "removedirs", "rmtree", "rename", "renames", "replace",
    "write_text", "write_bytes", "mkdir", "makedirs", "chmod", "chown", "lchown", "symlink", "symlink_to",
    "link", "link_to", "hardlink_to", "touch", "truncate", "copyfile", "copy2", "copytree", "move", "open",
    "urlopen", "connect", "_exit", "modules", "environ", "putenv", "import_module", "load_module",
    "run_path", "run_module",
    # 读文件、列目录：原来有几处可以留，不能变多（读哪里由参数定，粗筛看不出来）
    "read_text", "read_bytes", "glob", "rglob", "iterdir", "listdir", "scandir", "walk", "readlink", "get_data",
    "lchmod", "chflags", "lchflags", "utime", "send", "sendall", "sendto",
})
DANGEROUS_ATTR_PREFIXES = ("exec", "spawn", "posix_spawn")
# 新加的测试文件（tests/added/）只许导入 Python 标准库和这几个顶层包。别的不查：那里的文件永远只在外层沙箱里跑，
# 平常的发现不导入它（那个目录不是包），所以不再按名字拦写法——拦得住的只有正常的测试。见 tests/added/README.md。
TEST_MAY_IMPORT = frozenset({"kernel", "tests", "guard"})


class RulesError(Exception):
    """名单不能用；str() 是给人看的大白话。"""


@dataclass(frozen=True)
class Rules:
    allow_edit: tuple[str, ...]
    allow_new: tuple[str, ...]
    frozen: tuple[str, ...]
    pinned: tuple[str, ...]
    allow_roots: tuple[str, ...] = ()
    kinds: tuple[tuple[str, tuple[str, ...]], ...] = ()  # (("gate", (路径…)), ("credentials", …), ("guard", …))
    way_back: tuple[str, ...] = ()  # 全范围开着也不许经 Kernel Line 改的（WAY_BACK）

    def kind_of(self, rel: str) -> str:
        """rel 在核心清单里算哪一类：gate / credentials / guard / core（其他核心）；不在核心清单里是空串。"""
        if not _any(self.frozen, rel):
            return ""
        return next((kind for kind, paths in self.kinds if _any(paths, rel)), "core")

    def editable(self, rel: str) -> bool:
        return rel in self.allow_edit or _any(self.allow_roots, rel)


def _match(pattern: str, rel: str) -> bool:
    """rel 合不合 pattern：以 / 结尾的是目录；带 * 的，* 只代表一段字母、数字、下划线（至少一个，不跨目录）；
    其余要完全相同。所以 tests/test_*.py 只认 tests/test_[A-Za-z0-9_]+\\.py，名字里放不进换行、反引号、空格。"""
    if pattern.endswith("/"):
        return rel.startswith(pattern) or rel + "/" == pattern
    if "*" not in pattern:
        return rel == pattern
    return re.fullmatch("[A-Za-z0-9_]+".join(re.escape(part) for part in pattern.split("*")), rel) is not None


_PLAIN_PATH = re.compile(r"[A-Za-z0-9_./@+-]+")


def show(rel: str) -> str:
    """给人看的路径。名字里有别的字符（换行、反引号、引号……）时不原样写出来：实例起的名字进不了报告的格式。"""
    return rel if _PLAIN_PATH.fullmatch(rel) else "".join(c if _PLAIN_PATH.fullmatch(c) else "?" for c in rel) + "（名字里有怪字符，已换成 ?）"


def _any(patterns: tuple[str, ...], rel: str) -> bool:
    return any(_match(p, rel) for p in patterns)


def make_rules(allow_edit, allow_new, frozen, pinned, allow_roots=(), kinds=None, way_back=None) -> Rules:
    """核对名单：白名单和核心清单不许相交（相交就是写错了，不猜谁说了算）。"""
    for name, value in (("ALLOW_EDIT", allow_edit), ("ALLOW_NEW", allow_new), ("FROZEN", frozen), ("PINNED", pinned),
                        ("ALLOW_ROOTS", allow_roots)):
        if not isinstance(value, tuple) or not all(isinstance(x, str) and x for x in value):
            raise RulesError(f"Kernel Line 的名单 {name} 要写成一组字符串字面量")
    for root in allow_roots:
        # 只认“一个顶层目录/”这种写法：写成 "" 或 "/"、带 * 的、多层的，都可能放开得比想的多。
        if not re.fullmatch(r"[A-Za-z0-9_]+/", root) or _any(frozen, root):
            raise RulesError(f"Kernel Line 的名单写错了：ALLOW_ROOTS 里的 {root!r} 要写成一个顶层目录（例如 kernel/），"
                             "而且不能整个在核心清单里")
    for entry in allow_edit:
        if _any(frozen, entry) or "*" in entry or entry.endswith("/"):
            raise RulesError(f"Kernel Line 的名单写错了：{entry} 在允许改的名单里，又在核心清单里"
                             "（或者不是一个写全的文件路径）")
    for pattern in allow_new:
        for f in frozen:
            if (f.endswith("/") and pattern.startswith(f)) or (not f.endswith("/") and _match(pattern, f)):
                raise RulesError(f"Kernel Line 的名单写错了：允许新建的 {pattern} 和核心清单里的 {f} 重叠")
    kinds = {} if kinds is None else kinds
    for kind, paths in kinds.items():
        if kind not in ("gate", "credentials", "guard") or not isinstance(paths, tuple) \
                or not all(isinstance(x, str) and x and _any(frozen, x) for x in paths):
            raise RulesError(f"Kernel Line 的名单写错了：核心清单里分出来的 {kind} 一类要写成一组字符串字面量，"
                             "而且每一项都得在核心清单里")
    return Rules(tuple(allow_edit), tuple(allow_new), tuple(frozen), tuple(pinned), tuple(allow_roots),
                 tuple((kind, tuple(kinds[kind])) for kind in ("gate", "credentials", "guard") if kind in kinds),
                 # 没写 WAY_BACK 的名单（更早的 Kernel）：整个核心清单都算，全范围在它上面等于没开
                 tuple(frozen if way_back is None else way_back))


def load_rules(kernel_root: Path) -> Rules:
    """读一份 Kernel（kernel_root 是它的仓库根）自己的名单。只按字面解析它的 kernel/kernel_line.py，不运行。"""
    source = Path(kernel_root) / "kernel" / "kernel_line.py"
    try:
        tree = ast.parse(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError) as e:
        raise RulesError(f"这份 Kernel 的 Kernel Line 名单读不懂（{source}：{e.__class__.__name__}）") from e
    found = {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in ("ALLOW_EDIT", "ALLOW_NEW", "FROZEN", "PINNED", "ALLOW_ROOTS", "MIXED",
                                           "CORE_GATE", "CORE_CREDENTIALS", "CORE_GUARD", "WAY_BACK")):
            try:
                found[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                raise RulesError(f"Kernel Line 的名单 {node.targets[0].id} 要写成一组字符串字面量") from None
    for name in ("ALLOW_EDIT", "ALLOW_NEW", "FROZEN", "PINNED"):
        if name not in found:
            raise RulesError(f"这份 Kernel 的 Kernel Line 名单里没有 {name}（{source}）")
    # 这份名单里有这一版代码不认的写法（“一个文件只放开一部分”试过、撤掉了）：不放行，而不是当它不存在——
    # 当它不存在，那个文件就成了整个放开。
    if "MIXED" in found:
        raise RulesError(f"这份 Kernel 的 Kernel Line 名单里有 MIXED，这一版把关不认这种写法（{source}）")
    # ALLOW_ROOTS 是 2026-12-10 放宽时加的：更早的 Kernel 没有，按“没有”算（只有 ALLOW_EDIT 里的可以改）。
    # 核心清单里分出来的三类：更早的 Kernel 没有。那样的 Kernel 也没有核心档，用不到。
    kinds = {kind: found[name] for kind, name in (("gate", "CORE_GATE"), ("credentials", "CORE_CREDENTIALS"),
                                                  ("guard", "CORE_GUARD")) if name in found}
    return make_rules(found["ALLOW_EDIT"], found["ALLOW_NEW"], found["FROZEN"], found["PINNED"],
                      found.get("ALLOW_ROOTS", ()), kinds, found.get("WAY_BACK"))


RULES = make_rules(ALLOW_EDIT, ALLOW_NEW, FROZEN, PINNED, ALLOW_ROOTS,
                   {"gate": CORE_GATE, "credentials": CORE_CREDENTIALS, "guard": CORE_GUARD}, WAY_BACK)  # 写错了，这个模块就导入不了

LINK = "link"
EMPTY = "empty-dir"  # 空目录（或里面只有缓存）：键是路径加一个 /。一个文件都不多，树却不一样了，所以也记
SPECIAL = "special"  # 管道、套接字、设备：不读（读管道会一直卡住），一律拒


def files(root: Path) -> dict[str, str]:
    """root 下的每个文件：{相对路径: sha256}；符号链接（文件或目录）记成 LINK 加它指向哪里，不跟进去
    （用 is_link 认）；空目录记成 {路径/: EMPTY}。不算 ownership.NOISE（缓存、git 元数据、实例的工作笔记）。"""
    root = Path(root)
    out: dict[str, str] = {}
    for here, dirs, names in os.walk(root, followlinks=False):
        rel_dir = Path(here).relative_to(root)
        keep = []
        for d in sorted(dirs):
            if _noise(d):
                continue
            if (Path(here) / d).is_symlink():
                out[(rel_dir / d).as_posix()] = _link(Path(here) / d)
            else:
                keep.append(d)
        linked = len(dirs) - len([d for d in dirs if _noise(d)]) - len(keep)
        dirs[:] = keep
        if not keep and not linked and all(_noise(n) for n in names) and Path(here) != root:
            out[rel_dir.as_posix() + "/"] = EMPTY
        for name in sorted(names):
            if _noise(name):
                continue
            p = Path(here) / name
            rel = (rel_dir / name).as_posix()
            if p.is_symlink():
                out[rel] = _link(p)
            elif not stat.S_ISREG(p.lstat().st_mode):
                out[rel] = SPECIAL
            else:  # 可执行位也算内容：只改权限、一个字不动，也是改了
                out[rel] = hashlib.sha256(p.read_bytes()).hexdigest() + (EXECUTABLE if p.stat().st_mode & 0o111 else "")
    return out


def _link(p: Path) -> str:
    """链接记成什么：LINK 加它指向哪里（surrogateescape：指向里有读不成字的字节也不会抛）。"""
    return LINK + ":" + os.fsdecode(os.readlink(p))


def is_link(value) -> bool:
    return isinstance(value, str) and (value == LINK or value.startswith(LINK + ":"))


def _noise(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in ownership.NOISE)


NOT_YET = "这一类还没有接进核心档"


def verdict(rel: str, in_base: bool, rules: Rules, core: bool = False, scope_all: bool = False) -> str:
    """动 rel 这个路径行不行。行返回空串，不行返回原因。in_base：基线里有没有它（改、删）还是没有（新建）。
    core：核心档开着没有（内核配置 kernel_line.core_tier）。开着时，核心清单里“其他核心”一类的现有文件可以改
    （整个候选因此要多过一道核心复审，kernel_flow）；关口、凭据、看护三类照旧不收。"""
    kind = rules.kind_of(rel)
    if scope_all:  # 全范围（kernel_line.scope: all，用户定的）：Kernel 的文件都可以改，只留“回得去的那条路”给决定方
        if not ownership.is_kernel(rel):
            return "归 SIA 可改部分：一次 Run 要么走 Kernel Line，要么走 SIA Line，两种路径不能混在一个候选里"
        if _any(rules.way_back, rel):
            return WAY_BACK_WHY
        return ""
    if kind and core:
        if kind != "core":
            return (f"在核心清单的“{KIND_PLAIN[kind]}”一类里：{NOT_YET}（它要多一道专门的保护，还没有做，见 ADR-0023），"
                    "现在不能经 Kernel Line 改")
        if not in_base:
            return "核心清单管着的位置上不许新建文件（核心档只许改现有的核心文件）"
        return ""
    if kind:
        return "在核心清单里：核心档没有打开，现在不能经 Kernel Line 改（核心档要多过一道独立复审；打开它是放宽权限，由人在内核配置里写 kernel_line.core_tier，见 ADR-0023）"
    if not ownership.is_kernel(rel):
        return "归 SIA 可改部分：一次 Run 要么走 Kernel Line，要么走 SIA Line，两种路径不能混在一个候选里"
    if in_base:
        if _any(rules.pinned, rel):
            return "是现有的测试、夹具或假件，必须逐字节不变（只许新加测试文件）"
        if rules.editable(rel):
            return ""
        return ("不在 Kernel Line 允许改的范围里（只许改 " + "、".join(rules.allow_roots + rules.allow_edit)
                + " 里现有的、不在核心清单里的文件）")
    if _any(rules.allow_new, rel):
        return ""
    return ("不在 Kernel Line 允许新建的名单里（现在只许新建 " + "、".join(rules.allow_new)
            + "；测试怎么写见 tests/added/README.md）")


def touched_core(base: Path, candidate: Path, rules: Rules) -> list[str]:
    """候选动了（改、删、新建）核心清单里的哪些路径。只要有一个，整个候选算核心档。"""
    old, new = files(base), files(candidate)
    return sorted(rel for rel in set(old) | set(new) if old.get(rel) != new.get(rel) and rules.kind_of(rel))


def beyond_open(base: Path, candidate: Path, rules: Rules) -> list[tuple[str, str]]:
    """候选里放开档不收、全范围才收的路径：[(路径, 哪一类)]。类别：gate / credentials / guard / core
    （核心清单里的四类）、tests（现有的测试、夹具、假件，或 tests/added/ 之外新加的测试）、other（别的 Kernel 文件）。"""
    old, new = files(base), files(candidate)
    out = []
    for rel in sorted(r for r in set(old) | set(new) if old.get(r) != new.get(r)):
        if not ownership.is_kernel(rel) or (rel in new and not verdict(rel, rel in old, rules)):
            continue
        out.append((rel, rules.kind_of(rel) or ("tests" if _any(rules.pinned, rel) else "other")))
    return out


def gate(base: Path, candidate: Path, rules: Rules | None = None, core: bool = False, scope_all: bool = False) -> list[str]:
    """静态把关。通过返回空列表，否则返回大白话的问题，一条一项。
    scope_all：全范围（内核配置 kernel_line.scope: all）。路径上只剩两条：是 Kernel 的文件、不在 WAY_BACK 里。
    现有的测试可以改、文件可以删、可以新建；看不见的字符、藏东西的排版、大小上限照查，形状检查不做（批准人读全部差异）。

    base：正在运行的那份 Kernel 的完整文件树（存储副本）；candidate：候选的完整文件树。
    rules：不给就读 base 自己的名单（load_rules）。候选里的名单不读。"""
    base, candidate = Path(base), Path(candidate)
    if rules is None:
        try:
            rules = load_rules(base)
        except RulesError as e:
            return [f"没法把关，所以不放行：{e}"]
    old, new = files(base), files(candidate)
    problems: list[str] = []
    changed = sorted(rel for rel in set(old) | set(new) if old.get(rel) != new.get(rel))
    if len(changed) > MAX_CHANGED_FILES:
        problems.append(f"一次改动的文件太多（{len(changed)} 个，上限 {MAX_CHANGED_FILES} 个）：拆成几次做")
    for rel in changed:
        if not _PLAIN_PATH.fullmatch(rel):
            problems.append(f"{show(rel)}：文件名只能用字母、数字和 . _ / - @ +")
            continue
        if is_link(new.get(rel)):
            problems.append(f"{rel}：是符号链接，Kernel Line 不收链接"
                            + ("（基线里也有这个链接，但指向变了）" if is_link(old.get(rel)) else ""))
            continue
        if new.get(rel) == EMPTY:
            problems.append(f"{rel.rstrip('/')}：是空目录（或里面只有缓存），Kernel Line 不收空目录")
            continue
        if old.get(rel) == EMPTY and (candidate / rel).is_dir():
            continue  # 原来空着的目录里现在有东西了：按里面的每个文件各自判
        if new.get(rel) == SPECIAL:
            problems.append(f"{rel}：不是普通文件（管道、套接字之类），Kernel Line 不收")
            continue
        why = verdict(rel, rel in old, rules, core, scope_all)
        if why:
            problems.append(f"{'删掉了' if rel not in new else '改了' if rel in old else '新建了'} {rel}：{why}")
        elif rel not in new:
            if not scope_all:
                problems.append(f"删掉了 {rel}：Kernel Line 不许删文件")
        else:
            problems += _content_problems(rel, base / rel if rel in old else None, candidate / rel,
                                          in_core=bool(rules.kind_of(rel)) or (scope_all and rel in old), scope_all=scope_all)
    if not problems:  # 批准人要把完整的差异读完：多到读不过来就不收，而不是截掉一段
        in_core = (tuple(r for r in changed if r in old and r in new) if scope_all
                   else tuple(touched_core(base, candidate, rules)) if core else ())
        lines, cap = review_lines(base, candidate, in_core), MAX_CORE_REVIEW_LINES if in_core else MAX_REVIEW_LINES
        if len(lines) > cap:
            problems.append(f"改动太大，人读不过来：给批准人读的有 {len(lines)} 行，上限 {cap} 行。拆成几次做")
        # 按给人看时的样子算长度（< 和 & 会展开、看不见的字符会写成 \\x..）：显示不全的不给批，也不截。
        long = wide_lines(base, candidate, in_core)
        if long:
            problems.append(f"有 {len(long)} 行太长（给人看时超过每行 {MAX_REVIEW_LINE_CHARS} 格，中文字占两格），显示不全的不给批："
                            + clean(long[0][:60], False) + "…")
    return problems


def _unseen(c: str) -> bool:
    """人眼看不见、分不清、或者会改变显示顺序的字符：控制字符、格式字符（零宽、改方向、BOM）、
    行分隔符、普通空格以外的各种空格。换行和制表符不算。"""
    return c not in "\n\t " and unicodedata.category(c) in ("Cc", "Cf", "Zs", "Zl", "Zp", "Cs", "Co", "Cn")


def clean(text: str, tabs_and_newlines: bool = True) -> str:
    """实例写的字要放进给人看的地方（摘要、PR、拒绝原因）之前先过这里：看不见的字符不删，换成看得见的
    写法（\\x1b、\\u202e、\\r）；把 & 和 < 转义掉（HTML、注释标记就都不起作用了）。换行和制表符可以留。"""
    out = []
    for c in str(text):
        if c == "\r":
            out.append("\\r")
        elif _unseen(c):
            out.append(f"\\x{ord(c):02x}" if ord(c) < 256 else f"\\u{ord(c):04x}" if ord(c) < 65536 else f"\\U{ord(c):08x}")
        else:
            out.append(c)
    text = "".join(out)
    if not tabs_and_newlines:
        text = " ".join(text.split())
    return text.replace("&", "&amp;").replace("<", "&lt;")


_CODING = re.compile(rb"^[ \t\f]*#.*?coding[:=][ \t]*([-\w.]+)")


def _decoding_problem(rel: str, data: bytes) -> str:
    """Python 导入一个文件时会认 BOM 和头两行里的编码声明，把关和给人看的差异是按 UTF-8 读的。
    两边读出来的不是同一份代码，把关和人读就都白做了。所以：不许有 BOM、不许有编码声明（写 utf-8 也不许）、
    必须是 UTF-8；最后再按 Python 导入的办法（交字节）解析一遍，和按 UTF-8 解码后解析的结果必须一样。"""
    if data.startswith(codecs.BOM_UTF8) or data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return f"{rel}：文件开头有 BOM（编码标记），不收"
    if any(_CODING.match(line) for line in re.split(rb"\r\n|\r|\n|\x0c", data)[:3]):
        return f"{rel}：文件开头有源码编码声明（coding:），不收：Python 会照它读，和给人看的不是同一份"
    try:
        found = tokenize.detect_encoding(io.BytesIO(data).readline)[0]
    except SyntaxError as e:
        return f"{rel}：源码编码认不出来（{e}）"
    if found != "utf-8":
        return f"{rel}：源码编码不是 UTF-8（是 {found}），不收"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return f"{rel}：不是 UTF-8 编码的文本文件"
    try:
        same = ast.dump(ast.parse(data)) == ast.dump(ast.parse(text))
    except (SyntaxError, ValueError):
        return ""  # 读不懂的源码后面另有一条报
    return "" if same else f"{rel}：按 Python 导入的办法读（认编码声明）和按 UTF-8 读，得到的不是同一份代码，不收"


def width(text: str) -> int:
    """一行字显示出来占几格：中文这类宽字符占两格；宽度看字体的那一类（弯引号、破折号、省略号，
    Unicode 的 Ambiguous）也按两格，往宽里算。行长按这个量，不按字数。"""
    return sum(2 if unicodedata.east_asian_width(c) in "WFA" else 1 for c in text)


def _codepoint(c: str) -> str:
    return f"U+{ord(c):04X}"


_LITERAL_TOKENS = tuple(getattr(tokenize, name) for name in ("STRING", "COMMENT", "FSTRING_MIDDLE", "TSTRING_MIDDLE")
                        if hasattr(tokenize, name))


def _new_lines(old_text: str, new_text: str) -> set[int]:
    """new_text 里这次新写的行（行号从 1 起）：和 old_text 按行比，改过的、插进来的都算；挪了地方的也算新写的。"""
    import difflib
    matcher = difflib.SequenceMatcher(None, old_text.split("\n"), new_text.split("\n"), autojunk=False)
    return {n + 1 for tag, _, _, j1, j2 in matcher.get_opcodes() if tag in ("replace", "insert") for n in range(j1, j2)}


def _visibility_problems(rel: str, text: str, was: str | None = None) -> list[str]:
    """给人读的代码里不许有读不出来的东西：
    - 字符串和注释之外不许有非 ASCII 字符（长得一样的外文字母当标识符，人分不清）；
    - 任何地方不许有看不见的字符（零宽、改方向、控制字符、回车、怪空格）。中文这类看得见的字，在字符串和注释里照常。
    was 不是 None（只有核心文件这样调）：只查这次新写的行。现有的核心文件里本来就有白名单之外的字符（箭头、方括号），
    整份都查的话一行也改不了；放开档的文件照旧整份查。"""
    out = []
    fresh = None if was is None else _new_lines(was, text)
    for n, line in enumerate(text.split("\n"), 1):
        if fresh is not None and n not in fresh:
            continue
        bad = sorted({c for c in line if not _allowed(c)})
        if bad:
            out.append(f"{rel}:{n} 有不在许可范围里的字符（{'、'.join(_codepoint(c) for c in bad[:5])}）：只许 ASCII、中文字"
                       "和常用中文标点；看不见的、长得像别的字的，在字符串和注释里也不收")
    if not rel.endswith(".py"):  # 不是源码：没有“字符串和注释之外”这回事，只查上面那一条
        return out[:10]
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if fresh is not None and not (set(range(tok.start[0], tok.end[0] + 1)) & fresh):
                continue
            if tok.type not in _LITERAL_TOKENS and not tok.string.isascii():
                out.append(f"{rel}:{tok.start[0]} 字符串和注释之外有非 ASCII 字符（{clean(tok.string[:30])}）："
                           "标识符、运算符只能用 ASCII，长得一样的外文字母人分不清")
    except (tokenize.TokenError, SyntaxError, IndentationError) as e:
        out.append(f"{rel}：源码拆不成词（{e.__class__.__name__}），没法检查里面的字符")
    return out[:10]


def review_lines(base: Path, candidate: Path, in_core: tuple[str, ...] = ()) -> list[str]:
    """给批准人读的差异，一行一条（没有清洗过）：改了的文件是完整的按行差异，新加的文件是全文。
    由 Kernel 自己从两棵树算出来，不听实例怎么说。读不成文本的文件只记一行。
    in_core：核心档里动了的核心文件（touched_core）。这些文件不列改后的全文（多数太长），改成列：
    完整的差异、每个动了的定义改前和改后的全文、Kernel 算出来的“动了哪些定义、多了哪些顶层语句和导入”（_core_rows）。"""
    return [line for _, line in _review_rows(base, candidate, in_core)]


def wide_lines(base: Path, candidate: Path, in_core: tuple[str, ...] = ()) -> list[str]:
    """给批准人读的那些行里，内容显示出来超过行长上限的。前缀（差异行的 “+”“-”“ ” 一格、全文的行号几格）
    不算进内容，按实际的前缀宽度扣，不多给。"""
    return [line for prefix, line in _review_rows(base, candidate, in_core)
            if width(clean(line)) - prefix > MAX_REVIEW_LINE_CHARS]


def units(text: str) -> list[tuple[str, int, int, str]] | None:
    """一份源码拆成一条一条：（名字, 第一行, 最后一行, 原文）。最外层的每条语句是一条；class 再往里拆一层，
    它的每个成员各是一条（名字写成 `类.成员`），class 那一行（基类、修饰符）自己也是一条（名字是类名）。
    没有名字的语句（裸的调用、if、for……）名字是空串。读不懂返回 None。"""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    lines = text.split("\n")

    def one(stmt: ast.stmt, prefix: str = "") -> tuple[str, int, int, str]:
        first = min([stmt.lineno] + [d.lineno for d in getattr(stmt, "decorator_list", [])])
        names = sorted({n for node in ([stmt] if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                                       else ast.walk(stmt)) for n in _bound_names(node)}
                       if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                       else {stmt.name})
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            names = ["导入 " + "、".join(a.name + (f" as {a.asname}" if a.asname else "") for a in stmt.names)
                     + (f"（从 {'.' * stmt.level}{stmt.module or ''}）" if isinstance(stmt, ast.ImportFrom) else "")]
        return prefix + "、".join(names), first, stmt.end_lineno, "\n".join(lines[first - 1:stmt.end_lineno])

    out = []
    for stmt in tree.body:
        if isinstance(stmt, ast.ClassDef) and stmt.body:
            first = min([stmt.lineno] + [d.lineno for d in stmt.decorator_list])
            head_end = min([b.lineno] + [d.lineno for d in getattr(b, "decorator_list", [])] for b in stmt.body[:1])[0] - 1
            head_end = max(head_end, first)
            out.append((stmt.name, first, head_end, "\n".join(lines[first - 1:head_end])))
            out += [one(member, stmt.name + ".") for member in stmt.body]
        else:
            out.append(one(stmt))
    return out


def changed_units(was: str, now: str) -> tuple[list, list, list] | None:
    """（改了的, 新加的, 去掉的）。改了的：[(名字, 改前那一条, 改后那一条)]；新加的、去掉的：[那一条]。
    每一条是 units 的一项。名字相同、原文不同算改了；没有名字的按原文认。读不懂返回 None。"""
    old, new = units(was), units(now)
    if old is None or new is None:
        return None
    left = Counter(u[3] for u in old)
    fresh = []
    for u in new:
        if left[u[3]] > 0:
            left[u[3]] -= 1
        else:
            fresh.append(u)
    kept = Counter(u[3] for u in new)
    gone = []
    for u in old:
        if kept[u[3]] > 0:
            kept[u[3]] -= 1
        else:
            gone.append(u)
    changed, added = [], []
    for u in fresh:
        before = next((g for g in gone if g[0] and g[0] == u[0]), None)
        if before is not None:
            gone.remove(before)
            changed.append((u[0], before, u))
        else:
            added.append(u)
    return changed, added, gone


def shape_notes(rel: str, was: str, now: str) -> list[str]:
    """形状检查在一个核心文件上看到的东西（新的导入、危险名字、新的属性名……）。核心档里不因此拒绝，
    原样列给核心复审和批准人。读不懂返回空表（那样的文件 gate 已经拒了）。"""
    try:
        return _growth(rel, _marks(ast.parse(was)), _marks(ast.parse(now)))
    except (SyntaxError, ValueError):
        return []


def _numbered(u: tuple[str, int, int, str]) -> list[tuple[int, str]]:
    rows = []
    for n, line in enumerate(u[3].split("\n"), u[1]):
        number = f"{n:4d}| "
        rows.append((len(number), number + line))
    return rows


def _core_rows(rel: str, was: str, now: str) -> list[tuple[int, str]]:
    """一个动了的核心文件，差异之后给批准人读的东西。"""
    name = show(rel)
    if not rel.endswith(".py"):
        rows = [(0, f"=== 改后的全文 {name}（带行号） ===")]
        # 行长上限只管这次新写的行：这类文件（策略、技能、决策记录）原来就有很宽的行，不是这个候选藏的
        fresh = _new_lines(was, now)
        return rows + [(p if n in fresh else 10 ** 6, row) for n, (p, row) in enumerate(_numbered(("", 1, 0, now)), 1)]
    found = changed_units(was, now)
    if found is None:
        return [(0, f"=== {name}：读不懂，列不出动了哪些定义 ===")]
    changed, added, gone = found

    def label(u) -> str:
        return u[0] or f"（没有名字的语句，第 {u[1]} 行）"

    old_names = {u[0] for u in (units(was) or []) if u[0]}
    seen: set[str] = set()
    twice = sorted({u[0] for u in (units(now) or []) if u[0] and (u[0] in seen or seen.add(u[0]))})
    shadow = [n for n in twice if n in old_names or n in {u[0] for u in added}]
    rows = [(0, f"=== {name}：Kernel 算出来的改动清单 ==="),
            (0, "改了的定义：" + ("、".join(c[0] for c in changed) or "没有")),
            *([(0, "**同一个名字定义了两次，后一个盖住前一个（等于改了它）：" + "、".join(shadow) + "**")] if shadow else []),
            (0, "新加的定义、顶层语句、导入：" + ("、".join(label(u) for u in added) or "没有")),
            (0, "去掉的：" + ("、".join(label(u) for u in gone) or "没有"))]
    notes = shape_notes(rel, was, now)
    rows.append((0, "形状检查看到的（核心档里不因此拒绝，请判断）：" + ("没有" if not notes else "")))
    rows += [(2, "- " + n.split("。形状检查不收")[0]) for n in notes]
    for cname, before, after in changed:
        rows.append((0, f"--- {name} 的 {cname}：改前（第 {before[1]} 到 {before[2]} 行） ---"))
        rows += _numbered(before)
        rows.append((0, f"--- {name} 的 {cname}：改后（第 {after[1]} 到 {after[2]} 行） ---"))
        rows += _numbered(after)
    for u in added:
        rows.append((0, f"--- {name} 新加的 {label(u)}（第 {u[1]} 到 {u[2]} 行） ---"))
        rows += _numbered(u)
    for u in gone:
        rows.append((0, f"--- {name} 去掉的 {label(u)}（改前第 {u[1]} 到 {u[2]} 行） ---"))
        rows += _numbered(u)
    return rows


def _review_rows(base: Path, candidate: Path, in_core: tuple[str, ...] = ()) -> list[tuple[int, str]]:
    """review_lines 的每一行，连同它前缀占几格：（前缀宽度, 整行）。"""
    import difflib
    old, new = files(base), files(candidate)
    out: list[tuple[int, str]] = []
    for rel in sorted(r for r in set(old) | set(new) if old.get(r) != new.get(r)):
        def text(root: Path, there: bool) -> list[str] | None:
            if not there:
                return []
            try:  # 只按 \n 分行：别的“行分隔符”留在行里，显示时看得见
                return (Path(root) / rel).read_bytes().decode("utf-8").split("\n")
            except (OSError, UnicodeDecodeError):
                return None
        was, now = text(base, rel in old), text(candidate, rel in new)
        word = "删掉了" if rel not in new else "改了" if rel in old else "新加了（全文）"
        out.append((0, f"=== {word} {show(rel)} ==="))
        if was is None or now is None:
            out.append((0, "（不是文本文件或读不了，这里列不出内容）"))
        elif was == now:
            out.append((0, "（内容没变，变的是可执行权限）"))
        else:
            if "\n".join(was).rstrip("\n") == "\n".join(now).rstrip("\n"):
                out.append((0, "（字没变，变的只是文件末尾的换行）"))
            diff = [line for line in difflib.unified_diff(was, now, lineterm="", n=3)][2:]
            prose = not rel.endswith(".py")  # 不是源码的文本：行长上限只管这次新写的行，原来就宽的行不算这个候选的
            out += [(0 if line.startswith("@@") else 10 ** 6 if prose and line[:1] in (" ", "-") else 1, line)
                    for line in diff]
            if rel in in_core and rel in old and rel in new:
                out += _core_rows(rel, "\n".join(was), "\n".join(now))
            elif rel in old and rel in new:  # 改了的文件再给改后的全文（带行号）：只看差异看不出上下文
                out.append((0, f"=== 改后的全文 {show(rel)}（带行号） ==="))
                fresh = _new_lines("\n".join(was), "\n".join(now)) if prose else None
                for n, line in enumerate(now, 1):
                    number = f"{n:4d}| "
                    out.append((len(number) if fresh is None or n in fresh else 10 ** 6, number + line))
    return out





def review_text(base: Path, candidate: Path) -> str:
    return "\n".join(clean(line) for line in review_lines(base, candidate))


def _layout_problems(rel: str, old_text: str, new_text: str, tree: ast.AST, only_new: bool = False) -> list[str]:
    """这次新写的行里，把东西藏到读的人看不到的地方的几种写法：
    - 开头的空格太多、缩进之外连着 4 个以上的空格（后面的东西在不换行的代码块里被推出视野；制表符整份文件都不许）；
      字符串里的也算，简单为先。只管这次新写的行，原来就有的对齐注释不挡路；
    - 一行里用分号隔开的几条语句（整份文件都查，按语法树认，字符串和注释里的分号不算）。"""
    import difflib
    out = []
    old_lines, new_lines = old_text.split("\n"), new_text.split("\n")
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    for tag, _, _, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "insert"):
            for n in range(j1, j2):
                rest = new_lines[n].lstrip(" ")
                if len(new_lines[n]) - len(rest) > MAX_LEADING_SPACES:  # 续行、空行也算：开头的空格一样把东西往右推
                    out.append(f"{rel}:{n + 1} 开头的空格超过 {MAX_LEADING_SPACES} 个：后面的东西会被推到看不见的地方，不收")
                if " " * (MAX_INNER_SPACES + 1) in rest:
                    out.append(f"{rel}:{n + 1} 缩进之外连着的空格超过 {MAX_INNER_SPACES} 个："
                               "后面的东西会被推到看不见的地方，不收")
    fresh = _new_lines(old_text, new_text) if only_new else set()
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            block = getattr(node, field, None)
            block = [x for x in block if isinstance(x, ast.stmt)] if isinstance(block, list) else []
            for before, after in zip(block, block[1:]):
                if only_new and after.lineno not in fresh:
                    continue
                if after.lineno <= (before.end_lineno or before.lineno):  # 同一块里两条语句落在同一行：只能是分号
                    out.append(f"{rel}:{after.lineno} 一行里用分号隔开了几条语句：一行只写一条，不收")
    return out[:10]


def _content_problems(rel: str, old: Path | None, new: Path, in_core: bool = False, scope_all: bool = False) -> list[str]:
    """一个允许动的文件，内容上的问题。old 是 None 表示新建的。
    in_core：这是核心档里的一个核心文件。对它不做形状检查（“只能照原来已有的写法改”会把大部分正当的核心改动挡掉）：
    形状检查看到的东西改成列给核心复审和批准人看（shape_notes），由他们判；看不见的字符、藏东西的排版照查，
    但只查这次新写的行（现有的核心文件里本来就有白名单之外的字符）。"""
    data = new.read_bytes()
    if len(data) > MAX_FILE_BYTES:
        return [f"{rel}：太大（{len(data)} 字节，上限 {MAX_FILE_BYTES}）"]
    runnable = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    if new.stat().st_mode & runnable and not (scope_all and old is not None and old.stat().st_mode & runnable):
        return [f"{rel}：带可执行权限，Kernel Line 不收可执行文件"]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return [f"{rel}：不是文本文件"]
    if not rel.endswith(".py"):
        # 不是源码的文本（策略、技能、决策记录、笔记）：它们是以后的 Agent 和人要读的话。看不见的字符照查，只查新写的行。
        try:
            before = old.read_text(encoding="utf-8") if old is not None else ""
        except (OSError, UnicodeDecodeError):
            before = ""
        return _visibility_problems(rel, text, before)
    wrong = _decoding_problem(rel, data)
    if wrong:
        return [wrong]
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError) as e:
        return [f"{rel}：源码读不懂（{e.__class__.__name__}：{e}）"]
    try:
        was = old.read_text(encoding="utf-8") if old is not None else ""
    except (OSError, UnicodeDecodeError):
        was = ""
    if in_core and (old is None or not was):
        return [f"{rel}：正在运行的那一份读不了，没法和它比，所以不放行"]
    unseen = _visibility_problems(rel, text, was if in_core else None)
    if unseen:
        return unseen
    hidden = _layout_problems(rel, was, text, tree, only_new=in_core)
    if hidden:
        return hidden
    if old is None:
        return _new_test_problems(rel, tree)
    if scope_all and rel.startswith("tests/"):
        return []
    reach = _reaches_added_tests(rel, tree)
    if reach:
        return reach
    if in_core:
        return []
    try:
        before = _marks(ast.parse(old.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
        before = {}
    return _growth(rel, before, _marks(tree))


def _reaches_added_tests(rel: str, tree: ast.Module) -> list[str]:
    """tests/added/ 之外的文件不许导入那里的东西：那里的文件只该在外层沙箱里运行，被别处导入就是在沙箱外运行了。
    只认写出来的 import；用字符串拼出来的动态导入认不出来——那和直接执行任意代码是一回事，靠复审和批准人读。"""
    out = []
    for node in ast.walk(tree):
        names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                 else [node.module or "", *(f"{node.module}.{a.name}" for a in node.names)]
                 if isinstance(node, ast.ImportFrom) else [])
        if any(n == "tests.added" or n.startswith("tests.added.") for n in names):
            out.append(f"{rel}:{node.lineno} 导入了 tests/added/ 里的东西：那里的测试只在外层沙箱里跑，别的文件不许导入它")
    return out[:5]


def _new_test_problems(rel: str, tree: ast.Module) -> list[str]:
    """新加的测试文件（tests/added/ 下的）：只查导入——标准库、kernel、guard、tests 之外的不收，相对导入和 `import *` 不收。

    别的不查。这不是因为测试里写什么都安全，而是因为安全不靠这里：这些文件只在外层沙箱里运行
    （kernel_flow 的检查、bin/test --added），沙箱外没有任何东西导入它们。"""
    out: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.ImportFrom) and (node.level or any(a.name == "*" for a in node.names)):
            out.append(f"{rel}:{node.lineno} 相对导入、`import *` 不收：新加的测试只能按全名导入")
            continue
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
        for name in names:
            top = name.split(".")[0]
            if top not in sys.stdlib_module_names and top not in TEST_MAY_IMPORT:
                out.append(f"{rel}:{node.lineno} 导入了 {name}：新加的测试只能导入 Python 标准库、kernel、guard、tests"
                           "（写法见 tests/added/README.md）")
    return out[:10]


def _root_name(node: ast.AST) -> str | None:
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
        node = node.value if not isinstance(node, ast.Call) else node.func
    return node.id if isinstance(node, ast.Name) else None


def _own_params(tree: ast.AST) -> set[int]:
    """可以当“自己”看的名字节点：方法（直接写在 class 里的 def）的第一个参数，在这个方法自己的函数体里、
    且整个方法里没有被重新赋值过。别处叫 self / cls 的变量不算——名字谁都能起。返回这些 Name 节点的 id()。"""
    own: set[int] = set()

    def body_names(fn, name: str):
        """fn 自己这一层里叫 name 的 Name 节点；不进嵌套的 def / lambda / class（那里的同名参数是另一个东西）。"""
        stack = list(fn.body)
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                continue
            if isinstance(node, ast.Name) and node.id == name:
                yield node
            stack.extend(ast.iter_child_nodes(node))

    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef):
            continue
        for fn in cls.body:
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            params = fn.args.posonlyargs + fn.args.args
            if not params:
                continue
            first = params[0].arg
            rebound = any(isinstance(n, ast.Name) and n.id == first and isinstance(n.ctx, (ast.Store, ast.Del))
                          for n in ast.walk(fn)) or any(isinstance(n, (ast.Global, ast.Nonlocal)) and first in n.names
                                                        for n in ast.walk(fn))
            if not rebound:
                own.update(id(n) for n in body_names(fn, first))
    return own


def _root(node: ast.AST) -> ast.AST:
    while isinstance(node, (ast.Attribute, ast.Subscript, ast.Call)):
        node = node.value if not isinstance(node, ast.Call) else node.func
    return node


def _imported_names(tree: ast.AST) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names)
    return names


def _marks(tree: ast.AST) -> dict[tuple[str, str], list[int]]:
    """一份源码里要盯的东西：{(哪一类, 名字): [出现的行号…]}。类别：import、name、attr、assign、use、chain。"""
    out: dict[tuple[str, str], list[int]] = {}
    own, imported = _own_params(tree), _imported_names(tree)

    parents = {id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}

    def mark(kind: str, name: str, node: ast.AST) -> None:
        out.setdefault((kind, name), []).append(getattr(node, "lineno", 0))

    def used_at_once(node: ast.AST) -> bool:
        """node 是不是当场被调用、或者当场再往里取（`x(...)`、`x.y`），而不是被存起来、传出去。"""
        parent = parents.get(id(node))
        return ((isinstance(parent, ast.Call) and parent.func is node)
                or (isinstance(parent, ast.Attribute) and parent.value is node and isinstance(parent.ctx, ast.Load)))

    def mine(node: ast.AST) -> bool:
        return id(_root(node)) in own

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mark("import", alias.name, node)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                mark("import", f"{'.' * node.level}{node.module or ''} 里的 {alias.name}", node)
        # 双下划线：名字、属性、参数名、函数名、字符串里的都算（`__builtins__`、`o.__class__`、'{0.__globals__}'）。
        for text in ((node.id,) if isinstance(node, ast.Name) else (node.attr,) if isinstance(node, ast.Attribute)
                     else (node.arg or "",) if isinstance(node, (ast.arg, ast.keyword))
                     else (node.name,) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                     else (node.value,) if isinstance(node, ast.Constant) and isinstance(node.value, str) else ()):
            if "__" in text:
                mark("dunder", "", node)
        if isinstance(node, ast.ClassDef):
            mark("class", node.name, node)
        # 内置的名字：不管是调用还是只是拿来用（`p = print`），原文件里没出现过的都算新增。
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in _BUILTINS:
            what = parents.get(id(node))
            what = node if not (isinstance(what, ast.Call) and what.func is node) else what
            up = parents.get(id(what))
            # `raise SystemExit`、`raise ValueError(...)` 里的异常类不管（裁定）；别的内置名、别的地方都算。
            if not (isinstance(up, ast.Raise) and up.exc is what and node.id in _EXCEPTIONS):
                mark("builtin", node.id, node)
        for name in _bound_names(node):
            if name in _EXCEPTIONS:
                mark("rebind", name, node)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "type":
            starred = any(isinstance(x, ast.Starred) for x in node.args) or any(kw.arg is None for kw in node.keywords)
            if starred or len(node.args) + len(node.keywords) != 1:  # 展开的参数看不出有几个：按多参数算
                mark("type3", "", node)
        # 导入进来的名字只许当场用：`名字.属性`、`名字(...)`。存起来、放进容器、当参数或默认值、返回、
        # 出现在 lambda、推导式、海象、for 里，都看不出之后拿它做什么，一律不收。
        if isinstance(node, ast.Name) and node.id in imported:
            if not isinstance(node.ctx, ast.Load) or not used_at_once(node):
                mark("loose", node.id, node)
            elif isinstance(parents.get(id(node)), ast.Call):
                mark("use", f"{node.id}(…)", node)
        if isinstance(node, ast.Name) and node.id in DANGEROUS_NAMES:
            mark("name", node.id, node)
        elif isinstance(node, ast.Attribute):
            if isinstance(node.ctx, ast.Load):
                mark("attrname", node.attr, node)
                if isinstance(node.value, ast.Name) and node.value.id in imported and not used_at_once(node):
                    mark("bare", f"{node.value.id}.{node.attr}", node)
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                if not mine(node):
                    mark("assign", "", node)
            elif (node.attr in DANGEROUS_ATTRS or node.attr.startswith(DANGEROUS_ATTR_PREFIXES)
                    or (node.attr.startswith("__") and node.attr.endswith("__"))):
                mark("attr", node.attr, node)
            # 从导入进来的名字上取东西：取什么都记一笔（原来没取过的就是新增）；连着取两层的另记一笔。
            # 这样 `_versions.filelock.replace_text(…)`、`m = _versions.shutil` 都算新增，不靠属性名猜。
            if isinstance(node.value, ast.Name) and node.value.id in imported:
                mark("use", f"{node.value.id}.{node.attr}", node)
            elif (isinstance(node.value, ast.Attribute) and isinstance(node.value.value, ast.Name)
                  and node.value.value.id in imported):
                mark("chain", f"{node.value.value.id}.{node.value.attr}.{node.attr}", node)
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
            # 别的对象的属性里的容器：`模块.表["x"] = …`。本地变量的下标赋值不算。
            if isinstance(node.value, ast.Attribute) and not mine(node):
                mark("assign", "", node)
    return out


_BUILTINS = frozenset(dir(builtins))
# 内置的异常类：从 builtins 里算出来，不手写清单。
_EXCEPTIONS = frozenset(n for n in dir(builtins) if isinstance(getattr(builtins, n), type)
                        and issubclass(getattr(builtins, n), BaseException))

_KIND_TEXT = {
    "import": "新增了导入 {name}",
    "name": "新增了一处 {name}（动态执行、开文件、按名字取属性这一类）",
    "attr": "新增了一处 .{name}（执行命令、动进程、写删改文件、联网、退出进程、内部属性这一类；"
            "内核按名字认，分不清对象是什么）",
    "assign": "新增了一处给别的对象的属性赋值（只许在方法里给自己——方法的第一个参数——的属性赋值）",
    "use": "新增了一处 {name}：从导入进来的模块或类上取了一样原来没取过的东西（经它能够到别的模块）",
    "loose": "新增了一处把导入进来的 {name} 存起来或传出去的写法（赋值、放进容器、当参数或默认值、返回、lambda、"
             "推导式、海象、for）：导入的名字只许当场用，写成 {name}.属性 或 {name}(...)",
    "bare": "新增了一处把 {name} 取下来不当场调用的写法（存起来或传出去之后拿它做什么，形状检查看不见）",
    "attrname": "新增了一个原来文件里没出现过的属性名或方法名 .{name}",
    "dunder": "新增了一处双下划线的名字（名字、属性、参数名、函数名或字符串里的 __ 都算）",
    "class": "新增了一个类 {name}（允许改的 Kernel 文件里不收新的类）",
    "builtin": "新增了一个原来文件里没出现过的内置名字 {name}（调用它或者只是拿来用都算）",
    "rebind": "把内置异常的名字 {name} 绑到了别的东西上（raise 后面的异常名是不查的，所以这些名字不许重新绑定）",
    "type3": "新增了一处多参数的 type(...)（这是在造类）",
    "chain": "新增了一处 {name}：经一个导入的模块再往里取（够到了别的模块）",
}


def _bound_names(node: ast.AST) -> list[str]:
    """这个语法节点绑定（或解除绑定、声明）了哪些名字：赋值、for、with、海象、推导式、del 的目标，参数名，
    def/class 的名字，except … as，import … as，global/nonlocal，match 里的捕获。"""
    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return [node.id]
    if isinstance(node, ast.arg):
        return [node.arg]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return [node.name]
    if isinstance(node, ast.ExceptHandler):
        return [node.name] if node.name else []
    if isinstance(node, ast.alias):
        return [node.asname or node.name.split(".")[0]]
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return list(node.names)
    if isinstance(node, (ast.MatchAs, ast.MatchStar)):
        return [node.name] if node.name else []
    if isinstance(node, ast.MatchMapping):
        return [node.rest] if node.rest else []
    if isinstance(node, getattr(ast, "TypeAlias", ())):  # Python 3.12 才有
        return [node.name.id] if isinstance(node.name, ast.Name) else []
    if isinstance(node, tuple(getattr(ast, x) for x in ("TypeVar", "ParamSpec", "TypeVarTuple") if hasattr(ast, x))):
        return [node.name]
    return []


def _growth(rel: str, before: dict, after: dict) -> list[str]:
    """形状检查：允许改的文件和基线比，不收新的导入、危险名字、给别的对象赋值、新的类、新的属性名、
    双下划线、把导入的名字存起来或传出去。原来就有的可以留，不能变多。

    这是减少明显越界的粗筛，**不是安全边界**：它按写法认，分不清对象是什么，认真要绕总绕得过。
    安全边界是批准人把摘要里的完整差异当任意代码来读（kernel_summary）。"""
    counts = Counter({k: len(v) for k, v in before.items()})
    out = []
    for (kind, name), lines in sorted(after.items()):
        extra = len(lines) - counts[(kind, name)]
        if kind in ("use", "attrname", "builtin") and counts[(kind, name)]:
            continue  # 原来就有的同一样东西，多用几次不算
        if extra > 0:
            out.append(f"{rel}:{lines[-extra]} " + _KIND_TEXT[kind].format(name=name)
                       + "。形状检查不收：允许改的 Kernel 文件只能照原来已有的写法改")
    return out
