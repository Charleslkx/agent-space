#!/usr/bin/env bash
# Install official service files and, by default, the NaiveProxy-capable build.
set -euo pipefail
variant=${MCP_CADDY_VARIANT:-naive}
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }
case "$variant" in naive|standard) ;; *) fail 'MCP_CADDY_VARIANT must be naive or standard' ;; esac
[ "$EUID" -eq 0 ] || fail 'run as root'
if command -v caddy >/dev/null; then
  printf 'Using the existing Caddy installation.\n'
  exit
fi

if [ "$variant" = naive ]; then
  docker buildx version >/dev/null || fail 'Docker Buildx is required to build the NaiveProxy variant'
  build_dir=$(mktemp -d)
  trap 'rm -rf -- "$build_dir"' EXIT
  # The official builder supplies compatible Go, xcaddy and Caddy versions.
  docker buildx build --pull --output "type=local,dest=$build_dir" - <<'EOF'
FROM caddy:builder AS builder
RUN CGO_ENABLED=0 xcaddy build --output /usr/bin/caddy-naive \
    --with github.com/caddyserver/forwardproxy=github.com/klzgrad/forwardproxy@naive
FROM scratch
COPY --from=builder /usr/bin/caddy-naive /caddy
EOF
  "$build_dir/caddy" list-modules | grep -Fx http.handlers.forward_proxy >/dev/null
fi

keyring=/usr/share/keyrings/caddy-stable-archive-keyring.asc
curl -fsSL https://dl.cloudsmith.io/public/caddy/stable/gpg.key -o "$keyring"
chmod 644 "$keyring"
cat > /etc/apt/sources.list.d/mcp-caddy.list <<EOF
deb [signed-by=$keyring] https://dl.cloudsmith.io/public/caddy/stable/deb/debian any-version main
EOF
apt-get update
apt-get install -y caddy
[ "$variant" = naive ] || exit 0

"$build_dir/caddy" validate --adapter caddyfile --config /etc/caddy/Caddyfile
install -m 755 "$build_dir/caddy" /usr/bin/caddy.naive
dpkg-divert --divert /usr/bin/caddy.default --rename /usr/bin/caddy
restore_stock() {
  update-alternatives --remove caddy /usr/bin/caddy.naive || true
  update-alternatives --remove caddy /usr/bin/caddy.default || true
  dpkg-divert --divert /usr/bin/caddy.default --rename --remove /usr/bin/caddy
  systemctl restart caddy
}
trap restore_stock ERR
update-alternatives --install /usr/bin/caddy caddy /usr/bin/caddy.default 10
update-alternatives --install /usr/bin/caddy caddy /usr/bin/caddy.naive 50
systemctl restart caddy
trap - ERR
