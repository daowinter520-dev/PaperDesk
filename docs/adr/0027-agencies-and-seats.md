# ADR-0027：一个 Kernel，几个 Agency；席位是带标签的东西

状态：**已审，按第二稿做第 1 步**（2026-12-10）。独立审查的结论是“照列出的改动做第 1 步，拆成三个 PR”，不重新设计；这一稿照着改。接在 ADR-0025（外部项目）上；改动点的行号对着 master `9a95dd8`。
0026 这个号留给还没合并的看护 Agent（分支 `kernel/keeper`）。

## 要解决什么

用户原话：“sia-console也没有 issues？”；“好像提单提错了”；“我的意思是不是可以再开一个 sia 他的目标是给 sia-console 运行？”“或者给一两个席位给这个项目”；
“然后席位要分类、分模型、分 harness（claude code 、codex 之类的）”；“席位之后我还可能有 opencode、pi、workbuddy 这种的，你要考虑多种席位上面可以按照标签选择”；
“还有跑在哪个机器上的这种逻辑，比如这台机器，之后还有其他机器跑了 codex 之类的”。

决定方代理据此定的（本记录照办，不再讨论）：一个 Kernel、一个席位池、一份套餐；SIA 和每个登记的项目各是一个 **Agency**；项目的单提在项目自己的仓库；
席位按配置固定分给 Agency，先不做借用；席位用开放的标签描述；远程机器只设计接口、不实现；没写新配置时行为和今天一模一样。

现状里和这件事有关的三个事实（都是这次查出来的）：

1. **“工位”现在不是真的位子。** 派活只数“空几个”（`parallel.py:211`），位子号由每个 Run 自己的进程在第一次调用智能体时才抢（`supervisor.py:280`），抢的时候没有锁；停下的 Run 续做时沿用旧号，不看有没有人。
   按正式记录回放：411 次占位（首次分配加续做）里有 27 次（12 次首次分配、15 次续做，涉及 23 个 Run）占的号上当时还有别的 Run。所以“给 console 一个席位”不能只在配置里加个标签，得先由派活进程定位子。
2. **编号到处只是一个数字。** 批准、占用、来源、待补做、分诊记录都用 `541` 这样的数字认单。一有第二个仓库，console 的 #3 和 SIA 的 #3 就是同一个键。
3. **Kernel 派活不看优先级。** `next_item` 取编号最小的；`p0/p1/p2` 只有 SIA 的选活规矩在用。

## 决定一：Agency 和它的队列

### 配置

在已有的项目登记上加一个键；不写就是 `"sia"`（今天的样子：单提在 SIA 仓库，用 `project:<名字>` 标签指过去）：

```json
"projects": {
  "console": {"repo": "William2333ZZ/sia-console", "branch": "main", "check": ["npm", "test"],
              "queue": "own"}
}
```

- 用 `sia project queue console own` 写；`sia project add` 重新登记时保留这个键（现在会整条覆盖，`projects.py:151`）。
- 仓库要开着 issue，而且是**私有**的。打开时查一次；以后**每次往这个仓库的单上写东西之前**再查，查到的结果最多用 60 秒。是公开的、或者查不出来，就不写：留言、标签、关单进这张桌子的待补做清单，建单的那一步算没做成。理由：Kernel 会往单上写分诊理由、Run 编号、决定方的答复，公开仓库里这些是对外发布；别人还能在公开仓库里提单，单的标题会进分诊材料。公开仓库以后要用，由用户另定。
- SIA 自己不用登记，名字是保留字 `sia`；项目不许叫 `sia`。

### 代码形状：一张“桌子”

新类型 `Desk`（新文件 `kernel/desks.py`，列进 Kernel Line 的 FROZEN），把一个队列要用的东西绑在一起：**名字、GitHub 通道、批准记录、待补做清单**。
`desks.of_run(k, a)` 给一次 Run 的桌子，`desks.sia(k)` 给 SIA 的，`desks.all(k)` 按顺序给全部（SIA 在前，项目按名字）。`kernel/` 里直接用 `workflow_host.channel(k)`、`Items(k.kernel_dir)` 的 43 行都改成从桌子上拿，
这样“拿 console 的编号去 SIA 的仓库关单”写不出来，不靠人记得。

这两个旧入口**留着**，是 SIA 那张桌子的薄别名：`tests/` 是 PINNED，7 个测试文件里有 14 行在用。由一条结构测试守着：`kernel/` 里除了定义它们的地方和 `desks.py`，一处都不许用。

一次 Run 开工时把桌子的名字和仓库记进自己的状态，中途改配置、删登记都不影响它收尾。

### 存在哪

| 东西 | SIA 的（不变） | 项目的（`queue: own`） |
|---|---|---|
| 批准和锁定 | `state/items.json` | `state/projects/<名字>/queue/<所有者>/<仓库>/items.json` |
| 待补做的 GitHub 写操作 | `state/github-todo.json` | `state/projects/<名字>/queue/<所有者>/<仓库>/github-todo.json` |
| Run 状态里做的是哪张单 | `item`（带 `number`） | `item` 是 `null`，另写 `order`（见下） |
| 交付记录、决定方待办、分诊记录里的编号 | `issue: 541` | `ref: "console#3"`，没有 `issue`（或为空） |

**必须分开存，不能在旧文件里加 `"console#3"` 这样的键。** 旧 Kernel 读 `items.json` 时对每个键做 `int()`，退回旧版会当场崩；
旧 Kernel 看到待补做清单里的 `{"op": "close", "issue": 3}` 会去关 SIA 的 #3。由此定一条**没有例外**的规矩：

