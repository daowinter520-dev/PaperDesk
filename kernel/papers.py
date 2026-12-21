"""固定的论文阅读产线：收集、精读、独立审查、发布 Markdown。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.error import URLError

from kernel import paper_sources as sources, paper_reading, paper_recovery, paper_summary_skill

KIND = "paper"
MAX_RETURNS = 2
TEMPLATE = Path(__file__).with_name("paper_template.md")


def read_json(path: Path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def write_text(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def write_json(path: Path, value):
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def store(home: Path) -> Path:
    return Path(home) / "kernel" / "papers"


def config(home: Path) -> dict:
    value = read_json(Path(home) / "kernel" / "config.json", {}).get("paper", {})
    if not value.get("vault"):
        raise ValueError('请在 kernel/config.json 的 paper.vault 中填写 Obsidian 知识库目录')
    return value


def _host_path(value) -> Path:
    """Accept native paths and Windows paths pasted into a WSL/Lima config."""
    text = str(value or '').strip()
    match = re.match(r'^([A-Za-z]):[\\/](.*)$', text)
    if match and os.name != 'nt':
        return Path('/mnt') / match.group(1).lower() / match.group(2).replace('\\', '/')
    return Path(text).expanduser()


def reading_project(home: Path) -> Path | None:
    """Find the formal Paper Reading project without making it a hard dependency."""
    settings = config(home)
    candidates = []
    configured = settings.get('reading_project') or os.environ.get('SIA_PAPER_READING_PROJECT')
    if configured:
        candidates.append(_host_path(configured))
    candidates.append(Path.home() / 'Documents' / 'ChatGPT' / '论文阅读')
    users = Path('/mnt/c/Users')
    if users.is_dir():
        candidates.extend(p / 'Documents' / 'ChatGPT' / '论文阅读' for p in users.iterdir() if p.is_dir())
    for candidate in candidates:
        candidate = candidate.resolve()
        if (candidate / 'articles').is_dir() and (candidate / 'reports').is_dir():
            return candidate
    return None


def _safe_project_title(value) -> str:
    title = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', ' ', str(value or '未命名论文'))
    title = re.sub(r'\s+', ' ', title).strip(' .')
    return (title or '未命名论文')[:100]


def _project_rel(project: Path, path: Path) -> str:
    return path.resolve().relative_to(project.resolve()).as_posix()


def _copy_project_file(source: Path, target: Path):
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if target.is_symlink() or target.read_bytes() != source.read_bytes():
            raise ValueError(f'《论文阅读》项目文件冲突：{target.name}')
        return
    with target.open('xb') as dst, source.open('rb') as src:
        shutil.copyfileobj(src, dst)


def _publish_project_copy(home: Path, a: dict, note: str, root: Path, name: str) -> str:
    project = reading_project(home)
    if not project or a['paper'].get('mode') == 'ask':
        return ''
    paper = a['paper']
    existing_rel = a.get('project_note')
    if existing_rel:
        existing = (project / existing_rel).resolve()
        if existing.is_file() and project.resolve() in existing.parents:
            return _project_rel(project, existing)
    day = project / 'articles' / datetime.now().astimezone().strftime('%Y-%m-%d')
    day.mkdir(parents=True, exist_ok=True)
    index = max(1, int(paper.get('project_index') or 1))
    used_indices = {
        int(match.group(1))
        for path in day.glob('*.md')
        if (match := re.match(r'^(\d+)-.+\.md$', path.name))
    }
    title = _safe_project_title(paper.get('title'))
    article = day / f'{index:02d}-{title}.md'
    while index in used_indices or article.exists():
        index += 1
        article = day / f'{index:02d}-{title}.md'
    token = f'{index:02d}'
    asset_dir = day / 'assets' / token
    asset_dir.mkdir(parents=True, exist_ok=True)
    if paper.get('figure_policy') == 'crop':
        # A reviewer can replace a rejected crop with a page reference. Keep the
        # provenance ledger, but do not copy an archived file that is no longer
        # referenced by the published note.
        sources_to_copy = [root / key for key in a.get('figure_hashes', {})
                          if (root / key).is_file() and f"]({key})" in note]
    else:
        sources_to_copy = [path for path in (root / 'assets').rglob('*') if path.is_file()] if (root / 'assets').is_dir() else []
    assets_root = root / 'assets'
    for source in sources_to_copy:
        try:
            relative = source.relative_to(assets_root)
        except ValueError:
            relative = Path(source.name)
        _copy_project_file(source, asset_dir / relative)
    project_note = re.sub(r'\]\(assets/([^)]*)\)', rf'](assets/{token}/\1)', note)
    project_note = re.sub(rf'\]\(\.\./assets/{re.escape(name)}/([^)]*)\)', rf'](assets/{token}/\1)', project_note)
    write_text(article, project_note)
    return _project_rel(project, article)


def batch_file(home: Path, name: str) -> Path:
    if not re.fullmatch(r"b-\d{8}-\d{12}", name):
        raise ValueError("批次编号格式不对；使用 sia paper status 查看编号")
    return store(home) / "batches" / (name + ".json")


def new_batch(home: Path, mode: str, title: str, items: list[dict], reread=False) -> dict:
    batch = {"id": datetime.now().astimezone().strftime("b-%Y%m%d-%H%M%S%f"),
             "mode": mode, "title": title, "items": items, "reread": reread}
    write_json(batch_file(home, batch["id"]), batch)
    return batch


def catalog(home: Path) -> dict:
    return read_json(store(home) / "catalog.json", {})


def slug(paper: dict) -> str:
    return hashlib.sha256((paper["id"] + paper.get("version", "") + paper.get("sha256", "")).encode()).hexdigest()[:16]


def duplicate(home: Path, paper: dict) -> dict | None:
    for old in catalog(home).values():
        if (old.get("sha256") == paper.get("sha256") or
                (old["id"] == paper["id"] and old.get("version", "") == paper.get("version", ""))):
            if (Path(config(home)["vault"]).expanduser() / old["note"]).is_file():
                return old
    return None


def select_notes(home: Path, question: str, limit: int) -> list[dict]:
    vault = Path(config(home)["vault"]).expanduser()
    words = re.findall(r"[a-zA-Z0-9_-]+|[\u4e00-\u9fff]{2,}", question.lower())
    scored = []
    for index, item in enumerate(catalog(home).values()):
        note = vault / item["note"]
        if note.is_file():
            text = note.read_text(encoding="utf-8").lower()
            score = sum(text.count(word) for word in words)
            scored.append((score, index, item))
    scored.sort(key=lambda row: row[:2], reverse=True)
    return [row[2] for row in scored[:limit]]


def batch_summary(home: Path, batch: dict) -> str:
    lines = [f"批次 {batch['id']}：{batch['title']}"]
    for item in batch["items"]:
        paper = item.get("paper", {})
        lines.append(f"- [{item.get('status', 'pending')}] {paper.get('title') or item.get('input', '')}"
                     + (f" → {item['note']}" if item.get("note") else "")
                     + (f"；{item['error']}" if item.get("error") else ""))
    return "\n".join(lines)


def _emit_progress(progress, stage, message, **fields):
    if not progress:
        return
    event = {'stage': stage, 'message': str(message)[:600], **fields}
    try:
        progress(event)
    except Exception:
        # Progress is advisory and must never turn a successful paper into a failure.
        pass


def run_batch(home: Path, batch: dict, download_only=False, resume=False, *, desk_instructions=None, network_only=False,
              only_indices=None, progress=None) -> tuple[int, str]:
    settings = config(home)
    k = cfg = adapter = None
    if not download_only:
        if sys.platform not in ("darwin", "linux"):
            return 2, (f"批次 {batch['id']} 已保存。智能体执行需要 macOS 或 Linux；"
                       "当前系统可以使用 --download-only 收集全文和 Zotero 入库。")
        from kernel.supervisor import Kernel
        from kernel.limits import ConfigError
        from kernel.supervisor import Refused
        try:
            k = Kernel(home)
            cfg, adapter = k._config()
            k._lock()
            if resume:
                k._recover()
            else:
                k._preflight(cfg)
        except (ConfigError, Refused) as e:
            return 2, f"批次 {batch['id']} 已保存：{e}"
    zotero = sources.Zotero(settings["zotero"]) if settings.get("zotero") else None
    save = lambda: write_json(batch_file(home, batch["id"]), batch)
    _emit_progress(progress, 'batch_started', f'任务已启动，共 {len(batch["items"])} 篇论文。', total=len(batch['items']))
    try:
        for index, item in enumerate(batch["items"]):
            if only_indices is not None and index not in only_indices:
                continue
            if item.get("status") in ("published", "duplicate"):
                continue
            if network_only and item.get("status") == "failed" and not item.get("network_error"):
                continue  # A scheduled network retry must not restart unrelated model failures.
            if k and k._stop_requested():
                _emit_progress(progress, 'stopped', '任务收到停止请求，已保留当前进度。', index=index, total=len(batch['items']))
                return 3, batch_summary(home, batch) + "\n已叫停，使用 paper resume 续做。"
            title = item.get('paper', {}).get('title') or item.get('input', '')
            _emit_progress(progress, 'item_started', f'开始处理第 {index + 1}/{len(batch["items"])} 篇：{title}',
                           index=index, total=len(batch['items']))
            item.pop("review", None)
            item.pop("error", None)
            item.pop("network_error", None)
            try:
                if batch["mode"] != "ask":
                    directory = store(home) / "sources" / batch["id"] / str(index + 1)
                    paper = item.get("paper", {})
                    if not paper.get("pdf") or not Path(paper["pdf"]).is_file():
                        _emit_progress(progress, 'source_fetch', f'正在获取第 {index + 1}/{len(batch["items"])} 篇论文原文。',
                                       index=index, total=len(batch['items']))
                        downloaded = zotero.download(paper["zotero_key"], directory) if zotero and paper.get("zotero_key") else None
                        if downloaded:
                            paper.update(downloaded)
                            paper["id"] = sources.identity(paper)
                            paper.setdefault("version", "")
                        else:
                            paper = sources.resolve(item["input"], directory, paper)
                        item["paper"] = paper
                        item["status"] = "downloaded"
                        save()
                        _emit_progress(progress, 'source_ready', f'第 {index + 1}/{len(batch["items"])} 篇原文已准备完成。',
                                       index=index, total=len(batch['items']))
                    if zotero:
                        zotero.ingest(paper, batch.get("collection") or settings.get("collection", "SIA Papers"), save)
                        item["status"] = "ingested"
                        save()
                        _emit_progress(progress, 'zotero_ready', f'第 {index + 1}/{len(batch["items"])} 篇已完成 Zotero 入库。',
                                       index=index, total=len(batch['items']))
                    old = duplicate(home, paper) if not batch["reread"] else None
                    if old:
                        item.update(status="duplicate", note=old["note"])
                        save()
                        _emit_progress(progress, 'duplicate', f'第 {index + 1}/{len(batch["items"])} 篇与历史笔记重复，已复用已有结果。',
                                       index=index, total=len(batch['items']))
                        continue
                    paper["slug"] = slug(paper)
                else:
                    paper = item["paper"]
                if download_only:
                    continue
                previous_answers = []
                if item.get("attempt"):
                    a = k._attempt(item["attempt"])
                    if a.get("kind") != KIND or a["paper"].get("batch") != batch["id"] or a["paper"].get("slug") != paper.get("slug"):
                        raise ValueError("精读检查点与本批论文不匹配，已保留现场。")
                    if a["status"] == "running":
                        raise ValueError("已有精读进程正在处理本篇，请勿重复执行。")
                    if a["status"] == "succeeded" and a.get("paper_published"):
                        item.update(status="published", note=a["paper_published"])
                        if a.get("project_note"):
                            item["project_note"] = a["project_note"]
                        if review := latest_review(a):
                            item["review"] = review
                        save()
                        continue
                    if a["status"] in ("stopped", "waiting", "limit_reached"):
                        if a["status"] == "waiting":
                            from kernel import decision, workflow_host
                            dm = (decision.CommandLineDecisionMaker(k.kernel_dir)
                                  if desk_instructions is not None else workflow_host.decision_maker(k))
                            if dm.open_items(a["id"]):
                                item["status"] = "waiting"
                                save()
                                if desk_instructions is not None:
                                    return 3, "等待答复，请在任务对话中查看。"
                                return 3, batch_summary(home, batch) + "\n请先用 sia inbox 回答问题。"
                        a["resumes"] += 1
                    elif resume and not a.get("paper_verified") and paper_recovery.can_resume(a, paper):
                        a["resumes"] += 1
                        k.record.event("paper_step_resumed", a["id"], step=a["calls"][-1]["step"])
                    elif a["status"] != "succeeded" and not a.get("paper_verified"):
                        if desk_instructions is not None:
                            previous_answers = a.get("answers", [])
                        a = None
                else:
                    a = None
                if a is None:
                    task = {**paper, "figure_policy": "crop", "mode": batch["mode"], "batch": batch["id"],
                            "vault": str(Path(settings["vault"]).expanduser().resolve()),
                            "pdftotext": settings.get("pdftotext") or shutil.which("pdftotext") or "pdftotext"}
                    a = k._new_attempt(paper["title"], cfg, paper=task)
                    item["attempt"] = a["id"]
                if desk_instructions is not None:
                    a["desk_instructions"] = desk_instructions
                    if previous_answers:
                        a["answers"] = previous_answers
                item["status"] = "reading"
                paper["project_index"] = index + 1
                a["paper"]["project_index"] = index + 1
                save()
                _emit_progress(progress, 'reading_started', f'正在精读第 {index + 1}/{len(batch["items"])} 篇，并进行证据核验。',
                               index=index, total=len(batch['items']))
                code, report = drive(k, a, cfg, adapter)
                item["status"] = "published" if code == 0 else a["status"]
                item["recovery"] = paper_recovery.summary(a)
                review = latest_review(a)
                if review:
                    item["review"] = review
                if a.get("paper_published"):
                    item["note"] = a["paper_published"]
                    if a.get("project_note"):
                        item["project_note"] = a["project_note"]
                    for field in ("title", "authors", "title_source"):
                        if field in a["paper"]:
                            item["paper"][field] = a["paper"][field]
                if code:
                    item["error"] = a["reason"]
                save()
                if code:
                    _emit_progress(progress, 'item_failed', f'第 {index + 1}/{len(batch["items"])} 篇处理失败：{a["reason"]}',
                                   index=index, total=len(batch['items']))
                else:
                    destination = a.get('project_note') or a.get('paper_published', '')
                    suffix = f'，已保存到《论文阅读》项目：{destination}' if a.get('project_note') else ''
                    _emit_progress(progress, 'item_finished', f'第 {index + 1}/{len(batch["items"])} 篇已完成精读和保存{suffix}。',
                                   index=index, total=len(batch['items']))
                if code == 3:
                    if desk_instructions is not None:
                        return code, a["reason"] + " 请在任务对话中处理后续做。"
                    return code, batch_summary(home, batch) + "\n使用 sia paper resume " + batch["id"] + " 续做。"
            except (OSError, ValueError, URLError) as e:
                item.update(status="failed", error=str(e))
                if isinstance(e, paper_recovery.ReadFailure) and not item.get("attempt"):
                    item["network_error"] = True
                save()
                _emit_progress(progress, 'item_failed', f'第 {index + 1}/{len(batch["items"])} 篇处理失败：{e}',
                               index=index, total=len(batch['items']))
        code = 1 if any(i.get("status") == "failed" for i in batch["items"]) else 0
        if not download_only:
            update_index(home, batch)
        _emit_progress(progress, 'batch_finished', '本轮任务已完成。' if code == 0 else '本轮任务结束，仍有论文未完成。',
                       total=len(batch['items']), code=code)
        return code, batch_summary(home, batch)
    finally:
        if k and hasattr(k, "_lock_file"):
            k._lock_file.close()


def prepare(k, a: dict):
    ws = Path(a["workspace"])
    for name in ("impl", "review", "source"):
        (ws / name).mkdir(parents=True, exist_ok=True)
    paper = a["paper"]
    if paper["mode"] == "ask":
        for entry in paper["sources"]:
            dest = ws / "source" / entry["slug"]
            dest.mkdir()
            shutil.copy2(Path(paper["vault"]) / entry["note"], dest / "note.md")
            for name in ("pages.json", "fulltext.md"):
                shutil.copy2(Path(entry["source_dir"]) / name, dest / name)
            pdf = Path(entry["source_dir"]) / "paper.pdf"
            if pdf.is_file():
                shutil.copy2(pdf, dest / "paper.pdf")
            assets = Path(paper["vault"]) / "assets" / entry["slug"]
            if assets.is_dir():
                shutil.copytree(assets, ws / "source" / "assets" / entry["slug"], dirs_exist_ok=True)
        write_json(ws / "source" / "papers.json", paper["sources"])
    else:
        shutil.copy2(paper["pdf"], ws / "source" / "paper.pdf")
        write_json(ws / "source" / "metadata.json", {key: value for key, value in paper.items()
                                                     if key not in ("vault", "pdftotext", "pdf")})
    a["phase"] = "work"


def extract(k, a: dict, cfg) -> tuple[int, str]:
    """PDF 解析也经总控运行，沿用时长上限和叫停。"""
    from kernel import launcher
    ws = Path(a["workspace"])
    if a["paper"]["mode"] == "ask" or all((ws / "source" / name).is_file() for name in ("pages.json", "fulltext.md")):
        return 0, ""
    inst = k._new_instance(a, launcher.ROLES[0])
    started = time.monotonic()
    left = lambda: float(cfg.limits.per_attempt_seconds) - a["active_seconds"] - (time.monotonic() - started)
    kind, output, code = k._run_process(a, inst, [a["paper"]["pdftotext"], "-layout", "-enc", "UTF-8",
                                               str(ws / "source" / "paper.pdf"), str(ws / "impl" / "fulltext.txt")],
                                       None, min(120, max(1, left())), left, label="paper-extract")
    a["active_seconds"] += time.monotonic() - started
    if kind in ("stopped", "time_limit"):
        k._finish(a, "stopped" if kind == "stopped" else "limit_reached", "PDF 解析已暂停，现场保留。")
        return 3, output
    target = ws / "impl" / "fulltext.txt"
    if code or kind != "finished" or not target.is_file():
        raise ValueError("PDF 解析失败，请安装 Poppler 的 pdftotext，或配置 paper.pdftotext；" + output[-400:])
    pages = target.read_text(encoding="utf-8").split("\f")
    if pages and not pages[-1].strip():
        pages.pop()
    if pages:
        paper_reading.identify_stamp(a["paper"], pages[0])
    if not any(p.strip() for p in pages):
        raise ValueError("PDF 没有可提取的文本；当前版本需要文本型 PDF")
    write_json(ws / "source" / "pages.json", pages)
    write_text(ws / "source" / "fulltext.md", "\n\n".join(f"## Page {i}\n\n{text}" for i, text in enumerate(pages, 1)))
    target.unlink()
    return 0, ""


def next_step(k, a: dict, time_left=lambda: 90) -> dict:
    calls = a.get("calls", [])
    last_call = calls[-1] if calls else {}
    if (last_call.get("outcome") in ("stopped", "time_limit", "quota", "login")
            and last_call.get("session") and last_call.get("state_dir")
            and not last_call.get("handoff_consumed")):
        root = Path(a["workspace"]) / "impl"
        zone = root if last_call["role"] == "implementer" else Path(a["workspace"]) / "review"
        if (zone / ".sia" / "result.json").is_file():
            from kernel import workflow_host
            text = workflow_host._take(zone, "result.json")
            try:
                result = json.loads(text or "null")
            except ValueError:
                result = None
            if (last_call["role"] == "reviewer" and isinstance(result, dict)
                    and result.get("verdict") in ("pass", "fail")):
                last_call["handoff_consumed"] = True
                a["history"].append({"role": "reviewer", "step": "paper-review", "ok": True,
                                     "result": result, "session": last_call["session"],
                                     "state_dir": last_call["state_dir"], "output": "恢复暂停前已写下的审查判定。"})
                return next_step(k, a, time_left)
            if isinstance(result, dict) and result.get("handoff") == "review":
                paper_reading.materialize(k, a, root, time_left)
            if (isinstance(result, dict) and result.get("handoff") == "review"
                    and not validate_artifact(a, root)):
                # The agent handed off before the interruption; review the saved work directly.
                normalize_math(root)
                last_call["handoff_consumed"] = True
                a["history"].append({"role": last_call["role"], "step": last_call.get("step", "paper-read"),
                                     "ok": True, "result": result, "session": last_call["session"],
                                     "state_dir": last_call["state_dir"], "output": "恢复暂停前已写下的交审请求。"})
                return {"kernel": {"op": "review_copy", "step": "paper-review-copy"}}
        return {"next": {"role": last_call["role"], "step": last_call.get("step", "paper-read"),
                         "prompt": ("资源暂停已解除，请复用同一会话中已读的原文和已有证据，"
                                    "下一步优先批量写出 note.md 和 evidence.json 并按原协议交审。"
                                    "证据覆盖主方法和核心实验即可；无法确认的细节省略或标注。"
                                    "必要的补查合并到一次工具调用，不再逐条反复检索全文。"),
                         "_resume": {"session": last_call["session"], "state_dir": last_call["state_dir"]}}}
    # Failed transport calls stay in the ledger but never count as review rounds or handoffs.
    history = [h for h in a["history"] if "question" not in h and not h.get("interruption")]
    task = a["paper"]
    protocol = ('完成后写 .sia/result.json：{"handoff":"review"}。只写 note.md、evidence.json 和 assets/。'
                'evidence.json 是非空数组，每项 {"claim":"中文结论", "page":1, "quote":"原文连续短句"}；'
                '页码以 fulltext.md 的 Page 为准，quote 必须能在对应页找到，不使用省略号拼接。')
    protocol += paper_reading.GUIDE
    if task.get("title_source") in ("filename", "url"):
        protocol += ('在 result.json 中另加 "metadata":{"title":"PDF 首页的正式题名", "authors":["作者"]}。')
    if task["mode"] == "ask":
        protocol += ('每项证据另加 "paper":"对应论文 slug"。引用只用 ../source/papers.json 中的论文。'
                     'note.md 中使用 [论文标题](../papers/<slug>.md) 链接，并注明页码。')
    prompt = paper_summary_skill.single_paper_prompt(
        TEMPLATE.read_text(encoding="utf-8"), task["title"], ask=task["mode"] == "ask")
    prompt += ("关键数字、公式和结论附页码/图表号，区分作者主张、实验支持和你的推断。"
               "无法确认的信息明确标注。"
               "同类检索合并执行，证据优先覆盖主方法和核心实验，不必穷尽所有细节；"
               "及时写出候选笔记交审。禁止将整页论文作为插图。\n" + protocol)

    def call(role, step, text, cont=False):
        interrupted = a["history"] and a["history"][-1].get("interruption")
        if interrupted and role == "implementer":
            text += "\n上次调用中断。先检查现有 note.md、evidence.json 和 assets，复用有效进度，只补未完成的部分，重新交审。"
            cont = bool(a["history"][-1].get("session"))
        return {"next": {"role": role, "step": step, "prompt": text, "continue": cont}}

    def done(ok, text):
        return {"done": {"ok": ok, "summary": text}}

    if not history:
        return call("implementer", "paper-read", prompt)
    last = history[-1]
    if not last.get("ok"):
        return done(False, last.get("output", "论文处理没有完成"))
    if last.get("kernel") == "review_copy":
        if a["history"][-1].get("interruption"):
            from kernel import workflow_host
            ws = Path(a["workspace"])
            digest = last["data"]["digest"]
            if workflow_host.impl_digest(a, ws / "impl") != digest:
                return done(False, "待审笔记与检查点不一致，已停止恢复。")
            copy = ws / "review" / workflow_host.REVIEW_COPY_DIR
            if copy.is_symlink() or not copy.is_dir() or workflow_host.impl_digest(a, copy) != digest:
                return {"kernel": {"op": "review_copy", "step": "paper-review-copy"}}
        return call("reviewer", "paper-review",
                    "你是独立的论文把关方。审查 copy/note.md、copy/evidence.json，原始材料在 ../source/。"
                    "请对照全文核对方法、公式、关键数字与实验设定、结论边界及引用，逐图核对图号和裁切范围，含无关正文、截断或整页截图必须退回，无法分离则仅留页码。不修改笔记。"
                    '分级规则：事实、数字、公式、核心证据缺失或错引、结论越界、图片错误均为 blocker，须 fail 并逐条写入 blocking_issues。'
                    '仅措辞、排版等不改变含义的建议属于 minor，核实实质内容无误后明确 pass，建议写入 suggestions，不要求返工。'
                    '无问题为 clear 并 pass。三组列表无内容时填 []。不能确认核心事实时不得通过。'
                    '任务：' + task["title"] + '\n结束时写 .sia/result.json：'
                    '{"verdict":"pass" 或 "fail", "report":"具体核验结果与修改意见", '
                    '"severity":"clear/minor/blocker 三选一", "blocking_issues":[], "suggestions":[], '
                    '"bad_figures":["页码:图号"], "figures_only":false}。'
                    '有错误图片必须 fail，按文件名 fig2-p4 填 ["4:2"]，无需修图。仅图片问题且内容已通过才填 figures_only=true。')
    result = last.get("result") or {}
    if last.get("role") == "reviewer":
        grade = paper_reading.review_grade(result)
        if grade["grade"] != "blocker":
            return done(True, "论文笔记已通过独立核验。" + ("另有非阻断建议。" if grade["grade"] == "minor" else ""))
        result = result if isinstance(result, dict) else {}
        bad = paper_reading.flagged(a, result)
        if bad:
            a.setdefault("figure_fallbacks", {}).update(dict.fromkeys(bad, True))
            if result.get("figures_only") is True and not a.get("figure_recheck"):
                root = Path(a["workspace"]) / "impl"
                paper_reading.materialize(k, a, root, time_left)
                if not validate_artifact(a, root):
                    a["figure_recheck"] = True
                    last["image_recheck"] = True
                    return {"kernel": {"op": "review_copy", "step": "paper-review-copy"}}
        failures = sum(h.get("role") == "reviewer" and not h.get("image_recheck") for h in history)
        if failures > MAX_RETURNS + a.get("manual_review_rounds", 0):
            return done(False, "笔记审查仍未通过，已到修改次数上限。")
        return call("implementer", "paper-fix", "请按把关意见修改后重新交审：\n"
                    + str(result.get("report") or grade["detail"]) + "\n"
                    + ("阻断项：" + str(result["blocking_issues"]) + "\n" if result.get("blocking_issues") else "")
                    + ("不合格插图由系统转为原文页码，不要手动改图。" if bad else "") + protocol, True)
    if result.get("handoff") == "review":
        metadata = result.get("metadata") or {}
        if task.get("title_source") in ("filename", "url") and isinstance(metadata, dict):
            if isinstance(metadata.get("title"), str) and metadata["title"].strip():
                task["title"] = metadata["title"].strip()
                task["title_source"] = "paper"
                task["metadata_corrected"] = True
            if isinstance(metadata.get("authors"), list) and all(isinstance(n, str) for n in metadata["authors"]):
                task["authors"] = metadata["authors"]
        paper_reading.materialize(k, a, Path(a["workspace"]) / "impl", time_left)
        error = validate_artifact(a, Path(a["workspace"]) / "impl")
        if error:
            retries = sum(h.get("step") == "paper-evidence-fix" for h in history)
            if retries >= MAX_RETURNS:
                return done(False, error)
            return call("implementer", "paper-evidence-fix", "证据检查未通过：" + error + "\n" + protocol, True)
        normalize_math(Path(a["workspace"]) / "impl")
        return {"kernel": {"op": "review_copy", "step": "paper-review-copy"}}
    if result.get("give_up"):
        return done(False, str(result["give_up"]))
    if last.get("step") == "paper-result-fix":
        return done(False, "动手方没有按协议交审。")
    return call("implementer", "paper-result-fix", protocol, True)


def normalize_math(root: Path):
    """Obsidian uses dollar delimiters; normalize before the review snapshot is taken."""
    path = root / "note.md"
    text = path.read_text(encoding="utf-8")
    normalized = obsidian_math(text)
    if normalized != text:
        write_text(path, normalized)


def obsidian_math(text: str) -> str:
    sections = re.split(r"(```.*?```|`[^`\n]*`)", text, flags=re.S)
    for i in range(0, len(sections), 2):
        sections[i] = sections[i].replace(r"\[", "$$").replace(r"\]", "$$").replace(r"\(", "$").replace(r"\)", "$")
    return "".join(sections)


def validate_artifact(a: dict, root: Path) -> str:
    try:
        note = root / "note.md"
        if not note.is_file() or not note.read_text(encoding="utf-8").strip():
            return "缺少 note.md"
        evidence = read_json(root / "evidence.json", [])
        if not isinstance(evidence, list) or not evidence:
            return "evidence.json 需要至少一条原文证据"
        source = Path(a["workspace"]) / "source"
        allowed = {p["slug"] for p in a["paper"].get("sources", [])}
        for entry in evidence:
            if not isinstance(entry, dict) or not entry.get("claim") or not entry.get("quote"):
                return "每条证据需要 claim、page、quote"
            directory = source
            if a["paper"]["mode"] == "ask":
                if entry.get("paper") not in allowed:
                    return "证据引用了本次材料之外的论文"
                directory /= entry["paper"]
            pages = read_json(directory / "pages.json", [])
            page = entry.get("page")
            if type(page) is not int or not 1 <= page <= len(pages):
                return "证据页码超出全文范围"
            clean = lambda text: re.sub(r"\s+", "", text)
            if (not isinstance(entry["quote"], str) or not clean(entry["quote"])
                    or clean(entry["quote"]) not in clean(pages[page - 1])):
                return f"第 {page} 页找不到引用的原文"
        for path in root.rglob("*"):
            if path.is_symlink():
                return "笔记与图片应是普通文件"
        text = note.read_text(encoding="utf-8")
        if a["paper"].get("figure_policy") == "crop":
            return paper_reading.check_images(a, root, text)
        for target in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", text):
            rel = Path(target)
            if rel.is_absolute() or ".." in rel.parts or not target.startswith("assets/") or not (root / rel).is_file():
                return f"图片应保存为 assets/ 中的本地文件：{target}"
        return ""
    except (OSError, ValueError, TypeError) as e:
        return "笔记或证据文件无法读取：" + str(e)


def latest_review(a):
    # A previous copy's pass (or an interrupted reviewer's result file) is not a verdict.
    for h in reversed(a.get("history", [])):
        if h.get("kernel") == "review_copy" or h.get("role") == "implementer":
            break
        if h.get("role") == "reviewer" and h.get("step") == "paper-review":
            if h.get("ok") and not h.get("interruption") and "question" not in h:
                return paper_reading.review_grade(h.get("result"))
            break
    return None


def done_gate(k, a: dict, root: Path | None = None) -> str:
    from kernel import workflow_host
    root = root or Path(a["workspace"]) / "impl"
    copies = [i for i, h in enumerate(a["history"]) if h.get("kernel") == "review_copy" and h.get("ok")]
    if not copies:
        return "论文笔记尚未交独立把关方核验"
    last = copies[-1]
    seen = a["history"][last]["data"]
    if seen.get("digest") != workflow_host.impl_digest(a, root):
        return "笔记在审查后发生变化，需要重新审查"
    review = latest_review(a)
    if not review or review["grade"] == "blocker":
        return "论文把关方尚未判定通过"
    return validate_artifact(a, root)


def drive(k, a: dict, cfg, adapter) -> tuple[int, str]:
    try:
        code, text = extract(k, a, cfg)
        if code:
            return code, text
        if a["status"] != "succeeded" and not a.get("paper_verified"):
            # Persist extraction before starting a billable step.
            k._save(a)
            code, text = k._drive(a, cfg, adapter)
            if code:
                return code, text
        error = done_gate(k, a)
        if error:
            raise ValueError(error)
        a["paper_verified"] = True
        k._save(a)
        publish(k.home, a)
        k._finish(a, "succeeded", "已保存论文阅读成果：" + a["paper_published"])
        return 0, a["reason"]
    except (OSError, ValueError) as e:
        k._finish(a, "failed", str(e))
        return 1, str(e)


def publish(home: Path, a: dict):
    paper = a["paper"]
    ws = Path(a["workspace"])
    root = ws / "impl"
    vault = Path(paper["vault"])
    name = paper["slug"]
    folder = "topics" if paper["mode"] == "ask" else "papers"
    rel = f"{folder}/{name}.md"
    settings = config(home)
    if paper.get("metadata_corrected") and paper.get("zotero_key") and settings.get("zotero"):
        sources.Zotero(settings["zotero"]).update_metadata(paper)
    assets = root / "assets"
    note = obsidian_math((root / "note.md").read_text(encoding="utf-8"))
    if paper.get("figure_policy") == "crop":
        if error := paper_reading.check_images(a, root, note):
            raise ValueError(error)
        for key in a.get("figure_hashes", {}):
            if f"]({key})" in note:
                target = vault / "assets" / name / Path(key).name
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    with target.open('xb') as f:
                        f.write((root / key).read_bytes())
                if target.is_symlink() or target.read_bytes() != (root/key).read_bytes():
                    raise ValueError("同名图片内容不同，已保留原件")
    elif assets.is_dir():
        shutil.copytree(assets, vault / "assets" / name, dirs_exist_ok=True)
    note = paper_reading.decorate(note, paper, ws / "source" / "paper.pdf")
    project_note = note
    note = re.sub(r"(!\[[^\]]*\]\()assets/", r"\g<1>../assets/" + name + "/", note)
    metadata = {"title": paper["title"], "year": paper.get("year", ""),
                "doi": paper.get("doi", ""), "arxiv": paper.get("arxiv", ""),
                "version": paper.get("version", ""), "zotero_key": paper.get("zotero_key", ""), "tags": ["paper-reading"]}
    header = "---\n" + "\n".join(f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in metadata.items()) + "\n---\n\n"
    write_text(vault / rel, header + note)
    a["paper_published"] = rel
    if paper["mode"] != "ask":
        project_path = _publish_project_copy(home, a, project_note, root, name)
        if project_path:
            a["project_note"] = project_path
    if paper["mode"] != "ask":
        entries = catalog(home)
        entries[name] = {key: paper.get(key, "") for key in
                         ("id", "slug", "title", "authors", "year", "doi", "arxiv", "version", "sha256", "url", "pdf_url", "source_arxiv", "zotero_key")}
        entries[name].update(note=rel, project_note=a.get("project_note", ""), batch=paper["batch"],
                             source_dir=str(ws / "source"), published_at=time.time())
        write_json(store(home) / "catalog.json", entries)


def update_index(home: Path, batch: dict):
    vault = Path(config(home)["vault"]).expanduser()
    entries = catalog(home)
    summary = [f"# {batch['title']}", ""]
    for item in batch["items"]:
        title = item.get("paper", {}).get("title") or item.get("input", "")
        if item.get("status") == "published":
            summary.append(f"- [{title}](../{item['note']})")
        else:
            summary.append(f"- {title}：{item.get('status', 'pending')} {item.get('error', '')}")
    write_text(vault / "topics" / (batch["id"] + ".md"), "\n".join(summary) + "\n")
    lines = ["# 论文阅读索引", ""]
    for paper in entries.values():
        lines.append(f"- [{paper['title']}]({paper['note']}) · {paper.get('year', '')} {paper.get('version', '')}")
    lines += ["", "## 主题分析", ""]
    for path in sorted((vault / "topics").glob("*.md")):
        lines.append(f"- [{path.stem}](topics/{path.name})")
    write_text(vault / "index.md", "\n".join(lines) + "\n")
