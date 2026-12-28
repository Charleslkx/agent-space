# Superpowers MCP

从上游 GitHub 仓库（默认 `obra/superpowers@main`）镜像 Superpowers 技能库到内存快照（24 小时 TTL，支持按需刷新），通过 MCP 工具和资源暴露技能正文及配套文件，并在服务端完成 GitHub OAuth／静态 Token 鉴权与白名单校验。

## 1. 部署入口

Ubuntu／Debian 统一按 [Linux 部署运行手册](../DEPLOYMENT.md)执行。从已审核的分发包解出完整 `mcp/` 目录，保留共享脚本、隐藏示例文件和锁文件。从 `/opt/mcp/superpowers-pro` 执行命令。

| 项目 | 值 |
|---|---|
| 服务名 | `superpowers-pro` |
| 公开端点 | `https://实际域名/mcp` |
| 环境文件 | `/etc/superpowers-pro.env` |
| 配置前缀 | `SUPERPOWERS_MCP` |
| 配置详情 | [CONFIGURATION.md](CONFIGURATION.md) |

完整流程包含独立 GitHub OAuth App、服务启动、Caddy 站点发布、HTTPS、OAuth 和真实工具调用验收。仅启动进程不能视为部署完成。各服务配置与工具边界见配置详情；Agent 工具契约见 [AGENTS.md](AGENTS.md)。

## 2. 运维入口

日志、更新、备份和回滚见运行手册第 7 节。修改凭据或静态 Token 后重建容器；保持存储密钥与持久数据配套。本服务无宿主机 CLI 二进制依赖，更新依赖版本见运行手册第 7.1 节，测试通过后再重建生产实例。

首次安装自动选择官方最新稳定应用依赖；已有实例沿用本机记录，只有明确升级才重新解析。运行平台保留兼容范围。

## 3. 开发验证

先验证 Python／venv／环境内 pip；准备脚本自行管理隔离 uv，不依赖全局 uv。缺项修复见[统一预检](../DEPLOYMENT.md#21-python-与非默认工具预检)。

```bash
bash ../scripts/check-python.sh --setup
python3 ../scripts/prepare-python.py superpowers-pro --native
deploy/python/.venv/bin/python -B -m unittest discover -s tests -p 'test_*.py'
SUPERPOWERS_MCP_ENV_FILE=.env.example SUPERPOWERS_MCP_REDIS_ENV_FILE=.redis.env.example docker compose config --quiet
```

上线后按运行手册第 6 节验证未认证 401、OAuth 发现文档、GitHub 登录，以及 `list_skills` 与 `get_skill("using-superpowers")` 的实际返回。
