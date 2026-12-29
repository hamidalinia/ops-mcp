#!/usr/bin/env bash
# Usage: sudo bash install.sh [--root] [--local | --domain mcp.example.com]
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }
RUN_USER=opsmcp DOMAIN="" LOCAL=0
while [ $# -gt 0 ]; do
  case "$1" in
    --root) RUN_USER=root ;;
    --local) LOCAL=1 ;;
    --domain) DOMAIN="$2"; shift ;;
    *) echo "Unknown option: $1"; exit 1 ;;
  esac
  shift
done

if command -v apt-get >/dev/null; then
  apt-get update -qq && apt-get install -y -qq python3 curl tar openssl iproute2
else
  PM=$(command -v dnf || command -v yum)
  "$PM" install -y python3 curl tar openssl iproute
fi

# Local mode: only 127.0.0.1, fixed token, no domain, HTTPS or open ports
if [ "$LOCAL" = 1 ]; then
  SRC="$(cd "$(dirname "$0")" && pwd)"
  install -D -m 644 "$SRC/server.py" /opt/ops-mcp/server.py
  [ "$RUN_USER" = root ] || id "$RUN_USER" >/dev/null 2>&1 || useradd -r -m -s /bin/bash "$RUN_USER"
  TOKEN=$(openssl rand -hex 32)
  HASH=$(openssl rand -hex 24 | python3 /opt/ops-mcp/server.py hash)
  mkdir -p /etc/ops-mcp /var/lib/ops-mcp
  chown -R "$RUN_USER" /var/lib/ops-mcp
  chmod 700 /var/lib/ops-mcp
  ( umask 077; printf 'PASSWORD_HASH=%s\nAPI_TOKEN=%s\nSTATE_DIR=/var/lib/ops-mcp\n' "$HASH" "$TOKEN" > /etc/ops-mcp/env )
  cat > /etc/systemd/system/ops-mcp.service <<UNIT
[Unit]
Description=ops-mcp server
After=network.target
[Service]
User=$RUN_USER
EnvironmentFile=/etc/ops-mcp/env
ExecStart=$(command -v python3) /opt/ops-mcp/server.py
Restart=always
[Install]
WantedBy=multi-user.target
UNIT
  systemctl disable --now ops-mcp-caddy 2>/dev/null || true
  systemctl daemon-reload
  systemctl enable ops-mcp
  systemctl restart ops-mcp
  sleep 2
  systemctl is-active --quiet ops-mcp || { echo "Service failed: journalctl -u ops-mcp"; exit 1; }
  printf '\nMCP URL : http://127.0.0.1:8765/mcp\nHeader  : Authorization: Bearer %s\n(For an MCP client running on this same server.)\n' "$TOKEN"
  exit 0
fi

systemctl stop ops-mcp-caddy 2>/dev/null || true
if ss -ltn | grep -qE ':(80|443)\s'; then
  echo "Port 80 or 443 is already in use (another web server?). Aborting."; exit 1
fi

if [ -z "$DOMAIN" ]; then
  # read the public IP from the network card; ask a web service only behind NAT
  is_public() { python3 -c 'import ipaddress,sys; sys.exit(not ipaddress.ip_address(sys.argv[1]).is_global)' "$1" 2>/dev/null; }
  IP=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p')
  if ! is_public "$IP"; then
    for url in https://api.ipify.org https://icanhazip.com https://ifconfig.me/ip; do
      IP=$(curl -4 -fsS -m 8 "$url" 2>/dev/null | tr -d '[:space:]') || true
      is_public "$IP" && break
    done
  fi
  is_public "$IP" || { echo "Could not find the public IP. Run again with --domain your.domain.com"; exit 1; }
  DOMAIN="${IP//./-}.sslip.io"
fi

CADDY_VERSION=2.11.9
case "$(uname -m)" in
  x86_64) ARCH=amd64 SUM=0e85544340290a16ce4bfb76fe7d65e9de1bf3a6e67f5ccfff30b30d27ea4c73e078077b7bf3e58ae60b6b12e44327705287059c775bca5782e8ee85ea7edd75 ;;
  aarch64) ARCH=arm64 SUM=9e5e76d7888542924de2c25353ae87c5f77e2a22c5b1198633cae13688922282e05383d142599205c88d8d80eee5e967d291214d7abce4835329a191b20dd6e0 ;;
  *) echo "Unsupported CPU"; exit 1 ;;
