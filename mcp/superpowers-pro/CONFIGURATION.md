# Superpowers MCP — 配置与运维

部署入口：[统一 Linux 部署运行手册](../DEPLOYMENT.md)。首次部署与升级以该手册为准；本文保留服务配置、缓存刷新机制、安全限制和客户端参考。

## 1. 架构

本服务通过 GitHub tarball API 将上游 Superpowers 技能仓库镜像到进程内存中的只读快照，本地不运行外部 CLI 子进程，也不向客户端暴露出站凭据。

```mermaid
sequenceDiagram
    participant C as 客户端
    participant N as Caddy :443
    participant P as superpowers-pro :8771
    participant R as Redis
    participant G as GitHub OAuth
    participant T as GitHub Tarball API

    C->>N: POST /mcp
    N->>P: proxy_pass 127.0.0.1:8771
    alt 首次连接（OAuth 客户端）
        P->>C: 401 + OAuth metadata
        C->>P: /authorize
        P->>G: GitHub 登录 (read:user)
        G->>P: /auth/callback
        P->>R: 存加密的 client 注册与 token
        P->>C: 签发 JWT
    else 静态 token 客户端
        Note over P: 比对 SUPERPOWERS_MCP_STATIC_TOKENS
    end
    P->>P: AuthMiddleware 校验 login 在白名单内
    alt 缓存未命中或超过 24h TTL（或调用 refresh_skills）
        P->>T: GET /repos/{repo}/tarball/{ref} (If-None-Match)
        T-->>P: 200 tarball 或 304 Not Modified
        P->>P: 安全解包并构建内存 SkillSnapshot
    end
    P-->>C: 返回工具结果或资源正文
```

服务暴露四个 MCP 工具（`list_skills`、`get_skill`、`get_skill_file`、`refresh_skills`）和三个 MCP 资源（`superpowers://skills`、`superpowers://skills/{name}`、`superpowers://skills/{name}/{path*}`）。

## 2. GitHub OAuth App

按 [统一部署手册第 3 节](../DEPLOYMENT.md)创建独立 App，Homepage 使用当前公开 origin（如 `https://superpowers.example.com`），callback 为该 origin 下的 `/auth/callback`。服务请求 `read:user`，登录后按 `SUPERPOWERS_MCP_GITHUB_USERS` 检查 GitHub login。

## 3. 环境变量

`/etc/superpowers-pro.env`，权限 `0600`，root 所有。所有必填项缺失都会让容器**启动失败**而非在调用时才报错。

| 变量 | 必填 | 说明 |
|---|---|---|
| `SUPERPOWERS_MCP_BASE_URL` | 是 | 对外 HTTPS origin，如 `https://superpowers.example.com`。必须是 origin，不能带 path，否则 OAuth metadata 与 JWT audience 会不一致 |
| `SUPERPOWERS_MCP_GITHUB_CLIENT_ID` | 是 | GitHub OAuth App Client ID |
| `SUPERPOWERS_MCP_GITHUB_CLIENT_SECRET` | 是 | GitHub OAuth App Client Secret |
| `SUPERPOWERS_MCP_GITHUB_USERS` | 是 | 逗号分隔的 GitHub 登录名白名单，大小写不敏感。**两条鉴权通道共用这一份名单** |
| `SUPERPOWERS_MCP_JWT_SIGNING_KEY` | 是 | 签发 MCP access token 的密钥，`openssl rand -hex 32`。轮换会让所有客户端重新登录 |
| `SUPERPOWERS_MCP_STORAGE_KEY` | 是 | Redis 中 OAuth 数据的 Fernet 密钥，`openssl rand -base64 32 \| tr '+/' '-_'`。轮换会让已存的注册无法解密 |
| `SUPERPOWERS_MCP_REDIS_PASSWORD` | 是 | Redis 密码，必须与 `/etc/superpowers-pro.redis.env` 一致 |
| `SUPERPOWERS_MCP_STATIC_TOKENS` | 否 | 静态 bearer token，格式 `login:token`，逗号分隔。见 §4 |
| `SUPERPOWERS_MCP_UPSTREAM_REPO` | 否 | 上游 GitHub 仓库（`owner/name` 格式），默认 `obra/superpowers` |
| `SUPERPOWERS_MCP_UPSTREAM_REF` | 否 | 上游分支、tag 或 commit ref，默认 `main` |
| `SUPERPOWERS_MCP_GITHUB_TOKEN` | 否 | 用于拉取上游 tarball 的可选 GitHub Personal Access Token（可提升 API 速率上限，或访问私有镜像）；只存在服务端，错误与日志中会自动脱敏 |
| `SUPERPOWERS_MCP_REFRESH_INTERVAL_SECONDS` | 否 | 后台／TTL 自动刷新间隔（秒），默认 `86400`（24 小时），最小值 `60` |
| `SUPERPOWERS_MCP_MIN_REFRESH_INTERVAL_SECONDS` | 否 | 手动／按需刷新（`refresh_skills`）的最小冷却间隔（秒），默认 `60`，最小值 `0` |
| `SUPERPOWERS_MCP_BOOT_SYNC` | 否 | 设为 `0` 跳过容器启动时的预热拉取（`warm_up`）；默认 `1` |
| `SUPERPOWERS_MCP_REDIS_HOST` | compose 注入 | 默认 `redis` |

