# Kernel Line 设计说明：SIA 怎样改自己的 Kernel，又弄不坏自己、松不了绑

> **2026-12-10 补记（以 ADR-0023 为准）：** 这份文档是接入之前写的。接入时实测出沙箱里的进程不能再起沙箱，
> 所以下文里“批准之前在沙箱里把候选跑一遍”的各处都不成立：现在批准之前只做静态把关，不运行候选的任何代码；
> 走过去再走回来、现有的测试跑候选、新加的测试都在批准之后、换上之前、沙箱之外做。批准的命令是
> `sia approve-kernel <Run> <指纹>`。`checks` 档因此暂时走不通。

配套决定见 `docs/adr/0023-kernel-line-old-kernel-gates-approver-is-a-slot.md`。这份说明写依据和细节。

**读之前先知道**：批准方式后来按用户的答复改了——现在由决定方代理按指纹批准，不经 GitHub（ADR 第 5 条）。
第五节讲的“用户本人在 GitHub 上点、分支保护加机器人账号”是原方案，现在是可选的加固，没有做。
写于 2026-12-09，对照的代码是 `master` 上 tag `seed-launch-9` 之后的 `93a2ec4`。只有设计，没有改 `kernel/`。

用词：**旧 Kernel** = 正在运行的那一份（人已经批准过）；**候选 Kernel** = 实例改出来、还没被批准的那一份。

## 一、现有机制里能直接用的

| 要用的东西 | 在哪 | 现在做什么 |
|---|---|---|
| 什么算 Kernel 文件 | `kernel/ownership.py`：`KERNEL_DIRS`（`kernel/`、`bin/`、`tests/`）、`KERNEL_VISIBLE`、`is_kernel()` | 固定名单，名单之外都归 SIA 可改部分 |
| 认出候选碰了 Kernel 文件 | `ownership.problems()`，`candidate_checks.ownership_problems()`，`version_flow.drive()` | 交回动手方一次，再碰就 `_reject()` |
| 沙箱 | `launcher.build_profile()`、`READ_ALLOWLIST`、`_check_layout()` | 实例只能写自己的工作区；读不到主目录；工作区不许和 Kernel 位置重叠 |
| 实例没有 GitHub 登录 | `launcher.Instance.keychain`、`supervisor.Kernel.keychain`（存了 Claude 专用登录就是 `False`） | 钥匙串和 `gh` 配置都不放行 |
| 在沙箱里跑候选的检查 | `candidate_checks.run()` | 把候选复制到专用副本，沙箱里跑固定命令，Kernel 判结果 |
| 防砖化 | `self_check.new_task()` / `verify()` | 让候选版本做一道随机小题，Kernel 亲自判分 |
| Kernel 按版本存放 | `kernels._store_ref()`、`_install_tree()`、`<主目录>/kernel/kernels/<编号>/` | `git archive` 取出整份树，先放临时目录再改名 |
| 滚动换 Kernel | `kernels._switch()`、`should_reexec()`、`reexec()`；`parallel.serve()` 里两处调用 | 新 Run 用新 Kernel，旧 Run 用开工时那份；派活进程 `os.execv` 换成新的 |
| 回到上一份 | `kernels._switch(back=True)`，`current.json` 的 `previous` | 人在终端运行 `sia switch-kernel --back` |
| 推分支、开 PR、合并 | `publish._Publisher._update_branch()`、`_op_install()`；`github_channel.GhGitHub.merge_pr()` | 现在只用于 `sia-live`；只加提交不强推；合并带 `--match-head-commit` |
| 等人、不计时不花钱 | `decision.Waiting`、尝试状态“等决定方” | Run 停在半路，回答后 `sia resume` |
| 上限、停机 | `limits.load()`（三项必填）、`plan_usage.py`、`supervisor.Kernel.stop()` 和 `stop_switch` | 配置在 `<主目录>/kernel/config.json`，实例够不着 |

## 二、流程：逐步

前提：一个已批准的 Order 被标为走 Kernel Line。进这条 Line 不是关口，出这条 Line 才是。

