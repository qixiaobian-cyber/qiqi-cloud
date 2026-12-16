# 七七云端服务

七七（QiQi）Android 客户端的自建云端后端。单文件、零第三方依赖，只用 Python 标准库，
可以直接丢到任意 Python 3.9+ 的主机（VPS、免费云主机、树莓派）上跑。

提供三块能力：

| 能力 | 说明 |
|---|---|
| **账号** | 邮箱 + 密码注册/登录，PBKDF2-SHA256（12 万轮 + 随机盐），Bearer token 90 天 |
| **云同步** | 把客户端的备份 zip（会话、Bot 配置、记忆、工作区）上传到服务器，换机时拉回来恢复 |
| **云端 IM** | 服务器替手机维持 Telegram 长轮询；配置模型后由服务器直接调模型回复，手机不用开着 |

## 快速开始

```bash
python3 server.py --host 0.0.0.0 --port 8080 --data ./data
```

数据全部落在 `--data` 指定的目录（SQLite 单文件 `qiqi.db`）。

客户端在「设置 → 云端同步」里填 `http://你的地址:8080` 即可。

### 常驻运行（systemd）

```ini
[Unit]
Description=QiQi Cloud
After=network.target

[Service]
WorkingDirectory=/opt/qiqi-cloud
ExecStart=/usr/bin/python3 server.py --host 0.0.0.0 --port 8080 --data /opt/qiqi-cloud/data
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

## 接口

### 账号

```
POST /v1/auth/register   {"email","password"}  -> {"token","userId","email"}
POST /v1/auth/login      {"email","password"}  -> {"token","userId","email"}
GET  /v1/auth/me         Authorization: Bearer <token> -> {"userId","email"}
```

### 云同步

```
POST /v1/sync/push    Authorization: Bearer <token>, body = zip 原始字节 -> {"version"}
GET  /v1/sync/pull    Authorization: Bearer <token> -> zip 字节
GET  /v1/sync/meta    Authorization: Bearer <token> -> {"version","updatedAt","size"}
```

上传是整包覆盖，版本号自增。客户端只保留最新一份，不做历史版本。

### 云端 IM

```
POST /v1/im/register      {"channel":"telegram","token":"<bot token>"} -> {"ok":true}
POST /v1/im/unregister    {"channel":"telegram"}
GET  /v1/im/status        -> {"channels":[{"channel","updatedAt","connected"}]}
GET  /v1/im/poll?channel=telegram  -> {"messages":[{"conversationId","text","at"}]}
POST /v1/im/reply         {"channel","conversationId","text"} -> {"ok":bool}
POST /v1/im/agent-config  {"baseUrl","apiKey","model","systemPrompt"} -> {"ok":true}
```

`agent-config` 是云端代回复的关键：配置后，服务器收到 IM 消息会直接调用
OpenAI 兼容的 `/chat/completions` 并回发，手机不需要在线。

```
GET  /v1/health  -> {"ok":true,"time":<ms>}
```

## 安全说明

- 密码只存 PBKDF2 哈希，不存明文。
- **模型 API Key 以明文存在 SQLite 里**（`agent_configs` 表）。这是为了方便云端代回复，
  但意味着拿到服务器文件的人能读到它。若要更严，可以给这张表加一层对称加密。
- 没有内置 TLS。生产环境请在前面放 nginx / Caddy 做 HTTPS 反代，否则 token 是明文传输。

## 当前限制

- 云端 IM 只实现了 Telegram（`getUpdates` 长轮询）。QQ / 微信走 WebSocket 或专有协议，
  云端实现工作量较大，暂未包含。
- 同步是整包覆盖，没有增量与冲突合并。
- 单进程 + SQLite，适合个人自用；多实例部署需要换 Postgres 并加分布式锁。