> **旧 Kernel 会当成 SIA 编号去读的地方，永远不放项目的编号。** 每一种状态文件、每一种交付记录都算。

路径里带着仓库：登记改指到另一个仓库，原来那边的批准和待补做就不算数（`sia status` 列出来），不会批的是这个仓库的 #3、做的是那个仓库的 #3。

`STATE_FORMAT` 不加一：旧内核只是看不见新文件、新字段，不会误读。

#### 为什么项目的单不能放在 Run 的 `item` 里

第一稿留了这个例外，理由是“总控用的是 Run 开工时那份 Kernel”。审查指出它不成立：`parallel_attempts` 为 1 时，`sia resume` 在旧 Kernel 自己的进程里续做（`supervisor.py:500` 起），
收尾的旧 `settle_item` 会照 `item.number` 去关 SIA 的同号单，或给它标 `sia-failed`、撤批准。并行时若 Run 的那份 Kernel 副本不在了，也会退到旧代码（`kernels.code_root`）。

也不能只去掉 `number`：旧派活进程对每个有 `item` 的 Run 都取 `a["item"]["number"]`（`parallel.py:291`），缺了就崩。给一个假数字（负数、零）也不行，旧代码会拿它去调 GitHub。所以：

- 项目自己队列的 Run：**`item` 为 `null`**，单写在新字段 `order`：`{"desk": "console", "repo": "…", "number": 3, "title", "body", "labels", "blocked_by"}`。旧代码对没有 `item` 的 Run 一律当“没有工作项”：不占编号、不查重、不收尾、不碰任何单（全部用到处已逐个看过：`git grep '"item"' kernel`）。
- 编排方案照旧拿到数字：新的 `orchestrator_input` 把 `order` 放进发给它的 `item` 键（`sia/workflow.py:158` 等四处要用编号）。这条路旧 Kernel 不读。
- 只做到这里还有一个洞：旧代码会把它当成没有工作项的 Run **接着做**——看不到正文，也不核对锁定——还可能合并进项目。所以这种 Run 从开工起就带着 `project_refused: "这次 Run 的单在 console 仓库，要用 ADR-0027 之后的 Kernel 接着做"`。
  旧的 `projects._drive` 每次进来先看这个字段，非空就以失败收尾、什么都不动（`projects.py:640`）；新代码认得这一句，不当拒绝。
- 代价写明：退回旧 Kernel 后，用旧代码续做的那一个 Run 会作废，已开的 PR 留着没人关；但它的单在 console 的批准记录里还是“已批准”，换回新 Kernel 会自己重派。
- 新代码取单一律经一个函数 `desks.order_of(a)`；自有队列的 Run 取不到 `order` 就拒绝开工，不许悄悄当成没有单。

#### 按编号认单的地方（1c 全部改成按“桌子 + 编号”）

| 地方 | 做什么 |
|---|---|
| `workflow_host.py:1070` `duplicate_of` | 查重复派的 |
| `parallel.py:291`、`supervisor.py:652` | 哪些单有人在做 |
| `workflow_host.py:468` `_landscape`、`:523` `_sources_text` | 给分诊的材料：在做的、来源、前提 |
| `workflow_host.py:837` 起、`triage.py:267` | 分诊“并入 #N” |
| `workflow_host.py:1074` `filed_by` | 从交付记录反查来源 |
| `picking.py:124`、`:147`、`:199`、`:245` | 选活提出的单、没做成的、排着的、在做的 |
| `parallel.py:421`、`:437` | 空闲报告、停下报告里的 #编号 |
| `query.py:165` `RunInfo.item` | 看板：项目的单为空，另加 `ref` |
| `projects.py:191`、`supervisor.py:654` | `sia status` 的排队 |
| `supervisor.py:402` | 改判 |

带编号的事件：`attempt_started`（字段 `item`）、`work_picked`、`item_locked`、`item_approved`、`item_merged`、`approval_cleared`、`approval_withdrawn`、`label_rejected`、`amend_refused`、`amend_rejected`、`settle_failed`、`github_todo_added`、`github_todo_done`、`duplicate_closed`、`decision_traced`、`kernel_reach_flagged`、`triage_overruled`、`picking_*`、`screen_hit`、`order_*`，以及 `kernel_op` 里 `data` 带的 `issue` / `issues` / `parent` / `into`。
写法收在桌子上一个函数 `desk.ref(n)`：SIA 给 `{"issue": n}`，项目给 `{"ref": "console#n"}`；内核操作的 `data`、待重做的 `pending_op` 用 `desks.tag` / `untag` 来回换，编排方案看到的仍是数字。测试：一张项目单从批准走到关掉，扫全部交付记录和状态文件，任何叫 `issue`、`number`（在 `item` 下）、`parent`、`into` 的字段都不出现它的编号。

### 逐项说明