`/etc/superpowers-pro.redis.env` 只有一项 `SUPERPOWERS_MCP_REDIS_PASSWORD`，取值与主 env 相同。

## 4. 两条鉴权通道

`MultiAuth` 把 GitHub OAuth 和静态 token 并联。OAuth 一侧仍然独占路由（`MultiAuth.get_routes` 只委托给 `server`），所以加不加静态 token 都不影响 OAuth metadata 和回调端点。

静态 token（`StaticTokenVerifier`）用于无法交互式完成 OAuth 的客户端。先检查当前客户端版本的认证能力，再选择 OAuth 或静态 `Authorization: Bearer <token>` 请求头。

两条通道的授权语义一致：静态 token 的 claims 里带 `login`，走的是与 OAuth token 完全相同的 `AuthMiddleware` 白名单检查。

约束（全部在启动时校验，不合规直接拒绝启动）：

- token 至少 32 字符（建议 `openssl rand -hex 32`）
- token 对应的 login 必须同时出现在 `SUPERPOWERS_MCP_GITHUB_USERS` 里 —— 否则该 token 能通过鉴权但工具会被 `AuthMiddleware` 全部过滤掉
- 同一个 token 不能映射到两个 login

比对使用 `hmac.compare_digest` 且遍历全部条目，错误 token 的耗时与它和真 token 共享多长前缀无关。修改 `SUPERPOWERS_MCP_STATIC_TOKENS` 后需重启／重建容器使其生效（`docker compose up -d --force-recreate mcp`）。

