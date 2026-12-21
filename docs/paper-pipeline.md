# 论文阅读产线

固定流程：收集与查重 → 获取 PDF / Zotero 入库 → 逐篇精读 → 独立审查 → 保存到 Obsidian → 跨论文问答。
使用现有 SIA 智能体适配、沙箱、用量上限、提问和叫停能力。论文任务不会更换 SIA 版本，也不会开代码 PR。

## 运行条件

- 智能体执行沿用 SIA 的 macOS/Linux 支持与已有 `agent` 配置；Linux 目前的真实程序为 OpenCode。
- 安装 Poppler，保证 `pdftotext` 可执行；需要论文插图时还需 `pdftoppm`。
  工具不在默认路径时用 `paper init --pdftotext /绝对路径/pdftotext` 配置。
  Linux 上位于系统目录以外的工具及其依赖，按现有规则登记到 `sandbox_read`。
- 当前处理文本型 PDF，不做 OCR。PDF 没有文本时该篇报告失败，其他论文继续。
- Windows 可配置、收集 PDF、Zotero 入库、查看状态；智能体精读仍需在支持的平台执行。
  这次没有修改 SIA 的 Windows 沙箱支持。

Windows 本机已有 WSL 时，可以直接在 WSL 的 Linux 路径下运行以上流程。
例如本仓库对应 `/mnt/e/lwy-1/prog/sia-master`；Vault 也应填写 `/mnt/c/...` 形式的路径，不能填写 Windows 盘符路径。

## 配置

先沿用现有 SIA 主目录，其 `kernel/config.json` 已包含 `agent` 和 `limits`。
如果创建新的主目录，需要另外填写这两个现有配置项；论文初始化不会替你决定模型和用量上限。

```sh
python3 bin/sia --home /path/to/sia-home paper init --vault /path/to/ObsidianVault
```

Zotero 是可选连接。未配置时，PDF 保存在 SIA 工作目录，笔记照常写入 Vault。
这里使用官方 v3 HTTP API，不需要安装 MCP 插件。个人文库示例：

```sh
python3 bin/sia --home /path/to/sia-home paper init \
  --vault /path/to/ObsidianVault \
  --zotero-user 123456 \
  --zotero-key-file /path/to/zotero-key.txt \
  --collection 'SIA Papers'
```

Zotero API key 需要目标个人文库的读写及文件权限。文件上传使用 Zotero File Storage；WebDAV 附件获取不在本版范围内。
该个人文库需要与 Zotero 桌面端同步，才能在桌面端看到通过云 API 新增的内容。
`--zotero-url` 可指定兼容 API 的地址；本地 API 的写入支持取决于 Zotero 版本，本实现未对本地版本做实测。
连接信息只由宿主读取，API key 不交给阅读智能体。

初始化只更新 `paper` 配置，保留原来的内核配置。例如新增部分为：

```json
{
  "paper": {
    "vault": "/path/to/ObsidianVault",
    "pdftotext": "/usr/bin/pdftotext",
    "collection": "SIA Papers",
    "zotero": {
      "user_id": "123456",
      "api_key_file": "/path/to/zotero-key.txt"
    }
  }
}
```

## 使用

```sh
# 英文主题或 arXiv 查询表达式；取 arXiv 相关性排序的前 5 篇
python3 bin/sia --home /path/to/sia-home paper collect 'retrieval augmented generation' --limit 5

# 本地 PDF、arXiv ID/链接、DOI、提供 citation_pdf_url 的论文页面或直接 PDF 链接
python3 bin/sia --home /path/to/sia-home paper read /path/to/paper.pdf 2401.12345v2

# Zotero 分类名或 collection key；重名分类请用 key
python3 bin/sia --home /path/to/sia-home paper read --collection '我的论文'

# 仅收集全文和 Zotero 入库，稍后精读
python3 bin/sia --home /path/to/sia-home paper collect 'graph neural networks' --limit 5 --download-only

# 查看批次，然后续做；失败篇会重试，完成篇跳过
python3 bin/sia --home /path/to/sia-home paper status
python3 bin/sia --home /path/to/sia-home paper resume b-20261214-120000000000

# 基于最多 8 篇笔记及其全文回答问题
python3 bin/sia --home /path/to/sia-home paper ask '这些方法的实验设定和局限有什么区别？' --limit 8
```

