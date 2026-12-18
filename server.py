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

MAX_BODY = 64 * 1024 * 1024  # 单次请求上限 64MB
# 每个账号的备份配额。做公共服务时磁盘是有限的，不设上限一个人就能占满。
PER_USER_QUOTA = 32 * 1024 * 1024
# 全站磁盘水位：超过后拒绝新的上传，保护服务器不被写满
TOTAL_DISK_LIMIT = 8 * 1024 * 1024 * 1024
TOKEN_TTL = 90 * 24 * 3600

# 七站（new-api）对接。地址写死在这里，客户端不需要知道。
QIZHAN_BASE = "https://api.qdb.asia"
# 七站管理员 Key 与用户分组，部署时通过环境变量注入，不写进代码
QIZHAN_ADMIN_KEY = os.environ.get("QIZHAN_ADMIN_KEY", "")
# 新用户在七站的初始额度（美元 * 500000 是 new-api 的换算单位，这里直接给额度数）
QIZHAN_SIGNUP_QUOTA = int(os.environ.get("QIZHAN_SIGNUP_QUOTA", "500000"))
# 默认模型，用户首次使用时下发的默认值
QIZHAN_DEFAULT_MODEL = os.environ.get("QIZHAN_DEFAULT_MODEL", "gpt-4o-mini")
# 同一 IP 每小时最多注册几个账号
REGISTER_PER_IP_HOURLY = 5
# 同一 IP 每分钟最多几次登录尝试（防撞库）
LOGIN_PER_IP_MINUTE = 10
# 同一 IP 每 5 分钟最多发几个验证码
CODE_PER_IP_5MIN = 5
# 发码是异步的（七站发信要十几秒），任务状态放内存
CODE_JOBS = {}
CODE_JOBS_LOCK = threading.Lock()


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
            CREATE TABLE IF NOT EXISTS qizhan_accounts (
                user_id TEXT PRIMARY KEY,
                qz_user_id INTEGER NOT NULL,
                qz_username TEXT NOT NULL,
                qz_token TEXT NOT NULL,
                qz_access_token TEXT NOT NULL DEFAULT '',
                quota INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL
            )
            """
        )
        self.db.execute(
            """
            CREATE TABLE IF NOT EXISTS rate_limits (
                key TEXT PRIMARY KEY,
                count INTEGER NOT NULL,
                window_start INTEGER NOT NULL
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

    def email_exists(self, email: str) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM users WHERE email=?", (email.strip().lower(),)
        ).fetchone()
        return row is not None

    def user_id_by_email(self, email: str):
        row = self.db.execute(
            "SELECT id FROM users WHERE email=?", (email.strip().lower(),)
        ).fetchone()
        return row[0] if row else None

    def set_password(self, email: str, password: str):
        """改本地账号密码，返回用户 id。用于「邮箱已存在但没绑七站」的接管。"""
        email = email.strip().lower()
        salt = secrets.token_hex(16)
        with self.lock:
            cur = self.db.execute(
                "UPDATE users SET salt=?, password_hash=? WHERE email=?",
                (salt, hash_password(password, salt), email),
            )
            self.db.commit()
            if cur.rowcount == 0:
                return None
        return self.user_id_by_email(email)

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

    def rate_limit(self, key: str, limit: int, window_sec: int) -> bool:
        """滑动窗口限流。返回 True 表示放行。"""
        now = now_ms()
        window_start = now - window_sec * 1000
        with self.lock:
            row = self.db.execute(
                "SELECT count, window_start FROM rate_limits WHERE key=?", (key,)
            ).fetchone()
            if not row or row[1] < window_start:
                self.db.execute(
                    "INSERT OR REPLACE INTO rate_limits (key, count, window_start) VALUES (?,1,?)",
                    (key, now),
                )
                self.db.commit()
                return True
            if row[0] >= limit:
                return False
            self.db.execute("UPDATE rate_limits SET count=count+1 WHERE key=?", (key,))
            self.db.commit()
            return True

    def rate_count(self, key: str, window_sec: int) -> int:
        """只读当前窗口内的计数，不累加。"""
        window_start = now_ms() - window_sec * 1000
        row = self.db.execute(
            "SELECT count, window_start FROM rate_limits WHERE key=?", (key,)
        ).fetchone()
        if not row or row[1] < window_start:
            return 0
        return row[0]

    def rate_bump(self, key: str, window_sec: int):
        """成功操作后累加计数。"""
        now = now_ms()
        window_start = now - window_sec * 1000
        with self.lock:
            row = self.db.execute(
                "SELECT count, window_start FROM rate_limits WHERE key=?", (key,)
            ).fetchone()
            if not row or row[1] < window_start:
                self.db.execute(
                    "INSERT OR REPLACE INTO rate_limits (key, count, window_start) VALUES (?,1,?)",
                    (key, now),
                )
            else:
                self.db.execute("UPDATE rate_limits SET count=count+1 WHERE key=?", (key,))
            self.db.commit()

    def qizhan_get(self, user_id: str):
        row = self.db.execute(
            "SELECT qz_user_id, qz_username, qz_token, qz_access_token, quota "
            "FROM qizhan_accounts WHERE user_id=?",
            (user_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "userId": row[0],
            "username": row[1],
            "token": row[2],
            "accessToken": row[3],
            "quota": row[4],
        }

    def qizhan_set(
        self, user_id: str, qz_user_id: int, username: str,
        token: str, access_token: str = "", quota: int = 0,
    ):
        with self.lock:
            self.db.execute(
                "INSERT OR REPLACE INTO qizhan_accounts "
                "(user_id, qz_user_id, qz_username, qz_token, qz_access_token, quota, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (user_id, qz_user_id, username, token, access_token, quota, now_ms()),
            )
            self.db.commit()

    def qizhan_update_quota(self, user_id: str, quota: int):
        with self.lock:
            self.db.execute(
                "UPDATE qizhan_accounts SET quota=? WHERE user_id=?", (quota, user_id)
            )
            self.db.commit()

    def total_blob_size(self) -> int:
        row = self.db.execute("SELECT COALESCE(SUM(length(blob)),0) FROM sync_blobs").fetchone()
        return row[0] if row else 0

    def user_blob_size(self, user_id: str) -> int:
        row = self.db.execute(
            "SELECT COALESCE(length(blob),0) FROM sync_blobs WHERE user_id=?", (user_id,)
        ).fetchone()
        return row[0] if row else 0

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
        """写入备份。超配额或磁盘水位时抛 ValueError，由路由转成 4xx。"""
        if len(blob) > PER_USER_QUOTA:
            raise ValueError(f"备份超过单账号上限（{PER_USER_QUOTA // 1024 // 1024}MB）")
        # 全站水位：扣掉这个用户旧备份后仍超限就拒绝
        projected = self.total_blob_size() - self.user_blob_size(user_id) + len(blob)
        if projected > TOTAL_DISK_LIMIT:
            raise ValueError("服务器存储已满，暂时无法上传")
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


class QizhanError(Exception):
    """七站返回的业务错误，message 直接给用户看。"""


# 七站的报错是英文的，用户看不懂。这里把常见的翻成中文，没收录的原样返回。
QIZHAN_ERROR_ZH = {
    "Email address is already in use": "这个邮箱已经注册过了，直接登录",
    "Email is already in use": "这个邮箱已经注册过了，直接登录",
    "Verification code is incorrect or has expired": "验证码不对或已过期，请重新获取",
    "Email verification is enabled, please enter email address and verification code":
        "请填邮箱和验证码",
    "Username is already taken": "这个用户名已被占用",
    "Username or password is incorrect, or user has been banned":
        "七站的用户名或密码不对（或者账号已被封）",
    "Invalid username or password": "七站的用户名或密码不对",
    "Username contains invalid characters": "用户名含有不支持的字符",
    "Password must be at least 8 characters": "密码至少 8 位",
    "Invalid email format": "邮箱格式不对",
    "User registration is disabled": "七站目前关闭了注册",
    "Too many requests": "操作太频繁，请稍后再试",
}


def translate_qizhan_error(msg: str) -> str:
    """把七站的英文报错翻成中文；没收录的原样返回。"""
    text = (msg or "").strip()
    for en, zh in QIZHAN_ERROR_ZH.items():
        if en.lower() == text.lower():
            return zh
    # 包含匹配：七站有时会在后面拼细节
    for en, zh in QIZHAN_ERROR_ZH.items():
        if en.lower() in text.lower():
            return zh
    return text


class QizhanClient:
    """
    七站（new-api）对接。

    用管理员 Key 调管理接口，为七七账号在七站开一个用户并签发令牌。
    这样用户只用七七账号登录，就能直接用七站的模型额度。

    管理员接口（new-api）：
      POST /api/user/register   管理员建号（需要 AdminUserAuth）
      POST /api/token/          创建令牌（用户态，需要 New-Api-User 头）
      GET  /api/user/self       查余额（用户态）
    """

    def __init__(self, base: str = QIZHAN_BASE, admin_key: str = None):
        self.base = base.rstrip("/")
        self.admin_key = admin_key if admin_key is not None else QIZHAN_ADMIN_KEY

    def _call(self, method: str, path: str, body=None, token: str = None, user_id: int = None):
        url = self.base + path
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        else:
            # 管理员 Key 走 Authorization，同时要带 New-Api-User 指明操作者
            headers["Authorization"] = f"Bearer {self.admin_key}"
        if user_id is not None:
            headers["New-Api-User"] = str(user_id)
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            msg = raw
            try:
                parsed = json.loads(raw)
                msg = parsed.get("message") or parsed.get("error", {}).get("message") or raw
            except Exception:
                pass
            raise QizhanError(f"七站返回 {e.code}: {msg[:200]}")
        except Exception as e:
            raise QizhanError(f"连不上七站: {e}")

    def send_code(self, email: str) -> None:
        """让七站给这个邮箱发验证码。七七的验证码就是七站发的。"""
        url = f"{self.base}/api/verification?email={urllib.parse.quote(email)}"
        req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode() or "{}")
            if not data.get("success", True):
                raise QizhanError(data.get("message") or "验证码发送失败")
        except urllib.error.HTTPError as e:
            raise QizhanError(f"验证码发送失败（{e.code}）")
        except QizhanError:
            raise
        except Exception as e:
            raise QizhanError(f"连不上七站: {e}")

    def register_user(self, username: str, password: str, email: str, code: str) -> None:
        """
        用验证码在七站注册。

        七站的注册接口只返回 `{"success":true}`，**不返回用户 ID**，
        所以这里只管建号，ID 与 access_token 一律从随后的登录接口拿。
        """
        res = self._call("POST", "/api/user/register", {
            "username": username,
            "password": password,
            "email": email,
            "verification_code": code,
        })
        if not res.get("success", False):
            raise QizhanError(translate_qizhan_error(res.get("message") or "七站注册失败"))

    def login_user(self, username: str, password: str) -> dict:
        """七站账号密码登录，返回 {id, token}。token 是 access_token。"""
        res = self._call("POST", "/api/user/login", {
            "username": username,
            "password": password,
        })
        if not res.get("success", False):
            raise QizhanError(translate_qizhan_error(res.get("message") or "七站登录失败"))
        data = res.get("data") or {}
        access = data.get("access_token")
        uid = (data.get("user") or {}).get("id")
        if not access or uid is None:
            raise QizhanError("七站登录没返回 access_token")
        return {"id": int(uid), "token": access}

    def create_user(self, username: str, password: str, email: str = "") -> int:
        """在七站建一个用户，返回七站的用户 ID。"""
        if not self.admin_key:
            raise QizhanError("服务端未配置七站管理员 Key")
        payload = {
            "username": username,
            "password": password,
            "display_name": username,
            "quota": QIZHAN_SIGNUP_QUOTA,
        }
        if email:
            payload["email"] = email
        # 管理员建号接口
        res = self._call("POST", "/api/user/register", payload)
        if not res.get("success", True):
            msg = res.get("message") or "建号失败"
            # 用户名已存在时，尝试按用户名查回 ID
            raise QizhanError(msg)
        data = res.get("data") or {}
        uid = data.get("id")
        if uid is None:
            raise QizhanError("七站没有返回用户 ID")
        return int(uid)

    def create_token(self, access_token: str, user_id: int, name: str = "qiqi") -> str:
        """
        用**用户自己的登录态**签一个无限期令牌，返回完整 key。

        new-api 的令牌 key 在创建后是掩码的，必须再调 POST /api/token/:id/key
        才能拿到明文。两步都要用户态（自己的 access_token + New-Api-User）。
        """
        payload = {
            "name": name,
            "remain_quota": 0,
            "expired_time": -1,
            "unlimited_quota": True,
            "model_limits_enabled": False,
            "model_limits": "",
            "allow_ips": "",
            "group": "",
        }
        res = self._call(
            "POST", "/api/token/", payload,
            token=access_token, user_id=user_id,
        )
        if not res.get("success", False):
            raise QizhanError(res.get("message") or "创建令牌失败")

        # 找到刚建的那个令牌 id（创建接口不返回 id）
        listing = self._call(
            "GET", "/api/token/?p=1&size=20",
            token=access_token, user_id=user_id,
        )
        items = (listing.get("data") or {}).get("items") or []
        mine = next((i for i in items if i.get("name") == name), None)
        if mine is None:
            raise QizhanError("建了令牌但找不到它")
        token_id = mine.get("id")

        # 再取明文
        detail = self._call(
            "POST", f"/api/token/{token_id}/key", None,
            token=access_token, user_id=user_id,
        )
        key = (detail.get("data") or {}).get("key")
        if not key:
            raise QizhanError("七站没有返回令牌明文")
        return key if key.startswith("sk-") else f"sk-{key}"

    def self_quota(self, access_token: str, user_id: int) -> dict:
        """查用户余额，用于在 App 里展示。"""
        res = self._call("GET", "/api/user/self", token=access_token, user_id=user_id)
        data = res.get("data") or {}
        return {
            "quota": data.get("quota", 0),
            "usedQuota": data.get("used_quota", 0),
            "username": data.get("username", ""),
        }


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

    def _client_ip(self) -> str:
        """
        取真实客户端 IP。

        走 HTTPS 域名时，请求经过 Altare 的反代，`self.client_address` 看到的是
        反代的内网地址——所有人都一样，限流会变成全站共用。
        只有在直连方确实是内网地址时才信 X-Forwarded-For，否则外部可以随便伪造头绕过限流。
        """
        peer = self.client_address[0]
        private = (
            peer.startswith("10.")
            or peer.startswith("192.168.")
            or peer.startswith("127.")
            or peer == "::1"
            or any(peer.startswith(f"172.{i}.") for i in range(16, 32))
        )
        if private:
            fwd = self.headers.get("X-Forwarded-For", "")
            if fwd:
                # 最左边是真实客户端，后面的都是代理链
                first = fwd.split(",")[0].strip()
                if first:
                    return first
            real = self.headers.get("X-Real-IP", "").strip()
            if real:
                return real
        return peer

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

    def _send_code_async(self, email: str, ip: str):
        """
        后台发码。

        七站发一封邮件要 3-12 秒，同步等会把请求拖到网关超时（502）。
        所以立即返回「已受理」，真正结果写进 code_jobs，客户端轮询 /v1/auth/code-status。
        """
        job_id = secrets.token_hex(8)
        with CODE_JOBS_LOCK:
            CODE_JOBS[job_id] = {"email": email, "state": "sending", "error": None}

        def work():
            try:
                QizhanClient().send_code(email)
                with CODE_JOBS_LOCK:
                    CODE_JOBS[job_id] = {"email": email, "state": "sent", "error": None}
                self.store.rate_bump(f"code:{ip}", 300)
            except QizhanError as e:
                with CODE_JOBS_LOCK:
                    CODE_JOBS[job_id] = {"email": email, "state": "failed", "error": str(e)}
            except Exception as e:
                with CODE_JOBS_LOCK:
                    CODE_JOBS[job_id] = {"email": email, "state": "failed", "error": str(e)}

        threading.Thread(target=work, daemon=True).start()
        return job_id

    # ---------- routes ----------

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/v1/health":
            return self._json(200, {"ok": True, "time": now_ms()})

        if path == "/v1/auth/code-status":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            job = (qs.get("job") or [""])[0]
            with CODE_JOBS_LOCK:
                info = CODE_JOBS.get(job)
            if not info:
                return self._json(404, {"error": "没有这个任务"})
            return self._json(200, info)

        if path == "/v1/auth/me":
            user = self._auth()
            if not user:
                return self._json(401, {"error": "未登录"})
            return self._json(200, {
                "userId": user[0],
                "email": user[1],
                "quotaBytes": PER_USER_QUOTA,
                "usedBytes": self.store.user_blob_size(user[0]),
            })

        if path == "/v1/qizhan/credentials":
            user = self._auth()
            if not user:
                return self._json(401, {"error": "未登录"})
            existing = self.store.qizhan_get(user[0])
            if not existing:
                # 老账号（注册时还没接七站）补建：用本地邮箱对应的七站用户名
                return self._json(404, {"error": "这个账号还没绑定七站，请重新注册"})

            # 刷新余额；access_token 可能已过期，过期就用密码重新登一次
            quota, used = existing.get("quota", 0), 0
            try:
                info = QizhanClient().self_quota(existing["accessToken"], existing["userId"])
                quota = info.get("quota", quota)
                used = info.get("usedQuota", 0)
                self.store.qizhan_update_quota(user[0], quota)
            except QizhanError:
                pass
            return self._json(200, {
                "baseUrl": QIZHAN_BASE + "/v1",
                "apiKey": existing["token"],
                "model": QIZHAN_DEFAULT_MODEL,
                "username": existing["username"],
                "quota": quota,
                "usedQuota": used,
            })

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

        if path == "/v1/auth/send-code":
            ip = self._client_ip()
            if self.store.rate_count(f"code:{ip}", 300) >= CODE_PER_IP_5MIN:
                return self._json(429, {"error": "验证码发送太频繁，请稍后再试"})
            data = self._read_json() or {}
            email = (data.get("email") or "").strip().lower()
            if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
                return self._json(400, {"error": "邮箱格式不对"})
            if self.store.email_exists(email):
                return self._json(400, {"error": "这个邮箱已经注册过，直接登录"})
            job = self._send_code_async(email, ip)
            return self._json(200, {"ok": True, "job": job})

        if path == "/v1/auth/register":
            ip = self._client_ip()
            if self.store.rate_count(f"reg:{ip}", 3600) >= REGISTER_PER_IP_HOURLY:
                return self._json(429, {"error": "注册太频繁，请稍后再试"})
            data = self._read_json() or {}
            email = (data.get("email") or "").strip().lower()
            password = data.get("password") or ""
            code = (data.get("code") or "").strip()
            if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
                return self._json(400, {"error": "邮箱格式不对"})
            if len(password) < 6:
                return self._json(400, {"error": "密码至少 6 位"})
            if not code:
                return self._json(400, {"error": "请填邮箱验证码"})
            if self.store.email_exists(email):
                return self._json(400, {"error": "这个邮箱已经注册过，直接登录"})

            # 先用验证码在七站建号——验证码由七站发，所以这一步同时验证了邮箱
            qz = QizhanClient()
            username = "q7_" + hashlib.sha256(email.encode()).hexdigest()[:12]
            try:
                qz.register_user(username, password, email, code)
                # 注册接口不返回 ID，登录一次把 id 与 access_token 一起拿到
                access = qz.login_user(username, password)
                qz_id = access["id"]
                qz_token = qz.create_token(access["token"], qz_id)
            except QizhanError as e:
                return self._json(400, {"error": str(e)})

            token, err = self.store.register(email, password)
            if err:
                return self._json(400, {"error": err})
            # 把七站账号绑到七七账号上
            user = self.store.user_by_token(token)
            if user:
                self.store.qizhan_set(
                    user[0], qz_id, username, qz_token,
                    access["token"], QIZHAN_SIGNUP_QUOTA,
                )
            # 只有真正注册成功才计数
            self.store.rate_bump(f"reg:{ip}", 3600)
            user = self.store.user_by_token(token)
            return self._json(200, {"token": token, "userId": user[0], "email": user[1]})

        if path == "/v1/auth/link-qizhan":
            """
            已有七站账号的用户，用七站密码把两者绑起来。

            场景：用户早在七站注册过（有额度），不想新建一个空号。
            七七这边建本地账号，七站那边直接用已有账号登录拿令牌。
            """
            ip = self._client_ip()
            if self.store.rate_count(f"link:{ip}", 3600) >= REGISTER_PER_IP_HOURLY:
                return self._json(429, {"error": "操作太频繁，请稍后再试"})
            data = self._read_json() or {}
            email = (data.get("email") or "").strip().lower()
            password = data.get("password") or ""
            qz_user = (data.get("qzUsername") or "").strip()
            qz_pass = data.get("qzPassword") or ""
            if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
                return self._json(400, {"error": "邮箱格式不对"})
            if len(password) < 6:
                return self._json(400, {"error": "密码至少 6 位"})
            if not qz_user or not qz_pass:
                return self._json(400, {"error": "请填七站的用户名和密码"})

            existing_uid = self.store.user_id_by_email(email)
            if existing_uid:
                # 邮箱已存在：已绑七站的直接去登录；没绑的允许用七站凭据接管
                if self.store.qizhan_get(existing_uid):
                    return self._json(400, {"error": "这个邮箱已经注册过，直接登录"})

            qz = QizhanClient()
            try:
                access = qz.login_user(qz_user, qz_pass)
                qz_token = qz.create_token(access["token"], access["id"])
            except QizhanError as e:
                return self._json(400, {"error": str(e)})

            if existing_uid:
                # 接管：用本次填的密码覆盖本地密码，再把七站绑定补上
                user_id = self.store.set_password(email, password)
                token = self.store._issue_token(user_id)
                user = self.store.user_by_token(token)
            else:
                token, err = self.store.register(email, password)
                if err:
                    return self._json(400, {"error": err})
                user = self.store.user_by_token(token)
            if user:
                info = {}
                try:
                    info = qz.self_quota(access["token"], access["id"])
                except QizhanError:
                    pass
                self.store.qizhan_set(
                    user[0], access["id"], qz_user, qz_token,
                    access["token"], info.get("quota", 0),
                )
            self.store.rate_bump(f"link:{ip}", 3600)
            return self._json(200, {"token": token, "userId": user[0], "email": user[1]})

        if path == "/v1/auth/login":
            ip = self._client_ip()
            if not self.store.rate_limit(f"login:{ip}", LOGIN_PER_IP_MINUTE, 60):
                return self._json(429, {"error": "尝试太频繁，请稍后再试"})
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
            try:
                version = self.store.push(user[0], blob)
            except ValueError as e:
                return self._json(413, {"error": str(e)})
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
