---
name: codex-quota-monitor
description: Monitor a local Codex ChatGPT account's 5-hour quota and resume a paused Codex session when the window resets. Use for recurring quota checks and long-running projects that need checkpoint and resume.
---

# Codex 5 小时额度监控

使用随附的 [监控脚本](scripts/quota_monitor.py)。需要 Python 3.10+ 和已登录 ChatGPT 的 Codex CLI。脚本通过本机 App Server 的 `account/rateLimits/read` 查询 300 分钟窗口，无需发起模型对话。`tmux` 为推荐项，缺失时可交互配置或降级为后台独立进程模式。

## 启动与检查

用户授权后台监控和恢复后，先检查 `tmux` 是否可用（不要求当前会话运行在 `$TMUX` 内）：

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
    nohup python3 /path/to/quota_monitor.py watch --project "$PWD" --no-tmux > /tmp/codex-quota-watch.log 2>&1 < /dev/null &
    ```

从该 Codex 会话的工作目录启动。把下面的路径换成已安装 Skill 的绝对路径，为每个项目选择不同的 tmux 会话名。

```bash
tmux new-session -d -s codex-quota-my-project python3 /path/to/quota_monitor.py watch --project "$PWD"
python3 /path/to/quota_monitor.py status --project "$PWD"
```

默认每 300 秒查询，剩余低于 20% 时等待本轮重置。使用 `watch --interval SECONDS --threshold PERCENT` 覆盖默认值，无 `tmux` 时加 `--no-tmux`。状态按项目真实路径和 Codex 用户目录隔离。查询时间和重置时间使用本地时区。用 `tmux capture-pane -pt codex-quota-my-project` 查看后台输出（降级模式查看重定向日志及 `state_dir/*.runner.log`）。主机重启后重新启动监控。

后台队列可在没有会话 ID 时读取第一行 JSON，此时只返回状态。额度查询失败时保留队列和已提交任务，等待下一次有效读数。

长任务开始、阶段切换和接近下一次轮询时查看 `status`。遇到 `STALE`，先检查 tmux 输出、网络和登录。只读查询失败或窗口信息无效时，后台等待下次成功查询再考虑恢复。

## 暂停并恢复

1. 看到 `PAUSE` 后，在最近的安全停点保存进度、下一步和运行中任务的标识。已提交的后台计算可继续。对仍有已授权工作且需要续跑的会话，将 `status` 输出的暂停标记原样放在最终回复最后一行。脚本从 `CODEX_THREAD_ID` 获取会话，也可向 `status` 传入明确的 `--thread-id`。缺少标记时检查项目路径和本地会话记录。
2. 后台确认已达重置时间且实测剩余额度达到阈值后，检查本项目会话最后一轮是否正常结束并带有效标记。满足条件时在独立 tmux 会话中按原会话 ID 触发一次 `codex exec resume`。用户后续消息、中止或已启动的新轮次会使旧标记失效。无需继续、用户要求停止或仍待用户决定时，省略暂停标记。
3. tmux 内的恢复进程再次核对用户消息、任务状态和额度时效，关闭标准输入，按原线程 ID 启动 CLI，沿用原会话的沙箱设置。恢复后先检查用户最新指令、已有进程及产物，再继续已授权的未完成工作。

## 确认恢复结果

再次运行上面的 `status` 命令。第一行 JSON 中的 `state_dir` 指向本机私有状态目录，`last_resume` 给出最近一次派发及其回执。按原暂停轮次在 `ledger.json` 查找其他会话。每个轮次的 `.log` 保存 CLI 标准错误与关键事件名，`.exit.json` 保存启动和退出状态。

| 状态 | 含义 |
|---|---|
| `launching` / `dispatched` | 正在派发或已创建 tmux，仍需确认模型启动 |
| `turn_observed` | CLI 已返回匹配的线程 ID 和新轮次启动事件 |
| `completed` | 该轮收到完成事件且进程正常退出，具体任务进度以结果文件为准 |
| `superseded` | 原暂停记录已失效或额度读数过期，跳过本次恢复 |
| `unconfirmed` / `failed` | 缺少匹配的启动事件或执行失败，检查日志、退出码及原会话 |

同一暂停轮次只派发一次。派发后若一直没有启动回执，核对 tmux 会话、CLI 登录和任务产物，确认没有运行中的重复任务后再人工接续。升级脚本后重启对应的监控进程以载入新版本。

暂停依赖 Codex 主动结束当前轮。恢复需要本地可读的持久会话记录以及支持 `codex exec resume --json` 的 CLI，适用于与 `--project` 完全匹配的工作目录。
