# 七七云端服务 · 服务器部署指令

给另一个 AI 执行。目标服务器：Altare 沙盒（Ubuntu 24.04，PRoot 容器，无 systemd）。

## 连接信息

```
主机：sg-sgp02.altare.global（域名，IP 会变）
端口：26090
用户：root
密码：<见私密渠道，不写进仓库>
```

SSH 命令：

```bash
sshpass -p "$QIQI_SSH_PASS" ssh -o StrictHostKeyChecking=no -p 26090 root@sg-sgp02.altare.global
```

## 一、确认环境

```bash
python3 --version || apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3
```

期望输出 Python 3.12.3 或更高。

## 二、上传服务端代码

本地文件路径：`~/workspace/qiqi-cloud/server.py`（约 22KB）

```bash
mkdir -p /opt/qiqi-cloud/data
# 用 scp 上传：
sshpass -p "$QIQI_SSH_PASS" scp -o StrictHostKeyChecking=no -P 26090 \
  server.py root@sg-sgp02.altare.global:/opt/qiqi-cloud/server.py
```

## 三、启动服务

**重要：绝对不要用 `pkill -f "server.py"` 或 `pkill -f "python3 server.py"`** ——
SSH 会话自己的命令行里也含这串字符，pkill 会把当前 shell 连同 SSH 连接一起杀掉，
表现为"服务器失联"。

停旧进程的正确方式：

```bash
# 先看 PID
ps aux | grep "[p]ython3 server.py" | awk '{print $2}'
# 再按 PID 精确 kill
kill <PID>
```

启动：

```bash
cd /opt/qiqi-cloud && setsid nohup python3 server.py \
  --host 0.0.0.0 --port 26104 --data /opt/qiqi-cloud/data \
  >> /opt/qiqi-cloud/server.log 2>&1 < /dev/null &
```

验证（服务器本机）：

```bash
sleep 4
python3 -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:26104/v1/health',timeout=5).read().decode())"
```

期望：`{"ok": true, "time": ...}`

验证（公网）：

```bash
curl -s --max-time 10 http://sg-sgp02.altare.global:26104/v1/health
```

## 四、端口说明

| 端口 | 用途 |
|---|---|
| 26090 | SSH，Altare 固定占用，**不能给应用用** |
| 26104 | 服务端口，对外直通 HTTP |

26104 是**明文 HTTP**，不要用 `https://` 访问（会得到 "Client sent an HTTP request to an HTTPS server"）。

## 五、自启动

这台机器是 PRoot 容器，没有 systemd，没有 cron。用登录钩子兜底：

```bash
cat > /opt/qiqi-cloud/autostart.sh <<'EOF'
#!/bin/bash
if ! python3 -c "import socket,sys; s=socket.socket(); s.settimeout(1); sys.exit(0 if s.connect_ex(('127.0.0.1',26104))==0 else 1)" 2>/dev/null; then
  cd /opt/qiqi-cloud
  setsid nohup python3 server.py --host 0.0.0.0 --port 26104 --data /opt/qiqi-cloud/data \
    >> /opt/qiqi-cloud/server.log 2>&1 < /dev/null &
fi
EOF
chmod +x /opt/qiqi-cloud/autostart.sh
grep -q qiqi-cloud-autostart /root/.bashrc || \
  printf '\n# qiqi-cloud-autostart\n/opt/qiqi-cloud/autostart.sh >/dev/null 2>&1\n' >> /root/.bashrc
```

## 六、功能验证

### 6.1 注册

```bash
curl -s -X POST http://sg-sgp02.altare.global:26104/v1/auth/register \
  -H 'Content-Type: application/json' \
  -d '{"email":"test@example.com","password":"test123456"}'
```

期望返回 `{"token":"...","userId":"...","email":"test@example.com"}`

### 6.2 查询配额

```bash
TOKEN=<上一步的 token>
curl -s http://sg-sgp02.altare.global:26104/v1/auth/me -H "Authorization: Bearer $TOKEN"
```

