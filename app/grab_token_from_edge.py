#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""从 Edge/Chrome 的本地存储里读 libseat 登录态，一条命令完成「更新 token」。

三种用法：

    python grab_token_from_edge.py
        直接扫（已经登录过、浏览器也关了）

    python grab_token_from_edge.py --open --follow
        帮你打开浏览器，你登录（微信验证码手机上输），程序自动等待并抓取

    python grab_token_from_edge.py --open --follow --upload
        同上，抓完再自动 scp 到服务器（需要在 .env 里配 SERVER_SSH）

为什么不能全自动：吉大 CAS 每次登录都要微信验证码，验证码在本人微信里，
程序拿不到。所以只能在 token 过期时手动登录一次，这个脚本把剩下的都自动化了。
"""

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

from seatbot.api import build_auth_header

ROOT = Path(__file__).resolve().parent
ORIGINS = ("libseat.jlu.edu.cn",)
LOGIN_URL = "https://libseat.jlu.edu.cn"
EDGE_PATHS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    "/usr/bin/microsoft-edge",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
]


def profile_dirs():
    roots = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(os.path.join(local, "Microsoft", "Edge", "User Data"))
        roots.append(os.path.join(local, "Google", "Chrome", "User Data"))
    for base in roots:
        if not os.path.isdir(base):
            continue
        for entry in os.listdir(base):
            leveldb = os.path.join(base, entry, "Local Storage", "leveldb")
            if os.path.isdir(leveldb):
                yield leveldb


def candidate_files():
    for leveldb in profile_dirs():
        for path in glob.glob(os.path.join(leveldb, "*")):
            name = os.path.basename(path)
            if name in ("LOCK", "LOG", "LOG.old", "CURRENT") or name.startswith("MANIFEST"):
                continue
            yield path


def decode_blob(blob):
    texts = []
    for encoding in ("utf-8", "utf-16-le"):
        try:
            texts.append(blob.decode(encoding))
        except UnicodeDecodeError:
            pass
    return texts


def extract_objects(text):
    results = []
    for match in re.finditer(r"\{", text):
        snippet = text[match.start():match.start() + 2000]
        depth = 0
        end = -1
        for index, char in enumerate(snippet):
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    end = index + 1
                    break
        if end <= 0:
            continue
        candidate = snippet[:end]
        if '"token"' not in candidate:
            continue
        try:
            obj = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(obj, dict):
            results.append(obj)
    return results


def find_info_objects():
    found = []
    for path in candidate_files():
        try:
            raw = open(path, "rb").read()
        except OSError:
            continue
        if not any(origin.encode() in raw for origin in ORIGINS):
            continue
        for text in decode_blob(raw):
            for origin in ORIGINS:
                for match in re.finditer(re.escape(origin), text):
                    window = text[match.start():match.start() + 4000]
                    for obj in extract_objects(window):
                        if obj.get("token") and (obj.get("id") or obj.get("userId")):
                            info = obj.get("data") if isinstance(obj.get("data"), dict) else obj
                            if info.get("token"):
                                info["_file"] = os.path.basename(path)
                                found.append(info)
    return found


def verify(info):
    headers = {
        "Authorization": build_auth_header(info),
        "SPACE": "LIBRARY",
        "Accept": "*/*",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    }
    session = requests.Session()
    session.trust_env = False
    resp = session.get(
        "https://libseat.jlu.edu.cn/v1/users/%s/detail" % (info.get("id") or info.get("userId")),
        headers=headers, timeout=15)
    if resp.status_code != 200:
        return None, "HTTP %s：%s" % (resp.status_code, resp.text[:120])
    body = resp.json()
    payload = body.get("data") if isinstance(body, dict) and "data" in body else body
    return payload or {}, ""


def open_browser():
    path = None
    for candidate in EDGE_PATHS:
        if os.path.exists(candidate):
            path = candidate
            break
    path = path or shutil.which("msedge") or shutil.which("chrome") or shutil.which("chromium")
    if not path:
        print("没找到浏览器，请手动打开 %s" % LOGIN_URL)
        return None
    print("正在打开浏览器：%s" % path)
    return subprocess.Popen([path, LOGIN_URL], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def upload(cfg, restart=False):
    ssh = getattr(cfg, "server_ssh", "") or os.environ.get("SERVER_SSH", "")
    if not ssh:
        print("\n[跳过上传] .env 里没配 SERVER_SSH（形如 root@1.2.3.4），token 只存在本机")
        return
    remote_dir = (getattr(cfg, "server_path", "") or "/opt/seatbot").rstrip("/")
    remote_token = "%s/token.json" % remote_dir
    target = "%s:%s" % (ssh, remote_token)
    print("\n正在上传到 %s …" % target)
    try:
        result = subprocess.run(["scp", str(ROOT / "token.json"), target],
                                capture_output=True, text=True, timeout=60)
    except Exception as exc:  # noqa: BLE001
        print("[上传失败] %s" % exc)
        return
    if result.returncode != 0:
        print("[上传失败] %s" % (result.stderr or result.stdout)[:300])
        return
    print("[上传成功] 服务器上的 token 已更新")

    # 收紧权限
    try:
        subprocess.run(["ssh", ssh, 'chmod 600 "%s"' % remote_token],
                       capture_output=True, text=True, timeout=30)
    except Exception:  # noqa: BLE001
        pass

    if not restart:
        print("请重启服务让新 token 生效：systemctl --user restart seatbot")
        return

    # 兼容两种部署：用户级服务（无 sudo）和系统级服务
    command = (
        'export XDG_RUNTIME_DIR=/run/user/$(id -u); '
        'export DBUS_SESSION_BUS_ADDRESS=unix:path=$XDG_RUNTIME_DIR/bus; '
        'systemctl --user restart seatbot 2>/dev/null '
        '|| sudo -n systemctl restart seatbot 2>/dev/null '
        '|| echo RESTART_FAILED'
    )
    print("正在重启服务器上的 seatbot …")
    try:
        result = subprocess.run(["ssh", ssh, command],
                                capture_output=True, text=True, timeout=60)
    except Exception as exc:  # noqa: BLE001
        print("[重启失败] %s（请手动重启）" % exc)
        return
    if "RESTART_FAILED" in (result.stdout or "") or result.returncode != 0:
        print("[重启失败] 请手动执行：systemctl --user restart seatbot")
    else:
        print("[重启成功] 新 token 已生效")


def main():
    parser = argparse.ArgumentParser(description="抓取（并可选上传）libseat 登录态")
    parser.add_argument("--open", action="store_true", help="先帮你打开浏览器")
    parser.add_argument("--follow", action="store_true", help="持续等待，直到检测到登录")
    parser.add_argument("--timeout", type=int, default=300, help="等待秒数，默认 300")
    parser.add_argument("--upload", action="store_true", help="抓完自动 scp 到服务器")
    parser.add_argument("--restart", action="store_true",
                        help="上传后顺便重启服务器上的 seatbot（配合 --upload）")
    args = parser.parse_args()

    if args.open:
        open_browser()
        print("""
