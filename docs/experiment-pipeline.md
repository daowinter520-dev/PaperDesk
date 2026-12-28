# 自主实验

入口是 `sia experiment`。需求方给出研究目标和资源范围后，动手方设计实验、实现、运行、分析结果，
根据证据决定修复、重试或补充实验；独立把关方审查设计、实现和结论。需要人处理的事项持久保存，回答后续做。

第一版以 Cairn 的 `capability_bench` 与 `pause_tradeoff` 为真实案例。两组现有设计的必选阶段全部通过才算完成，
暂停策略使用 8/9/10/11 秒细扫、120 次正式测量和40个有效配对。可选 memory sweep 不包含在这次必选验收里。
实验的研究假设、对照、指标、配置和下一步由智能体决定；现有协议的阶段依赖与验收门槛由内核把守。

## 配置

已有 Ubuntu/WSL Cairn 部署示例：

```bash
python3 bin/sia --home "$HOME/.sia-exp" experiment init \
  --project "$HOME/cairnsandbox-main" \
  --model-home "$HOME/.sia-paper" \
  --budget-cny 50 --input-price 2 --output-price 8 --cache-read-price 0.04 \
  --cpu 8 --memory-mib 6144 --min-available-mib 2048 \
  --disk-gib 80 --minutes 480 --job-minutes 240 \
  --delivery-dir /mnt/e/lwy-1/prog/sia-master/.sia/experiment-delivery/automatic

python3 bin/sia --home "$HOME/.sia-exp" experiment probe
python3 bin/sia --home "$HOME/.sia-exp" experiment start '研究目标与验收要求'
```

Windows 入口自动转交默认 WSL，将盘符路径转换为 `/mnt/<盘符>/...`，参数按 argv 传递。
WSL、KVM、Docker、已有实验模板/层以及宿主 Python 环境必须可用；缺少权限、部署或容量时明确报告阻塞。
`probe` 不调用模型、不创建 VM。既有环境脚本仅由宿主读取，不复制给智能体。

`--model-home` 复用模型连接和受保护的密钥文件路径，不复制密钥。
价格单位为人民币/百万词元。金额、单价与验收约定保存在任务记录里，续做不会重置已花费用。
网关在请求前以文本字节数加协议余量预留输入、限制输出词元并预留输出费用；响应后按真实 usage 结算。
缺失 usage 或连接中断保守记账；并发请求共享预留账本；进程崩溃未结算的预留继续占用额度。
第三方网关实际账单与返回的 usage 仍应核对，价格由需求方提供。预算绑定登记模型。

`cpu` 和 `memory-mib` 限制宿主运行器的 CPU 亲和性、地址空间和可提交的 VM 配置；
节点容器及 Firecracker 的实际资源还由既有 Cairn 配置和协议的宿主容量检查约束，不能将它们宣称为整机硬配额。
正式作业前检查节点健康、JAIL、无其他 VM、磁盘及 WSL/Windows 内存余量。
不通过时保留现场，不删除其他任务的 VM。其他程序在测量期间启动任务会污染环境，应保持专用节点空闲。

## 设计与执行

动手方在 `experiment-plan.json` 写研究问题、假设、指标、控制变量、分析方法和实验图。
每项实验包含 `id`、`suite`、`stage`、`depends_on` 与 `inputs`。

```json
{
  "question": "固定条件下，不同工具负载的资源画像有什么差异？",
  "hypotheses": ["结果必须由真实测量支持"],
  "metrics": ["CPU核秒", "宿主和guest内存", "调用时延"],
  "controls": ["相同依赖层", "固定种子", "配对区组"],
  "analysis": "完整保留失败，按区组做配对分析",
  "experiments": [
    {"id": "unit-tests", "suite": "environment", "stage": "unit-tests",
     "depends_on": [], "inputs": {}},
    {"id": "doctor", "suite": "capability", "stage": "doctor",
     "depends_on": ["unit-tests"], "inputs": {"config": "eval/capability_bench/configs/smoke.json"}}
  ]
}
```

示例仅展示一项的形状；实际设计必须覆盖只读 `source/contract.json` 中的全部必选阶段，缺失或依赖有环会被拒绝。

动手方每轮写 `.sia/result.json`，请求 `experiment.action=run/review/finish/blocked`。
运行请求携带 `case`，不接受任意 shell 或 argv。每次执行前独立审查当前候选树，再由宿主生成固定命令。
输入使用项目相对路径，或 `@实验编号/产物相对路径` 引用当前版本已通过的作业。
普通阶段输入 `config`，分析输入 `batch`；暂停计划输入 `calibration`，smoke 输入 `plan`，main 输入 `plan/acceptance`。
wrapper 作业先调用 Cairn 原始 `freeze` 门控冻结自己的矩阵，通过后才运行生成的配置；冻结失败就保留失败，不启动测量。