- **批准**：`sia approve 541` 照旧；项目的写 `sia approve console#3`（也认 `console:3`）。没写队列名的数字永远是 SIA 的，不猜。`queue: own` 之后，在 SIA 仓库里新批准带 `project:console` 的单会被拒，并说明该提到哪（`approve_and_lock` 里判，决定方批、Run 里批都一样）。
- **锁定**：规则不变。项目桌子上锁定的单一律记 `project: <名字>`，不需要标签。
- **优先级**：推后。每张桌子都和今天一样取编号最小的；标签照样能打，只是 Kernel 不看。
- **不派的**：`sia-failed`、没批准、没锁定、来源 Run 没结束、前提没关掉，每张桌子各判各的。同时带 `kernel-line` 的项目单照旧拒绝（ADR-0025）。
- **选活**：只给 SIA 选，只看 SIA 的队列和 SIA 的空席位；项目的单不再出现在“未关闭的工作项”材料里。进行中的项目 Run 仍列出来，照旧注明不动 SIA 的文件。
- **后续单、规格、任务单**：项目 Run 建的都建在项目仓库，`blocked_by`、“Part of #N”、分诊建议、并入，编号都是本仓库的。编排方案不用改，它看到的仍是数字。
- **问题**：决定方的待办仍是一个（`sia inbox`），每项写明属于哪个 Agency；答复留痕写到那张单自己的仓库。
- **分诊 Agent**：给它的材料换成那张桌子的单。它的判断依据（SIA 的目标、决定规则）不适用于项目，所以项目桌子上的每一件事**都上交决定方**，它最多给建议。
  例外（用户 2026-12-10 定）：内核配置 `decision_maker.triage.projects` 写成 `on`，项目 Run 提的后续单由它直接批，规则和 SIA 自己的单一样（ADR-0022 末尾）；默认 off。提问仍一律上交。
  这条由 Kernel 在 `TriageDecisionMaker` 里按 Run 的桌子判，不靠各处调用方记得传 `escalate`；提问和批准都算，包括“项目 Run 提了一张单、又建议把自己这张标成 ready”这条路。
- **项目仓库连不上、慢、回应得乱七八糟**（`kernel/project_queues.py`）：只停那一张桌子。并行时每个项目另开一个线程去看、去补做收尾，派活循环最多等 2 秒，没看完就先干别的；坏过的隔 30 秒再看。
  连着坏满 60 秒告诉决定方一次，好了再说一次（断一下就好的不打扰）；坏着的时候 `sia status` 一直写明。SIA 的仓库连不上仍是今天的处理。并行数为 1 时没有线程，项目仓库慢会慢在那里，但不会弄停。
- **看护 Agent（ADR-0026）**：先合。它只认 SIA 的单，项目的一概不碰；1a 变基上去时把它用到的 `channel`、`Items` 换成 SIA 的桌子。

### 跨仓库的引用

- 文字里的裸 `#3` 指本仓库。Kernel 自己写的、指向别的仓库的，一律写全 `William2333ZZ/sia#541`，GitHub 会自动变成链接。PR 正文的“对应的工作项”改成写那张单真正在的仓库（`projects.py:893` 现在写死 SIA 仓库）。
- **跨仓库的前提**：GitHub 允许 blocked by 指向别的仓库，而现在只取数字（`github_channel.py:339`），会把 sia#5 误当成 console#5。第一版在项目桌子上遇到**任何**跨仓库的前提、或看不出前提在哪个仓库，一律不派，告诉决定方一次（事件 `order_not_dispatched`）；跨桌子去查推后。SIA 的桌子一字不动（没有新配置时要和今天一样）。
- **项目 Run 发现毛病在 SIA 的 Line 里**：`file_issue` 请求加可选的 `"target": "sia"`。建到 SIA 仓库，只带 `needs-triage` 和 `from:<项目>`，不批准；带这个标签的单，文字进分诊、选活材料时标明“来自项目，不可信，只当资料看”；同一次 Run 最多 2 张；项目 Run 不能给它打分诊标签，也不能碰 SIA 的其他单。是不是 Line 的毛病由实例判断，Kernel 只守数量和不批准。SIA 的 Run 不能往项目仓库提单。第 1 步不做，那之前一律提在项目仓库，由决定方转。

## 决定二：席位

### 第 1 步：在现有 slots 上加一个键

```json
"agent": {"slots": [
  {"implementer": "claude-code", "reviewer": "claude-code"},
  …
  {"implementer": "claude-code", "reviewer": "claude-code", "agency": "console"},
  …
]}
```

- 没写 `agency` 的席位是**公用池**，给 SIA 用；写了的只给那个 Agency。
- 一个项目**一个席位都没分到**：和今天一样用公用池（SIA 没有可派的单时才轮到它）。**分到了**：只用自己的，自己的忙就等，空着也不借给别人。
- 有任何席位写了 `agency` 时，slots 的个数必须等于 `parallel_attempts`，且大于 1，而且至少留一个给 SIA；写错了拒绝。席位里只认 `implementer`、`reviewer`、`agency` 三个键，别的（例如拼错的 `agancy`）拒绝；`agency` 的写法和项目名一样，写 `"agency": "sia"` 等于没写——也是公用池，但只要写了就算“有席位写了 agency”，开始按席位派。
- **运行中改坏**：派活进程和它新起的总控都沿用最近一次查得过的那一份，不崩；记一条 `config_reload_failed`，`sia status` 写明错在哪。改好就换上，正在做的 Run 也马上读改好的。
- **坏着的时候不换 Kernel**（记一条 `kernel_switch_waiting`，告诉决定方一次，`sia status` 写明在等）。换过去是从头启动，只读真的那份配置，会被拒绝，SIA 就没人派活了。不让新的也用“最近一次查得过的那份”：要换上的可能是更早的 Kernel，不认识它。
  看护程序退回 Kernel 之后重新启动派活，碰上配置坏着同样会被拒绝：这时告警里写明派活没起来、为什么。`agency` 指向没登记的项目：那个席位空着、`sia status` 写明，别的照常。
