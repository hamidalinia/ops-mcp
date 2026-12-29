# ops-mcp
Manage your Linux VPS from an MCP client. One Python file, no dependencies.

> Warning: anyone who has your password can control the server. Do not install on a server with important data.

## Install (Ubuntu 20.04+, AlmaLinux / Rocky / CentOS Stream 8+)
```bash
git clone https://github.com/hamidalinia/ops-mcp.git
cd ops-mcp
sudo bash install.sh          # runs as a limited user
sudo bash install.sh --root   # full server control
```
Local only (MCP client on the same server, no domain needed): `sudo bash install.sh --root --local`

Optional: `--domain mcp.example.com` (default is a free sslip.io name).

Add the printed URL to your MCP client as a custom connector and sign in with the password.
Use it only with a client and provider that are available in your country, under their terms.

- Logs: `journalctl -u ops-mcp`, commands: `/var/lib/ops-mcp/audit.log`
- Uninstall: `systemctl disable --now ops-mcp ops-mcp-caddy`
