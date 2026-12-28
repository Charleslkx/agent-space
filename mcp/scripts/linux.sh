#!/usr/bin/env bash
# Shared host preparation. Service wrappers supply name and loopback port.
set -euo pipefail
service=${1:?service required}
app_port=${2:?port required}
mode=${3:-check}
domain=${DOMAIN:?set DOMAIN to a public hostname}
proxy=${MCP_PROXY:-caddy}
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }
[[ ${#domain} -le 253 && "$domain" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$ ]] || fail 'invalid DOMAIN: use a lowercase hostname without scheme, port or path'
case "$mode" in check|install) ;; *) fail 'usage: scripts/ubuntu.sh [check|install]' ;; esac
case "$proxy" in caddy|nginx) ;; *) fail 'MCP_PROXY must be caddy or nginx' ;; esac
[ -r /etc/os-release ] || fail 'Ubuntu or Debian is required'
. /etc/os-release
case "$ID:$VERSION_ID" in
  ubuntu:22.04|ubuntu:24.04|ubuntu:26.04|ubuntu:26.10|debian:12|debian:13) ;;
  *) fail "unsupported OS: $ID $VERSION_ID" ;;
esac
case "$(uname -m)" in x86_64|aarch64) ;; *) fail 'amd64 or arm64 is required' ;; esac
[ "$EUID" -eq 0 ] || fail 'run with sudo env DOMAIN=hostname scripts/ubuntu.sh check (or install)'
command -v systemctl >/dev/null || fail 'systemd is required'
case "$service:$app_port" in brave-search-pro:8766|firecrawl-pro:8767|exa-pro:8769|lark-cli-pro:8768|lark-doc-pro:8765|colab-cli-mcp:8770|superpowers-pro:8771) ;; *) fail 'unknown service or mismatched port' ;; esac
for cmd in curl openssl ss getent; do
  command -v "$cmd" >/dev/null || fail "missing $cmd; install prerequisites from DEPLOYMENT.md first"
done
getent ahosts "$domain" >/dev/null || fail "$domain has no DNS result"
# Inspect each occupied port before starting the selected proxy.
for port in 80 443; do
  if ss -H -ltn "sport = :$port" | grep -q .; then
    listeners=$(ss -H -ltnp "sport = :$port")
    while IFS= read -r listener; do
      [[ "$listener" == *\""$proxy"\"* ]] || fail "TCP $port is occupied by a process other than $proxy; select the existing proxy with MCP_PROXY or migrate it first"
    done <<< "$listeners"
  fi
done
if ss -H -ltn "sport = :$app_port" | grep -q .; then
  printf 'TCP %s is occupied; for an existing %s deployment verify ownership before continuing.\n' "$app_port" "$service" >&2
  # Existing deployments can be checked again, but fresh installs cannot claim their port.
  [ "$mode" != install ] || fail 'application port is already occupied; use check for an existing deployment'
fi
df -Pm / | awk 'NR==2 { exit ($4 < 2048) }' || fail 'at least 2 GiB free disk is required'
awk '/MemTotal/ { exit ($2 < 1048576) }' /proc/meminfo || fail 'at least 1 GiB RAM is required'
if [ "$mode" = install ]; then
  apt-get update
  apt-get install -y ca-certificates curl openssl iproute2 python3 python3-venv
fi
bash "$(dirname -- "${BASH_SOURCE[0]}")/check-python.sh" --setup
if [ "$mode" = install ]; then
  if ! command -v docker >/dev/null; then
    # Do not remove a host container runtime automatically.
    for pkg in docker.io docker-compose docker-compose-v2 docker-doc docker-buildx podman-docker containerd runc; do
      if dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null | grep -qx 'install ok installed'; then
        fail "conflicting package $pkg; migrate the existing runtime before installing Docker CE"
      fi
    done
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL "https://download.docker.com/linux/$ID/gpg" -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
    cat > /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/$ID
Suites: $VERSION_CODENAME
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF
    apt-get update
    apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  fi
  docker compose version >/dev/null 2>&1 || fail 'existing Docker lacks Compose plugin; install a compatible plugin from its package source'
  systemctl enable --now docker
  if [ "$proxy" = caddy ]; then
    bash "$(dirname -- "${BASH_SOURCE[0]}")/install-caddy.sh"
  else
    apt-get install -y nginx certbot
  fi
  systemctl enable --now "$proxy"
fi
command -v "$proxy" >/dev/null || fail "missing $proxy; install prerequisites from DEPLOYMENT.md first"
docker compose version >/dev/null
docker compose up --help | grep -q -- '--wait-timeout' || fail 'Compose with --wait-timeout support is required; upgrade the plugin'
docker info >/dev/null
if [ "$proxy" = caddy ]; then
  # Adapt a site as well as validating the live configuration so older builds
  # missing a required directive fail before publishing the first MCP site.
  DOMAIN="$domain" bash "$(dirname -- "${BASH_SOURCE[0]}")/caddy.sh" "$service" render |
    caddy adapt --adapter caddyfile --config - >/dev/null
  caddy validate --adapter caddyfile --config /etc/caddy/Caddyfile
else
  command -v certbot >/dev/null || fail 'missing certbot; install prerequisites from DEPLOYMENT.md first'
  nginx -t
fi
printf 'Host check passed for %s at %s; verify public DNS and external TCP 80/443 separately.\n' "$service" "$domain"
