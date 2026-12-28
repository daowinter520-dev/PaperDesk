# ADR-0017：Codex 作为第二种智能体程序，接在同一个适配接口后面

状态：已采用（任务单 #95，2026-12-09）

## 背景

决定方定的组织方式（#95）：
- 一个 SIA、一个队列，两种智能体程序。
- 一次尝试里动手方和把关方默认来自不同的程序：一家写，另一家审。
- 两家的用量分开记，不报美元。
- 隔离不放松。

## 决定

### 接在哪里

`kernel/agents.py` 里加 `CodexAdapter`，和 `ClaudeCodeAdapter` 并列，都满足同一个 `Adapter` 接口（`argv` / `parse`）。其余（工位、队列、审查、检查、换版本）全部共用。

- 按工位配程序：内核配置 `agent.slots` 写每个工位的一对程序，例如：
  ```json
  "agent": {"slots": [{"implementer": "claude-code", "reviewer": "codex"},
                      {"implementer": "codex", "reviewer": "claude-code"}]}
  ```
  - 工位比并行数少时循环使用。
  - 旧写法 `{"adapter": "claude-code"}` 照旧：所有工位、所有角色都用它。
- 一次尝试第一次调用智能体前，内核给它定工位和这一对程序，记在尝试状态的 `slot` 和 `programs` 里（事件 `programs_assigned`）。续做、防砖化检查都用同一对。
- 编排协议不变。Codex 实例收到的提示和 Claude 实例的同一份，适配里只转换两处只对 Claude Code 成立的写法：
  - 开头的斜杠命令 `/mattpocock-skills:<技能>`，换成"先完整读一遍这个技能的 SKILL.md，照它做"。技能文件用内核持有的同一份副本，只读。
  - 新会话开头加一段内核说明：提到 Agent 工具、子智能体时，Codex 没有这个工具，自己依次做完。
  - `sia/workflow.py` 归 SIA，不改它。
- 模型写死在 `kernel/launcher.py`：动手方 `gpt-6.2-sol`（套餐说明里的 "go-to model for coding"），把关方 `gpt-6.2-astra`（"most capable model for complex coding"）。和 Claude 一侧的 sonnet / opus 对应。

### 启动参数（写死在 `launcher.codex_argv`）

```
codex exec --json --skip-git-repo-check --ignore-user-config --ignore-rules
           -s danger-full-access -c approval_policy="never" -m <模型> -C <写区域> [resume <会话>] <提示>
```

- 启动的是 Codex 本体 `/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex`。`codex-cli/bin/codex` 只是转过去的 shell 脚本。
- 读结果：`--json` 的事件流。
  - `thread.started` 给会话号，续做用 `exec … resume <会话号> <回答>`。
  - 最后一条 `agent_message` 是回答，`turn.completed` 带用量（词元数）。
  - `turn.failed` 或 `error` 表示失败。
- 超时、时长上限、叫停仍由内核管，和 Claude 实例同一段代码。
- Codex 没有单次预算参数，也不按美元计：它的调用花费记 0，报告里只写调用次数、用时和词元数。用量按套餐额度的统一口径见 #38。

### 两层沙箱怎么叠

Codex 自带的沙箱在 macOS 上也是 `sandbox-exec`。macOS 不许已经在沙箱里的进程再套一层：实测在内核沙箱里运行 `sandbox-exec` 或 `codex sandbox macos` 都报 `sandbox_apply: Operation not permitted`。开着 Codex 自带的沙箱，它运行的每条命令都会失败。

所以 Codex 自带的沙箱关掉（`-s danger-full-access`），内核的沙箱照旧整个罩住 Codex 和它拉起的一切。
- 这一项不放宽内核的任何规则：读写范围、网络、信号、系统服务仍由内核的规则决定。
- Codex 自带沙箱原本要挡的，内核的沙箱都已经挡住。
- `tests/test_codex.py` 的 `CodexSandbox` 钉住了"嵌套不行"这一事实。

### Codex 实例比 Claude 实例多的规则（只加在 Codex 实例上）

1. **偏好设置服务，按域收紧。**
   - Codex 启动时要经系统的偏好设置服务读自己的托管设置（`com.openai.codex`）。读不到就拒绝启动："Failed to synchronize managed preferences"，实测只放行 `cfprefsd.daemon` 也不行。
   - 内核放行 `com.apple.cfprefsd.agent` / `cfprefsd.daemon` 两个服务，同时：
     - `(deny user-preference-write)`：什么偏好都写不了；
     - `(deny user-preference-read)`，只放回 `com.openai.codex` 和全局域。
   - 实测：沙箱里 `defaults read com.apple.dock`、`com.apple.finder` 都读不到，`defaults write` 写不进去，沙箱外也没有被写入。
   - 风险：能读全局域（语言、地区等一般设置）和 Codex 自己的设置。
   - #24 记过"系统服务默认允许时，实例能经偏好设置服务在沙箱外写文件"。这里没有退回那种情况：写一律拒绝，读只限两个域。
2. **登录。** 见下一节。

Claude 实例的沙箱规则一字不变。

### 登录：SIA 专用的一份，不碰用户自己的 ~/.codex

