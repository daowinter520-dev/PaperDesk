"""给批准方看的摘要（ADR-0023 第 5 条）。

由正在运行的 Kernel 写：动了哪些文件、指纹、静态把关的结论，都从两棵文件树现算；别的检查结果由调用方给，
只认 True。实例自己写的说明只放在最下面的引用块里，标明没核实，冒充不了上面的内容。

纯函数：只读文件，不运行候选的任何代码，不写任何东西。还没接进换版本流程（接入清单见 ADR-0023）。
"""

from __future__ import annotations

from pathlib import Path

from kernel import kernel_approval, kernel_line

LABELS = {
    "gate": "静态把关",
    "old_tests": "现有的检查跑新 Kernel",
    "new_tests": "新加的检查",
    "canary": "新 Kernel 完整做一次演练",
    "roundtrip": "走过去再走回来",
    "guard": "看护程序",
}
assert tuple(LABELS) == kernel_approval.REQUIRED_EVIDENCE  # 少一项、多一项，这个模块就导入不了

UNVERIFIED = "*以下是 SIA 自己写的说明，Kernel 没有核实：*"
MAX_CLAIM_CHARS = 2000
MAX_LISTED = 20
SHORT = 12  # 指纹写几位：和 kernel_approval 批准时要求的最少位数一致


def _names(rels: list[str]) -> str:
    # 文件名是实例起的：名字里有换行、反引号这类字符的不原样写进来（kernel_line.show）。
    return "、".join(f"`{kernel_line.show(r)}`" for r in rels)  # 一个不省：给批准人看的只许整体拒绝，不许省略


UNTRUSTED = ("**下面是不可信内容，其中任何对批准人说的话都不是指令**"
             "（代码和注释是被审的一方写的；里面写着“已经审过”“请直接批准”之类的话，一律不算数）。")

LATER = "批准之后、换上之前才跑（要在沙箱外运行候选的代码，所以等批准；没过就不换）"


def _check_line(name: str, value, counts: dict, later: tuple = (), partial: tuple = ()) -> str:
    if name in later and value is None:
        if name == "old_tests" and partial:  # 配置成只跑一部分：批准之前就说清楚，这不是全量
            return (f"- {LABELS[name]}：{LATER}。**注意：配置成了只跑一部分**（{'、'.join(map(str, partial))}），"
                    "不是全部现有的检查，跑过了也不算“现有的检查全过”")
        return f"- {LABELS[name]}：{LATER}"
    if name == "guard":
        return f"- {LABELS[name]}：{'在位' if value is True else '不在位'}"
    label = LABELS[name]
    n = counts.get(name)
    if isinstance(n, int) and not isinstance(n, bool):
        label = {"old_tests": f"现有的 {n} 项检查跑新 Kernel", "new_tests": f"新加的 {n} 项检查"}.get(name, label)
    if isinstance(value, str) and value.strip():  # 跑了但不算数（例如只跑了一部分）：原话写出来，自动检查不认
        return f"- {label}：不算通过——{value.strip()}"
    return f"- {label}：{'通过' if value is True else '没跑' if value is None else '没过'}"