宿主运行器持有 CP/Docker 权限，是实验部署的可信操作边界；它执行的是独立审查过的项目快照。
智能体会话继续使用现有 SIA 沙箱，不获得 Docker 套接字、宿主配置或 CP 凭据。
候选宿主代码具有部署权限，因此审查也要核对文件访问、资源归属及清理；这不等于对任意恶意项目代码的安全执行承诺。
环境修复可增加登记的 `environment.unit-tests/build-node/restart-node` 作业，修改冻结的验收文件会被拒绝。
`unit-tests` 固定运行能力组、远程执行、层和暂停组四份测试，不注入线上服务凭据；
保留实际命令、路径及原始JUnit记录，每份文件都须有实际执行且无失败。旧的仅两份测试收据需补跑。
已配置 Docker 访问权限的实验账号直接运行 Docker；适配原交互脚本时，仅其明确的 Docker 包装调用可跳过 sudo，
其他 sudo 调用会被拒绝，输入端关闭，不允许后台等待密码。宿主配置加载超时会保存为可恢复的阻塞。

实现/实验图变化后，旧版本的通过记录不再满足当前版本验收，必须重新校准和验证。
报告文字更新不使同一版本的测量失效。分析使用原始批次副本，旧证据保留。
固定宿主参数的等价输入写法、独立两组之间的纯排序调整可复用原测量，但必须用当前完整源码和受保护原计划
重新算出原始指纹；真实输入、源码、冻结输出别名、环境及组内依赖变化仍触发重新验证。原收据和数据不改写。
实验运行与智能体会话分离，宿主记录进程身份、退出码、原始批次和产物校验值。
中断作业保留为 incomplete，续做时检查残留，只使用匹配的进程身份发送退出信号，重新检查环境后使用新目录。
不将不同版本、失败重试或不完整批次拼成一次通过。

## 问答、状态与交付

```bash
python3 bin/sia --home "$HOME/.sia-exp" experiment status
python3 bin/sia --home "$HOME/.sia-exp" experiment events
python3 bin/sia --home "$HOME/.sia-exp" experiment answer 1 '回答或已完成的配置操作'
python3 bin/sia --home "$HOME/.sia-exp" experiment resume 1
python3 bin/sia --home "$HOME/.sia-exp" experiment wait-resources 1 --answer-question 2
python3 bin/sia --home "$HOME/.sia-exp" stop
```

`events` 返回可供聊天前端读取的任务、作业和待答问题。当前 Codex 会话读取这些事件，在聊天中转达问题，
将回答按问题编号写回并续做；SIA CLI 本身没有向一个已关闭的 Codex 会话推送或将其唤醒的接口。
没有答复时任务保持等待；答复后仍重新检查实际条件。

`wait-resources` 仅用于已确认是资源条件的指定问题：保持 WSL 运行，不调用模型，周期复检原有门槛；
满足后记录真实检测结果、回答该问题并续做指定的原任务。它不自动回答其他目标或取舍问题。
原任务因技术调用上限或检查点暂停、且没有待答问题时，可省略 `--answer-question`，达标后直接续做。
实验独立配置使用较宽的调用次数及单轮词元保护，避免继承默认80次调用或因长缓存上下文过早中断；
每条API请求仍先按原人民币总预算预留费用，调用次数配置不放宽费用、CPU、内存或时长上限。
本机 WSL 会在没有前台工作时停止，因此 Windows 空闲内存必须在完整 WSL/Docker 环境运行时测量。
Windows 内存读取使用内核持有的 `GlobalMemoryStatusEx` 小探针；首次通过系统自带 .NET 编译器构建，
后续直接读取，不在每次采样时启动 PowerShell/WMI。每次续做和智能体调用前都刷新环境证据，旧快照不作为开跑依据。
作业启动前若仅有 Windows 内存暂低且节点空闲，宿主先自动复检最多120秒；仍不满足才报告用户，门槛保持不变。

最终交付已内置：动手方提交finish后，宿主从有哈希收据的原始记录重新计算正式报告数值，再交独立把关方终审，
最后导出并核验完整证据包。上述步骤全部成功后才能返回succeeded。
正式报告数值由程序渲染；智能体原稿保存为REPORT.original.md。可识别的原稿表格/百分比差异写入report-audit.json，
其余自由文本留在原稿中，不被宣称为已自动证明的科学推断。

