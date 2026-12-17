#!/usr/bin/env python3
"""七站对接的端到端测试：发码 → 注册 → 签令牌 → 调模型。

用真实邮箱跑，需要人工从邮箱取验证码：
    python3 test_qizhan_flow.py <email>

不传邮箱时只验证「发码」这一步。
"""
import importlib.util
import sys
import json
import urllib.request
import urllib.error


def load():
    spec = importlib.util.spec_from_file_location("srv", "server.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def main():
    m = load()
    email = sys.argv[1] if len(sys.argv) > 1 else ""
    qz = m.QizhanClient()

    if not email:
        print("用法: python3 test_qizhan_flow.py <email> [code]")
        print("不给参数时只测试模块加载与常量")
        print("QIZHAN_BASE =", m.QIZHAN_BASE)
        print("QIZHAN_SIGNUP_QUOTA =", m.QIZHAN_SIGNUP_QUOTA)
        return

    code = sys.argv[2] if len(sys.argv) > 2 else ""
    username = "q7_" + __import__("hashlib").sha256(email.encode()).hexdigest()[:12]
    password = "QiqiTest2026!"

    if not code:
        print(f"[1/4] 发验证码到 {email} ...")
        qz.send_code(email)
        print("      已发送，去邮箱取验证码后重跑：")
        print(f"      python3 test_qizhan_flow.py {email} <验证码>")
        return

    print(f"[1/4] 用验证码在七站注册 {username} ...")
    qz_id = qz.register_user(username, password, email, code)
    print(f"      七站用户 ID = {qz_id}")

    print("[2/4] 用新账号登录七站 ...")
    access = qz.login_user(username, password)
    print(f"      登录成功，access_token 长度 {len(access['token'])}")

    print("[3/4] 签发令牌并取明文 ...")
    key = qz.create_token(access["token"], qz_id)
    print(f"      令牌 = {key[:12]}...{key[-6:]}")

    print("[4/4] 用这个令牌调七站 /v1/models ...")
    req = urllib.request.Request(
        m.QIZHAN_BASE + "/v1/models",
        headers={"Authorization": f"Bearer {key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode())
        models = data.get("data") or []
        print(f"      可用模型 {len(models)} 个，前 3 个：")
        for item in models[:3]:
            print("        -", item.get("id"))
        print("\n全部通过 ✓")
    except urllib.error.HTTPError as e:
        print("      调用失败:", e.code, e.read().decode()[:200])
    except Exception as e:
        print("      调用失败:", e)


if __name__ == "__main__":
    main()
