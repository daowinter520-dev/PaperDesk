# Codex 实测记录（任务单 #95）

环境：macOS 26.6.2，ChatGPT 应用自带的 Codex CLI 0.171.0-alpha.13.2。日期 2026-12-09。

## 已经实测的

| 事项 | 结论 |
| --- | --- |
| 在内核沙箱里启动 Codex（不加任何规则） | 拒绝启动："failed to load configuration: Failed to synchronize managed preferences" |
| 只放行 `cfprefsd.daemon` | 仍然拒绝启动 |
| 放行 `cfprefsd.agent` 和 `cfprefsd.daemon`，禁止写偏好、读只限 `com.openai.codex` 与全局域 | 能启动（出现 `thread.started`）；沙箱里 `defaults read com.apple.dock` / `com.apple.finder` 读不到，`defaults write` 写不进去 |
| 在内核沙箱里再套 `sandbox-exec` / `codex sandbox macos` | `sandbox_apply: Operation not permitted`，所以 Codex 自带的沙箱只能关掉（`-s danger-full-access`），由内核的沙箱罩住 |
| 内核写死的启动参数（新会话、`resume <会话号>` 两种） | Codex 都接受：错误参数会报 `unexpected argument`，内核的参数走到了按会话号找记录那一步 |
| 真实登录 | 用户自己的 `~/.codex` 登录被服务器判为"刷新令牌已作废"（401 token_revoked），沙箱内外都一样。所以改为 SIA 专用登录（ADR-0017） |

## 真实验收：标准小自改题，两种交叉搭配各一次（2026-12-09）

- 前提：用户做了 SIA 专用登录 `/Users/hhdz/SIA/sia-home/codex-login`。
- 两次都用测试主目录，GitHub 和决定方用假的。测试主目录里的 `codex-login` 是指向上面那份专用登录的链接。
- 题目：新建 `sia/hello_codex.py`，`python3 -m sia.hello_codex` 只输出一行 `SIA-HELLO-CODEX`，不改别的文件。
- 两次在两个测试主目录里同时跑，共用同一份专用登录。

| 搭配 | 结果 | 用时 | Claude 花费 | Codex 调用 | Codex 用量（输入 / 输出词元，每次） |
| --- | --- | --- | --- | --- | --- |
| Codex 写（gpt-6.2-sol）、Claude 审（opus） | 成功：防砖化检查通过，换上第 2 版 | 4.4 分钟 | $0.70（全是把关方） | 4 次，全部完成，每次 20–46 秒 | 13.5 万–20.2 万 / 900–1,300 |
| Claude 写（sonnet）、Codex 审（gpt-6.2-astra） | 成功：防砖化检查通过，换上第 2 版 | 6.9 分钟 | $0.27（全是动手方） | 7 次，全部完成，每次 19–61 秒 | 14.0 万–22.4 万 / 1,000–1,600 |

观察：
- 两次的防砖化检查都由候选版本用同一对程序再做一遍题，所以每种搭配都完整走了两遍"写 → 审"。
- Codex 每次调用的输入在 14 万词元上下，九成以上命中缓存。大头是内核说明、技能说明和仓库内容。
- 没有出现"刷新后的登录写成了新文件"（`codex_login_refreshed` 0 次）。专用登录的 auth.json 由 Codex 经链接原地更新。用户自己的 `~/.codex/auth.json` 没有被碰过（修改时间仍是 12 月 2 日）。
- 两次的审查结论都以把关方的报告原文进了记录；通过后变更说明由编排方案照常写出，Codex 当把关方时写的结论格式与 Claude 相同，编排协议没有为它改动。
- 第一次试跑（没计入上表）失败了，原因是跑的过程中我改了 ADR-0017。那是受保护的内核文件，内核按开始时的副本比对，判为"候选版本改了内核文件"。不是 Codex 的问题，说明这条防线照常工作。

验收用的脚本不进仓库（它会建测试主目录、调真实智能体）。步骤就是上面写的配置加一项已批准的工作，然后 `sia serve`。
