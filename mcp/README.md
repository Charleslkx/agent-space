# MCP 服务

部署和开发前先按[运行手册](DEPLOYMENT.md#21-python-与非默认工具预检)验证 Python、venv 与 pip；uv 由准备脚本隔离管理。

首次配置时动态获取官方当时的最新稳定应用版本；已有安装复用当前版本，明确升级时重新查询。运行平台保留兼容范围。

七个远程 MCP 的 Ubuntu／Debian 部署统一从 [DEPLOYMENT.md](DEPLOYMENT.md) 开始。安装使用[已审核的分发包](DEPLOYMENT.md#91-生成并审核分发包)，共享脚本、配置示例和锁文件随服务一起保留。

七个服务均支持 Claude、ChatGPT／Codex、Gemini、Antigravity、Grok、Cursor 等客户端（[回调白名单](DEPLOYMENT.md#61-客户端回调白名单)），包括 Gemini 网页版自定义 MCP，通过公开 HTTPS 地址连接并完成 GitHub 授权。

| 服务 | 配置参考 |
|---|---|
| [Brave Search](brave-search-pro/README.md) | [配置](brave-search-pro/CONFIGURATION.md) |
| [Google Colab CLI](colab-cli-mcp/README.md) | [配置](colab-cli-mcp/CONFIGURATION.md) |
| [Firecrawl](firecrawl-pro/README.md) | [配置](firecrawl-pro/CONFIGURATION.md) |
| [Exa](exa-pro/README.md) | [配置](exa-pro/CONFIGURATION.md) |
| [Lark CLI](lark-cli-pro/README.md) | [配置](lark-cli-pro/CONFIGURATION.md) |
| [Lark Doc](lark-doc-pro/README.md) | [配置](lark-doc-pro/CONFIG.md) |
| [Superpowers](superpowers-pro/README.md) | [配置](superpowers-pro/CONFIGURATION.md) |

部署 Agent 按运行手册收集输入、执行安装、完成 OAuth 和业务验收；缺少凭据或浏览器授权时记录未完成项，保留已有配置。客户端 Agent 的工具调用契约继续放在各服务现有 `AGENTS.md` 中。