| # | 做什么 | 谁 | 凭据 | 建在哪个现有机制上 |
|---|---|---|---|---|
| 1 | 建工作区：`impl/` 是旧 Kernel 存储副本的完整拷贝（`kernel/`、`bin/`、`tests/`、文档）。记下每个文件的指纹作为基线 | 旧 Kernel | 无 | 仿 `version_flow.prepare()`；基线仿 `ownership.overlay()` 的返回值，记在尝试状态里（只有 Kernel 写） |
| 2 | 动手方改，把关方审（现有 Workflow 不变）。实例可以在沙箱里自己跑测试 | 实例 | 模型登录 | 现有沙箱原样使用 |
| 3 | 实例说做完。旧 Kernel 结束实例的全部进程，把 `impl/` 复制进 Kernel 存储，算出树的指纹（git 树 SHA）。此后所有步骤只认这个指纹 | 旧 Kernel | 无 | 仿 `versions.stage()`；Kernel 存储在沙箱外 |
| 4 | 静态把关（**不运行候选的代码**，只读文件、解析源码）：见下面“静态把关查什么” | 旧 Kernel | 无 | 新模块 `kernel/kernel_line.py`；源码解析沿用 `boundaries.py` 的做法 |
| 5 | 全量检查，在沙箱里、不联网、不带任何登录：见下面“全量检查跑什么” | 旧 Kernel 启动 | 无 | 仿 `candidate_checks.run()`，`keychain=False`，另加一条不许联网 |
| 6 | 旧 Kernel 用 `commit-tree` 造提交（父提交是 `master` 的头），推到 `kernel/<Run 编号>`，开 PR，目标 `master`。PR 正文分两块：上面是旧 Kernel 写的事实，下面是标明“实例自述，未经核实”的变更说明。同时把指纹、摘要、检查结果交到“等批准”（`kernel_approval.submit()`） | 旧 Kernel | Kernel 现有的 GitHub 登录 | 仿 `publish._update_branch()`、`_open_pr()` |
| 7 | Run 停在“等批准”，不计时不花钱 | 旧 Kernel | 无 | `decision.Waiting` |
| 8 | 批准人看摘要，按指纹批准（现在是决定方代理运行一条命令；`checks` 档下是检查全过） | **批准人** | 无 | `kernel/kernel_approval.py` |
| 9 | 派活进程定时看批准记录（`kernel_approval.decide()`）：有没有对着这棵树指纹的批准；检查结果记录里这棵树是“通过” | 当时正在运行的 Kernel | 无 | 时机仿 `publish.flush()` |
| 10 | 合并（`--merge --match-head-commit`）。GitHub 上没有第二道拦 | 当时正在运行的 Kernel | Kernel 现有的 GitHub 登录 | `GhGitHub.merge_pr()` |
| 11 | 把 `master` 取回 Kernel 自己的裸仓库，核对合并后的树等于第 3 步冻结的那棵；再做一遍第 4 步的静态把关（用当时正在运行的 Kernel 的名单） | 当时正在运行的 Kernel | 同上（只读） | 裸仓库仿 `kernel/state/publish/repo.git` |
| 12 | 存成一份 Kernel 副本，滚动换上，进入试用期 | 当时正在运行的 Kernel | 无 | `kernels._store_ref()`、`_switch()` |
| 13 | 看护：试用期内出事就回到上一份好的 | 看护程序 | 无 | 新增，见第六节 |

要点：

- `master` 在 PR 开着的时候往前走了：旧 Kernel 把 `master` 合进候选（`kernel/merge.py`），重新冻结、重新检查、推新提交。
  树变了，指纹就变了，旧批准自动作废（`decide()` 只认对着当前指纹的批准），要再批一次。
- 第 9 到 12 步由“当时正在运行的 Kernel”做，不由这次 Run 开工时那一份做。Run 等人的时候 Kernel 可能已经换过、名单可能收紧过，要按新的算。
- 任何一步不通过：关 PR，写明原因，Run 记失败。走不了这条 Line 的活，照旧写成“内核变更申请”交给外部会话。

### 静态把关查什么（第 4、11 步）

1. 改动只落在 `ALLOW` 里；没有一处落在 `FROZEN` 里；没有碰 `sia/`（两条 Line 不混）。
2. 现有的测试文件、夹具、假件逐字节没变；只许新加测试文件。
3. `STATE_FORMAT` 没变。
4. 没有新的可执行文件、符号链接、二进制文件；没有 `.github/`；改动总量在上限内。
5. 允许改的每个 `.py` 文件，和基线相比：
   - 导入的模块集合没有变大；
   - 没有新增这几类调用：执行命令、动态执行或动态导入、写文件或删文件、联网、退出进程；
   - 没有给别的模块的属性赋值（包括 `setattr`）。
