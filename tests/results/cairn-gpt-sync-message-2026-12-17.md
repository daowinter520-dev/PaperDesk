用户要求将GPT项目与本机SIA研究进度对齐。以下是2026-12-17已核验的交接记录，请纳入本对话后续研究背景；本次只同步进度，不启动实验、不生成新设计，简短确认即可。

1. 用户已选WSL源码为准：/home/daowinter/cairnsandbox-main（Ubuntu-22.04，daowinter）。Windows E:\lwy-1\prog\cairnsandbox-main为本机项目/提交入口，两份源码不自动同步。
2. 本对话的边界复验实际归档已核查：dual-task-boundary-results-boundary-20261215T015919Z-f8d068.zip，SHA256 c45fe678f23a94e6cbb35bf573bbba18e7aebc0b455e1bfc50415becddfdc0f5。8/9/10秒×20块×3策略=180成功记录、60完整配对，结果验证与清理标记通过，冻结预算1225.6044921875MiB与reference一致。独立复算四项配对均值和A延迟P95与归档一致；置信区间本次未独立复算。21个归档科学源码与当前WSL一致。
3. 边界均值（秒，按8/9/10秒）：B收益5.628/6.886/7.747；A延迟5.951/5.064/3.863；sum收益-0.323/1.822/3.884；makespan收益-1.781/-0.770/0.425。A延迟P95为10.385/6.316/5.290。均值转正不代表每次均改善。
4. SIA独立任务a-0001也已succeeded：capability180正式+90预热、wrapper20；pause8/9/10/11秒、120条/40配对、原135测试通过；数值复核、更正、独立终审和14270文件证据包已自动交付。此批与边界180/60为独立协议，禁止混用样本或校准。正式报告200ms elapsed开销已由原稿1.46%纠正为0.46%，原稿保留。
5. SIA原任务历史累计保守费用38.89226648元/50元。接入没有新增研究任务或SIA模型调用。后续每新任务默认50元，原连接OpenCode/deepseek-flash，输入2/输出8/缓存读0.04元每百万词元；续做不重置账本。
6. 用户约定后续由Codex澄清/适配/提交，SIA执行设计、实现、实验、分析、纠错、核验和交付，保持验收标准。Cairn本机项目已安装AGENTS.md、.sia-research.json、scripts/sia_research.py及docs/research/sia-research-context.md。直接在本机Codex cairnsandbox-main项目发起需求可读取这些约定；云端GPT不能直接操作本机WSL。
7. 当前SIA仅登记cairn-v1原两组实验（120/40）；180/60边界协议和游戏实验尚未接入SIA自动验收，需先适配执行器/报告核验/交付门控。游戏方向仍是调研设计，没有本机实测验收。后续优先考虑B驻留时间与A延迟约束，或另行明确游戏试点目标，不能套旧矩阵冒充新研究。

本机详细对齐记录：E:\lwy-1\prog\cairnsandbox-main\docs\research\sia-research-context.md；WSL同路径相对项目根。该文件为快照，不会自动更新云端对话。以上历史结果只能作研究背景，不得作为新任务的通过证据。