实例的 `CODEX_HOME` 是它自己状态目录里的 `.codex`：
- 每次新建，里面是内核写的空 `config.toml`；
- 加上 `--ignore-user-config` / `--ignore-rules`。

所以实例读不到用户的 Codex 配置、会话、MCP 设置，自己写进去的设置下次也不生效。

登录用 SIA 专用的一份，在 SIA 主目录下的 `codex-login/`，不在内核存储里。
- 实例 `CODEX_HOME` 里的 `auth.json`、`auth.json.lock`、`auth.lock` 是指向那里的链接。
- 沙箱只放行这三个文件可读写，`codex-login/` 下的其他文件写不了。
- 几个工位共用一份登录，Codex 刷新登录时靠它自己的锁文件互相让开。
- Codex 如果把刷新后的登录写成了自己的新文件（而不是写进链接），内核在调用结束后把它存回 `codex-login/`（事件 `codex_login_refreshed`）。内核只搬文件，不读内容。
- 内核配置里用到 Codex、专用登录还没做时，内核用大白话拒绝开始，并给出登录命令：
  ```
  CODEX_HOME=<SIA 主目录>/codex-login /Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex login
  ```

为什么不直接只读用户自己的 `~/.codex/auth.json`：
- Codex 刷新登录时服务器会作废旧的刷新令牌。新令牌写不回去，这份登录就失效了。
- 用户自己用的 Codex 和 SIA 的几个工位共用一份时，任何一边写不回去或抢着刷新，另一边就被登出。
- #95 实测时用户自己的登录已经被服务器判为"刷新令牌已作废"。是不是那几次只读试跑引起的，查不清。
- 专用一份的代价：同一个 ChatGPT 账号多一份登录。

#### 这次登录失效的经过和教训（2026-12-09）

经过：
1. 摸 Codex 能不能在内核沙箱里跑时，做过几次试跑：实例的 `CODEX_HOME` 里放了指向用户 `~/.codex/auth.json` 的链接，沙箱只许读、不许写。
2. 之后再用用户自己的登录跑 Codex，沙箱内外都报"刷新令牌已作废"（401 token_revoked）。`~/.codex/auth.json` 的修改时间没有变。
3. 最可能的原因：某次试跑时访问令牌到期，Codex 去刷新。服务器发了新的刷新令牌、同时作废旧的，但新令牌写不回只读的文件，手里只剩已作废的旧令牌。也可能在试跑前就已被作废，查不清。
4. 结果：用户重新做了一次登录（SIA 专用的那份）。

教训：
- 登录文件不能只读挂给会自己刷新令牌的程序。要么让它能写回，要么完全不给。
- 不和用户自己正在用的登录共用一份。
- 摸底试跑也照这两条做：只读挂载看起来更安全，实际会把登录弄坏。

正式主目录的专用登录在 `/Users/hhdz/SIA/sia-home/codex-login`。

风险：实例能读到这份专用登录（和 Claude 实例能经钥匙串读到 Claude Code 登录同理，ADR-0010 已接受），也能改坏或删掉它。坏了只影响 SIA，重新登录即可，用户自己的 Codex 不受影响。

### 用量分两本账；一家额度用完时不停工

- 每次调用记下它用的程序（`calls[].program`）。Codex 的调用另记词元数。
- `status` 和摘要里按程序分开写调用次数、用时、词元数。Codex 的调用不写美元。
- 调用失败、输出里是"额度用完"的说法时：
  - 记下这一家用完了（`kernel/state/programs.json`，1 小时后再试，事件 `program_exhausted`）；
  - 这次尝试按"到了上限"停下，现场保留，可以续做；
  - 之后新开的尝试，凡是配到这一家的角色先改用另一家（`programs_assigned` 事件里写明）。
- 已经开始的尝试续做时仍用原来那一对：会话接不到另一家去。

## Considered Options

- **另起一个 Codex 版 SIA**：两套各管各的版本会互相打架，决定方否了。
- **关掉内核的沙箱、靠 Codex 自带的沙箱**：#95 明确不许，而且 Codex 的沙箱只管它运行的命令，管不到它本身的读写和网络。
- **放行偏好设置服务不加域限制**：等于退回 #24 堵上的口子（能改任何应用的偏好）。不采用。
- **只读用户自己的 ~/.codex/auth.json**：见上，刷新时会把登录弄失效。不采用。
- **把技能装进 Codex 的技能目录（`$CODEX_HOME/skills`）**：Codex 会把它们列进上下文。但启动写法不同，而且实例能往那个目录里添技能，影响同一会话。改用"读技能文件照做"，技能文件只在内核的只读副本里。

## 后果

- 额度用完的识别靠输出里的说法（`usage limit` 等）。两家改了说法就认不出来，会按普通报错处理（这次尝试失败，不会被当成成功）。#38 做完后应改用额度读数。
- Codex 的调用不受美元上限约束，只受每次尝试的时长上限和单次超时约束，直到 #38 按套餐用量设上限。
- 续 Codex 会话时，内核保留这个会话的记录文件（`sessions/` 下文件名带会话号的）和 Codex 的状态库（`state*.sqlite*`），其余照样清掉。
- 真实验收（两种交叉搭配各做一次标准小自改题）记在 `docs/research/codex-measurements.md`。
