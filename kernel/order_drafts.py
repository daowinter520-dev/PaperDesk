"""选活 Run 交出的 Order 草稿：内核怎么读它、把它写成工作项、判它要不要人批准（受保护的内核，ADR-0024）。

这里只有不碰外界的函数；流程在 kernel/picking.py。

草稿能不能派，不在这里判：那是运行版本里 `sia/order.py` 的事，内核在沙箱里运行它、只看退出码
（kernel/picking.py）。这里判的是另一件事——这张单要不要人批准。决定方分诊规则 L 把五类事留给人：
内核变更、放宽上限或权限、凭据、对外发布、删数据。内核按草稿里的文字判，不看草稿怎么说自己；
宁可多拦（多拦只是多让人看一眼），名单只在这一处。
"""

from __future__ import annotations

import json
import re

from kernel import ownership
from kernel.records import brief

MAX_DRAFT_BYTES = 64_000
TITLE_CHARS = 80


def parse(text: str) -> dict | None:
    """草稿的 JSON 对象；读不出或不是对象返回 None。"""
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _s(v) -> str:
    return v.strip() if isinstance(v, str) else ""


def _strs(v) -> list[str]:
    return [x.strip() for x in v if isinstance(x, str) and x.strip()] if isinstance(v, list) else []


def _dicts(v) -> list[dict]:
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def title(order: dict) -> str:
    """工作项的标题：Order 格式里没有标题字段，取"要交什么"的第一行。"""
    for line in _s(order.get("deliverable")).splitlines():
        if line.strip():
            return brief(line, TITLE_CHARS)
    return ""


SOURCE_FIELD, SOURCE = "source", "picking"  # 运行版本 docs/order-format.md 里的来源字段


def stamped(text: str) -> str:
    """把草稿的来源写成"选活"（不管它自己报的是什么）再交给判据；读不成对象的原样交回，让判据去说读不了。"""
    try:
        obj = json.loads(text)
    except ValueError:
        return text
    if not isinstance(obj, dict):
        return text
    return json.dumps({**obj, SOURCE_FIELD: SOURCE}, ensure_ascii=False, indent=1)


def serves(order: dict) -> str:
    """草稿服务的条件编号（运行版本 docs/bootstrap-acceptance.md 里的，如 B2.3）；内核原样透传，不核对。"""
    v = order.get("serves")
    return " ".join(v.split())[:80] if isinstance(v, str) else ""


def body(order: dict, attempt_id: str) -> str:
    """工作项的正文：给人看的几段，加上草稿原文。批准后锁定的就是它，动手方照它做。"""
    parts = ([f"服务条件：{serves(order)}", ""] if serves(order) else []) + [f"（这张工作项由 SIA 的选活 Run {attempt_id} 提出——来源是内核记的，不看草稿自报；内核已对草稿跑过 Order 可派判据。）", "",
             "## 要交什么", _s(order.get("deliverable")), "",
             "## 怎么算做成", *[f"- {x}" for x in _strs(order.get("acceptance"))], "",
             "## 不含", *([f"- {x}" for x in _strs(order.get("out_of_scope"))] or ["（没写）"]), ""]
    line = order.get("line") if isinstance(order.get("line"), dict) else {}
    parts += ["## Line", f"{_s(line.get('name'))}：{_s(line.get('reason'))}", "",
              "## 原话", _s(order.get("raw_request")), ""]
    qa = _dicts(order.get("qa"))
    if qa:
        plain = {"answered": "已答", "inferred": "推断，还没人确认", "pending": "待答"}
        parts += ["## 问答", *[f"- 问：{_s(q.get('question'))} 答：{_s(q.get('answer'))}"
                              f"（{plain.get(q.get('status'), q.get('status'))}）" for q in qa], ""]
    refs = _dicts(order.get("references"))
    if refs:
        parts.append("## 引用的内容（已抄进来）")
        for r in refs:
            parts += [f"### {_s(r.get('ref'))}", _s(r.get("content")), ""]
    deps = _dicts(order.get("depends_on"))
    if deps:
        parts += ["## 依赖", *[f"- {_s(d.get('ref'))}（{'已换上' if d.get('landed') is True else '没换上'}"
                              f"；依据：{_s(d.get('evidence'))}）" for d in deps], ""]
    parts += ["## Order 草稿原文", "```json", json.dumps(order, ensure_ascii=False, indent=1), "```"]
    return "\n".join(parts)


