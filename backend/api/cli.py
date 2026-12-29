"""本地命令行作为已启动服务的普通客户端，不直接访问模型和记忆。"""
import asyncio
import getpass
import os
import uuid

import httpx


async def chat_session(http, username, password, read_message):
    login = await http.post("/auth/login", headers={"X-PW-Request": "login"},
                            json={"username": username, "password": password})
    login.raise_for_status()
    headers = {"X-CSRF-Token": login.headers["X-CSRF-Token"]}
    conv_id = None
    try:
        while True:
            try:
                message = (await asyncio.to_thread(read_message)).strip()
            except EOFError:
                break
            if not message or message.lower() in ("quit", "exit", "退出"):
                break
            body = {"message": message, "client_request_id": str(uuid.uuid4()), "conv_id": conv_id}
            response = await http.post("/chat", json=body, headers=headers)
            response.raise_for_status()
            result = response.json()
            conv_id = result["conv_id"]
            print(result["response"])
    finally:
        logout = await http.post("/auth/logout", headers=headers)
        if logout.status_code != 401:
            logout.raise_for_status()


async def main():
    print("ProgramWeave · 输入 quit 退出")
    url = f"http://127.0.0.1:{int(os.getenv('API_PORT', '8000'))}"
    try:
        async with httpx.AsyncClient(base_url=url, timeout=60, trust_env=False) as http:
            await chat_session(http, input("用户名 > ").strip(), getpass.getpass("密码 > "),
                               lambda: input("你 > "))
    except httpx.HTTPStatusError as exc:
        raise SystemExit(f"请求未完成，HTTP {exc.response.status_code}") from None
    except httpx.RequestError:
        raise SystemExit("无法连接本地服务，请确认 API 已启动及 API_PORT 配置") from None