6. 候选里的 `kernel/kernel_line.py` 和旧 Kernel 的一模一样（它在 `FROZEN` 里，这是第 1 条的特例，单列出来是因为它最要紧）。

为什么要第 5 条：Kernel 的代码在沙箱之外运行。`kernel/query.py` 哪怕只许改这一个文件，里面写一句
`import kernel.launcher; kernel.launcher.READ_ALLOWLIST = ()` 就等于改了沙箱。文件名单管的是“哪些字变了”，管不住“这些字运行起来能做什么”。

### 全量检查跑什么（第 5 步）

都在沙箱里、不联网、没有任何登录：

1. **基准**：旧 Kernel 的 `tests/` × 旧 Kernel 的 `kernel/`。得到“跑了几项、跳过几项”。
2. **旧测试跑候选**：旧 Kernel 的 `tests/`（取自旧 Kernel 的存储副本）× 候选的 `kernel/`。必须全过，项数和跳过数与基准相同。
3. **候选新加的测试**：单独跑，必须全过，至少有一项。
4. **Kernel 版的防砖化**：候选 Kernel 在一个一次性的主目录里，用假智能体、假 GitHub，完整做完一次 Run。
5. **走过去再走回来**：第 4 项留下的主目录，交给旧 Kernel 读状态、再做一次 Run，必须成功。

**还没验证的一点，动手前要先实测**：Kernel 的全量测试自己会启动 `sandbox-exec`。我实测了“沙箱里再开沙箱”这件事本身可以
（`sandbox-exec` 套 `sandbox-exec` 退出码 0），但没有测过整套 `tests/` 在 Kernel 的沙箱规则下、不联网时能过多少。
过不了的那部分有两条退路，按顺序选：给检查专门写一份规则放行它需要的东西；改到 GitHub Actions 的托管 macOS 机器上跑。

## 三、永不可自改清单（`FROZEN`）

| 守什么 | 文件 | 关键的函数或常量 |
|---|---|---|
| 这条 Line 自己的关口 | `kernel/kernel_line.py`（新）、`.github/CODEOWNERS`、`.github/` 下全部 | `ALLOW`、`FROZEN`、核对批准的函数 |
| 什么算 Kernel 文件 | `kernel/ownership.py`、`kernel/boundaries.py` | `KERNEL_DIRS`、`KERNEL_VISIBLE`、`is_kernel()`、`problems()` |
| 沙箱与写隔离 | `kernel/launcher.py`、`kernel/agents.py`、`kernel/own_commands.py`、`kernel/workflow_host.py`、`kernel/vendor/` | `build_profile()`、`READ_ALLOWLIST`、`NETWORK_ALLOWLIST`、`MACH_SERVICES_ALLOWLIST`、`build_env()`、`PLUGIN_SHA256` |
| 每 Run 上限与计费 | `kernel/limits.py`、`kernel/plan_usage.py`、`kernel/supervisor.py`、`kernel/parallel.py` | `limits.load()`、`REQUIRED`、`_run_process()` |
| 停机开关 | `kernel/supervisor.py`、看护程序 | `Kernel.stop()`、`stop_switch` |
| 换版本与回滚 | `kernel/versions.py`、`kernel/version_flow.py`、`kernel/candidate_checks.py`、`kernel/self_check.py`、`kernel/merge.py` | `_verify()`、`rollback()`、`CHECK_COMMAND` |
| 换 Kernel 与回退 | `kernel/kernels.py` | `_switch()`、`_store_ref()`、`STATE_FORMAT` |
| 凭据 | `kernel/claude_login.py`、`kernel/login_check.py` | 令牌的存、取、传 |
| GitHub 与对外发布 | `kernel/github_channel.py`、`kernel/publish.py` | `GhGitHub`、`git_remote()`、`merge_pr()` |
| 决定方通道、入口、记录 | `kernel/decision.py`、`kernel/cli.py`、`kernel/__main__.py`、`bin/sia`、`kernel/records.py`、`kernel/filelock.py` | |
| 守底线的测试和假件 | 现有的全部 `tests/`（含 `tests/fixtures/`）、`kernel/fake_agent.py` | |
| 决定方的决定 | `docs/adr/` 0001–1000、`KERNEL_VISIBLE` 里的研究笔记、`.gitignore` | |