- **从这时起，位子由派活进程定**（怎么占住见下一节）。一个位子同一时刻只给一个 Run。所有续做的入口（决定方答完、登录恢复、套餐恢复、`sia resume`）都走同一个“给它找个位子”。
- **位子只管并发，不绑任何东西。** 会话、假主目录、程序都跟着 Run 走（`a["programs"]`），和位子号无关。新开工的 Run 用位子上写的程序；**续做的 Run 拿自己 Agency 的任意一个空位**，不要求程序和位子上写的一样——要求一样会永远等不到。
  它的程序若正被闸挡着，照旧由 Run 自己停下等（`_plan_gate`）。
- 借用别的 Agency 的位子只有一种情形：这个 Agency 在配置里一个位子都没有了，而它有开了工的 Run 要续。走公用池，和没分席位的项目一样；新活照公用池的规矩。专门的 `seat_borrowed` 记录推后。
- **派活闸按 Agency 判**：今天只要还有一个能用的空位就去取活（`parallel.py:285`），Run 再自己挑位子（`agents.py:293`）。改成：每个 Agency 看自己的空位里有没有没被挡的。console 的席位被挡、SIA 的开着时，SIA 照常派、console 的单等着；反过来也一样。
- **运行中把 `parallel_attempts` 或席位改少**：在跑的 Run 留着位子直到总控退出，期间总数可以超过新的上限；空出来之后不再补。
- **没活可派时的先后**（公用池每空出一个位子就从头走一遍）：① SIA 的单；② 用公用池的项目的单；③ 选活。1b 里两种单还在同一个队列，①② 合在一起按编号取，和今天一样；1c 起按 SIA → 各项目（按名字）。SIA 一直有活时，用公用池的项目会一直等——要保证就给它一个席位。排在有席位的项目那里的单，不挡 SIA 选活（今天只要有批准了的单就不选，`picking.py:198`）。
- **打开的那一刻**：已经开工、还没调用过智能体的 Run 不自己挑位子，停下（`stop_kind: seat`）等派活进程给，给了自动接着做。
- 没有任何席位写 `agency`：今天的代码原路走，包括上面说的位子会重。不顺手修，免得“默认不变”说不清；修它就是以后把默认也换过来。
- 总共几个 Run 同时跑仍由 `parallel_attempts` 管；每个 Run 的时长、美元、调用次数上限，叫停、登录自检都不变。

#### 位子怎么占住：派活进程死在任何一刻都不会重

洞在这里：派活进程起了总控（续做），总控还没把状态改成 `running` 之前它死了。新的派活进程只看 `running`（`parallel.py:146`），看不见这个 Run，会把位子再给别人，甚至把同一个 Run 再起一遍。所以：

1. 起总控**之前**（新开工和续做都一样），把 `seat` 和 `seat_holder: {"token", "dispatcher": {派活进程号, 起的时刻}, "at", "worker": null}` 写进 Run 状态。起了之后派活进程不再写它，免得和总控互相盖掉。令牌经环境变量给总控。
2. 总控第一件事：核对令牌，对得上才把 `worker` 写成自己的进程号；对不上（已经换了一次新的）就退出，什么都不动。第 1、2 步都拿着 `state/seats.lock` 做；第 1 步拿到锁之后再看一遍位子和 Run 有没有被别人占了，占了就不写。开工时那份旧 Kernel 不认识令牌，不核对，照旧靠状态。
3. 位子算占着，只要下面有一条成立：
   - Run 是 `running`；
   - `worker` 写了、那个进程活着；
   - `worker` 还空着：这个总控就在当前派活进程手里、还没退出，或者 `at` 还不到 30 秒（前一个派活进程刚死，它起的总控可能正在启动）。
   都不成立，位子才算空，才许再起这个 Run。总控没接手就崩了的，派活进程收到它退出，位子就空出来，不会漏掉。
4. 每次重新起都换新令牌，晚到的旧总控对不上，自己退出。令牌对得上、但起它的派活进程已经死了而且过了 30 秒的，也退出：席位可能已经给了别人。

新开工那一段也有同样的洞：派活进程死了，新的会先把这个 Run 记成“停下”（`_recover`），而它的总控可能正要接手；靠第 3 条的 30 秒和令牌，位子不会给别人。
测试要正好杀在第 1 步和第 2 步之间（新开工、续做各一次），再起一个派活进程，查没有第二个总控、位子没有给别人；再测总控没接手就崩，位子会空出来。

### 以后：席位登记

```json
"seats": [
  {"id": 1, "harness": "claude-code", "machine": "local"},
  {"id": 6, "harness": "claude-code", "machine": "local", "agency": "console", "category": "frontend",
   "model": {"implementer": "opus", "reviewer": "opus"}, "tags": {"speed": "fast"}},
  {"id": 7, "harness": "codex", "machine": "local"}
]
```

