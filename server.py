#!/usr/bin/env python3
"""ops-mcp: a small MCP server (Streamable HTTP + OAuth 2.1) to manage a Linux server.
Standard library only, Python 3.6+. Listens on 127.0.0.1; put HTTPS in front of it."""
import base64, hashlib, hmac, html, json, os, secrets, signal, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, urlencode, urlparse

PUBLIC_URL = os.environ.get("PUBLIC_URL", "http://127.0.0.1:8765").rstrip("/")
PORT = int(os.environ.get("PORT", "8765"))
STATE_DIR = os.environ.get("STATE_DIR", "./state")
PASS_HASH = os.environ.get("PASSWORD_HASH", "")  # salt_hex:hash_hex
ACCESS_TTL, REFRESH_TTL, MAX_OUT = 3600, 30 * 86400, 60000
LOCK = threading.RLock()
CODES, HITS = {}, {}

def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()

def hash_password(pw, salt=None):
    salt = salt or os.urandom(16)
    return salt.hex() + ":" + hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 200000).hex()

def check_password(pw):
    salt = bytes.fromhex(PASS_HASH.split(":")[0])
    return hmac.compare_digest(hash_password(pw, salt), PASS_HASH)

def limited(key, limit, add=True):
    """Sliding 10 minute window per key (client IP), so strangers cannot lock out the owner."""
    with LOCK:
        now = time.time()
        if len(HITS) > 5000:
            HITS.clear()
        hits = [t for t in HITS.get(key, []) if t > now - 600]
        full = len(hits) >= limit
        if add and not full:
            hits.append(now)
        HITS[key] = hits
        return full

def safe_redirect(u):
    if not isinstance(u, str) or len(u) > 500 or any(not 32 < ord(c) < 127 for c in u) or "#" in u:
        return False
    p = urlparse(u)
    return bool(p.hostname) and (p.scheme == "https"
                                 or (p.scheme == "http" and p.hostname in ("localhost", "127.0.0.1")))

def load():
    try:
        with open(os.path.join(STATE_DIR, "state.json")) as f:
            return json.load(f)
    except FileNotFoundError:
        return {"clients": {}, "tokens": {}}

def save(state):
    fd, tmp = tempfile.mkstemp(dir=STATE_DIR)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    os.replace(tmp, os.path.join(STATE_DIR, "state.json"))

def audit(entry):
    with LOCK, open(os.path.join(STATE_DIR, "audit.log"), "a") as f:
        f.write(time.strftime("%F %T ") + json.dumps(entry, ensure_ascii=False)[:2000] + "\n")

def clip(s):
    return s if len(s) <= MAX_OUT else s[:MAX_OUT] + "\n...[truncated]"

def t_shell(a):
    timeout = max(1, min(int(a.get("timeout", 60)), 600))
    with tempfile.TemporaryFile() as out:
        p = subprocess.Popen(["/bin/bash", "-c", a["command"]], stdin=subprocess.DEVNULL,
                             stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            status = "exit code %d" % p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            status = "killed: timeout"
        out.seek(0)
        return clip(out.read(MAX_OUT + 1).decode("utf-8", "replace")) + "\n[" + status + "]"

def t_read(a):
    with open(a["path"], "rb") as f:
        return clip(f.read(MAX_OUT + 1).decode("utf-8", "replace"))

def t_write(a):
    with open(a["path"], "w", encoding="utf-8") as f:
        f.write(a["content"])
    return "written"

def t_list(a):
    return clip("\n".join(n + ("/" if os.path.isdir(os.path.join(a["path"], n)) else "")
                          for n in sorted(os.listdir(a["path"]))))

def tool(name, desc, props, required, readonly):
    return {"name": name, "description": desc,
            "inputSchema": {"type": "object", "properties": props, "required": required},
            "annotations": {"readOnlyHint": readonly, "destructiveHint": not readonly}}

S = {"type": "string"}
TOOLS = [
    tool("shell", "Run a bash command on the server.", {"command": S, "timeout": {"type": "integer"}}, ["command"], False),
    tool("read_file", "Read a text file.", {"path": S}, ["path"], True),
    tool("write_file", "Create or overwrite a text file.", {"path": S, "content": S}, ["path", "content"], False),
    tool("list_dir", "List a directory.", {"path": S}, ["path"], True),
]
HANDLERS = {"shell": t_shell, "read_file": t_read, "write_file": t_write, "list_dir": t_list}

def rpc(msg):
    method, params = msg.get("method"), msg.get("params") or {}
    if method == "initialize":
        result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "ops-mcp", "version": "0.1.0"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        audit({"tool": name, "args": {k: v for k, v in args.items() if k != "content"}})
        try:
            text, err = HANDLERS[name](args), False
        except Exception as e:
            text, err = "%s: %s" % (type(e).__name__, e), True
        result = {"content": [{"type": "text", "text": text}], "isError": err}
    else:
        return {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32601, "message": "Method not found"}}
    return {"jsonrpc": "2.0", "id": msg.get("id"), "result": result}

