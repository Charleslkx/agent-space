# Lark Doc MCP

通过 GitHub OAuth 提供飞书文档、Markdown、画板、电子表格与多维表格操作。飞书凭据保存在 Compose 状态卷。

文档与 Wiki 的评论支持只读查询，可分页读取评论正文、回复和 Docx 定位信息。插入大图或附件时，`create_media_upload` 签发一次性 HTTP `PUT` 上传链接，客户端直传文件后把 `upload_id` 交给 `insert_media`，不再经由模型传 Base64；`insert_media` 也可通过 SSRF 校验从公网 HTTPS 链接拉取。用法、权限和验收步骤见[配置文档](CONFIG.md#10-mcp-工具)。

## 1. 部署入口

Ubuntu／Debian 统一按 [Linux 部署运行手册](../DEPLOYMENT.md)执行。从已审核的分发包解出完整 `mcp/` 目录，保留共享脚本、隐藏示例文件和锁文件。从 `/opt/mcp/lark-doc-pro` 执行命令。

| 项目 | 值 |
|---|---|
| 服务名 | `lark-doc-pro` |
| 运行方式 | Docker Compose |
| 公开端点 | `https://实际域名/mcp` |
| 环境文件 | `/etc/lark-doc-pro.env` |
| 配置前缀 | `LARK_MCP` |
| 配置详情 | [CONFIG.md](CONFIG.md) |

完整流程包含独立 GitHub OAuth App、服务启动、Caddy 站点发布、HTTPS、OAuth 和真实工具调用验收。仅启动进程不能视为部署完成。

## 2. 迁移旧部署

从 systemd 切换到 Compose 时，按[统一部署手册](../DEPLOYMENT.md#42-lark-doc-飞书状态与旧部署迁移)保留原域名、GitHub OAuth 配置、CLI 版本和服务账户状态。旧服务暂留供切换失败时回滚。

若来源还是 `lark-markdown-mcp`，迁移时使用旧 unit、环境文件及状态目录作为来源。保留签名密钥和飞书配置，按 `lark-doc-pro` 的名称和回调重新连接客户端。原状态目录保留到验收通过。

从 `lark-doc` 改名到 `lark-doc-pro` 时，按[服务改名迁移](../DEPLOYMENT.md#43-服务改名迁移)迁移环境文件、状态目录、systemd 单元和客户端注册。

## 3. 运维入口

日志、更新、备份和回滚见运行手册第 7 节。修改凭据后用 `sudo docker compose up -d --force-recreate --wait` 让容器重新加载环境文件。首次安装自动选择官方最新稳定 CLI／应用依赖；已有实例沿用本机记录，只有明确升级才重新解析。

## 4. 开发环境

```bash
bash ../scripts/check-python.sh --setup
python3 ../scripts/prepare-python.py lark-doc-pro --native
deploy/python/.venv/bin/python -B -m unittest discover -s tests -v
cd .. && MCP_SERVICE=lark-doc-pro lark-doc-pro/deploy/python/.venv/bin/python -B -m unittest tests.test_oauth_clients
```

`tests/` 为服务单元测试（含媒体上传与 URL 下载的 SSRF 防护）；`prepare-python.py` 解析或升级依赖时也会在候选环境中运行它。最后一条在 `mcp/` 目录运行 OAuth 客户端注册契约，覆盖[客户端回调白名单](../DEPLOYMENT.md#61-客户端回调白名单)中的各客户端回调。
