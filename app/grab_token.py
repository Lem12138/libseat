#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""一键取 token：程序自己开一个 Edge 窗口，你在里面正常登录，登录完 token 自动存下来。

用法（最简单）：
    python grab_token.py

然后：
    1. 会弹出一个 Edge 窗口，已经打开了 https://libseat.jlu.edu.cn
    2. 你点「登录」，扫码或输账号密码，手机上收到微信验证码输进去
    3. 进到图书馆首页（能看到「座位预约」）之后什么都不用做
    4. 脚本自动检测到登录状态，把 token 存进 token.json，然后自己关掉窗口

原理：用 Edge 的远程调试端口（--remote-debugging-port）连上去，等页面 localStorage
里出现 info（就是登录成功后 uni-app 存的那份），再按前端的规则拼出 Authorization。
不需要装 selenium，也不需要你按 F12。
"""

import argparse
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlparse

ROOT = Path(__file__).resolve().parent

EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    "/usr/bin/microsoft-edge",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
]

# 页面里执行的脚本：等 localStorage.info 出现，并按前端规则拼鉴权头
PROBE_JS = r"""
(() => {
  const raw = window.localStorage.getItem('info');
  if (!raw) return '';
  let info;
  try { info = JSON.parse(raw); } catch (e) { return ''; }
  if (info && info.data) info = info.data;
  if (!info || !info.token) return '';
  const tenant = info.tenantId || info.tenantID || 1;
  const uid = info.id || info.userId;
  if (!uid) return '';
  return 'junyue-server ' + btoa(encodeURI(tenant + ':' + uid + ':' + info.token));
})()
"""


class WebSocket(object):
    """够用就好的 WebSocket 客户端：只处理文本帧和 ping。"""

    def __init__(self, url, timeout=10):
        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            "GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n" % (path, host, port, key)
        )
        self.sock.sendall(request.encode("ascii"))
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("WebSocket 握手失败")
            response += chunk
        if b"101" not in response.split(b"\r\n", 1)[0]:
            raise RuntimeError("WebSocket 握手被拒绝：%r" % response[:120])

    def send_json(self, payload):
        data = json.dumps(payload).encode("utf-8")
        header = bytearray([0x81])
        length = len(data)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", length)
        mask = os.urandom(4)
        header += mask
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def _read_exact(self, count):
        buffer = b""
        while len(buffer) < count:
            chunk = self.sock.recv(count - len(buffer))
            if not chunk:
                raise RuntimeError("连接已断开")
            buffer += chunk
        return buffer

    def recv_json(self):
        while True:
            first = self._read_exact(2)
            opcode = first[0] & 0x0F
            length = first[1] & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read_exact(8))[0]
            data = self._read_exact(length) if length else b""
            if opcode == 0x9:  # ping
                self.sock.sendall(bytes([0x8A, 0x80]) + os.urandom(4))
                continue
            if opcode in (0x1, 0x2):
                return json.loads(data.decode("utf-8"))

    def close(self):
        try:
            self.sock.close()
        except Exception:  # noqa: BLE001
            pass


def find_browser(explicit=None):
    if explicit:
        return explicit
    for path in EDGE_CANDIDATES:
        if os.path.exists(path):
            return path
    found = shutil.which("msedge") or shutil.which("chrome") or shutil.which("chromium")
    if found:
        return found
    raise SystemExit("没找到 Edge/Chrome，用 --browser 指定浏览器路径")


def wait_for_debugger(port, timeout=25):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/json/version" % port, timeout=2) as resp:
                json.loads(resp.read().decode("utf-8"))
                return True
        except Exception:  # noqa: BLE001
            time.sleep(0.4)
    return False


def first_page_target(port):
    with urllib.request.urlopen("http://127.0.0.1:%d/json" % port, timeout=5) as resp:
        targets = json.loads(resp.read().decode("utf-8"))
    for target in targets:
        if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
            return target
    return None


def evaluate(ws, expr, msg_id):
    ws.send_json({
        "id": msg_id,
        "method": "Runtime.evaluate",
        "params": {"expression": expr, "returnByValue": True, "awaitPromise": False},
    })
    while True:
        message = ws.recv_json()
        if message.get("id") != msg_id:
            continue
        result = message.get("result", {}).get("result", {})
        return result.get("value")


def main():
    parser = argparse.ArgumentParser(description="弹出浏览器，登录后自动把 token 存进 token.json")
    parser.add_argument("--browser", help="浏览器可执行文件路径（默认自动找 Edge）")
    parser.add_argument("--port", type=int, default=9333, help="调试端口，冲突就换一个")
    parser.add_argument("--url", default="https://libseat.jlu.edu.cn", help="登录地址")
    parser.add_argument("--timeout", type=int, default=600, help="等你登录的最长秒数")
    parser.add_argument("--headless", action="store_true", help="无界面（不推荐，看不到要你操作）")
    args = parser.parse_args()

    browser = find_browser(args.browser)
    profile = Path(tempfile.mkdtemp(prefix="seatbot-edge-"))
    command = [
        browser,
        "--remote-debugging-port=%d" % args.port,
        "--user-data-dir=%s" % profile,
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate",
    ]
    if args.headless:
        command.append("--headless=new")
    command.append(args.url)

    print("正在启动浏览器…")
    proc = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ws = None
    try:
        if not wait_for_debugger(args.port):
            print("浏览器没能开起来（调试端口没响应）。可以手动打开 Edge 再试，或用 --browser 指定路径。")
            return 1

        target = first_page_target(args.port)
        if not target:
            print("没找到可操作的页面标签。")
            return 1

        ws = WebSocket(target["webSocketDebuggerUrl"])
        print("""
============================================================
现在到这个窗口里操作（就这一步）：

  1. 点「登录」，扫码或者输账号密码
  2. 手机上收到微信验证码，输进去
  3. 进到图书馆首页，能看到「座位预约」就行了

脚本会自动检测，不用你回来按任何键。
（这个窗口是你自己控制的前台窗口，脚本只读登录状态，不碰你的操作）
============================================================
""")

        deadline = time.time() + args.timeout
        last_hint = 0
        header = ""
        while time.time() < deadline:
            try:
                header = evaluate(ws, PROBE_JS, int(time.time() * 1000) % 1000000)
            except Exception as exc:  # noqa: BLE001
                print("读取页面状态失败：%s" % exc)
                break
            if header:
                break
            waited = int(time.time() - (deadline - args.timeout))
            if waited - last_hint >= 15:
                last_hint = waited
                print("还在等你登录…（已等 %d 秒，最多 %d 秒）" % (waited, args.timeout))
            time.sleep(1.5)

        if not header:
            print("\n没等到登录状态。可能原因：")
            print("  * 还没登录完（重新跑一次本脚本即可）")
            print("  * 登录后页面没跳到首页，手动点一下「我的」再来")
            return 1

        payload = header.split(None, 1)[1]
        decoded = urllib.parse.unquote(
            base64.b64decode(payload + "=" * (-len(payload) % 4)).decode("utf-8"))
        tenant, user_id, _token = decoded.split(":", 2)

        token_file = ROOT / "token.json"
        info = {"tenantId": tenant, "id": int(user_id), "token": _token}
        data = {"info": info, "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "source": "grab_token.py"}
        token_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

        print("\n[成功] 已拿到登录态")
        print("   userId=%s，tenantId=%s" % (user_id, tenant))
        print("   已写入 %s" % token_file)
        print("\n接下来：python book.py --resolve-only")
        print("（浏览器窗口可以关掉了）")
        return 0
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(main())