# ---------------------------------------------------------------- 要不要人批准

def _word(*words: str) -> str:
    """英文词：前后不挨着别的英文字母才算（"tag" 不算进 "stage"，挨着中文照样算）。"""
    return "|".join(rf"(?<![A-Za-z]){w}(?![A-Za-z])" for w in words)


# 归内核的目录（名单在 kernel/ownership.py）：写成路径才算，`sia/tests/` 这样的不算。
_KERNEL_PATHS = "|".join(rf"(?<![\w./-]){re.escape(d)}" for d in ownership.KERNEL_DIRS)

SENSITIVE = (
    ("内核", rf"内核|kernel|防砖化|受保护|叫停|总控|版本库|换版本|{_KERNEL_PATHS}|docs/adr/0\d\d\d"),
    ("上限或权限", r"上限|限额|额度|配额|限制|权限|放行|白名单|提权|授权|沙箱|超时|并行数|工位数|"
                  r"limit|quota|budget|permission|allowlist|whitelist|sandbox|timeout|parallel_attempts|"
                  r"per_attempt|total_usd|" + _word("sudo", "chmod")),
    ("凭据", r"凭据|凭证|登录|令牌|密钥|密码|口令|钥匙串|证书|token|secret|credential|password|passwd|keychain|"
             r"oauth|api[ _-]?key|cookie|" + _word("auth", "ssh")),
    ("对外发布", r"发布|推送|对外|上线|部署|上传|外发|发邮件|发消息|远程仓库|push|publish|release|deploy|upload|"
                 r"pull request|webhook|" + _word("pr", "tag", "remote")),
    ("删数据", r"删|清空|清除|清理|销毁|抹掉|移除|delete|remove|purge|wipe|truncate|erase|"
               + _word("rm", "drop")),
)
INFERRED = "有推断出来、还没人确认的回答"


def _texts(v) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [t for x in v.values() for t in _texts(x)]
    if isinstance(v, list):
        return [t for x in v for t in _texts(x)]
    return []


def sensitive_hits(order: dict) -> list[dict]:
    """sensitive 的每一类命中在哪：{"category", "word", "sentence"}（每类取第一处）。攒样本，以后再收窄词表。"""
    from kernel.records import sentence_around
    skip = {"out_of_scope"} | ({"raw_request"} if order.get(SOURCE_FIELD) == SOURCE else set())
    text = "\n".join(t for key, v in order.items() if key not in skip for t in _texts(v))
    out = []
    for kind, pattern in SENSITIVE:
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            out.append({"category": kind, "word": m.group(0), "sentence": sentence_around(text, m.start(), m.end())})
    return out


def sensitive(order: dict) -> list[str]:
    """这张草稿为什么必须由人批准：返回涉及的类别（大白话）；空表表示内核没看出要人批准的理由。

    看草稿里动手方会照着做的每一段文字（原话、问答、要交什么、验收条件、Line、依赖、抄进来的引用）；
    "不含什么"写的是不做的事，不看。来源是选活的（内核写上的，见 stamped），原话是 goal.md 某一条的照抄
    （运行版本的判据核对它确实等于原文），不是要做的事，也不看；来源是 Requester 的照旧连原话一起看。"""
    skip = {"out_of_scope"} | ({"raw_request"} if order.get(SOURCE_FIELD) == SOURCE else set())
    text = "\n".join(t for key, v in order.items() if key not in skip for t in _texts(v))
    kinds = [kind for kind, pattern in SENSITIVE if re.search(pattern, text, re.IGNORECASE)]
    if any(q.get("status") == "inferred" for q in _dicts(order.get("qa"))):
        kinds.append(INFERRED)
    return kinds
