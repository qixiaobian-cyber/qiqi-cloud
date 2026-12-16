#!/usr/bin/env python3
"""
七七云端服务：账号注册/登录、云端备份同步、云端 IM 网关。

只用 Python 标准库（http.server + sqlite3 + urllib），不依赖第三方包，
方便直接丢到免费云主机（如 Altare）上跑。

启动：
    python3 server.py --host 0.0.0.0 --port 8080 --data ./data

接口：
    POST /v1/auth/register   {"email","password"} -> {"token","userId","email"}
    POST /v1/auth/login      {"email","password"} -> {"token","userId","email"}
    GET  /v1/auth/me         Authorization: Bearer <token> -> {"userId","email"}
    POST /v1/sync/push       Authorization: Bearer <token>, body = zip 字节 -> {"version"}
    GET  /v1/sync/pull       Authorization: Bearer <token> -> zip 字节
    GET  /v1/sync/meta       Authorization: Bearer <token> -> {"version","updatedAt","size"}
    POST /v1/im/register     {"channel":"telegram","token":"..."} -> {"channel","ok"}
    GET  /v1/im/status       -> {"channels":[...]}
    POST /v1/im/unregister   {"channel":"telegram"}
    GET  /v1/health          -> {"ok":true}
"""
import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY = 64 * 1024 * 1024  # 64MB
TOKEN_TTL = 90 * 24 * 3600


def now_ms() -> int:
    return int(time.time() * 1000)


def hash_password(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), 120_000
    ).hex()