期望含 `"quotaBytes": 33554432`（32MB）与 `"usedBytes"`。

### 6.3 上传备份

```bash
echo "test" > /tmp/t.zip
curl -s -X POST http://sg-sgp02.altare.global:26104/v1/sync/push \
  -H "Authorization: Bearer $TOKEN" --data-binary @/tmp/t.zip
```

期望 `{"version": 1}`

### 6.4 下载备份

```bash
curl -s http://sg-sgp02.altare.global:26104/v1/sync/pull \
  -H "Authorization: Bearer $TOKEN" -o /tmp/dl.zip
cmp /tmp/t.zip /tmp/dl.zip && echo "内容一致"
```

### 6.5 超配额拒绝

```bash
head -c 40000000 /dev/urandom > /tmp/big.zip
curl -s -X POST http://sg-sgp02.altare.global:26104/v1/sync/push \
  -H "Authorization: Bearer $TOKEN" --data-binary @/tmp/big.zip
```

期望 `{"error": "备份超过单账号上限（32MB）"}`

## 七、清理测试账号

```bash
cd /opt/qiqi-cloud && python3 -c "
import sqlite3
db = sqlite3.connect('data/qiqi.db')
db.execute('DELETE FROM users WHERE email LIKE ?', ('%test%',))
db.execute('DELETE FROM sync_blobs WHERE user_id NOT IN (SELECT id FROM users)')
db.execute('DELETE FROM tokens WHERE user_id NOT IN (SELECT id FROM users)')
db.execute('DELETE FROM rate_limits')
db.commit()
print('剩余用户:', db.execute('SELECT COUNT(*) FROM users').fetchone()[0])
"
```

## 七点五、七站对接（重要）

七七账号与七站（new-api，`https://api.qdb.asia`）打通：注册七七账号时用**七站发的邮箱验证码**，
同时在七站建一个同名账号并签发无限期令牌。用户登录七七后直接用七站的模型额度。

### 必须配置的环境变量

```bash
export QIZHAN_ADMIN_KEY='<七站管理员 Key>'
export QIZHAN_SIGNUP_QUOTA=500000
export QIZHAN_DEFAULT_MODEL=gpt-4o-mini
```

建议写进 `/opt/qiqi-cloud/env.sh` 并 `chmod 600`，启动脚本里 `source` 它。

### 启动命令（带环境变量）

```bash
cd /opt/qiqi-cloud
source ./env.sh
setsid nohup python3 server.py --host 0.0.0.0 --port 26104 --data /opt/qiqi-cloud/data >> /opt/qiqi-cloud/server.log 2>&1 < /dev/null &
```

### 注册流程（三步）

1. **发验证码** `POST /v1/auth/send-code {"email":"a@b.com"}`
   → 服务端调七站 `GET /api/verification?email=...`，七站发信
2. **注册** `POST /v1/auth/register {"email","password","code"}`
   → 服务端用验证码调七站 `POST /api/user/register` 建号
   → 再调 `POST /api/token/` 签发令牌
   → 最后在本地建七七账号并绑定七站账号
3. **取模型凭据** `GET /v1/qizhan/credentials`（需登录）
   → 返回 `{baseUrl, apiKey, model, quota, usedQuota}`

### 验证命令

```bash
BASE=https://qiqi.go.altare.global

# 1. 发验证码（会真的发一封邮件到该邮箱）
curl -s -X POST $BASE/v1/auth/send-code -H 'Content-Type: application/json' -d '{"email":"你的邮箱@example.com"}'

# 2. 用邮件里的验证码注册
curl -s -X POST $BASE/v1/auth/register -H 'Content-Type: application/json' -d '{"email":"你的邮箱@example.com","password":"test123456","code":"123456"}'

# 3. 用返回的 token 取七站凭据
curl -s $BASE/v1/qizhan/credentials -H "Authorization: Bearer <token>"
```

