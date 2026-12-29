#!/usr/bin/env bash
# Usage: sudo bash install.sh [--root] [--domain mcp.example.com]
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }
RUN_USER=opsmcp DOMAIN=""
while [ $# -gt 0 ]; do
  case "$1" in
    --root) RUN_USER=root ;;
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

systemctl stop ops-mcp-caddy 2>/dev/null || true
if ss -ltn | grep -qE ':(80|443)\s'; then
  echo "Port 80 or 443 is already in use (another web server?). Aborting."; exit 1
fi

if [ -z "$DOMAIN" ]; then
  IP=$(curl -4 -fsS https://api.ipify.org)
  DOMAIN="${IP//./-}.sslip.io"
fi

case "$(uname -m)" in
  x86_64) ARCH=amd64 ;;
  aarch64) ARCH=arm64 ;;
  *) echo "Unsupported CPU"; exit 1 ;;
esac
curl -fsSL "https://caddyserver.com/api/download?os=linux&arch=$ARCH" -o /usr/local/bin/ops-mcp-caddy
chmod 755 /usr/local/bin/ops-mcp-caddy

SRC="$(cd "$(dirname "$0")" && pwd)"
install -D -m 644 "$SRC/server.py" /opt/ops-mcp/server.py
[ "$RUN_USER" = root ] || id "$RUN_USER" >/dev/null 2>&1 || useradd -r -m -s /bin/bash "$RUN_USER"

PASSWORD=$(openssl rand -base64 18)
HASH=$(printf '%s\n' "$PASSWORD" | python3 /opt/ops-mcp/server.py hash)
mkdir -p /etc/ops-mcp /var/lib/ops-mcp /var/lib/ops-mcp-caddy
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