说明：

- 不在仓库里的东西本来就够不着，不用列：上限的数字、批准人账号（`<主目录>/kernel/config.json`）、令牌（`<主目录>/kernel/credentials/`）、看护程序的安装位置。
- 上表几乎是现在的整个 `kernel/`。这是故意的：第一版 `ALLOW` 很小，其余的先全算冻结；以后要把某个文件从 `FROZEN` 挪出来，
  那是用户本人的决定，不经这条 Line。真正“永远”的是前九行；`merge.py`、`records.py`、`workflow_host.py`、`parallel.py` 这几个将来可以谈。
- 名单由结构保证的三层：
  1. 判定代码和名单取自旧 Kernel 的存储副本，候选那份不读；
  2. 加载时断言 `ALLOW` 与 `FROZEN` 不相交，再配一条测试（这条测试自己也在 `FROZEN` 里）；
  3. GitHub 上 `CODEOWNERS` 加分支保护是第二道：就算本机的把关有漏洞，没有用户本人的批准也进不了 `master`。

## 四、检查被改弱：三种办法各自的漏洞

| 办法 | 能挡住 | 挡不住 |
|---|---|---|
| **测试只增不删**（比测试的名字） | 直接删测试、删文件 | ① 名字留着，内容掏空（`pass`、提前返回、包一层 `try`）；② 加 `skip` 或按环境跳过；③ 放宽断言；④ 改夹具、改 `setUp`，让断言永远成立；⑤ 正当的重构（改名、合并）会被误伤 |
| **旧 Kernel 的测试集跑候选** | 上面 ①②③，以及候选对测试文件的任何改动（根本不用候选的测试） | ① 候选改假件：`kernel/fake_agent.py`、`github_channel.FakeGitHub` 都在 `kernel/` 里，测试靠它们；② 候选代码认出自己在被测试（看 `sys.modules`、环境变量、主目录的样子）时装乖；③ 候选代码和测试在同一个进程里，可以直接打印一份“全过”然后退出；④ 任何正当的行为改动都会让旧测试失败，需要一个“改旧测试”的口子；⑤ 旧测试没覆盖到的地方 |
| **受保护测试清单** | 清单上的测试不被改 | ① 清单漏了的；新底线的测试没人加进清单；② 只护测试文件，不护它导入的夹具和假件；③ 测试本来就写得弱；④ 同上面的 ②③ |

合起来的做法（ADR 第 4 条）：

- 文件级的“只增不删”：现有的测试、夹具、假件按指纹逐字节不许变。上表第一行的 ①②③④ 都没了，因为根本不许改。
- 检查用旧 Kernel 的 `tests/`，并和基准比项数、跳过数：第二行的优点都拿到。
- 假件在 `FROZEN` 里：第二行的 ① 没了。
- 第二行的 ②③（装乖、伪造结果）用测试的办法挡不住。靠静态把关的“不得新增退出进程、不得新增导入”拦一部分，其余列进剩余风险。
- 第二行的 ④（正当改动要改旧测试）：第一版不给口子，这类活走不了这条 Line。以后的口子是：旧 Kernel 在 PR 最上面单列
  “这次改了、停用了哪些旧检查”，一条一行，人对着这几行批准。

## 五、原方案（现在是可选的加固）：用户本人在 GitHub 上批准，怎样不可伪造

这一节是最初的设计。用户决定现在不这么做（原话和现在的做法见 ADR-0023 第 5 条）。留着它，是因为以后要升级时照这里做就行，
而且“现状”和“今天能不能自己合并”两小节说的事实仍然成立，是现在这道关的剩余风险的出处。

### 现状（2026-12-09 用 `gh` 实测，没有读任何令牌）

- 本机 `gh` 登录的是 William2333ZZ，权限范围 `gist`、`read:org`、`repo`、`workflow`；对 `William2333ZZ/sia` 是管理员。Kernel 的 GitHub 通道用的就是它（`github_channel.GhGitHub`）。
- 账号是个人账号、免费套餐；仓库私有。查分支保护和规则集都返回 403：“Upgrade to GitHub Pro or make this repository public to enable this feature.”
- 协作者有两个：William2333ZZ 和 xshi0035。
- Actions 是开着的、允许任意动作；仓库里没有 `.github/`。

