---
name: agy-quota-monitor
description: Use when running long Antigravity (agy) sessions across projects that need recurring quota checks, graceful checkpointing below a remaining quota threshold, or automatic single-shot conversation resume after quota resets.
---

# AGY 额度监控与自动会话恢复

使用随附的 [监控脚本](scripts/quota_monitor.py) 监控本机 `agy` 订阅账号的额度桶（同时覆盖 `5h` 与 `weekly`），并在额度恢复后按原会话 ID 自动续跑一次。跨项目通用，状态按项目真实路径与 `ANTIGRAVITY_APP_DATA_DIR`（默认 `~/.gemini/antigravity-cli`）隔离。

需要 Python 3.10+ 和已登录订阅账号的 `agy` CLI（`agy usage --json` 可用；纯 `GEMINI_API_KEY` BYOK 或无 5h/weekly 桶的按量 PAYG 账号不适用）。`tmux` 为推荐项，缺失时可交互配置或降级为后台独立进程模式。

## 核心默认策略

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `--interval` | `300` | 每 300 秒零消耗调用一次 `agy usage --json` |
| `--threshold` | `20` | 任一受监控窗口（`5h` 或 `weekly`）剩余低于 `20%` 时进入 `PAUSE` |
| `--group` | `auto` | 根据所在会话最后一次 `PLANNER_RESPONSE.model` 自动匹配 `Gemini Models`（`gemini`）或 `Claude and GPT models`（`3p`）；可显式覆盖为 `gemini` / `3p` |

## 启动与检查

用户授权后台监控和自动恢复后，先检查 `tmux` 是否可用（不要求当前会话运行在 `$TMUX` 内）：

```bash
command -v tmux
```

- **若未检测到 `tmux`**：先**询问用户**是否配置 `tmux`。
  - **用户允许**：执行以下命令安装并配置，完成后再次确认 `command -v tmux`，再按下方 `tmux` 方式启动监控：
    ```bash
    curl -fsSL https://raw.githubusercontent.com/Charleslkx/tmux-setup/refs/heads/main/tmux-setup.sh | bash -s -- --yes
    ```
  - **用户不允许（或安装失败）**：降级为后台独立进程模式启动，传入 `--no-tmux`（恢复任务会自动用 `start_new_session=True` 脱离运行，日志写入 `state_dir/*.runner.log`）：
    ```bash
    nohup python3 /path/to/agy-quota-monitor/scripts/quota_monitor.py watch --project "$PWD" --no-tmux > /tmp/agy-quota-watch.log 2>&1 < /dev/null &
    ```

在目标项目根目录启动监控。为每个项目选择不同的 tmux 会话名，并把脚本路径替换为已安装 Skill 的绝对路径。

```bash
tmux new-session -d -s agy-quota-my-project python3 /path/to/agy-quota-monitor/scripts/quota_monitor.py watch --project "$PWD"
python3 /path/to/agy-quota-monitor/scripts/quota_monitor.py status --project "$PWD"
```

- 常用可选参数：`--interval SECONDS`、`--threshold PERCENT`、`--group auto|gemini|3p`、`--no-tmux`。
- 如需为恢复轮次固定执行策略，可在 `watch` 启动时传入 `--model`、`--effort`、`--mode`（`accept-edits` / `auto` / `plan`）、`--sandbox` 或 `--project-id`。
- `watch` 每次轮询同时保存 `gemini` 与 `3p` 两组额度状态；同一项目内切换模型无需重启监控。
- 查看后台输出：`tmux capture-pane -pt agy-quota-my-project`。主机重启后重新启动监控。
- 无 `--conversation-id` 调用 `status` 时仅返回第一行 JSON 状态（默认展示 `gemini` 或 `--group` 指定组，同时附带完整 `groups`）。

长任务开始、阶段切换和接近下一次轮询时运行 `status`。遇到 `STALE`，先检查 tmux 输出、网络与 `agy` 登录态；查询失败或窗口过期时保留已有状态，等待下一次成功读数。

## 暂停并恢复

1. 看到 `PAUSE` 后，在最近的安全停点保存进度、下一步和运行中任务标识。已有后台计算可继续。对仍有已授权工作且需要自动续跑的会话，把 `status` 输出第二行的暂停标记 `[agy-quota-pause <step_index> <hold_until>]` 原样放在最终回复最后一行。脚本优先读取 `ANTIGRAVITY_CONVERSATION_ID`，也可显式传 `--conversation-id`。无需续跑、用户要求停止或仍待用户确认时，省略标记。
2. 后台监控确认对应模型组的 `5h` 与 `weekly` 窗口均已达到重置时间且实测剩余 >= 阈值后，核对只读 `conversation_summaries.db` 与 `transcript.jsonl`：匹配本项目 `workspace_uris`、非子代理、未 `killed`、当前处于空闲态（`CASCADE_RUN_STATUS_IDLE` 且 `not_fully_idle == 0`），且最后一轮正常完成（`PLANNER_RESPONSE`、`status == "DONE"`、无 `tool_calls`）并带有效标记。满足条件时在独立 tmux 会话中执行一次 `agy --conversation <id> -p "<prompt>" --output-format stream-json`。
3. tmux 内的恢复进程二次核对额度时效、最新用户消息、模型组与空闲态，清理父会话 `ANTIGRAVITY_*` 环境变量后关闭 `stdin` 启动 CLI。恢复后先检查用户最新指令、现有进程与产物，再继续未完成工作。

用户后续发消息、取消轮次或启动新轮次都会使旧暂停标记自动失效。

## 确认恢复结果

再次运行 `status`。第一行 JSON 中的 `state_dir` 指向本机私有状态目录，`last_resume` 给出最近一次派发与回执；其他轮次在 `ledger.json` 查看。每个检查点（`<conversation_id>-<step_index>`）生成 `.log` 和 `.exit.json`。

| 状态 | 含义 |
|---|---|
| `launching` / `dispatched` | 正在派发或已创建 tmux，尚未确认模型启动 |
| `turn_observed` | 已收到匹配 `conversation_id` 的流式事件 |
| `completed` | 收到匹配会话的 `SUCCESS` 且进程退出码为 `0`（具体任务进度以产物为准） |
| `superseded` | 原暂停记录已失效、会话非空闲、额度组未恢复或读数过期，跳过本次恢复 |
| `unconfirmed` / `failed` | 缺少匹配会话回执或执行失败，检查 `.log`、退出码与原会话 |

同一检查点（`<conversation_id>:<step_index>`）只派发一次。派发后若长期无启动回执，先检查 tmux 会话、`agy` 登录态和任务产物，确认没有重复运行后再人工接续。

## 常见误用

- **只看 `5h` 忽略 `weekly`**：两组额度都受 `5h` 和 `weekly` 双重约束，任一低于 `20%` 均应暂停。
- **跨模型组误恢复**：使用 `claude-*` / `gpt-*` 的会话只受 `3p` 组限制，使用 `gemini-*` 的会话只受 `gemini` 组限制；切勿用 `--group gemini` 覆盖 `3p` 会话，除非明确要改用 Gemini 组。
- **在需要人工审批的模式下无人值守恢复**：`agy -p` 无法交互点确认，恢复长任务前在 `watch` 上明确所需的 `--mode` / `--sandbox` 与权限配置。
- **在对话已结束且等待用户决定时保留暂停标记**：省略标记，避免额度恢复后擅自继续。
