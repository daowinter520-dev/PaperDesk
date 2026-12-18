# PaperDesk · 研报台

在本地浏览器中提交论文，生成带原文链接和插图的中文精读笔记。可以按主题定时检索、汇总每日简报，并按配置投递到自己的微信公众号。

**[下载 v3 完整软件包](https://github.com/daowinter520-dev/PaperDesk/releases/download/v3/SIA-PaperDesk-Model-v3.zip)** · [在线阅读使用指南](docs/paperdesk.md) · [下载 Markdown 指南](https://github.com/daowinter520-dev/PaperDesk/releases/download/v3/PaperDesk-Guide-v3.md) · [版本与校验值](https://github.com/daowinter520-dev/PaperDesk/releases/tag/v3)

## macOS + Lima（v4 开发预览）

[Mac 安装与使用指南](docs/paperdesk-macos.md) · Mac 使用专用 ZIP，**不是**上面的 Windows / Linux v3 包，也不是 GitHub 的源码压缩包。完整解压后双击 `PaperDesk.command`，首次联网部署，后续复用虚拟机。此预览版尚待 Apple Silicon 和 Intel 真机验收。

在 Linux / WSL 仓库根目录运行 `python3 -B -m paperdesk.package --macos dist/PaperDesk-macOS.zip` 生成可分发包。运行 `python3 -B -m unittest tests.test_macos` 验证启动器模拟、打包和服务生命周期。

## 第一次使用（Windows / Linux）

1. **准备环境**：Windows 需要 WSL 2 + Ubuntu，也可使用原生 Linux。需要 Python 3.10+、bubblewrap、Poppler 和 Linux 版 OpenCode。安装步骤见[指南第 04 节](docs/paperdesk.md)。这些系统依赖和模型额度不包含在 ZIP 内。
2. **启动**：将完整软件包解压至固定目录。Windows 用户先双击 `Check-Setup.cmd`，通过后双击 `PaperDesk.cmd`；Linux 用户按指南第 04 节启动。
3. **配置模型**：在「模型与 API」填写自己的网关、模型 ID、协议和 API Key。首次建议保留「仅保存在本地」，用一篇论文验证效果。精读会将论文内容发送给所选模型服务，可能产生费用。
4. **开启自动化**：按[指南第 02 节](docs/paperdesk.md)设置每日检索、简报和微信投递。按计划执行时，设备和后台服务需要保持运行。

## 数据与分享

每位使用者单独部署和配置。请只分享发布包和使用指南，不要分享启动私链、模型或公众号密钥、`~/.sia-paper` 数据目录和个人论文库。Obsidian 为可选阅读工具。

## 开发验证

仓库根目录即程序目录。离线检查参考命令：

```sh
python3 -B -m unittest tests.test_paperdesk tests.test_papers tests.test_papers_runtime
node tests/test_reader.js
```

Node.js 仅用于阅读器测试，日常运行不需要。打包和维护步骤见[完整指南](docs/paperdesk.md)。
