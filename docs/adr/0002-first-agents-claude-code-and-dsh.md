# 种子的智能体是 Claude Code；dsh 作为已验证可用的备件

种子里的动手方和把关方都是 Claude Code（ADR-0001）。dsh 已实测能无人值守工作，它的调用方式和隔离结论都保留下来作为备件：等 SIA 自己长出"接入第二种智能体"的能力时直接使用。Codex 本机未安装（ADR-0005）。

## 修订记录

- 2026-12-09 初版：第一版接入 Claude Code 和 dsh 两种，Codex 之后再接。
- 2026-12-09 修订：按用户决定，种子只用 Claude Code（见 ADR-0001 的修订记录），dsh 从"第一版的第二种智能体"降为备件。下面的实测结果保持不变。

## 实测（2026-12-09）

两者分别在空目录里无人值守地完成同一个任务：写 `fizz.py` 和 `test_fizz.py`，运行测试，只回复 PASS 或 FAIL。

- dsh：`dsh --profile headless --permission-mode workspace-write --approval-policy never "<任务>"`，退出码 0，回复 PASS，约 4 秒。思考过程输出到 stderr，最终答复输出到 stdout。`--json` 输出机器可读的事件流（含 token 用量，不含金额），`--session-id` 可以续接会话。
- Claude Code：`claude -p "<任务>" --permission-mode acceptEdits --allowedTools "Bash(python3:*)" Write Edit Read`，退出码 0，回复 PASS，约 10 秒。`--output-format json` 会报告每次调用的金额，`--max-budget-usd` 可以限定单次调用的花费。
- 两者生成的测试，记录者都另外运行复核过，均通过。

仍未验证：多步骤的长任务、失败或超时时的表现、多次运行的稳定性。这三项已作为种子规格（#1）的验收条件，只针对 Claude Code 验证。