esac
TMP=$(mktemp -d)
curl -fsSL "https://github.com/caddyserver/caddy/releases/download/v$CADDY_VERSION/caddy_${CADDY_VERSION}_linux_$ARCH.tar.gz" -o "$TMP/caddy.tgz"
echo "$SUM  $TMP/caddy.tgz" | sha512sum -c - >/dev/null || { echo "Caddy checksum mismatch. Aborting."; exit 1; }
tar -xzf "$TMP/caddy.tgz" -C "$TMP" caddy
install -m 755 "$TMP/caddy" /usr/local/bin/ops-mcp-caddy
rm -rf "$TMP"
id opsmcp-web >/dev/null 2>&1 || useradd -r -M -s /bin/false opsmcp-web

SRC="$(cd "$(dirname "$0")" && pwd)"
install -D -m 644 "$SRC/server.py" /opt/ops-mcp/server.py
[ "$RUN_USER" = root ] || id "$RUN_USER" >/dev/null 2>&1 || useradd -r -m -s /bin/bash "$RUN_USER"

PASSWORD=$(openssl rand -base64 18)
HASH=$(printf '%s\n' "$PASSWORD" | python3 /opt/ops-mcp/server.py hash)
mkdir -p /etc/ops-mcp /var/lib/ops-mcp /var/lib/ops-mcp-caddy
chown -R opsmcp-web /var/lib/ops-mcp-caddy
rm -f /var/lib/ops-mcp/state.json   # reinstall logs everyone out
chown -R "$RUN_USER" /var/lib/ops-mcp
chmod 700 /var/lib/ops-mcp
( umask 077; printf 'PUBLIC_URL=https://%s\nPASSWORD_HASH=%s\nSTATE_DIR=/var/lib/ops-mcp\n' "$DOMAIN" "$HASH" > /etc/ops-mcp/env )
printf '%s {\n  reverse_proxy 127.0.0.1:8765\n}\n' "$DOMAIN" > /etc/ops-mcp/Caddyfile

cat > /etc/systemd/system/ops-mcp.service <<UNIT
[Unit]
Description=ops-mcp server
After=network.target
[Service]
User=$RUN_USER
EnvironmentFile=/etc/ops-mcp/env
ExecStart=$(command -v python3) /opt/ops-mcp/server.py
Restart=always
[Install]
WantedBy=multi-user.target
UNIT
cat > /etc/systemd/system/ops-mcp-caddy.service <<UNIT
[Unit]
Description=HTTPS for ops-mcp
After=network-online.target
[Service]
User=opsmcp-web
AmbientCapabilities=CAP_NET_BIND_SERVICE
NoNewPrivileges=true
Environment=XDG_DATA_HOME=/var/lib/ops-mcp-caddy XDG_CONFIG_HOME=/var/lib/ops-mcp-caddy
ExecStart=/usr/local/bin/ops-mcp-caddy run --config /etc/ops-mcp/Caddyfile --adapter caddyfile
Restart=always
[Install]
WantedBy=multi-user.target
UNIT

if command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; then
  firewall-cmd --permanent --add-service=http --add-service=https && firewall-cmd --reload
elif command -v ufw >/dev/null; then
  ufw allow 80/tcp && ufw allow 443/tcp
fi
systemctl daemon-reload
systemctl enable ops-mcp ops-mcp-caddy
systemctl restart ops-mcp ops-mcp-caddy

STATUS="NOT READY - check: journalctl -u ops-mcp-caddy (are ports 80/443 open at your provider?)"
for _ in $(seq 1 30); do
  if curl -fsS -m 5 -o /dev/null "https://$DOMAIN/.well-known/oauth-authorization-server" 2>/dev/null; then
    STATUS="OK"; break
  fi
  sleep 3
done

cat <<INFO

==================== ops-mcp ====================
HTTPS    : $STATUS
MCP URL  : https://$DOMAIN/mcp
Password : $PASSWORD
(No username needed. Save the password now.)

Connect to Claude:
  1. Open claude.ai > Customize > Connectors
  2. Add a custom connector (name: my-server)
  3. Paste the MCP URL, then click Add / Continue
  4. Click Connect, enter the password, click Allow
  5. In a new chat ask: "run uptime on my server"

Lost the password? Run install.sh again with the same options.
=================================================
INFO