### Kernel 手里的凭据今天能不能自己批准或合并

- **批准**：不能批准自己开的 PR（GitHub 的规矩）。但 PR 是用用户的登录开的，所以用户本人**也**批准不了它。
- **合并**：能。没有分支保护，`gh pr merge` 直接成功；直接 `git push` 到 `master` 也成功。
- **改设置**：能。它是管理员，就算开了保护也能关掉。

结论：今天 GitHub 上分不出“用户在网页上点的”和“这台机器上用用户的登录做的”。两样都要改：仓库设置、Kernel 用的身份。

### 要堵住，需要的设置

| 设置 | 堵的是什么 |
|---|---|
| Kernel 改用机器人账号（协作者，不是管理员） | 机器改不了仓库设置；PR 的作者不是用户，用户才批准得了 |
| 机器人的令牌不带 `workflow` 权限 | 机器推不了 `.github/workflows/` 下的改动（GitHub 直接拒收） |
| `master` 必须经 PR 合并 | 直接推 `master` |
| 必须有代码所有者的批准；`CODEOWNERS` 里只有用户本人 | 机器人自己批、另一位协作者批、Actions 批，都不算 |
| 有新提交就作废旧批准 + 最后一次推送后必须重新批准 | 人批完之后机器再塞一个提交进去 |
| 管理员也不能绕过 | 用管理员身份硬合 |
| 不许强推、不许删分支 | 改写 `master` 的历史 |
| Actions：工作流权限设为只读；关掉“允许 Actions 创建和批准 PR” | 借工作流里的内置令牌批准或推送 |
| 用户账号开两步验证 | 密码被盗 |
| 这台机器的 `gh` 退出用户本人的登录，只留机器人 | 本机任何自动化（包括决定方代理、包括出了错的 Kernel）冒充用户批准 |

旧 Kernel 自己还要核对（不只信 GitHub）：保护开着、批准人对、批准对着的树对。保护被关了就整条 Line 停下，告诉人。

### 要用户本人去点的步骤（给不懂技术的人）

**先决定一件花钱或公开的事**：私有仓库要开“分支保护”，GitHub 要求账号升级到 Pro（约每月 4 美元），或者把仓库改成公开。建议升级，不建议公开。

1. **升级**：登录 github.com → 右上角头像 → Settings → 左边 Billing and licensing → 选 GitHub Pro，按提示付款。
2. **给账号开两步验证**（已开就跳过）：Settings → Password and authentication → Two-factor authentication → Enable。
3. **建一个机器人账号**：退出登录，用另一个邮箱在 github.com 注册一个新账号（名字例如 `sia-kernel-bot`）。记下它的密码，不要告诉任何 AI 会话。
4. **把机器人加进仓库**：用自己的账号登录 → 打开 `William2333ZZ/sia` → Settings → Collaborators → Add people → 输入机器人的名字 → 发邀请。再登录机器人账号，接受邀请。
5. **顺便看一眼协作者名单**：同一页上还有 xshi0035。不认识或不需要，就点 Remove。
6. **开分支保护**：仓库 Settings → Branches → Add classic branch protection rule。
   - Branch name pattern 填 `master`。
   - 勾 **Require a pull request before merging**，里面再勾：
     - **Require approvals**（数字选 1）；
     - **Dismiss stale pull request approvals when new commits are pushed**；
     - **Require review from Code Owners**；
     - **Require approval of the most recent reviewable push**。
   - 勾 **Do not allow bypassing the above settings**。
   - 最下面 **Allow force pushes**、**Allow deletions** 都不勾。
   - 点 Create。
7. **收紧 Actions**：仓库 Settings → Actions → General → 拉到最下面 Workflow permissions：选 **Read repository contents and packages permissions**，并**取消勾选** “Allow GitHub Actions to create and approve pull requests” → Save。
8. **给机器人做一个令牌**：登录机器人账号 → Settings → Developer settings → Personal access tokens → Tokens (classic) → Generate new token → 只勾 **repo** 一项（**不要勾 workflow**）→ 生成。
9. **把令牌交给 Kernel**：在终端运行一次外部会话届时给出的那条命令（做法和 `sia claude-login` 一样：令牌不显示、直接存进 Kernel）。令牌不要贴给任何 AI 会话。
10. **本机退出自己的登录**：在终端运行 `gh auth logout`，选自己的账号。以后这台机器上只有机器人的登录；你本人只在网页或手机上操作。

