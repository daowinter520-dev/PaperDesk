# 套餐用量的实测记录（任务单 #38，2026-12-09）

SIA 的实例跑在用户的订阅套餐上，用户不按美元付钱。这里记下两家各自怎么报套餐额度、在哪读、读数长什么样。都是实测，测试里钉住了字段（`tests/test_plan_usage.py`；真实调用的一项在 `tests/test_live_claude.py` 的 `LivePlanReading`，要 `SIA_LIVE=1`）。

## Claude Code

- **在哪：** `--output-format stream-json` 的输出里，每次调用都有 `rate_limit_event` 事件。实测正式运行的全部记录：每次调用至少一条。
- **长什么样**（正式运行记录里的原样）：

  ```
  {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 1797084000,
   "rateLimitType": "seven_day", "overageStatus": "rejected", "overageDisabledReason": "out_of_credits",
   "isUsingOverage": false, "unifiedWindows": {"seven_day": {"utilization": 0.61, "resetsAt": 1797084000, "status": "allowed"}}}}
  ```

- **有哪些窗口：** 这个账号现在只报 `seven_day` 一个窗口（用户的套餐）。`unifiedWindows` 是一张表，有五小时窗口时会多一项 `five_hour`。内核按表读，不写死窗口名。
- **读数多久更新：** 每次调用都报一次，是调用时那一刻的数。正式运行一天之内从 0.45 涨到 0.61，粒度是 0.01（一个百分点）。
- **用完时：** `status` 不再是 `allowed`（`allowed_warning` 表示快到了，仍可用）。调用会报错，报错说法见 `agents.QUOTA_EXHAUSTED`。内核两样都认。
- **这次调用的词元数：** 结果行的 `model_usage_since_last_result`，按模型分开、含子智能体，字段有 `inputTokens`、`cacheReadInputTokens`、`cacheCreationInputTokens`、`outputTokens`。
  - 结果行的 `modelUsage` 是整个会话的累计数，续会话时会重复算，所以不用它。
  - 结果行的 `usage` 只是最后一轮的。
- **读数是整个账号的：** SIA 之外的用量、同时进行的别的 Run 的用量都算在里面。

## Codex

- **事件流里只有词元数：** `codex exec --json` 的 `turn.completed` 带 `usage`，没有额度读数。
  - 实测一次极小调用：`{"input_tokens": 16332, "cached_input_tokens": 13696, "cache_write_input_tokens": 0, "output_tokens": 5, "reasoning_output_tokens": 0}`。
  - `cached_input_tokens` 是 `input_tokens` 里从缓存读入的那部分。内核拆开记：新输入 = input − cached，缓存读入 = cached。
- **额度读数在它自己的会话记录里：** `CODEX_HOME/sessions/<年>/<月>/<日>/rollout-…-<会话号>.jsonl` 的 `token_count` 事件。
  - 这次调用的原样（credits 一项略去）：

    ```
    {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {"limit_id": "codex",
     "primary": {"used_percent": 69.0, "window_minutes": 10080, "resets_at": 1796887638}, "secondary": null,
     "plan_type": "pro", "rate_limit_reached_type": null}, "info": {...}}}
    ```

  - 实例的 CODEX_HOME 在它自己的状态目录里（ADR-0017），内核在调用结束后、清理之前读它。
  - `primary`、`secondary` 按 `window_minutes` 认窗口：300 是五小时，10080 是七天。这个账号现在只有七天窗口。
  - `rate_limit_reached_type` 不为空表示用完了。
  - 旧版本用 `resets_in_seconds` 而不是 `resets_at`，内核两种都认。
- **会话记录里还有 `credits.balance`：** 内核不读、不记。

## 测量办法

- Claude：读正式运行的过程记录（只读）。
- Codex：在一次性的测试目录里，用 SIA 专用的 Codex 登录做一次极小的真实调用（回答一个字），只打印会话记录里的 `rate_limits` 和 `info`，跑完删掉目录。