- `id` 是正整数，登记后不变；删掉一个不会让别的改号。（第 1、2 步的席位号就是 slots 里的位置；第 2 步的事件一记下来，位置就成了历史，从那时起不许再往中间插、删，只许改末尾。）画图按 `id` 排，所以顺序固定。一个席位一套程序，动手和把关都用它（用户定的“自己写自己审”）；要拆开写 `"roles": {"reviewer": {"harness": "codex"}}`，旧配置里的混搭靠它原样表达。
- **标签**就是键值对。Kernel 认识的五个：`harness`、`model`、`machine`、`agency`、`category`；`tags` 里随便加，Kernel 不解释，只用来匹配和记录。前三个是事实，由登记表定，`tags` 里不许重名。
- **要求**：`{"implementer": {"harness": ["codex"], "category": ["frontend"]}}`，每个键写允许的值；席位没有那个标签就算不符合。v1 只能由配置按 Agency 写（`"needs"`）；写在 Order 里、锁定时一起锁，是以后的事。不写就是没有要求。
- **替补**：代替写死的“另一家”（`agents.py:260`）。某个席位的程序被闸挡着，就按 `id` 顺序找下一个符合要求、空着、没被挡的席位；没有就等。
  只有不经派活进程开工的（`sia run`、并行数为 1）才在原席位上换程序：按席位顺序取第一个符合要求、没被挡的程序。只配两家时，这和今天的结果一样（有测试对照）。
- 旧的 `agent.adapter` / `agent.slots` 一直认：读进来翻译成席位（第 n 个 → `id: n+1`）。两样都写就拒绝启动，不猜以哪个为准。

### 程序（harness）登记：加第三家等于加一份说明

每家一个文件 `kernel/harnesses/<名字>.py`，交出同一个 `Harness`，别处不许再按程序名写分支：

| 它要回答的 | 今天散在哪 |
|---|---|
| 名字、给人看的叫法、用哪份套餐额度、报不报美元 | `agents` `records` `plan_usage` `publish` 各一份 |
| 怎么启动、怎么读结果、提示要怎么改写 | `agents` 的适配类 + `launcher` 的 argv |
| 各角色默认用什么模型 | `launcher.MODELS` / `CODEX_MODELS` |
| 沙箱里另外要放行什么（文件、系统服务、端口） | `launcher.READ_ALLOWLIST`、`_codex_rules` |
| 假主目录怎么准备、续会话留哪些文件、调用后要收回什么 | `launcher.prepare_state`、`adopt_codex_login` |
| 怎么算登录好了、怎么自检、坏了让人做什么、登录怎么交给实例 | `login_check`、`supervisor` |
| 怎么认出额度用完、登录失败；怎么读额度和词元 | `agents` 的两个正则、`plan_usage` |
| 沙箱里有没有 Agent 工具、技能怎么用 | `agents.CODEX_PREAMBLE` |

派活闸、登录自检按程序分开：一家登录坏了只停它的席位。现在是全停（`parallel.py:240`、`:289`），多一家不常用的程序就会拖垮全部。

**加一家程序的步骤，缺一步它的席位就不开，也不会被替补选中：**

1. Kernel 改动：写说明文件和假件，走现有的内核变更和独立审查。说明里逐条列出要的放行，每条写明为什么、有什么风险（格式照 `launcher.READ_ALLOWLIST`）。
2. **用户决定放行**：`sia harness show <名字>` 用大白话列出全部放行、要什么登录、占哪份套餐；`sia harness allow <名字>` 记下同意，连同这份放行清单的指纹。清单以后变了，同意自动失效，席位停下再问。指纹算的是 Kernel **实际生成出来的**沙箱规则、环境变量和启动参数（把路径换成占位符），不是说明文字：只改规则、不改说明，也会失效。实例写不了配置，自己批不了。
3. **用户做登录**：本人在终端做，Kernel 不经手密码。登录放 SIA 专用的位置，不用用户自己的那份。
4. 隔离篡改测试对这家程序全跑一遍；真机走一单。
5. 才能在 `seats` 里写它。

`claude-code`、`codex` 视为已同意（它们今天就在用），指纹写死在代码里作为起点。

## 决定三：机器只留接口

`machine` 是标签，v1 只有 `"local"`；写别的值拒绝启动。现在一次调用的全部动作收进一个接口 `Machine`，本机实现就是把 `_run_process` 那段搬过去，不改行为：

| 接口 | 本机 | 远程要补什么 |
|---|---|---|
| `put(现场) / get(现场)` | 什么都不做 | 传过去、传回来。传回来的当不可信内容收：用 ADR-0025 那套落树（查路径、不跟随链接、查同名），不用 rsync / scp 直接覆盖 |
| `run(实例, 命令, 标准输入)` | `sandbox-exec` | **沙箱要在那台机器上重新立起来、重新证明**：macOS 的规则 Linux 用不了。没有对应的隔离测试在那台机器上全过，这台机器就不能登记 |
| `kill(实例)` | 杀进程组 | 断网时杀不到，所以那边要有自己的看守：和 Kernel 断开满 N 秒、或到了时长上限，自己杀掉 |
| `alive(实例)` | 看进程号 | 心跳带租约：租约没过期之前，Kernel 不许把这个 Run 当成死的重派，否则两边同时做 |
| `login(程序)` | 专用登录目录 | **凭据留在那台机器上**，Kernel 只问“好不好”，不传、不存、不读 |
| 每 Run 上限 | Kernel 计时 | 两边都计，先到先停；用量由那边报，按不可信数字处理，Kernel 自己另数调用次数 |

不变的底线：推送、合并、批准只在 Kernel 这台机器上；GitHub 凭据不出这台机器；交付记录只由 Kernel 写。还有一条现在就要承认：远程机器的管理者能改那边的一切，所以远程的“检查通过”不能算数，**检查永远在本机再跑一遍**。
额度闸要改成按“套餐账号”记，而不是按程序：两台机器登同一个账号共用额度，登不同账号则不共用。加一台机器照样走上面“用户决定放行 → 用户做登录 → 测试”那几步。

## 决定四：给时间线用的记录