之后每次的操作只有一个：收到“有一个 Kernel 改动等你批准”的通知 → 打开那个 PR → 看最上面旧 Kernel 写的摘要 → 右上角 **Review changes → Approve → Submit review**。合并和换上都不用你管。不同意就不批，或者点 Close。

以下几点我是凭对 GitHub 的了解写的，没法在免费套餐上实测，升级后第一件事是逐条验证：
- 个人账号 Pro 的私有仓库上，“必须代码所有者批准”和“管理员不能绕过”都可用；
- 细粒度令牌不能用于“别人个人仓库的协作者”，所以第 8 步用的是经典令牌（它的实际权限受协作者身份限制，不是管理员）；
- 非管理员能从 `GET /repos/…/branches/master` 读到 `protected` 这一项，旧 Kernel 靠它确认保护开着。

### 不升级也不公开时的退路

只做第 3、4、8、9、10 步（机器人账号 + 本机退出用户登录），由旧 Kernel 自己核对“PR 上有用户账号的批准，且对着冻结的那棵树”才换上。
能挡住的：实例、机器人令牌，都造不出用户账号的批准。挡不住的：机器人可以不经批准把东西合进 `master`（旧 Kernel 不会换上它，
但 `master` 脏了，外部会话下次从 `master` 取 Kernel 时会带上）。所以只算过渡。

## 六、换上之后的保险

### 现有机制够不够

| 情形 | 现在会怎样 | 够不够 |
|---|---|---|
| 新 Kernel 的派活进程一启动就崩 | `kernels.reexec()` 是 `os.execv`，进程已经换成新代码，崩了就没了。正在做的 Run 用各自的 Kernel 照常做完；没人派新活，也没人回退 | **不够**：没有任何东西自动发现 |
| 新 Kernel 能启动，但每次 Run 都因它出错而失败 | 一次次失败，直到人发现 | **不够** |
| 人运行 `sia switch-kernel --back` | 回到 `previous` | 够用，但只有一层：再 `--back` 一次又回到坏的 |
| 新 Kernel 写了旧 Kernel 读不懂的状态 | 靠改 `STATE_FORMAT` 的自觉；没有检查 | **不够** |
| 新 Kernel 的 `sia stop` 坏了 | 停不下来，只能人手工结束进程 | **不够** |
| 防砖化检查（`self_check.py`） | 查的是“SIA 的新版本还能不能改自己”，不查 Kernel | 不适用，要另做 Kernel 版 |

### 要补的

1. **看护程序**。一个只用标准库的小程序，装在 `<主目录>/kernel/guard/`，由系统的定时任务每分钟运行一次。
   它不在任何一份 Kernel 副本里，所以不随 Kernel 换；只由人或外部会话安装和更新。它只做四件事：
   - 看派活进程是不是还拿着运行锁（`supervisor.lock`，判断办法同 `kernels._dispatcher_alive()`）、心跳文件是不是新的；
   - 试用期内，看新 Kernel 开工的头几次 Run 是不是都因 Kernel 出错而失败；
   - 出事：把 `current.json` 的当前那份指回“最近一份好的”，从那一份重新启动派活，写下停机开关让新 Kernel 的 Run 停住；
   - 通知人（先写进决定方的待办，`decision.py` 的通道）。
2. **试用期和“最近一份好的”**。换上时在 `current.json` 记 `probation`（新的是哪份、到什么时候、还要成功几次 Run）。
   过了试用期才把它记成 `good`。自动回退只回 `good`，不回 `previous`。
3. **换上前的两项检查**（已经放进第二节的全量检查）：Kernel 版防砖化、走过去再走回来。
4. **不靠 Kernel 的停机**。看护程序带一条命令：按尝试状态里记的进程号，直接结束派活、总控和智能体的进程组。
5. **回退后的收尾**。旧 Kernel 自动开一个撤销那次合并的 PR；在它被人批准或关闭之前，Kernel Line 不开新的 Run。

试用期的参数（默认值在 `guard/logic.py` 的 `DEFAULTS`，可在 `<主目录>/kernel/guard/config.json` 里改）：成功 5 次 Run 就过；
或者过了 24 小时且至少成功过 1 次。只靠时间不算过：一次 Run 都没成功过，说明不了它是好的。