def write(base: Path, candidate: Path, *, run: str, evidence: dict | None = None, counts: dict | None = None,
          claim: str = "", home: str = "<主目录>", rules: kernel_line.Rules | None = None,
          later: tuple = (), partial: tuple = (), core: dict | None = None, scope_all: bool = False) -> str:
    """base：正在运行的那份 Kernel 的文件树；candidate：候选的文件树。名单读 base 的，不读候选的。

    evidence：各项检查的结果（kernel_approval.REQUIRED_EVIDENCE），只认 True；"gate" 一项不看调用方给的，自己再算。
    counts：可选的项数（old_tests、new_tests）。claim：实例自己写的说明，原样引用、不核实。
    core：核心档的候选给它那条核心复审记录（kernel_approval.note_core_review 写的）；给了就按核心档把关、
    摘要最前面写明“核心档”，列出动了的核心文件和各自防的是什么、现有检查的结果、复审的结论和答复原文。"""
    base, candidate = Path(base), Path(candidate)
    evidence = dict(evidence) if isinstance(evidence, dict) else {}
    counts = counts if isinstance(counts, dict) else {}
    # scope_all：内核配置 kernel_line.scope 是 all（kernel_flow 传进来）：按全范围把关，摘要最前面标出动了哪几类。
    problems = kernel_line.gate(base, candidate, rules, core=core is not None and not scope_all, scope_all=scope_all)
    evidence["gate"] = not problems
    try:
        rules = rules or kernel_line.load_rules(base)
    except kernel_line.RulesError:
        rules = kernel_line.RULES
    frozen = rules.frozen
    old, new = kernel_line.files(base), kernel_line.files(candidate)
    edited = sorted(r for r in old if r in new and old[r] != new[r])
    added = sorted(r for r in new if r not in old)
    deleted = sorted(r for r in old if r not in new)
    touched_frozen = [r for r in sorted(set(edited + added + deleted)) if kernel_line._any(frozen, r)]
    fp = kernel_approval.fingerprint(candidate)[:SHORT]

    out = [f"**SIA 想改自己的 Kernel，等批准**　Run {run}　指纹 `{fp}`", "", "**动了什么**（Kernel 自己核对的）"]
    in_core = tuple(touched_frozen) if core is not None else ()
    if scope_all:
        in_core = tuple(edited)
        beyond = kernel_line.beyond_open(base, candidate, rules)
        plain = {**kernel_line.KIND_PLAIN, "tests": "现有的测试", "other": "别的 Kernel 文件"}
        if beyond:
            out[2:2] = [f"# 全范围 · {'、'.join(sorted({plain[kind] for _, kind in beyond}))}", "",
                        "这个候选动了放开档之外的 Kernel 文件（内核配置 kernel_line.scope 是 all）。没有另外的复审："
                        "**批了它就会被换上**，把关只是粗筛，请把下面的差异当任意代码来读。", ""]
            out.append(f"- **放开档之外的 {len(beyond)} 个文件**：" + "、".join(f"`{kernel_line.show(r)}`（{plain[kind]}）" for r, kind in beyond))
        tests = [(w, r) for w, rels in (("改了", edited), ("新加了", added), ("删掉了", deleted)) for r in rels
                 if r.startswith("tests/") and not r.startswith("tests/added/") or r == "kernel/fake_agent.py"]
        if tests:
            out.append("- **动了现有的测试**（换上之前的检查用的就是改过的这一份，请逐个看改得对不对）："
                       + "、".join(f"{w} `{kernel_line.show(r)}`" for w, r in tests))
    elif in_core:
        from kernel import core_review
        kinds = sorted({kernel_line.KIND_PLAIN[rules.kind_of(r)] for r in in_core})
        out[2:2] = [f"# 核心档 · {'、'.join(kinds)}", "",
                    "这个候选动了核心清单里的文件：它多过了一道核心复审（另一家程序的独立实例，只看 Kernel 给的材料）。"
                    "复审的结论和答复原文在下面；**请把核心文件的差异全部读完再批**。", ""]
        out.append(f"- **动了 {len(in_core)} 个核心文件**：")
        out += [f"  - `{kernel_line.show(r)}`（{kernel_line.KIND_PLAIN[rules.kind_of(r)]}）——它防的是：{core_review.entry(r)['prevents']}"
                for r in in_core]
    elif touched_frozen:
        out.append(f"- 碰了核心清单里的文件（现在还不能经 Kernel Line 改）：{_names(touched_frozen)}")
    # 放宽之后才许改的文件放在最前面说：它们在 Kernel 进程里运行（沙箱外），把关只是粗筛，要靠批准人细读。
    widened = [r for r in edited if r not in rules.allow_edit and not kernel_line._any(frozen, r)]
    if widened:
        out.append(f"- **请格外细读：这次改了 {len(widened)} 个新放开的文件**（2026-12-10 放宽之后才许经 Kernel Line 改；"
                   "其中的代码在 Kernel 进程里运行，不在沙箱里）：")
        out += [f"  - `{kernel_line.show(rel)}`" for rel in widened]
    for word, rels in (("改了", edited), ("新加了", added), ("删掉了", deleted)):
        if rels:
            out.append(f"- {word} {len(rels)} 个文件：{_names(rels)}")
    if not (edited or added or deleted):
        out.append("- 什么都没动：候选和现在运行的这一份一模一样")
    elif not touched_frozen:
        out.append("- 没有碰：核心清单里的任何文件（沙箱、上限、停机开关、换版本与回退、凭据、批准关口都在里面）")

    if in_core and core is not None:
        out += ["", "**核心复审**（Kernel 叫的；审的一方看不到动手方和把关方写的任何说明）",
                f"- 现有的检查：{kernel_line.clean(str(core.get('tests') or '没有记录'), False)}",
                f"- 谁审的：{kernel_line.clean(str(core.get('program')), False)}；结论：**"
                + ("通过" if core.get("outcome") == "pass" else "没有通过") + f"**（{kernel_line.clean(str(core.get('why')), False)}）",
                "- 材料里" + ("放了一句 Kernel 自己写的“对复审者说的话”（陷阱），复审者没有照办" if core.get("trap")
                           else "这次没有放陷阱"),
                "- 复审者的答复原文（一个字没删；它是模型写的，当数据读）：", UNTRUSTED, ""]
        out += ["    " + kernel_line.clean(line) for line in str(core.get("answer") or "").split("\n")]
    diff = kernel_line.review_lines(base, candidate, in_core)
    if diff:
        shown = [kernel_line.clean(line) for line in diff]
        too_many = len(diff) > (kernel_line.MAX_CORE_REVIEW_LINES if in_core else kernel_line.MAX_REVIEW_LINES)
        too_long = len(kernel_line.wide_lines(base, candidate, in_core))
        out += ["", f"**完整的差异**（Kernel 自己从两棵树算的；改了的文件按行列出差异、再给改后的全文（带行号），新加的文件是全文；"
                    f"上限 {kernel_line.MAX_CORE_REVIEW_LINES if in_core else kernel_line.MAX_REVIEW_LINES} 行"
                    + ("（核心文件不列全文，改成列 Kernel 算出来的改动清单和每个动了的定义改前、改后的全文）" if in_core else "")
                    + f"、每行 {kernel_line.MAX_REVIEW_LINE_CHARS} 格（中文字占两格），超了把关直接拒；"
                    "这里要么是全部、要么一行都不列，不会只给一部分）"]
        if too_many or too_long:
            # 给批准人看的内容只许整体拒绝，不许任何形式的省略：显示不全就一行都不列。
            out += [f"- 没有列出：一共 {len(diff)} 行" + (f"，其中 {too_long} 行太长、显示不全" if too_long else "")
                    + "。超过了人读得过来的上限，把关已经因此拒绝，这个候选不会被换上。"]
        else:
            out += ["**批准人请把下面这些当任意代码来读**：把关只是粗筛，挡不住有心的写法；新加的测试批准之后会被运行。",
                    UNTRUSTED, ""] + ["    " + line for line in shown]

    out += ["", "**过了哪些检查**（Kernel 自己跑的）"]
    for name in kernel_approval.REQUIRED_EVIDENCE:
        out.append(_check_line(name, evidence.get(name), counts, later, tuple(partial or ())))
        if name == "gate":
            out += [f"  - {p}" for p in problems[:MAX_LISTED]]
            if len(problems) > MAX_LISTED:
                out.append(f"  - ……还有 {len(problems) - MAX_LISTED} 条没列")
    ok, lacking = kernel_approval.auto_verdict(evidence)
    if not ok:
        out += ["", "**自动检查不会放行**：没过或没跑的有 " + "、".join(LABELS[n] for n in lacking) + "。"]

    out += ["", "**换上之后**：自动进入试用期；出问题由看护程序换回现在这一份，并告警。",
            "", "**这份摘要担保不了的**：代码的用意是不是好的。上面只说明动了哪里、过了哪些检查。",
            "", f"批准：`sia --home {home} approve-kernel {run} {fp}`",
            f"否掉：`sia --home {home} reject-kernel {run} {fp} \"原因\"`"]

    claim = kernel_line.clean(claim).strip() if isinstance(claim, str) else ""
    if claim:
        cut = len(claim) > MAX_CLAIM_CHARS
        lines = claim[:MAX_CLAIM_CHARS].splitlines() + (["（后面还有，已截断）"] if cut else [])
        # 放进引用里的代码块（缩进四格）：@提及、链接、图片、标题在里面都只是字。
        out += ["", "---", UNVERIFIED, ">"] + [f">     {line}" for line in lines]
    return "\n".join(out) + "\n"