class Store:
    def __init__(self, path: str):
        os.makedirs(path, exist_ok=True)
        self.db = sqlite3.connect(os.path.join(path, "qiqi.db"), check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                email TEXT UNIQUE NOT NULL,
                salt TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS tokens (
                token TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                expires_at INTEGER NOT NULL
            )
            """
        )
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS sync_blobs (
                user_id TEXT PRIMARY KEY,
                version INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                blob BLOB NOT NULL
            )
            """
        )
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS im_configs (
                channel TEXT PRIMARY KEY,
                token TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_configs (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                base_url TEXT NOT NULL,
                api_key TEXT NOT NULL,
                model TEXT NOT NULL,
                system_prompt TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        self.db.commit()
        self.lock = threading.Lock()

    # ---------- 账号 ----------

    def register(self, email: str, password: str):
        email = email.strip().lower()
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            return None, "邮箱格式不对"
        if len(password) < 6:
            return None, "密码至少 6 位"
        salt = secrets.token_hex(16)
        user_id = secrets.token_hex(16)
        with self.lock:
            try:
                self.db.execute(
                    "INSERT INTO users (id, email, salt, password_hash, created_at) VALUES (?,?,?,?,?)",
                    (user_id, email, salt, hash_password(password, salt), now_ms()),
                )
                self.db.commit()
            except sqlite3.IntegrityError:
                return None, "这个邮箱已经注册过"
        return self._issue_token(user_id), None

    def login(self, email: str, password: str):
        email = email.strip().lower()
        row = self.db.execute(
            "SELECT id, salt, password_hash FROM users WHERE email=?", (email,)
        ).fetchone()
        if not row:
            return None, "邮箱或密码不对"
        user_id, salt, expected = row
        if hash_password(password, salt) != expected:
            return None, "邮箱或密码不对"
        return self._issue_token(user_id), None

    def _issue_token(self, user_id: str) -> str:
        token = secrets.token_urlsafe(32)
        self.db.execute(
            "INSERT INTO tokens (token, user_id, expires_at) VALUES (?,?,?)",
            (token, user_id, now_ms() + TOKEN_TTL * 1000),
        )
        self.db.commit()
        return token

    def user_by_token(self, token: str):
        row = self.db.execute(
            "SELECT u.id, u.email, t.expires_at FROM tokens t JOIN users u ON u.id=t.user_id WHERE t.token=?",
            (token,),
        ).fetchone()
        if not row:
            return None
        user_id, email, expires_at = row
        if expires_at < now_ms():
            return None
        return user_id, email

    # ---------- 同步 ----------

    def push(self, user_id: str, blob: bytes):
        with self.lock:
            row = self.db.execute(
                "SELECT version FROM sync_blobs WHERE user_id=?", (user_id,)
            ).fetchone()
            version = (row[0] + 1) if row else 1
            self.db.execute(
                "INSERT OR REPLACE INTO sync_blobs (user_id, version, updated_at, blob) VALUES (?,?,?,?)",
                (user_id, version, now_ms(), blob),
            )
            self.db.commit()
        return version

    def pull(self, user_id: str):
        row = self.db.execute(
            "SELECT version, updated_at, blob FROM sync_blobs WHERE user_id=?", (user_id,)
        ).fetchone()
        return row

    def meta(self, user_id: str):
        row = self.db.execute(
            "SELECT version, updated_at, length(blob) FROM sync_blobs WHERE user_id=?",
            (user_id,),
        ).fetchone()
        if not row:
            return {"version": 0, "updatedAt": 0, "size": 0}
        return {"version": row[0], "updatedAt": row[1], "size": row[2]}

    # ---------- IM 云端网关 ----------

    def im_set(self, channel: str, token: str):
        with self.lock:
            self.db.execute(
                "INSERT OR REPLACE INTO im_configs (channel, token, updated_at) VALUES (?,?,?)",
                (channel, token, now_ms()),
            )
            self.db.commit()

    def im_del(self, channel: str):
        with self.lock:
            self.db.execute("DELETE FROM im_configs WHERE channel=?", (channel,))
            self.db.commit()

    def im_list(self):
        return self.db.execute(
            "SELECT channel, token, updated_at FROM im_configs ORDER BY channel"
        ).fetchall()

    def agent_config_set(self, base_url: str, api_key: str, model: str, system_prompt: str):
        with self.lock:
            self.db.execute(
                "INSERT OR REPLACE INTO agent_configs (id, base_url, api_key, model, system_prompt, updated_at) VALUES (1,?,?,?,?,?)",
                (base_url, api_key, model, system_prompt, now_ms()),
            )
            self.db.commit()

    def agent_config_get(self):
        row = self.db.execute(
            "SELECT base_url, api_key, model, system_prompt FROM agent_configs WHERE id=1"
        ).fetchone()
        if not row:
            return None
        return {"baseUrl": row[0], "apiKey": row[1], "model": row[2], "systemPrompt": row[3]}

    def agent_config_clear(self):
        with self.lock:
            self.db.execute("DELETE FROM agent_configs WHERE id=1")
            self.db.commit()


class CloudImGateway:
    """
    云端 IM 网关：服务器替手机维持 Telegram 长轮询，手机上收到的是中转后的消息。

    目前实现 Telegram（getUpdates 长轮询）；QQ/微信需要额外协议，留空。
    收到消息后写入内存队列，手机端通过 /v1/im/poll 拉取并回复 /v1/im/reply。
    """

    def __init__(self, store: Store):
        self.store = store
        self.threads = {}
        self.queues = {}  # channel -> list of messages
        self.lock = threading.Lock()
        self.replies = {}  # channel -> list of (conversation_id, text)

    def start_all(self):
        for channel, token, _ in self.store.im_list():
            self.start(channel, token)

    def start(self, channel: str, token: str):
        if channel in self.threads and self.threads[channel].is_alive():
            return
        if channel != "telegram":
            return
        t = threading.Thread(target=self._telegram_loop, args=(token,), daemon=True)
        self.threads[channel] = t
        t.start()

    def stop(self, channel: str):
        self.threads.pop(channel, None)

    def _ask_model(self, text: str) -> str:
        """用用户上传的模型配置回复一条 IM 消息。"""
        cfg = self.store.agent_config_get()
        if not cfg:
            return ""
        base = cfg["baseUrl"].rstrip("/")
        path = cfg.get("apiPath") or "/chat/completions"
        url = base + path
        messages = []
        if cfg["systemPrompt"]:
            messages.append({"role": "system", "content": cfg["systemPrompt"]})
        messages.append({"role": "user", "content": text})
        body = json.dumps(
            {"model": cfg["model"], "messages": messages, "stream": False}
        ).encode()
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {cfg['apiKey']}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read().decode())
            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            return (msg.get("content") or "").strip()
        except Exception as e:
            print("[cloud-im] model error:", e, flush=True)
            return ""

    def _telegram_loop(self, token: str):
        offset = 0
        while True:
            try:
                url = f"https://api.telegram.org/bot{token}/getUpdates"
                body = json.dumps(
                    {"offset": offset, "timeout": 25, "allowed_updates": ["message"]}
                ).encode()
                req = urllib.request.Request(
                    url, data=body, headers={"Content-Type": "application/json"}
                )
                with urllib.request.urlopen(req, timeout=40) as resp:
                    data = json.loads(resp.read().decode())
                if not data.get("ok"):
                    time.sleep(5)
                    continue
                for upd in data.get("result", []):
                    offset = max(offset, upd.get("update_id", 0) + 1)
                    msg = upd.get("message") or {}
                    text = msg.get("text")
                    if not text:
                        continue
                    chat = msg.get("chat") or {}
                    chat_id = str(chat.get("id", ""))
                    if not chat_id:
                        continue
                    with self.lock:
                        self.queues.setdefault("telegram", []).append(
                            {"conversationId": chat_id, "text": text, "at": now_ms()}
                        )
                        self.queues["telegram"] = self.queues["telegram"][-200:]
                    # 配了模型就直接在云端回复（手机不用开着）
                    if self.store.agent_config_get():
                        reply = self._ask_model(text)
                        if reply:
                            self.send("telegram", chat_id, reply)
                time.sleep(1)
            except Exception:
                time.sleep(5)

    def drain(self, channel: str):
        with self.lock:
            items = self.queues.get(channel, [])
            self.queues[channel] = []
        return items

    def send(self, channel: str, conversation_id: str, text: str):
        token_row = self.store.db.execute(
            "SELECT token FROM im_configs WHERE channel=?", (channel,)
        ).fetchone()
        if not token_row or channel != "telegram":
            return False
        token = token_row[0]
        try:
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            body = json.dumps(
                {"chat_id": conversation_id, "text": text[:4000], "disable_web_page_preview": True}
            ).encode()
            req = urllib.request.Request(
                url, data=body, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode()).get("ok", False)
        except Exception:
            return False


class Handler(BaseHTTPRequestHandler):
    store: Store = None
    gateway: CloudImGateway = None

    def log_message(self, fmt, *args):
        print("[%s] %s" % (time.strftime("%H:%M:%S"), fmt % args), flush=True)

    # ---------- helpers ----------

    def _json(self, code: int, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth(self):
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return None
        return self.store.user_by_token(header[7:].strip())

    def _read_json(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0 or length > MAX_BODY:
            return None
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return None

    # ---------- routes ----------

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/v1/health":
            return self._json(200, {"ok": True, "time": now_ms()})

        if path == "/v1/auth/me":
            user = self._auth()
            if not user:
                return self._json(401, {"error": "未登录"})
            return self._json(200, {"userId": user[0], "email": user[1]})

        if path == "/v1/sync/meta":
            user = self._auth()
            if not user:
                return self._json(401, {"error": "未登录"})
            return self._json(200, self.store.meta(user[0]))

        if path == "/v1/sync/pull":
            user = self._auth()
            if not user:
                return self._json(401, {"error": "未登录"})
            row = self.store.pull(user[0])
            if not row:
                return self._json(404, {"error": "还没有云端备份"})
            version, updated_at, blob = row
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("X-Sync-Version", str(version))
            self.send_header("X-Sync-Updated-At", str(updated_at))
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)
            return

        if path == "/v1/im/status":
            rows = self.store.im_list()
            channels = [
                {"channel": r[0], "updatedAt": r[2], "connected": r[0] in self.gateway.threads}
                for r in rows
            ]
            return self._json(200, {"channels": channels})

        if path == "/v1/im/poll":
            channel = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("channel", ["telegram"])[0]
            return self._json(200, {"messages": self.gateway.drain(channel)})

        return self._json(404, {"error": "not found"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path

        if path == "/v1/auth/register":
            data = self._read_json() or {}
            token, err = self.store.register(data.get("email", ""), data.get("password", ""))
            if err:
                return self._json(400, {"error": err})
            user = self.store.user_by_token(token)
            return self._json(200, {"token": token, "userId": user[0], "email": user[1]})

        if path == "/v1/auth/login":
            data = self._read_json() or {}
            token, err = self.store.login(data.get("email", ""), data.get("password", ""))
            if err:
                return self._json(400, {"error": err})
            user = self.store.user_by_token(token)
            return self._json(200, {"token": token, "userId": user[0], "email": user[1]})

        if path == "/v1/sync/push":
            user = self._auth()
            if not user:
                return self._json(401, {"error": "未登录"})
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0 or length > MAX_BODY:
                return self._json(400, {"error": "body 太大或为空"})
            blob = self.rfile.read(length)
            version = self.store.push(user[0], blob)
            return self._json(200, {"version": version})

        if path == "/v1/im/register":
            user = self._auth()
            if not user:
                return self._json(401, {"error": "未登录"})
            data = self._read_json() or {}
            channel = data.get("channel", "telegram")
            token = data.get("token", "").strip()
            if not token:
                return self._json(400, {"error": "缺少 token"})
            self.store.im_set(channel, token)
            self.gateway.start(channel, token)
            return self._json(200, {"channel": channel, "ok": True})

        if path == "/v1/im/unregister":
            user = self._auth()
            if not user:
                return self._json(401, {"error": "未登录"})
            data = self._read_json() or {}
            channel = data.get("channel", "telegram")
            self.store.im_del(channel)
            self.gateway.stop(channel)
            return self._json(200, {"channel": channel, "ok": True})

        if path == "/v1/im/agent-config":
            user = self._auth()
            if not user:
                return self._json(401, {"error": "未登录"})
            data = self._read_json() or {}
            self.store.agent_config_set(
                data.get("baseUrl", ""),
                data.get("apiKey", ""),
                data.get("model", ""),
                data.get("systemPrompt", ""),
            )
            return self._json(200, {"ok": True})

        if path == "/v1/im/reply":
            user = self._auth()
            if not user:
                return self._json(401, {"error": "未登录"})
            data = self._read_json() or {}
            ok = self.gateway.send(
                data.get("channel", "telegram"),
                str(data.get("conversationId", "")),
                str(data.get("text", "")),
            )
            return self._json(200, {"ok": ok})

        return self._json(404, {"error": "not found"})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    parser.add_argument("--data", default="./data")
    args = parser.parse_args()

    store = Store(args.data)
    gateway = CloudImGateway(store)
    Handler.store = store
    Handler.gateway = gateway
    gateway.start_all()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"qiqi cloud listening on {args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