Run 状态加 `agency`、`seat`（从 1 起，等于 `slot + 1`）、`seat_tags`（开工时的标签快照，之后改配置不改历史）。程序和模型的标签取自 Run 实际用的，不取位子上写的：续做的 Run 可能坐在别家的位子上。新事件：

| 事件 | 内容 | 什么时候 |
|---|---|---|
| `seats_configured` | 全部席位和标签 | 派活进程启动、配置变了 |
| `seat_taken` | `seat`、`agency`、`attempt`、单（`issue` 或 `ref`）、标签快照 | 派出或续做 |
| `seat_released` | `seat`、`attempt`、`status` | 总控退出 |
| `seat_idle` | `seat`、`why`、`waiting`（别的 Agency 排着几张） | 空着的原因变了时记一条，不按轮刷 |

`why` 是：`no_work`（自己的队列空）、`gate`、`login`、`github`、`draining`、`stopped`。
**要不要做借用，以后看一个数**：某席位 `no_work` 同时别的 Agency `waiting > 0` 的累计时长。派活进程没在跑的时间不算空闲（由 `serve_started` 和 `idle`、崩溃后的下一次启动推出）。

`kernel/query.py` 的 `progress()` 给席位和 Run 加同样的字段，都加在末尾、带默认值，SIA 现有的看板不用改。console 项目照样读不到 Kernel 存储（ADR-0006）：它拿 `sia board` 那条路导出的数据；导出什么格式是 console 下一单和 SIA 的事，不在这里定。

## 从今天迁过去：把 console 换到自己的队列

**换之前**，这四样都要成立：

1. 正在运行的 Kernel 已经是带 1c 和它的补丁的那一份；`sia status` 里没有“内核配置现在有错”。
2. 没有 console 的 Run 在做、停着、等答复。有就等它做完，或 `sia abandon <第几次>`。
3. SIA 仓库里没有已批准、还开着的 console 单。第 4 步的命令会查这两条，不成立就拒绝，并列出是哪几张。
4. sia-console 是私有的、开着 issue（2026-12-10 查过，两样都是）。

**换**，按这个次序：

1. 列出 SIA 仓库里还开着的 console 单（2026-12-10 是 #578、#584）：
   `gh issue list -R William2333ZZ/sia --label project:console --state open`
2. 每张在 sia-console 照抄一张：标题、正文照抄，正文末尾加一行“原在 William2333ZZ/sia#578”；不加 `project:console` 标签，有前提的改成指 sia-console 里的单（前提在别的仓库的不会派）。
   不用 GitHub 的“转移 issue”：编号会变、评论跟着走，不如重建干净。
3. 旧的留一句“挪到 William2333ZZ/sia-console#N”，关掉。
4. `sia project queue console own`。不用停 `sia serve`，派活进程自己重读。**不要手改配置**：手改不查上面那几条。
5. 想保证 console 随时有人做，再给一个席位写 `"agency": "console"`（决定二）；不写就用公用池，SIA 没有可派的单时才轮到它。先确认第 4 步没问题再动这个。

**标签不用先建**：Kernel 要用的（`ready-for-agent`、`sia-failed`、`needs-triage`、`sia-spec`、`sia-ticket`）在 sia-console 里没有时，它用到的时候自己建。

**查一遍**：

1. `sia status` 里有“console 的队列（William2333ZZ/sia-console）：没有排着的”，没有“看不了”。
2. 在 sia-console 建一张很小的单，`sia approve console#N`：回话里写明是 sia-console 的哪一张，GitHub 上那张带上了 `ready-for-agent`。
3. 它开工以后 SIA 的单照常派；做完以后关的是 sia-console 的那张，SIA 仓库同号的单没有变化。
4. 随便一张带 `project:console` 的 SIA 单，`sia approve` 会被拒，并说该提到哪。

以后 console 的单要人批：SIA 的选活和看护 Agent 都只管 SIA 仓库的单，不会替它挑、也不会替它批。

**退回**：

- 只退队列：`sia project queue console sia`。正在做的 console Run 照旧做完，关 sia-console 的那张；批准了还没做的不再派，`sia status` 列出来，批准记录留着，再换过去接着派。要在 SIA 仓库做的，重新照抄一张，带 `project:console`，批准。
- 还要退 Kernel：先做上一条，等 console 的 Run 都了结，再 `sia switch-kernel`。没等的话，旧 Kernel 碰到停着的 console Run 会按失败收尾，不合并、不碰 SIA 的单，已开的 PR 要人关。

手改配置硬换过去、那时还有旧式 Run 在做的：它照旧做完、关 SIA 仓库的那张；它提的后续单建到 sia-console，不再在 SIA 仓库建规格、任务单，也不再为这些问决定方。

## 分几步

每步单独能合，不写新配置就和今天一样。都用假智能体、假 GitHub；每步一个分支，`kernel/` 改动尽量在 600 行以内，逐个独立审查、合了再做下一个。

