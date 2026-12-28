"""边界的源码扫描（受保护的内核，ADR-0013；任务单 #26）。

只解析源码、不运行。两处共用这一份：
- tests/test_boundaries.py 拿它检查仓库里的内核和可改部分；
- 替换之前，内核拿它检查候选版本（kernel/candidate_checks.py）。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

from kernel import ownership


def sources(root: Path, skip: tuple[Path, ...] = ()) -> list[Path]:
    return sorted(p for p in Path(root).rglob("*.py")
                  if not any(s == p or s in p.parents for s in skip)
                  and not any(ownership.is_noise(part) for part in p.relative_to(root).parts))


def parse(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def imported(tree: ast.AST):
    """文件里每一处绝对导入：（顶层包名，行号）。包内的相对导入不算。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name.split(".")[0], node.lineno
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module.split(".")[0], node.lineno


def where(path: Path, line: int, base: Path) -> str:
    return f"{path.relative_to(base)}:{line}"


def imports_of(root: Path, banned: set[str], base: Path, skip: tuple[Path, ...] = ()) -> list[str]:
    return [f"{where(p, line, base)} 导入了 {name}"
            for p in sources(root, skip) for name, line in imported(parse(p)) if name in banned]


def non_stdlib_imports(root: Path, own: set[str], base: Path, skip: tuple[Path, ...] = ()) -> list[str]:
    allowed = set(sys.stdlib_module_names) | own
    return [f"{where(p, line, base)} 导入了 {name}"
            for p in sources(root, skip) for name, line in imported(parse(p)) if name not in allowed]


def modifiable_problems(tree: Path) -> list[str]:
    """SIA 可改部分违反的边界规矩，大白话。tree 是版本的文件树（或仓库根目录）：扫描其中
    所有不归内核的 .py（ADR-0014：名单之外都归可改部分），不只是 sia/。"""
    tree = Path(tree)
    kernel = tuple(tree / d.rstrip("/") for d in ownership.KERNEL_DIRS)
    # 可改部分自己的顶层模块和包（例如 sia、以后可能有的 tools），互相导入不算第三方。
    own = {p.stem if p.suffix == ".py" else p.name for p in tree.iterdir()
           if p not in kernel and (p.suffix == ".py" or (p.is_dir() and any(p.rglob("*.py"))))}
    out = []
    try:
        out += [f"{f}：可改部分不能导入内核模块，需要内核做的事经编排协议的 JSON 提出"
                for f in imports_of(tree, {"kernel"}, tree, skip=kernel)]
        out += [f"{f}：可改部分只用 Python 标准库，确实需要第三方包时先向决定方提出"
                for f in non_stdlib_imports(tree, own | {"kernel"}, tree, skip=kernel)]
    except (SyntaxError, UnicodeDecodeError, ValueError) as e:
        out.append(f"有源码读不懂（{e.__class__.__name__}：{e}）")
    return out