============================================================
请在打开的浏览器里登录 https://libseat.jlu.edu.cn
  · 扫码最快，或者输账号密码 + 手机微信里的验证码
  · 进到能看到「座位预约」的首页就行
不用关浏览器，也不用按 F12 —— 程序会自己发现。
============================================================
""")

    deadline = time.time() + (args.timeout if args.follow else 0)
    info = None
    while True:
        infos = find_info_objects()
        if infos:
            infos.sort(key=lambda item: len(str(item.get("token"))), reverse=True)
            candidate = infos[0]
            payload, error = verify(candidate)
            if payload:
                info = candidate
                print("检测到登录态（%s）：%s" % (candidate.get("_file", "?"), payload.get("nickname")))
                break
            print("扫到一份但已失效（%s），继续等…" % error)
        if time.time() >= deadline:
            break
        print("等待登录中…（还剩 %d 秒）" % int(deadline - time.time()))
        time.sleep(3)

    if not info:
        print("""
没找到可用的登录状态。检查一下：

  1. 是不是在 Edge 里登录的？（Chrome 也行，但火狐/手机不行）
  2. 登录后有没有看到「座位预约」首页？
  3. 再跑一次本脚本，加 --open --follow
""")
        return 1

    data = {
        "info": {
            "tenantId": info.get("tenantId") or info.get("tenantID") or 1,
            "id": int(info.get("id") or info.get("userId")),
            "token": info.get("token"),
        },
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "grab_token_from_edge.py",
    }
    path = ROOT / "token.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n[成功] token 已更新：%s" % path)

    if args.upload:
        from seatbot.config import load_config
        upload(load_config(), restart=args.restart)
    elif args.restart:
        print("\n[提示] --restart 要配合 --upload 使用")

    print("\n下一步：python book.py --resolve-only")
    return 0


if __name__ == "__main__":
    sys.exit(main())
