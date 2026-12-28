#!/usr/bin/env bash
# Render or publish one MCP site using the packaged Caddy systemd service.
set -euo pipefail
service=${1:?service required}
mode=${2:-render}
domain=${DOMAIN:?set DOMAIN to the full public hostname}
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }
[[ ${#domain} -le 253 && "$domain" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$ ]] || fail 'invalid DOMAIN: use a lowercase hostname without scheme, port or path'
case "$service" in
  lark-doc-pro)     port=8765 size=33554432 timeout=300 ;;
  brave-search-pro) port=8766 size=2097152  timeout=300 ;;
  firecrawl-pro)    port=8767 size=2097152  timeout=300 ;;
  lark-cli-pro)     port=8768 size=2097152  timeout=190 ;;
  exa-pro)          port=8769 size=2097152  timeout=900 ;;
  colab-cli-mcp)    port=8770 size=8388608  timeout=300 ;;
  superpowers-pro)   port=8771 size=2097152  timeout=300 ;;
  *) fail 'unknown service' ;;
esac
render() {
  cat <<EOF
$domain {
	request_body {
		max_size $size
	}
	log_skip
	reverse_proxy 127.0.0.1:$port {
		transport http {
			read_timeout ${timeout}s
			write_timeout ${timeout}s
		}
	}
}
EOF
}
case "$mode" in
  render) render; exit ;;
  install) ;;
  *) fail 'mode must be render or install' ;;
esac
[ "$EUID" -eq 0 ] || fail 'install mode requires root'
systemctl is-active --quiet caddy || fail 'start the packaged Caddy service first'

config=/etc/caddy/Caddyfile
site_dir=/etc/caddy/mcp-sites
site=$site_dir/$service.caddy
import_line="import $site_dir/*.caddy"
[ -f "$config" ] && [ ! -L "$config" ] || fail "expected a regular file at $config"

exec 9>/run/lock/mcp-caddy.lock
flock 9
install -d -m 755 "$site_dir"
[ ! -L "$site" ] || fail "site is a symlink: $site"

backup=$(mktemp -d)
trap 'rm -rf -- "$backup"' EXIT
cp -p "$config" "$backup/Caddyfile"
if [ -e "$site" ]; then cp -p "$site" "$backup/site"; fi
rollback() {
  cp -p "$backup/Caddyfile" "$config"
  if [ -e "$backup/site" ]; then cp -p "$backup/site" "$site"; else rm -f "$site"; fi
}
trap 'rollback' ERR
render > "$backup/rendered"
install -m 644 "$backup/rendered" "$site"
if ! grep -Fxq "$import_line" "$config"; then printf '\n%s\n' "$import_line" >> "$config"; fi
if ! caddy validate --adapter caddyfile --config "$config"; then
  rollback
  fail 'Caddy validation failed; restored prior files'
fi
if ! systemctl reload caddy; then
  rollback
  fail 'Caddy reload failed; restored prior files'
fi