`read` 同时提供输入和 `--collection` 时，将输入论文存入指定分类。
同一论文通过 DOI/arXiv 标识及 PDF 校验值匹配已有笔记。arXiv 版本另存，新版本保留旧笔记；
`--reread` 强制重读。已收集但没有笔记的论文会继续处理。
遇到付费墙、无 PDF、下载失败或解析失败时，保留该篇原因，不把保存链接当成全文成功。
自动检索目前只接 arXiv，按服务返回的相关性排序选择，不额外调用模型进行相关性筛选。

智能体处理中仍可从另一个终端使用 `sia --home … stop` 叫停。
`opencode.limits` 下的 `per_call`、`per_run`、`per_day` 可分别填 `null` 取消对应词元上限，用量仍然记录。
单一 OpenCode 配置中，`limits.per_attempt_minutes` 和 `limits.per_attempt_usd` 也可分别填 `null` 取消尝试时限和估算预算。
上述字段须显式保留，不能省略；`call_timeout_seconds` 等其他限制独立生效。
用量或时间达到上限时现场保留；调整现有上限后，使用 `paper resume <批次>` 继续。
智能体的需求提问仍使用 `sia inbox` / `sia answer`，回答后续做批次。

## 输出与核验

```text
ObsidianVault/
  papers/<论文标识>.md
  assets/<论文标识>/...
  topics/<批次编号>.md
  topics/<问答标识>.md
  index.md
```

每篇笔记按 `kernel/paper_template.md` 写作，包含方法、公式、实验、局限和研究启发。
必要插图使用原 PDF 的渲染页，保存相对链接；不会自动生成替代图。
首页元数据记录标题、年份、DOI/arXiv、版本及 Zotero 标识。
批次汇总列出新增笔记及失败/重复项的状态，不把重复论文当作新增阅读。

原始 PDF、带页码的全文、证据表和审查记录在 SIA 主目录下：

```text
kernel/papers/batches/       每批状态
kernel/papers/sources/       下载的 PDF
kernel/papers/catalog.json   已发布论文登记表
work/a-XXXX/source/          本次只读原文及页码
work/a-XXXX/impl/            候选笔记和证据
work/a-XXXX/review/          独立审查副本
kernel/runs/a-XXXX/          原有总控记录
```

候选证据使用 `evidence.json`，例如：

```json
[
  {"claim": "论文报告的具体结论", "page": 3, "quote": "原文连续的短句"}
]
```

程序检查原文短句是否存在于对应页，独立把关方检查数值、实验条件与结论是否相符。
原文定位通过并不等于语义准确；只有把关方通过的笔记才会发布。审查最多退回两次。
发布失败重跑时复用已核验现场，不重新阅读。笔记和图片保存在同一 Vault 内，可直接由 Obsidian 打开。

问答先用词匹配选择笔记，没有匹配时使用最近的笔记；不是语义检索。
选中的笔记及其全文一起交给智能体，回答同样经过独立审查。证据另有 `paper` 字段，引用本次选中论文的标识。
问答结果链接到对应的单篇笔记，不引入向量数据库或额外服务。

## 检查

```sh
python3 -m unittest tests.test_papers tests.test_papers_runtime -v
python3 -m unittest discover -s sia -t .
```

前一组的 HTTP 测试只访问本机临时 Zotero 测试服务，不访问真实文库，也不调用模型。
`test_papers_runtime` 在 macOS/Linux 上用系统沙箱、真实 pdftotext 和假智能体走完整流程；
缺少运行条件时明确跳过。真实模型的阅读质量和实际 Zotero 账户连接需要配置后实测。

协议依据：[arXiv API](https://info.arxiv.org/help/api/user-manual.html)、
[Zotero v3](https://www.zotero.org/support/dev/web_api/v3/basics)、
[Zotero 全文上传](https://www.zotero.org/support/dev/web_api/v3/file_upload)。
