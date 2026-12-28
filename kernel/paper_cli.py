"""论文命令行；收集和查看状态不依赖 macOS/Linux 智能体运行时。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from urllib.error import URLError

from kernel import paper_sources, papers


def positive(text):
    n = int(text)
    if n < 1:
        raise argparse.ArgumentTypeError("数量需要大于 0")
    return n


def parser():
    root = argparse.ArgumentParser(prog="sia", description="论文收集、精读与知识库问答")
    root.add_argument("--home", default=os.environ.get("SIA_HOME"), required="SIA_HOME" not in os.environ)
    outer = root.add_subparsers(dest="cmd", required=True)
    paper = outer.add_parser("paper", help="论文阅读产线")
    commands = paper.add_subparsers(dest="action", required=True)
    init = commands.add_parser("init", help="设置 Obsidian Vault 和可选的 Zotero 连接")
    init.add_argument("--vault", required=True)
    init.add_argument("--pdftotext", help="Poppler 的 pdftotext 可执行文件路径")
    init.add_argument("--zotero-user", help="Zotero 个人文库 user ID")
    init.add_argument("--zotero-key-file", help="存放 Zotero API key 的文件")
    init.add_argument("--zotero-url", help="默认 https://api.zotero.org")
    init.add_argument("--collection", help="默认入库分类（默认 SIA Papers）")
    for name, help_text in (("collect", "从 arXiv 检索、下载并精读"), ("read", "精读链接、PDF 或 Zotero 分类")):
        cmd = commands.add_parser(name, help=help_text)
        if name == "collect":
            cmd.add_argument("query", help="研究主题或 arXiv 查询表达式（英文检索词更合适）")
            cmd.add_argument("--limit", type=positive, default=5)
        else:
            cmd.add_argument("inputs", nargs="*", help="PDF 路径、论文 URL、DOI 或 arXiv ID")
        cmd.add_argument("--collection", help="无输入时读取的 Zotero 分类；有输入时为入库分类")
        cmd.add_argument("--reread", action="store_true", help="重新阅读已保存笔记的论文")
        cmd.add_argument("--download-only", action="store_true", help="仅获取全文和 Zotero 入库，之后用 resume 精读")
    ask = commands.add_parser("ask", help="基于知识库笔记和对应全文回答问题")
    ask.add_argument("question")
    ask.add_argument("--limit", type=positive, default=8, help="本次最多读取的相关论文数（默认 8）")
    resume = commands.add_parser("resume", help="续做一个批次；失败的论文也可以重新尝试")
    resume.add_argument("batch")
    resume.add_argument("--download-only", action="store_true")
    status = commands.add_parser("status", help="查看全部批次或指定批次")
    status.add_argument("batch", nargs="?")
    return root


def execute(args) -> tuple[int, str]:
    home = Path(args.home).expanduser().resolve()
    if args.action == "init":
        path = home / "kernel" / "config.json"
        raw = papers.read_json(path, {})
        settings = dict(raw.get("paper", {}))
        settings["vault"] = str(Path(args.vault).expanduser().resolve())
        if args.pdftotext:
            settings["pdftotext"] = args.pdftotext
        if args.collection:
            settings["collection"] = args.collection
        if args.zotero_user:
            zotero = dict(settings.get("zotero", {}))
            zotero["user_id"] = args.zotero_user
            settings["zotero"] = zotero
        if args.zotero_key_file or args.zotero_url:
            if not settings.get("zotero"):
                raise ValueError("配置 Zotero 连接时需要 --zotero-user")
            if args.zotero_key_file:
                settings["zotero"]["api_key_file"] = str(Path(args.zotero_key_file).expanduser().resolve())
            if args.zotero_url:
                settings["zotero"]["base_url"] = args.zotero_url
        raw["paper"] = settings
        papers.write_json(path, raw)
        return 0, f"论文产线配置已保存：{path}\n笔记目录：{settings['vault']}"
    if args.action == "status":
        paths = ([papers.batch_file(home, args.batch)] if args.batch else
                 sorted((papers.store(home) / "batches").glob("*.json")))
        if args.batch and not paths[0].is_file():
            raise ValueError("批次不存在")
        return 0, "\n\n".join(papers.batch_summary(home, papers.read_json(p)) for p in paths) or "还没有论文批次。"
    settings = papers.config(home)
    if args.action == "resume":
        batch = papers.read_json(papers.batch_file(home, args.batch))
        if batch is None:
            raise ValueError("批次不存在")
        return papers.run_batch(home, batch, args.download_only, resume=True)
    if args.action == "ask":
        selected = papers.select_notes(home, args.question, args.limit)
        if not selected:
            raise ValueError("知识库还没有已精读的论文，请先运行 paper read")
        name = hashlib.sha256((args.question + os.urandom(8).hex()).encode()).hexdigest()[:16]
        paper = {"id": "question:" + name, "slug": name, "title": args.question,
                 "sources": selected, "vault": str(Path(settings["vault"]).expanduser().resolve())}
        batch = papers.new_batch(home, "ask", args.question, [{"paper": paper, "status": "pending"}])
        return papers.run_batch(home, batch)
    if args.action == "collect":
        candidates = paper_sources.search(args.query, args.limit)
        if not candidates:
            return 1, "arXiv 没有返回匹配的论文。"
        items = [{"input": p["url"], "paper": p, "status": "pending"} for p in candidates]
        title = args.query
    elif args.inputs:
        items = [{"input": value, "status": "pending"} for value in args.inputs]
        title = "论文精读"
    elif args.collection:
        if not settings.get("zotero"):
            raise ValueError("请先用 paper init 配置 Zotero 连接")
        candidates = paper_sources.Zotero(settings["zotero"]).papers(args.collection)
        items = [{"input": p.get("url") or p.get("doi", ""), "paper": p, "status": "pending"} for p in candidates]
        title = args.collection
        if not items:
            return 1, "这个 Zotero 分类没有论文。"
    else:
        raise ValueError("请提供论文链接/PDF，或者 --collection <Zotero 分类>")
    batch = papers.new_batch(home, args.action, title, items, args.reread)
    if args.collection:
        batch["collection"] = args.collection
        papers.write_json(papers.batch_file(home, batch["id"]), batch)
    return papers.run_batch(home, batch, args.download_only)


def main(argv: list[str]) -> int:
    args = parser().parse_args(argv)
    try:
        code, message = execute(args)
    except (OSError, ValueError, KeyError, URLError) as e:
        code, message = 2, str(e)
    print(message)
    return code