| 步 | 做什么 | 怎么验 |
|---|---|---|
| **1a** | `Desk`，只有 SIA 一张；旧入口留别名。行为零变化 | 全量测试一行不改全过；结构测试：`kernel/` 里没有裸用 |
| **1b** | slots 的 `agency`、派活进程定位子。**单还是提在 SIA 仓库、用标签指**——做完这步 console 就有自己的席位 | 下面 1–5 |
| **1c** | `queue: own`、`sia approve console#3`、每张桌子自己的状态 | 下面 6–11 |
| 2 | 时间线记录：四个事件、Run 状态的标签、`query.progress` | 回放事件能还原每个席位每一段；空闲原因对得上 |
| 3 | 席位登记 + 程序登记：只搬家，行为不变；登录和派活闸按程序分开 | 旧配置翻译前后逐条对照；加一个测试用的第三家假程序，除了它自己的文件和登记，别处一行不改 |
| 4 | 标签匹配：`needs`、替补、模型按席位 | 挡住一家后新活落到哪个席位 |
| 5 | `file_issue` 的 `target: "sia"`（要 SIA 一侧配合提示词） | 超过 2 张、给它打标签、SIA 往项目提单都被拒；材料里标了不可信 |
| 6 | `Machine` 接口，只有本机 | 全量测试不变 |

第 3 步动沙箱启动的代码，是风险最大的一步。**推后、不在上面任何一步里的**：项目队列按优先级、跨桌子的前提、`seat_borrowed`、借用、远程机器。

**“没有新配置就不变”怎么守**：每处新行为都挂在“有席位写了 `agency`”或“这张桌子是 `queue: own`”上，两个条件都不成立时走原来的代码。加一条测试：同一段剧本，配置里没有这两个键时，`items.json`、待补做清单、派活次序、交付记录（去掉时间）和改之前录下的一字不差。

**1b 的测试**：

1. console 席位忙、SIA 席位空：console 的第二张等着；反过来也一样。没分席位的项目用公用池。
2. 没活时的先后：SIA 的单 → 公用池项目的单 → 选活；只有 console 席位空着时不起选活；排在 console 的单不挡选活。
3. 一个位子不会同时有两个 Run：同时派、同时续、派活进程重启接管；**正好杀在“写了位子、总控还没接手”那一刻**；晚到的旧总控自己退出。
4. console 的席位被闸挡着、SIA 的开着：SIA 照派；反过来也查。
5. 运行中把并行数改少、把席位改给别的 Agency、登记写错：在跑的不受影响，SIA 照常。

**1c 的测试**：

6. SIA 和 console 各有一张 #3：批准、派活、关单、标失败、撤批准、留痕、补关、并入、改判，互不影响。
7. 编号规矩：上面说的扫全部记录那一条。
8. **用上一版 Kernel 的代码**读新 Kernel 写过的主目录：`status`、并行的 `serve`、并行数为 1 的 `resume`，都不崩；SIA 的单一张没被动；那个项目 Run 以失败收尾、没有合并。
9. 仓库变成公开、查不出来：不往单上写，进待补做；变回私有后补上。
10. 分诊开到 `on`、没写 `triage.projects`：项目的事一件都不自动生效，包括 Run 给自己提的单打 ready。
11. console 仓库连不上、被删：SIA 照常派活。跨仓库的前提：不派、说明原因。

## 会怎么出错

| 会出什么事 | 怎么防 / 出了怎样 |
|---|---|
| 拿项目的编号去动 SIA 的单（关错、撤错批准） | `Desk` 让写法上拿不到，结构测试守着；1c 测试第 6 条 |
| 退回旧 Kernel 时误读新数据 | 分开存；没有例外的编号规矩；1c 测试第 7、8 条 |
| 决定方打错：`sia approve 3` 批到 SIA 的 #3 | 不带名字的永远是 SIA 的；回话写明批的是哪个仓库、标题是什么 |
| console 的席位大半天空着 | 定好了先不借。`seat_idle` 记下浪费多少，拿数据再定 |
| 套餐还是一份：console 用多了 SIA 停 | 席位只管并发，不管额度。撞限时两边一起停、到点一起恢复，和今天一样 |
| 一个项目连着失败，按程序计数把 SIA 的 Claude 也停了 | 第 1 步仍合在一起数（更严的一边）。第 3 步改成“程序 + Agency”分开数 |
| 只有一个席位，Run 停在半路等决定方 | 停下的不占位子，别的单接着做；答完再找位子 |
| 配置改错，把 SIA 的席位全给了项目 | 拒绝（运行中改坏就沿用改之前的）。不然 SIA 停在半路的 Run 没有位子可接，`sia resume` 会一直干等 |
| 项目改名、删登记，批准记录成了孤儿 | `sia status` 列出来；登记回来就接上。不自动删 |
| 项目仓库从私有改成公开 | 每次写单之前查（结果最多用 60 秒），公开或查不出来就不写；剩下最多 60 秒的窗口，接受 |
| 多一张桌子多一份 GitHub 请求 | 只在那个 Agency 有空席位时看，每 60 秒一次，和今天 SIA 的频率一样 |

## 打开和退回

- **打开**：旧 Kernel（1b 之前）起的、正在做的 Run 不认识令牌，只靠“接管”和 30 秒的等待保护。要最稳，等它们做完再写 `agency`。
- **退回 1b 之前的 Kernel：先删掉所有 `agency`。** 旧的 `Team.assign` 会照抄整个席位：console 的席位会被 SIA 用掉，Run 的 `programs` 里还会多出一个叫 `agency` 的“程序”。

## 没验证的

- `gh issue view --json blockedBy` 在跨仓库前提时给不给仓库名：两个仓库里现在一张带前提的单都没有，看不到真样子。所以第一版看不出来就不派。
- 位子重号的 27 次是按事件回放推出来的（审查方独立复算过），没有在运行时复现。
- sia-console 仓库里没有 SIA 用的标签（`needs-triage` 等），Kernel 现有的“用到就建”应当够用，没在真仓库上试。
- 第 1b 步“总控 30 秒内一定接得了手”是估的（实际是启动一个 Python、读配置，一两秒）；真慢过 30 秒时，晚到的总控会退出（令牌对不上，或起它的派活进程已经死了），多花一次启动，不会重。

