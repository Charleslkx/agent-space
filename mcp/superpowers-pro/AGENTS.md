# Superpowers MCP — Agent guide

## 1. Connect

Add `https://{your-domain}/mcp` to an OAuth-capable MCP client and complete GitHub login. Your login must be in `SUPERPOWERS_MCP_GITHUB_USERS`; a non-allowlisted login receives no tools. Deployment instructions are in [DEPLOYMENT.md](../DEPLOYMENT.md).

Clients without interactive OAuth may use an administrator-issued static bearer token in an `Authorization` header. Static tokens use the same login allowlist.

## 2. Discover and read skills before acting

This server mirrors the configured upstream Superpowers GitHub repository (default `obra/superpowers@main`) into an in-memory snapshot with a 24-hour TTL. Follow this workflow before starting work:

1. Call `list_skills` (or read `superpowers://skills`) to inspect available skills, their descriptions, `commit`, and `supporting_files`.
2. Call `get_skill(name)` (or read `superpowers://skills/{name}`) to read the full `SKILL.md` instructions for the chosen skill.
3. Call `get_skill_file(name, path)` (or read `superpowers://skills/{name}/{path*}`) for any supporting prompt, template, or script listed in `supporting_files` using its relative path.

MCP resource URIs:
- `superpowers://skills` — JSON skill index matching `list_skills`
- `superpowers://skills/{name}` — raw `SKILL.md` content
- `superpowers://skills/{name}/{path*}` — supporting UTF-8 file content

## 3. Refresh cooldown and read-only boundary

- **Read-only mirror**: `list_skills`, `get_skill`, `get_skill_file`, and all `superpowers://` resources only serve mirrored text. They never execute scripts or modify local or upstream files.
- **On-demand refresh**: Call `refresh_skills` only when you explicitly need an immediate upstream sync. Manual refreshes enforce a server-side cooldown (`SUPERPOWERS_MCP_MIN_REFRESH_INTERVAL_SECONDS`, default `60` seconds); calling sooner returns `skipped: true` with `retry_after_seconds`.
- **Stale fallback**: If an upstream fetch fails while a prior snapshot is cached, responses set `stale: true` and serve the last valid snapshot while automatic retries back off for `300` seconds.

Token management, environment variables, and OAuth callback allowlists are documented in [CONFIGURATION.md](CONFIGURATION.md).