OAuth 回调白名单（`ALLOWED_CLIENT_REDIRECT_URIS`）与其他服务共用，完整列表见[客户端回调白名单](../DEPLOYMENT.md#61-客户端回调白名单)。本服务的 WorkBuddy 回调为 `workbuddy://workbuddy/mcp/custom-mcp%3Asuperpowers-pro/oauth/callback`。

| 客户端 | redirect URI |
|---|---|
| 静态 token 客户端 | 不使用 OAuth 回调 |

Claude Code 发布的 CIMD 客户端在元数据拉取失败时会走 `_OriginCompatibleGitHubProvider` 的兜底分支注册。

## 5. 缓存刷新、Tarball 安全与超时

| 机制／上限 | 值 | 行为说明 |
|---|---|---|
| 自动刷新 TTL | `86400s`（24 小时） | `SUPERPOWERS_MCP_REFRESH_INTERVAL_SECONDS`；未过期快照直接从内存返回 |
| 手动刷新冷却 | `60s` | `SUPERPOWERS_MCP_MIN_REFRESH_INTERVAL_SECONDS`；冷却期内调用 `refresh_skills` 返回 `skipped: true` 与 `retry_after_seconds` |
| 失败退避与旧快照兜底 | `300s` | 已有快照时上游拉取失败会保留旧快照并返回 `stale: true`，同时在 `300s` 内不再重复触发自动拉取 |
| 上游 HTTP 超时 | `20s` | 请求 `https://api.github.com/repos/{repo}/tarball/{ref}`，携带 `If-None-Match`（ETag / 304 复用快照） |
| 入口代理超时 | `300s` | Caddy 与 Nginx 模板均使用 `300s` 读写超时及 `2 MiB` 请求体上限 |
| Tarball 体积上限 | `20 MiB` | 同时校验 `Content-Length` 与流式读取字节数，超限中止下载 |
| 单文件／总解压上限 | `512 KiB` / `16 MiB` / `1000` 文件 | 仅读取 `<root>/skills/<skill_dir>/...` 下的常规文件并要求 UTF-8 文本；忽略符号链接、硬链接、目录穿越（`..`）、绝对路径、控制字符和空字节 |

**启动预热行为**：当 `SUPERPOWERS_MCP_BOOT_SYNC=1`（默认）时，进程启动会尝试 `CATALOG.warm_up()`。若启动瞬间上游不可达，服务会记录脱敏告警并继续启动，等待首个工具或资源请求到来时再拉取；只有首次请求仍无法拉取且尚无任何可用快照时才会返回错误。

**上游 Token 保护**：`SUPERPOWERS_MCP_GITHUB_TOKEN` 仅在服务端发起 GitHub tarball 请求时放入 `Authorization` 请求头，不会透传给任何 MCP 客户端；异常文本与告警日志会通过 `_redact_secret` 替换明文及 URL 编码形式为 `[REDACTED]`。

## 6. 端口与同机共存

本服务容器内监听 `8765`，宿主机回环映射为 `127.0.0.1:8771`。统一端口、限流区和环境文件见 [部署运行手册](../DEPLOYMENT.md)。每个 Compose 项目使用独立 Redis 卷和 GitHub OAuth App。

## 7. 故障排查

| 现象 | 原因与处理 |
|---|---|
| 容器启动失败，`missing required environment variable: X` | `/etc/superpowers-pro.env` 缺项。env 文件只在容器**创建**时读取，改完要执行 `docker compose up -d --force-recreate mcp`，`restart` 不生效 |
| 静态 token 配了但容器起不来 | token 短于 32 字符，或对应 login 不在 `SUPERPOWERS_MCP_GITHUB_USERS` 里，或重复映射同一个 token。容器日志会指明具体原因 |
| 静态 token 客户端报 `Unauthorized` | 检查请求头 `Authorization: Bearer <token>`、`SUPERPOWERS_MCP_STATIC_TOKENS` 和容器是否已重建 |
| `tools/list` 是空的，但 GitHub 登录成功了 | 登录名不在 `SUPERPOWERS_MCP_GITHUB_USERS` 里。`AuthMiddleware` 的设计是过滤掉工具而非报错，所以表现为空列表 |
| 工具返回 `stale: true` | 上游 GitHub 刷新失败，当前返回最近一次有效快照，自动重试会退避 300 秒。检查服务器出站网络、仓库/分支名，或配置 `SUPERPOWERS_MCP_GITHUB_TOKEN` 缓解匿名 API 限流（403/429） |
| 首次调用报 `failed to load upstream skills` | 冷启动时没有任何缓存快照且上游不可达，或目标仓库／ref 下未找到有效 `SKILL.md`。检查日志、网络及 `SUPERPOWERS_MCP_UPSTREAM_REPO` / `SUPERPOWERS_MCP_UPSTREAM_REF` |
| `refresh_skills` 返回 `skipped: true` | 距上次刷新尝试未满 `SUPERPOWERS_MCP_MIN_REFRESH_INTERVAL_SECONDS`（默认 60 秒），按返回的 `retry_after_seconds` 稍后重试 |
| `/register` 返回 429 | 使用 Nginx 备选入口时，OAuth 动态注册限流 10r/m。正常客户端每次安装只注册一次，触发说明有异常重试 |
| 回调 404 | 入口必须代理**所有路径**，不能只配 `/mcp`。`/auth/callback`、`/register`、`/.well-known/*` 都要能通 |
| 换了 `SUPERPOWERS_MCP_STORAGE_KEY` 后所有客户端要重新登录 | 预期行为，旧的加密注册无法解密。`SUPERPOWERS_MCP_JWT_SIGNING_KEY` 同理 |