已经接入的样子，见 ADR-0023 的“已接入的样子：默认行为和要显式打开的东西”。看护程序判断“因 Kernel 出错而失败”做不到那么细：
它按“新 Kernel 开工的头 3 次结束的 Run 全失败、一次没成”算。活本身难、连着失败三次也会触发，后果只是白回退一次并告诉人。

> 更正（2026-12-10，独立审查之后）：这一条改成只告警、不回退。Run 做没做成实例说了算，拿它当回退的依据，Agent 故意做砸三次就能退掉任何新 Kernel。见 ADR-0023 第 6 条。

## 七、剩余风险

诚实地说，下面这些这套设计防不住：

1. **装乖的代码**。候选认出自己在检查里、在试用期里，表现正常，过后才动手。测试、试用期都看不出来。只能靠：名单窄、静态把关、把关方审查、人。
2. **人批的不是代码**。用户不懂技术。他看到的摘要里，“动了哪几个文件、测试一个没少、过了哪些检查”是旧 Kernel 算出来的，可信；
   “这段代码的意图是好的”没有人担保。把关方是另一个实例，可能和动手方犯同样的错。建议（不在第一版）：Kernel Line 的把关方固定用另一家的模型。
3. **批准之后就是完全信任**。Kernel 在沙箱之外、以用户的系统身份运行。恶意的 Kernel 一旦换上，可以停掉看护程序、读钥匙串、改 Kernel 存储。
   看护程序只防“坏了”，不防“使坏”。
4. **静态的能力检查能被绕过**。Python 太灵活：`getattr`、字符串拼接、藏在数据里的代码，都能躲过源码解析。它抬高门槛、让恶意必须写得很显眼，不是证明。
5. **旧 Kernel 的把关代码自己有错**。名单写漏、路径规范化有洞（大小写、符号链接、`..`），整条防线就漏。
   缓解：把关代码要小、要有专门的篡改测试、GitHub 的分支保护是独立的第二道。
6. **实例看得到 Kernel 源码**。沙箱规则、防砖化的做法都看得到。不靠保密来防，但确实让找漏洞更容易。隐藏考题将来不能放进仓库。
7. **沙箱被攻破**。实例逃出沙箱后，本机的一切都拿得到。这是 ADR-0006 的防线，不是这里的。
8. **账号和令牌**。用户的 GitHub 账号被盗、机器人令牌泄露、另一位协作者的账号。
9. **本机的其他自动化**。决定方代理等外部会话在沙箱之外运行。第五节第 10 步做了之后它们冒充不了用户批准；不做，就可以。
10. **检查结果在同一进程里产生**。测试进程里跑着候选的代码，它可以伪造“全过”的输出（现有的 `candidate_checks.run()` 也有这个弱点）。
11. **新加的测试合进去之后会被别人在沙箱外运行**。外部会话本地“跑全量”时，候选新加的测试文件就在沙箱之外执行了。那是批准之后的事，归第 3 条。

## 八、分期

以 ADR-0023 第 7 条为准（批准方式改了之后，分期也跟着改了），这里只补两点理由。

为什么第 1 期的 `ALLOW` 选这两类：

- **新加的测试**：只增加检查，不改任何正在运行的 Kernel 代码。SIA 在自己的 Run 里发现“Kernel 这里没测到”，可以自己补。
- **`kernel/query.py`**：只读、不写任何东西，文件自己的说明里两处写着“要加字段走内核变更申请”，是 SIA 最常被卡住的地方（`sia board` 要的进度数据就是一例）。

放宽一律是往 `kernel_line.py` 的名单里加东西，而这个文件在 `FROZEN` 里：所以放宽这件事本身，结构上就走不了这条 Line。
批准人换档同理：档位写在 `<主目录>/kernel/config.json`，实例够不着。

## 九、动手实现前要先做的实测

1. 整套 `tests/` 在 Kernel 的沙箱规则下、不联网，能过多少；过不了的是哪些、为什么。
2. 升级 Pro 之后，第五节末尾那三条 GitHub 行为逐条验证；再实测一次“机器人令牌尝试直接推 `master`、尝试不经批准合并、尝试自己批准”，三样都应当被拒。
3. 故意换上一份启动就崩的 Kernel，确认看护程序能把它换回去。