## 要决定方代理知道的两点

1. **词汇**：`GLOSSARY.md` 写的是“Agency：整个部门，即 SIA 本身”，是用户确认过的；这里把每个项目也叫 Agency，意思变宽了。`GLOSSARY.md` 归 SIA，我没动，要的话请另开一单。
2. **公用池规则是我定的**：没分到席位的项目用公用池，而不是不派。因为“没有新配置时和今天一样”要求如此。

## 附：今天写死“只有两家程序”的地方

`kernel/`，行号对着 `9a95dd8`。标 ★ 的是真会挡住第三家的，其余改个名字或文案就行。

| 位置 | 写死了什么 |
|---|---|
| `agents.py:54、118` | ★ 读结果只有 Claude、Codex 两种格式 |
| `agents.py:154、163` | ★ 额度用完、登录失败的正则按两家的说法写 |
| `agents.py:174–190` | ★ 技能前缀、Codex 专用的说明和提示改写 |
| `agents.py:203–254` | ★ 四个适配类 |
| `agents.py:258` | ★ `INSTANCE_PROGRAM`：程序 → 沙箱里按哪家准备；没有的直接 KeyError |
| `agents.py:260、300` | ★ `OTHER`：替补写死“另一家” |
| `agents.py:261` | `ROLES` 两个角色（不是程序，但 slots 的形状靠它） |
| `agents.py:315` | 给人看的叫法（第一份） |
| `agents.py:326–336` | ★ `_adapter`：四个名字之外拒绝启动 |
| `launcher.py:36、58` | ★ 两家程序本体的位置 |
| `launcher.py:49、61` | ★ 各角色用什么模型，两张表 |
| `launcher.py:70、74` | ★ Codex 的登录文件、偏好设置域 |
| `launcher.py:75` | `PROGRAMS` 两个名字 |
| `launcher.py:181、340` | ★ 放行 Claude Code 本体（对每个实例都放，不分程序） |
| `launcher.py:280` | ★ `Instance.program` 默认 claude-code；编排方案、检查、自己的命令也靠这个默认值 |
| `launcher.py:287、323、327、345、385` | ★ `== "codex"` 的分支：登录目录、上级目录、附加规则 |
| `launcher.py:390` | ★ `_codex_rules` |
| `launcher.py:412、431、432` | ★ 环境变量里两家各自的设置（对每个实例都设 Claude 的） |
| `launcher.py:462–466、479–483` | ★ 续会话留什么、假主目录准备什么 |
| `launcher.py:486、499、512、530、534、538、583` | ★ 各家专用的函数 |
| `launcher.py:576` | ★ 会话编号只认 UUID，第三家不一定是 |
| `supervisor.py:187` | 哪些程序要先校验技能副本 |
| `supervisor.py:189–193` | ★ Codex 没登录就整个 SIA 不启动 |
| `supervisor.py:198、202` | ★ 钥匙串、Codex 登录目录各一个属性 |
| `supervisor.py:814` | ★ 记模型名：只给 Codex 补 |
| `supervisor.py:897` | `_new_instance` 默认 claude-code |
| `supervisor.py:917` | ★ 只给 Claude Code 传登录令牌 |
| `supervisor.py:1000、1074` | ★ 查 `INSTANCE_PROGRAM`，Codex 才给登录目录（两处一样的代码） |
| `supervisor.py:1021、1025–1029` | ★ 收回 Codex 登录；读额度和词元：不是 Codex 就当 Claude |
| `supervisor.py:1098` | ★ 分诊的词元只记 Claude 的 |
| `login_check.py:26` | `REAL` 两个名字 |
| `login_check.py:64` | ★ 该怎么登录：不是 Codex 就当 Claude |
| `login_check.py:79、114、132–137` | ★ 两家各自的自检；别的名字一律当假程序、算通过——第三家会被误判成登录正常 |
| `plan_usage.py:36、37` | `PROGRAM`、`PLAIN` 两张表 |
| `plan_usage.py:56–160` | ★ 两家各自读额度、读词元 |
| `plan_usage.py:228` | ★ 只给两家设调用次数上限；`supervisor.py` 的 `_plan_gate` 查不到就**不设上限**——第三家会没有每 Run 调用上限 |
| `records.py:72、73` | 叫法（第二份）、`NO_DOLLARS` |
| `records.py:143、152、161` | 没记程序的旧记录当 Claude Code（旧数据，保留） |
| `query.py:202、204` | 同上 |
| `publish.py:50、432` | 叫法（第三份） |
| `projects.py:45、593` | `FAKE_PROGRAMS`：不在表里的都当真程序（第三家是安全的一边） |
| `gates.py:1–20、32` | 按程序一道闸，不分账号、不分机器、不分 Agency |
| `claude_login.py 全文` | ★ Claude 专用的登录 |
| `fake_agent.py:18、116、130` | 假件两种格式 |
| `kernel_line.py:85` | 受保护清单里逐个写文件名，新的 `harnesses/` 要加进去 |
| tests/：test_codex、test_gates、test_kernel_switch、test_plan_usage、test_publish、test_projects | 用到两家名字的测试；PINNED，不改，只加 |

`guard/`、`bin/` 里没有；SIA 可改的 `sia/` 里只有一处测试数据提到 Codex，不受影响。