内置重算覆盖能力组与封装对比的全部汇总中位数/成功率、off/1s/200ms配对采样开销、
暂停组的配对完成时间、均值/中位数、固定种子的bootstrap区间及原始基线容差，JUnit计数由原始XML读取。
原始记录与分析CSV/校准收据不一致会拒绝finish并交回自主诊断；原稿转录错误由正式报告的确定性生成更正。
原始测量、锁定的验收材料、历史失败和被替代批次均保持不变。

交付包默认位于实例主目录的deliveries/a-NNNN，可用init的--delivery-dir设置父目录，Windows入口会转换该路径。
包内包含REPORT.md、REPORT.original.md、facts.json、report-audit.json、review.json、money.json、
experiment-plan.json、contract.json、delivery.json、全部当前有效阶段和history/历史作业的收据/已取证文件，
以及原始验收文件与图表。manifest.json绑定全部文件的SHA-256；不导出模型配置、密钥或智能体完整会话。
文件先复制到目标父目录下的私有暂存区，逐文件核对，完成后原子改名发布；中断续做复用已核对副本。
费用必须无未结算预留且不超过原上限；导出失败不能宣布完成。磁盘/权限问题持久提问，恢复后无需重跑测量或重复调用模型。
status/events会返回正式报告路径。succeeded的最后门控还会核验已发布包的完整性。

已完成的历史实验只需一次升级交付，仍用原任务、原数据和原费用账本，自动补做数值重算、独立终审与导出：

```bash
python3 bin/sia --home "$HOME/.sia-exp" experiment deliver 1 \
  --output /mnt/e/lwy-1/prog/sia-master/.sia/experiment-delivery/automatic/a-0001
```

已内置交付的任务再次执行deliver只会核验现有包；不覆盖已有异版本目录。未完成任务使用resume接续。

验收同时核对独立审查指纹、全部必选阶段、原始测量数量/唯一性/成功与清理状态、有效配对、基线质量及证据校验值。
能力组 main 沿用原设计 P4：180 次完整终态中保留真实 OOM/超时/命令或校验失败，报告全体失败率，
只有独立输出校验通过的记录计为成功；基础设施中断、漏跑或未清理不能通过。前置阶段及暂停组的40个有效配对仍要求成功。
退出码为0、`analyze.status=passed` 或结果包存在均不足以宣布完成。

## 验证

```bash
python3 -m unittest tests.test_experiment_delivery tests.test_experiments tests.test_experiments_runtime tests.test_boundaries -v
python3 -m unittest tests.added.test_gateway tests.added.test_opencode tests.test_opencode_limits -v
python3 -m unittest discover -s sia -t .
```

闭环集成测试使用实际 SIA 沙箱与假智能体，实验执行替身不生成真实性能数据。
两组真实 Firecracker 实验、模型规划质量和实际账单需要在真实部署中分别核验。

本机案例 `a-0001` 已于2026-12-17完成真实闭环验收：能力组180次正式测量、90次独立预热与20次封装对比均成功；
暂停组120次正式测量全部成功，形成40个有效配对，基线质量通过；四份原始测试合计135项，无失败或跳过。
任务沿用同一费用账本，首次实验验收时保守人民币记账38.53531544元 / 50元，无未结算预留；
49项流水线/运行器/边界检查及17项SIA规定检查通过，未声称全量内核检查通过。
WSL重启引发的校准runtime不匹配由智能体诊断后重做校准与其依赖阶段，旧失败批次保留。
模型凭据由用户恢复后，真实小请求验证、资源自动复检、分析、补测及最终审查在原任务中接续，费用不重置。
本地交付目录为 `.sia/experiment-delivery/a-0001/`，包含原始收据、数据、验收材料和SHA-256索引。
先前由当前聊天补做的报告核验与导出，现已移入受保护的宿主完成流程。
原智能体报告将200ms计算耗时开销误写为1.46%，内置重算器从原始配对记录得到
`0.004584638263436913 × 100`并生成0.46%的正式显示值；原始测量、验收文件及收据均未改写。
内置交付已在同一真实任务上执行成功：新增一次独立终审后，SIA自行重算报告、保留原稿和差异、
导出当前/历史证据并通过完整性门控，任务重新到达succeeded。累计记账38.89226648元 / 50元，无未结算预留，
逻辑模型调用总数116；测量未重跑。新自动交付目录为`.sia/experiment-delivery/automatic/a-0001/`。
66项针对性检查、17项SIA规定检查通过；测试包含重复导出失败后的问答续做、复制中断、校验叫停、
数据/清单损坏、未结算费用、符号链接及伪造恢复包。早先人工导出的目录保持不变。