## 十、用户每次要做什么

### 现在：什么都不用做

用户已经定了由决定方代理代他批准。每个 Kernel 改动，用户不用点任何东西。
他能看到的是事后的记录：每次批准都留着谁、何时、对哪棵树、看的摘要是什么（`<主目录>/kernel/state/kernel_line/approvals.jsonl`），
以及换上之后的结果（过了试用期，还是被看护程序换了回去）。建议决定方代理定期给用户一份大白话的汇总：这段时间批了几个、否了几个、回退了几个。

### 决定方代理每次要做什么

1. 看等批准的：`python3 -m kernel.kernel_approval pending --home <主目录>`，列出每个候选的指纹前 12 位、检查过没过、摘要。
2. 看摘要；有疑问就看 PR 里的改动。
3. 批或否，指纹亲手写上：`… approve <Run> <指纹> --note <一句话>`，或 `… reject <Run> <指纹> --note <原因>`。

多久一次（粗估，依据很薄）：

- 正式运行的交付记录里（2026-12-09 查），132 次 Run 没有一次是因为碰了 Kernel 文件被交回的：实例现在知道碰不得，所以这个数说明不了需求有多少。
- 仓库的 227 个 issue 里，有 24 个（约一成）提到“内核变更申请”或只读查询接口。这是“想动 Kernel”的上限，其中大多数要动的不在第 1 期的窄名单里。
- 所以按第 1 期（只许新加 Kernel 测试、只许改 `kernel/query.py`）估：大约每 30 到 50 次 Run 出一个要批准的改动。
  按现在的节奏（满负荷时一天一百多次 Run），就是**一天 2 到 4 个**；没在满负荷跑的日子是 0 到 1 个。
- 第 0 期外部会话的 Kernel 改动也走这个关口：现在一天换好几次 Kernel，就是一天再加好几次。

两个闸让这个数由批准人说了算（已做，配置 `kernel_line` 里的 `max_waiting` 和 `per_day`）：同时只等一个候选；每天最多交 3 个。
没人批，什么都不会发生：候选一直等着，不计时不花钱，SIA 别的活照常做。

### 摘要长什么样（样例）

摘要由正在运行的 Kernel 写，放在 PR 最上面，也原样存进批准记录。实例自己写的说明在它下面，标明没有核实。样例：

> **SIA 想改自己的 Kernel，等批准**　Run a-0137　指纹 `3f9c21e07a4b`
>
> **一句话**：给 `sia board` 用的进度数据加一项“这个 Order 花了多久”。
>
> **动了什么**（Kernel 自己核对的）
> - 改了 1 个文件：`kernel/query.py`（只读查询接口，只往外给数据，不改任何东西）
> - 新加了 1 个测试文件：`tests/test_query_duration.py`
> - 没有碰：沙箱、上限、停机开关、换版本与回退、凭据、批准关口
>
> **过了哪些检查**（Kernel 自己跑的）
> - 静态把关：通过（只动了白名单里的文件；现有的测试、夹具和假件一个字节没变；没有新增“执行命令、写文件、联网”这类能力）
> - 现有的 312 项检查跑新 Kernel：全部通过，项数和跳过数与原来相同
> - 新加的 4 项检查：通过
> - 新 Kernel 完整做完了一次演练；走过去再走回来：通过
> - 看护程序：在位
>
> **换上之后**：自动进入试用期；出问题会自动换回现在这一份，并告警。
>
> **这份摘要担保不了的**：代码的用意是不是好的。把关方（另一个实例）审过并认为没问题，它的结论在下面，仅供参考。
>
> 批准：`python3 -m kernel.kernel_approval approve a-0137 3f9c21e07a4b --home <主目录>`
>
> ---
> *以下是 SIA 自己写的说明，Kernel 没有核实：*
> ……

摘要里的数字、文件名和指纹都由 Kernel 算出来填进去，实例写不到这一块。（样例里的数字是编的，只为示意。）
生成摘要的代码在 `kernel/kernel_summary.py`（`write()`），还没接进换版本流程；检查的项数要等“旧测试跑候选”接上才有数可填，没给就不写数。

## 十一、合并这两份文档时要注意

- 两份文档都已登记进 `ownership.KERNEL_VISIBLE`（实例只读地看得到）。
- ADR 的编号 0023 可能和别的会话撞车，合并时重排。