第 3 步返回的 `apiKey` 应该能直接调七站：

```bash
curl -s https://api.qdb.asia/v1/models -H "Authorization: Bearer sk-xxx"
```

## 六点五、发码是异步的

七站发一封验证邮件要 3-12 秒。如果服务端同步等，请求会一直挂着，
超过网关超时（约 30 秒）就返回 **502 Bad Gateway**，用户看到的是「发送失败」。

所以发码拆成两步：

```
POST /v1/auth/send-code  {"email":"a@b.com"}
  -> 立即返回 {"ok":true,"job":"67cfcdc805bdfcd5"}   （实测 1-2 秒，含 TLS 握手）

GET /v1/auth/code-status?job=67cfcdc805bdfcd5
  -> {"state":"sending"}  还在发
  -> {"state":"sent"}     已发出
  -> {"state":"failed","error":"..."}  失败
```

App 端拿到 job 后每秒轮询，最多等 40 秒。

## 六点六、真实 IP 与限流

走 HTTPS 域名时请求经过 Altare 反代，`client_address` 看到的是反代内网地址，
**所有人都一样**——不处理的话限流会变成全站共用（全站每小时只能注册 5 个）。

服务端会从 `X-Forwarded-For` / `X-Real-IP` 取真实 IP，但**只在直连方确实是内网地址时才信**，
否则外部可以伪造头绕过限流。已验证四种情况：

| 场景 | 结果 |
|---|---|
| 内网直连 + `X-Forwarded-For: 1.2.3.4` | 取 1.2.3.4 ✓ |
| 内网直连 + 无头 | 用 peer 地址 ✓ |
| **公网直连 + 伪造 XFF** | **忽略头，用 peer** ✓ |
| 内网直连 + `X-Real-IP` | 取该值 ✓ |

## 八、服务端配置常量

在 `server.py` 顶部：

| 常量 | 当前值 | 含义 |
|---|---|---|
| `PER_USER_QUOTA` | 32MB | 单账号备份上限 |
| `TOTAL_DISK_LIMIT` | 8GB | 全站磁盘水位 |
| `REGISTER_PER_IP_HOURLY` | 5 | 单 IP 每小时注册上限 |
| `LOGIN_PER_IP_MINUTE` | 10 | 单 IP 每分钟登录尝试 |
| `TOKEN_TTL` | 90 天 | 登录有效期 |
| `CODE_PER_IP_5MIN` | 5 | 单 IP 每 5 分钟发码上限 |
| `QIZHAN_BASE` | `https://api.qdb.asia` | 七站地址 |
| `QIZHAN_SIGNUP_QUOTA` | 500000 | 七站新用户初始额度 |
| `QIZHAN_DEFAULT_MODEL` | gpt-4o-mini | 默认模型 |

改完常量需要重启服务（按 PID kill 后重新 setsid 启动）。

## 九、数据位置

| 路径 | 内容 |
|---|---|
| `/opt/qiqi-cloud/server.py` | 服务端代码 |
| `/opt/qiqi-cloud/data/qiqi.db` | SQLite：用户、token、备份、IM 配置 |
| `/opt/qiqi-cloud/server.log` | 访问日志 |

## 十、排障

**Q：SSH 连不上（Connection timed out）**
A：大概率是执行了 `pkill -f "server.py"` 把 SSH 会话杀了。等 1-2 分钟，
或用 Altare 面板的「控制台」网页终端进去操作。

**Q：服务起不来，日志显示 `Address already in use`**
A：端口被占用。先 `ps aux | grep "[p]ython3 server.py"` 找 PID 再 kill。

**Q：`ss: command not found`**
A：容器精简版没装 iproute2。用 `ps aux | grep python` 或
`cat /proc/net/tcp` 代替。

**Q：公网访问返回 "Client sent an HTTP request to an HTTPS server"**
A：你用了 https 或访问了 26090。26104 是纯 HTTP。
