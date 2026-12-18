# PaperDesk · 研报台

在本地浏览器中提交论文，生成带原文链接和插图的中文精读笔记。可以按主题定时检索、汇总每日简报，并按配置投递到自己的微信公众号。

## 下载与使用指南

| 系统 | 完整软件包 | 中文指南 | 版本与校验值 |
| --- | --- | --- | --- |
| macOS 14+ | **[下载 Mac 版 ZIP](https://github.com/daowinter520-dev/PaperDesk/releases/download/v4-macos-preview/PaperDesk-macOS-v4-preview.zip)** | [在线阅读](https://github.com/daowinter520-dev/PaperDesk/blob/v4-macos-preview/docs/paperdesk-macos.md) · [下载指南](https://github.com/daowinter520-dev/PaperDesk/releases/download/v4-macos-preview/PaperDesk-Guide-macOS-v4-preview.md) | [v4 预览版](https://github.com/daowinter520-dev/PaperDesk/releases/tag/v4-macos-preview) |
| Windows / Linux | **[下载 v3 完整软件包](https://github.com/daowinter520-dev/PaperDesk/releases/download/v3/SIA-PaperDesk-Model-v3.zip)** | [在线阅读](docs/paperdesk.md) · [下载指南](https://github.com/daowinter520-dev/PaperDesk/releases/download/v3/PaperDesk-Guide-v3.md) | [v3 稳定版](https://github.com/daowinter520-dev/PaperDesk/releases/tag/v3) |

请使用上表中的完整软件包。GitHub 的 `Code → Download ZIP` 和 `Source code` 是源码，不是启动包。

## macOS 首次使用

1. 完整解压，将 `PaperDesk-macOS` 文件夹放在固定位置，双击 **`PaperDesk.command`**。首次联网安装 Lima、Ubuntu 和相关依赖，等浏览器打开后再关闭终端。
2. 在「模型与 API」填写自己的服务地址、协议、模型 ID 和 API Key。先保留「仅保存在本地」，用一篇公开论文试运行。论文内容会发送给所选模型服务，可能产生费用。
3. 需要登录后自动运行时，双击一次 `Enable-Autostart.command`。定时任务需要 Mac 保持登录、唤醒和联网。详见 [Mac 中文指南](https://github.com/daowinter520-dev/PaperDesk/blob/v4-macos-preview/docs/paperdesk-macos.md)。

**预览版说明**：目标为支持硬件虚拟化的 Apple Silicon 或 Intel Mac，尚未完成 Mac 真机验收。启动脚本未签名，遇到安全提示请先核实来源和校验值，不要关闭系统安全保护。

## Windows / Linux 首次使用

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