def issue(state, client_id):
    now = time.time()
    state["tokens"] = {k: v for k, v in state["tokens"].items() if v["exp"] > now}
    access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    state["tokens"][sha(access)] = {"type": "access", "exp": now + ACCESS_TTL, "client": client_id}
    state["tokens"][sha(refresh)] = {"type": "refresh", "exp": now + REFRESH_TTL, "client": client_id}
    save(state)
    return {"access_token": access, "refresh_token": refresh, "token_type": "Bearer", "expires_in": ACCESS_TTL}

PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<body style="font-family:sans-serif;max-width:360px;margin:60px auto;padding:0 16px">
<h2>ops-mcp</h2><p>Give <b>full control of this server</b> to:<br><code>%s</code></p>
<form method="post">%s<input type="password" name="password" placeholder="Password" required autofocus>
<button>Allow</button></form></body>"""

class Handler(BaseHTTPRequestHandler):
    server_version = "ops-mcp"
    timeout = 60

    def send(self, code, body=b"", ctype="application/json", headers=None):
        if not isinstance(body, (bytes, str)):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def ip(self):
        # we listen on localhost only; Caddy sets this header to the real client address
        return self.headers.get("X-Forwarded-For", self.client_address[0]).split(",")[-1].strip()

    def authorized(self):
        auth = self.headers.get("Authorization", "")
        t = load()["tokens"].get(sha(auth[7:])) if auth.startswith("Bearer ") else None
        static = os.environ.get("API_TOKEN", "")  # set only by install.sh --local
        if static and hmac.compare_digest(sha(auth), sha("Bearer " + static)):
            return True
        return bool(t) and t["type"] == "access" and t["exp"] >= time.time()

    def body(self, limit):
        n = int(self.headers.get("Content-Length") or 0)
        if n < 0 or n > limit:
            raise ValueError("bad body size")
        return self.rfile.read(n).decode()

    def form(self, raw):
        return {k: v[0] for k, v in parse_qs(raw).items()}

    def valid_client(self, q):
        c = load()["clients"].get(q.get("client_id", ""))
        return (c is not None and q.get("redirect_uri") in c["redirect_uris"]
                and q.get("response_type") == "code" and q.get("code_challenge_method") == "S256"
                and bool(q.get("code_challenge")))

    def consent(self, q, code=200):
        hidden = "".join('<input type="hidden" name="%s" value="%s">' % (html.escape(k), html.escape(v))
                         for k, v in q.items() if k != "password")
        self.send(code, PAGE % (html.escape(q["redirect_uri"]), hidden), "text/html; charset=utf-8")

    def do_GET(self):
        u = urlparse(self.path)
        if u.path.startswith("/.well-known/oauth-protected-resource"):
            self.send(200, {"resource": PUBLIC_URL + "/mcp", "authorization_servers": [PUBLIC_URL]})
        elif u.path.startswith("/.well-known/oauth-authorization-server"):
            self.send(200, {"issuer": PUBLIC_URL, "authorization_endpoint": PUBLIC_URL + "/authorize",
                            "token_endpoint": PUBLIC_URL + "/token", "registration_endpoint": PUBLIC_URL + "/register",
                            "response_types_supported": ["code"], "code_challenge_methods_supported": ["S256"],
                            "grant_types_supported": ["authorization_code", "refresh_token"],
                            "token_endpoint_auth_methods_supported": ["none"]})
        elif u.path == "/authorize":
            q = self.form(u.query)
            self.consent(q) if self.valid_client(q) else self.send(400, {"error": "invalid_request"})
        else:
            self.send(405 if u.path == "/mcp" else 404)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/mcp" and not self.authorized():
                return self.send(401, {"error": "invalid_token"}, headers={
                    "WWW-Authenticate": 'Bearer resource_metadata="%s/.well-known/oauth-protected-resource"' % PUBLIC_URL})
            raw = self.body(2000000 if path == "/mcp" else 8192)
            if path == "/mcp":
                self.mcp(raw)
            elif path == "/register":
                self.register(json.loads(raw))
            elif path == "/authorize":
                self.authorize(self.form(raw))
            elif path == "/token":
                self.token(self.form(raw))
            else:
                self.send(404)
        except (ValueError, KeyError, TypeError, AttributeError):
            self.send(400, {"error": "invalid_request"})

    def mcp(self, raw):
        msg = json.loads(raw)
        if "id" not in msg or "method" not in msg:
            return self.send(202)
        self.send(200, rpc(msg))

    def register(self, data):
        uris = data.get("redirect_uris")
        if limited("reg " + self.ip(), 10):
            return self.send(429, {"error": "too many registrations, wait 10 minutes"})
        if not (isinstance(uris, list) and 0 < len(uris) <= 5 and all(safe_redirect(u) for u in uris)):
            return self.send(400, {"error": "invalid_redirect_uri"})
        with LOCK:
            state = load()
            # drop the oldest registrations that hold no token
            used = {v["client"] for v in state["tokens"].values()}
            idle = sorted((c["at"], i) for i, c in state["clients"].items() if i not in used)
            for _, i in idle[:max(0, len(idle) - 49)]:
                del state["clients"][i]
            cid = secrets.token_urlsafe(16)
            state["clients"][cid] = {"redirect_uris": uris, "at": time.time()}
            save(state)
        self.send(201, {"client_id": cid, "redirect_uris": uris, "token_endpoint_auth_method": "none"})

    def authorize(self, q):
        if not self.valid_client(q):
            return self.send(400, {"error": "invalid_request"})
        with LOCK:
            if limited("login " + self.ip(), 10, add=False):
                return self.send(429, {"error": "too many attempts, wait 10 minutes"})
            if not check_password(q.get("password", "")):
                limited("login " + self.ip(), 10)
                return self.consent(q, 401)
            code = secrets.token_urlsafe(32)
            CODES[code] = dict(q, exp=time.time() + 120)
        args = {"code": code}
        if "state" in q:
            args["state"] = q["state"]
        uri = q["redirect_uri"]
        self.send(302, headers={"Location": uri + ("&" if "?" in uri else "?") + urlencode(args)})

    def token(self, f):
        bad = {"error": "invalid_grant"}
        with LOCK:
            state = load()
            if f.get("grant_type") == "authorization_code":
                c = CODES.pop(f.get("code", ""), None)
                challenge = base64.urlsafe_b64encode(
                    hashlib.sha256(f.get("code_verifier", "").encode()).digest()).rstrip(b"=").decode()
                if (not c or c["exp"] < time.time() or c["client_id"] != f.get("client_id")
                        or c["redirect_uri"] != f.get("redirect_uri") or c["code_challenge"] != challenge):
                    return self.send(400, bad)
                return self.send(200, issue(state, c["client_id"]))
            if f.get("grant_type") == "refresh_token":
                t = state["tokens"].pop(sha(f.get("refresh_token", "")), None)
                if (not t or t["type"] != "refresh" or t["exp"] < time.time()
                        or t["client"] != f.get("client_id")):
                    return self.send(400, bad)
                return self.send(200, issue(state, t["client"]))
        self.send(400, {"error": "unsupported_grant_type"})

class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True

if __name__ == "__main__":
    if sys.argv[1:] == ["hash"]:
        print(hash_password(sys.stdin.readline().rstrip("\n")))
        sys.exit()
    if not PASS_HASH:
        sys.exit("PASSWORD_HASH is not set")
    os.umask(0o077)
    os.makedirs(STATE_DIR, exist_ok=True)
    Server(("127.0.0.1", PORT), Handler).serve_forever()
