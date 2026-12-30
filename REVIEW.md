# 全仓审查与修复报告

2026-12-30 · 基线 `571ea46` 及审查开始时的工作区 · Superpowers Pro `522986d`

本次检查了 7 个 MCP 服务、9 个技能、1 个 VS Code 扩展及共用脚本。按源码入口统计，含审查时仅在本地的中文回复规范，该技能未随本次修复发布。旧目录中仅存的虚拟环境与缓存不计入项目。审查采用分组代码检查、缺陷复现、回归验证和最终交叉检查。

---

## 1. 处理结果

**测试日志脱敏**。模拟进程的失败断言可能打印继承的环境变量。两套额度测试现仅比较调用次数，复验使用隔离环境。

下表为本次修改建议与落实情况。优先级按故障可能影响的范围划分。

| 优先级 | 范围及发现 | 已实施的修改 | 验证位置 |
|---|---|---|---|
| 高 | 7 个服务对 OAuth 公共地址的限制不一致，可能生成错误的授权地址 | 拒绝用户信息、路径、查询串、片段和无效端口，保留飞书专用域名限制及文档上传的本机例外 | [跨服务契约](mcp/tests/test_oauth_clients.py)及各服务测试 |
| 高 | Firecrawl 连写短选项和飞书 CLI 参数顺序可使限制失效 | 检查连写参数且报错不回显值，要求 apps 子命令在选项前，逐段检查技能路径 | [Firecrawl](mcp/firecrawl-pro/tests/test_server.py) · [飞书 CLI](mcp/lark-cli-pro/tests/test_server.py) |
| 高 | Colab 带引号的凭据可能出现在输出中，技能安装包可能夹带临时配置 | 补齐脱敏规则，排除临时密钥文件，拒绝源目录和备份目录的符号链接 | [Colab](mcp/colab-cli-mcp/tests/test_server.py) · [安装器](skills/tests/test_installation.py) |
| 高 | AGY 在额度临界值、记录未写完、用户已发新指令时可能误恢复 | 用原始比例判定，核对顶层会话、摘要和最新输入，排除其他会话的完成事件 | [AGY 回归](skills/tests/test_agy_quota_monitor.py) |
| 高 | 部署脚本继承 UV_PROJECT_ENVIRONMENT，可能同步到无关环境 | 重建和升级均移除外部目标目录设置，限定在项目虚拟环境中执行 | [依赖策略](mcp/tests/test_python_policy.py) |
| 中 | Exa 上游地址含片段时，工具参数可能丢失 | 拒绝含查询或片段的上游地址 | [Exa](mcp/exa-pro/tests/test_server.py) |
| 中 | 飞书文档在 Windows 换行或同名标题下转换错误 | 识别代码围栏、公式、编号标题的行尾，按位置识别首个标题 | [飞书文档](mcp/lark-doc-pro/tests/test_batch_push.py) |
| 中 | Copilot 通知将业务失败当作成功 | 以服务响应码确认 Webhook 投递结果 | [通知验收](skills/tests/test_installation.py) |
| 中 | VS Code 取消关闭仍清理会话，数据库缺失时回退读取会创建空文件 | 取消时终止退出和重新打开流程，Python 始终只读连接，更新本地 VSIX 至 0.0.16 | [会话测试](vscode/codex-new-agent-button/tests/session.test.js) |
| 低 | 测试共用临时路径或依赖本机 tmux，技能索引含失效链接 | Firecrawl 通过子进程输出验证清理，Codex 隔离临时路径及 tmux，订正安装说明与文件树 | [Codex 回归](skills/tests/test_quota_monitor.py) · [技能索引](skills/README.md) |

---

## 2. 验证记录

共 **305 次测试执行通过**，无失败或跳过。共用 OAuth 测试按每个服务独立执行，包含重复的静态检查。下表不计额外脚本验收和重复复跑。

| 范围 | 通过次数 | 检查内容 |
|---|---:|---|
| MCP 服务 | 181 | Brave 13、Colab 14、Exa 44、Firecrawl 27、飞书 CLI 30、飞书文档 10、Superpowers 43 |
| MCP 共用检查 | 65 | 7 个隔离环境各跑 6 项 OAuth 测试，另有代理模板、版本选择、依赖策略和前置检查 23 项 |
| 技能 | 46 | AGY 16、Codex 额度 8、安装与通知等 22 |
| VS Code | 13 | 会话恢复、取消关闭、锁状态、宿主重启和数据库只读回退 |

- 使用 Python 3.12，按各服务的 uv.lock 创建临时环境。分别从服务目录运行 unittest discover，再从 mcp 目录指定 MCP_SERVICE 运行 OAuth 测试，避免依赖缺失导致静默跳过。
- Claude Code、Codex、Cursor、Copilot 和 OpenCode 通知均检查配置流程。前四项另跑通知脚本，OpenCode 覆盖两类离线事件。Obsidian 和中文回复规范检查安装复制与入口。
- 另检查 Python 编译、Shell 语法、公开源码、Git 空白错误和 VSIX 完整性。安装包内的扩展脚本、清单及说明与工作区一致。

本次为本地审查。未向真实账户发送通知，未操作生产部署或执行真实 OAuth 登录，未在运行中的 VS Code 宿主安装扩展。代理模板渲染和模拟测试不能覆盖实际 DNS、证书、客户端交互及第三方服务状态。
