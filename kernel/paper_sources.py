"""论文身份、arXiv 检索、全文获取和 Zotero Web API。只在宿主进程使用。"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ARXIV = "https://export.arxiv.org/api/query"
ATOM = {"a": "http://www.w3.org/2005/Atom", "x": "http://arxiv.org/schemas/atom"}
ARXIV_ID = re.compile(r"^(?:arxiv:|https?://(?:www\.)?arxiv\.org/(?:abs|pdf)/)?(\d{4}\.\d{4,5}|[a-z-]+(?:\.[A-Z]{2})?/\d{7})(v\d+)?(?:\.pdf)?$", re.I)
_last_arxiv_call = 0.0


class PublicFileRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected and urlsplit(req.full_url).netloc != urlsplit(newurl).netloc:
            # Zotero redirects attachment downloads to file storage; its API key stays at Zotero.
            redirected.remove_header("Zotero-api-key")
        return redirected


def fetch(url: str, data: bytes | None = None, headers: dict | None = None,
          method: str | None = None) -> tuple[bytes, str, str]:
    req = Request(url, data=data, headers={"User-Agent": "SIA-paper/1.0", **(headers or {})}, method=method)
    with build_opener(PublicFileRedirect()).open(req, timeout=45) as response:
        return response.read(), response.headers.get("Content-Type", ""), response.url


def arxiv_id(value: str) -> tuple[str, str] | None:
    match = ARXIV_ID.search(value.strip().split("?")[0])
    return (match[1], match[2] or "") if match else None


def doi_id(value: str) -> str:
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)", "", value.strip(), flags=re.I).lower()


def identity(paper: dict) -> str:
    if paper.get("arxiv"):
        return "arxiv:" + paper["arxiv"]
    if paper.get("doi"):
        return "doi:" + doi_id(paper["doi"])
    return "pdf:" + paper["sha256"]


def parse_feed(data: bytes) -> list[dict]:
    out = []
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ValueError("arXiv 返回的检索结果不是有效 Atom XML") from e
    for entry in root.findall("a:entry", ATOM):
        url = entry.findtext("a:id", "", ATOM)
        parsed = arxiv_id(url)
        if not parsed:
            continue
        number, version = parsed
        out.append({"title": " ".join(entry.findtext("a:title", "", ATOM).split()),
                    "authors": [e.findtext("a:name", "", ATOM) for e in entry.findall("a:author", ATOM)],
                    "year": entry.findtext("a:published", "", ATOM)[:4],
                    "abstract": " ".join(entry.findtext("a:summary", "", ATOM).split()),
                    "arxiv": number, "version": version,
                    "doi": entry.findtext("x:doi", "", ATOM).lower(),
                    "url": f"https://arxiv.org/abs/{number}{version}",
                    "pdf_url": f"https://arxiv.org/pdf/{number}{version}"})
    return out


def search(query: str, limit: int) -> list[dict]:
    params = urlencode({"search_query": query if ":" in query else f"all:{query}",
                        "start": 0, "max_results": limit, "sortBy": "relevance"})
    return arxiv_query(params)


def arxiv_query(params: str) -> list[dict]:
    global _last_arxiv_call
    # arXiv asks clients to leave three seconds between API requests.
    delay = 3 - (time.monotonic() - _last_arxiv_call)
    if delay > 0:
        time.sleep(delay)
    _last_arxiv_call = time.monotonic()
    return parse_feed(fetch(ARXIV + "?" + params)[0])


class CitationMeta(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values: dict[str, list[str]] = {}

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "meta" and values.get("content"):
            name = (values.get("name") or values.get("property") or "").lower()
            self.values.setdefault(name, []).append(values["content"])


def resolve(value: str, directory: Path, metadata: dict | None = None) -> dict:
    """返回与实际 PDF 关联的元数据；HTML 链接不算全文。"""
    directory.mkdir(parents=True, exist_ok=True)
    paper = dict(metadata or {})
    paper["input"] = value
    local = Path(value).expanduser()
    if not value.startswith(("http://", "https://")) and local.is_file():
        content = local.read_bytes()
        paper.setdefault("title", local.stem)
        paper.setdefault("title_source", "filename")
        paper.setdefault("url", "")
    else:
        parsed = arxiv_id(value)
        if parsed and not paper.get("pdf_url"):
            records = arxiv_query(urlencode({"id_list": "".join(parsed)}))
            if not records:
                raise ValueError(f"arXiv 没有返回论文：{value}")
            paper.update(records[0])
        url = paper.get("pdf_url") or value
        if doi_id(url).startswith("10."):
            url = "https://doi.org/" + doi_id(url)
        if urlsplit(url).scheme not in ("https", "http"):
            raise ValueError("输入应为 PDF 路径、HTTP 链接、DOI 或 arXiv ID")
        content, content_type, final_url = fetch(url)
        if not content.lstrip().startswith(b"%PDF-"):
            parser = CitationMeta()
            parser.feed(content.decode("utf-8", "replace"))
            meta = parser.values
            for field, name in (("title", "citation_title"), ("doi", "citation_doi"),
                                ("year", "citation_publication_date")):
                if meta.get(name):
                    paper[field] = meta[name][0][:4] if field == "year" else meta[name][0]
            if meta.get("citation_author"):
                paper["authors"] = meta["citation_author"]
            links = meta.get("citation_pdf_url", [])
            if not links:
                raise ValueError("页面没有可获取的 PDF 全文；请提供 PDF 链接或本地文件")
            paper.setdefault("url", final_url)
            paper["pdf_url"] = urljoin(final_url, links[0])
            content = fetch(paper["pdf_url"])[0]
        else:
            paper.setdefault("pdf_url", url)
        paper.setdefault("url", value)
        if not paper.get("title"):
            paper["title"] = Path(urlsplit(final_url).path).stem or value
            paper["title_source"] = "url"
    if not content.lstrip().startswith(b"%PDF-"):
        raise ValueError("获取到的文件不是 PDF，全文未获取成功")
    pdf = directory / "paper.pdf"
    pdf.write_bytes(content)
    paper.update(pdf=str(pdf.resolve()), sha256=hashlib.sha256(content).hexdigest())
    paper["id"] = identity(paper)
    paper.setdefault("version", "")
    return paper


class Zotero:
    """Zotero v3 个人文库；也可用支持写入的本地 API base_url。"""

    def __init__(self, settings: dict):
        self.base = settings.get("base_url", "https://api.zotero.org").rstrip("/")
        self.library = f"/users/{settings['user_id']}"
        self.headers = {"Zotero-API-Version": "3"}
        if settings.get("api_key_file"):
            self.headers["Zotero-API-Key"] = Path(settings["api_key_file"]).expanduser().read_text().strip()

    def request(self, path: str, value=None, method=None, headers=None):
        extra = dict(headers or {})
        data = value
        if value is not None and not isinstance(value, bytes):
            data = json.dumps(value, ensure_ascii=False).encode()
            extra["Content-Type"] = "application/json"
        body = fetch(self.base + self.library + path, data,
                     {**self.headers, **extra}, method)[0]
        return json.loads(body) if body else None

    def all(self, path: str) -> list[dict]:
        out, start = [], 0
        while True:
            page = self.request(path + ("&" if "?" in path else "?") + urlencode({"limit": 100, "start": start}))
            out.extend(page)
            if len(page) < 100:
                return out
            start += 100

    def create(self, path: str, data: dict) -> str:
        result = self.request(path, [data], headers={"Zotero-Write-Token": uuid.uuid4().hex})
        if result.get("failed"):
            raise ValueError("Zotero 写入失败：" + json.dumps(result["failed"], ensure_ascii=False))
        entry = next(iter((result.get("successful") or {}).values()), None)
        if entry:
            return entry["key"]
        unchanged = next(iter((result.get("unchanged") or {}).values()), None)
        if unchanged:
            return unchanged if isinstance(unchanged, str) else unchanged["key"]
        raise ValueError("Zotero 未返回写入的条目标识")

    def collection(self, name: str, create=False) -> str:
        collections = self.all("/collections")
        matches = [c["key"] for c in collections if c["key"] == name or c["data"]["name"] == name]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ValueError("Zotero 有多个同名分类，请使用 collection key")
        if create:
            return self.create("/collections", {"name": name, "parentCollection": False})
        raise ValueError(f"Zotero 分类不存在：{name}")

    def papers(self, collection: str) -> list[dict]:
        key = self.collection(collection)
        out = []
        for entry in self.all(f"/collections/{key}/items/top"):
            item = entry["data"]
            if item["itemType"] in ("note", "attachment"):
                continue
            creators = item.get("creators", [])
            paper = {"title": item.get("title", ""), "doi": item.get("DOI", ""),
                     "year": item.get("date", "")[:4], "url": item.get("url", ""),
                     "authors": [c.get("name") or (c.get("firstName", "") + " " + c.get("lastName", "")).strip()
                                 for c in creators], "zotero_key": entry["key"]}
            parsed = arxiv_id(paper["url"])
            if parsed:
                paper.update(arxiv=parsed[0], version=parsed[1])
            out.append(paper)
        return out

    def download(self, key: str, directory: Path) -> dict | None:
        for child in self.all(f"/items/{key}/children"):
            if child["data"].get("contentType") == "application/pdf":
                content = fetch(self.base + self.library + f"/items/{child['key']}/file",
                                headers=self.headers)[0]
                if not content.lstrip().startswith(b"%PDF-"):
                    raise ValueError("Zotero 附件不是可读取的 PDF")
                directory.mkdir(parents=True, exist_ok=True)
                pdf = directory / "paper.pdf"
                pdf.write_bytes(content)
                return {"pdf": str(pdf.resolve()), "sha256": hashlib.sha256(content).hexdigest()}
        return None

    def ingest(self, paper: dict, collection: str, remember) -> str:
        """每次创建后立即回写本地状态，上传失败重跑时复用条目和附件。"""
        collection_key = self.collection(collection, create=True)
        key = paper.get("zotero_key")
        if not key:
            candidates = self.all("/items/top?" + urlencode({"q": paper.get("doi") or paper["title"]}))
            for entry in candidates:
                item = entry["data"]
                same_doi = paper.get("doi") and doi_id(item.get("DOI", "")) == doi_id(paper["doi"])
                same_url = paper.get("arxiv") and arxiv_id(item.get("url", "")) == (
                    paper["arxiv"], paper.get("version", ""))
                if same_doi or same_url:
                    key = entry["key"]
                    break
        if not key:
            key = self.create("/items", {"itemType": "journalArticle", "title": paper["title"],
                              "creators": [{"creatorType": "author", "name": name} for name in paper.get("authors", [])],
                              "date": paper.get("year", ""), "DOI": paper.get("doi", ""),
                              "url": paper.get("url", ""), "collections": [collection_key], "tags": []})
        paper["zotero_key"] = key
        remember()
        entry = self.request(f"/items/{key}")
        groups = entry["data"].get("collections", [])
        if collection_key not in groups:
            self.request(f"/items/{key}", {"collections": [*groups, collection_key]}, method="PATCH",
                         headers={"If-Unmodified-Since-Version": str(entry["version"])})
        content = Path(paper["pdf"]).read_bytes()
        md5 = hashlib.md5(content).hexdigest()
        children = self.all(f"/items/{key}/children")
        if any(c["data"].get("md5") == md5 for c in children):
            return key
        attachment = paper.get("zotero_attachment")
        if not attachment:
            attachment = self.create("/items", {"itemType": "attachment", "parentItem": key,
                                     "linkMode": "imported_file", "title": "Full text", "filename": "paper.pdf",
                                     "contentType": "application/pdf", "tags": []})
            paper["zotero_attachment"] = attachment
            remember()
        endpoint = f"/items/{attachment}/file"
        headers = {"Content-Type": "application/x-www-form-urlencoded", "If-None-Match": "*"}
        auth = self.request(endpoint, urlencode({"md5": md5, "filename": "paper.pdf", "filesize": len(content),
                                                "mtime": int(time.time() * 1000)}).encode(), headers=headers)
        if not auth.get("exists"):
            fetch(auth["url"], auth["prefix"].encode() + content + auth["suffix"].encode(),
                  {"Content-Type": auth["contentType"]})
            self.request(endpoint, urlencode({"upload": auth["uploadKey"]}).encode(), headers=headers)
        return key

    def update_metadata(self, paper: dict):
        key = paper["zotero_key"]
        entry = self.request(f"/items/{key}")
        self.request(f"/items/{key}", {"title": paper["title"],
                     "creators": [{"creatorType": "author", "name": n} for n in paper.get("authors", [])]},
                     method="PATCH", headers={"If-Unmodified-Since-Version": str(entry["version"])})
