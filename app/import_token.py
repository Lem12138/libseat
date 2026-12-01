#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""备份方案：手动贴一次 token。

正常情况用不到——`login_test.py` 能全自动登录时，token 过期会自动重登。
但如果统一身份认证哪天要求短信二次验证、或者风控拦了服务器 IP，就用这个顶上：

    1. 浏览器打开 https://libseat.jlu.edu.cn 并登录
    2. F12 → Network → 筛 Fetch/XHR → 随便点一个 /v1/ 开头的请求
    3. 复制 Request Headers 里的整行：
         Authorization: junyue-server MToxOjIy......
    4. 跑这个脚本，粘进去

脚本会先验证 token 能不能用，再写进 token.json，之后 book.py 直接用。
"""

import argparse
import base64
import json
import sys
from urllib.parse import unquote

import requests

from seatbot.api import ApiError, LibSeat
from seatbot.config import load_config


def parse_header(raw):
    raw = (raw or "").strip().strip('"').strip("'")
    if raw.lower().startswith("authorization:"):
        raw = raw.split(":", 1)[1].strip()
    if not raw.lower().startswith("junyue-server"):
        raise SystemExit("这不是 junyue-server 开头的鉴权头，请确认复制的是 Authorization 那一行")
    payload = raw.split(None, 1)[1].strip()
    try:
        decoded = base64.b64decode(payload + "=" * (-len(payload) % 4)).decode("utf-8")
    except Exception:  # noqa: BLE001
        raise SystemExit("base64 解不开，可能复制少了字符")
    decoded = unquote(decoded)
    parts = decoded.split(":")
    if len(parts) < 3:
        raise SystemExit("解出来的格式不对（应为 租户:用户id:token），实际是：%s" % decoded[:60])
    tenant, user_id, token = parts[0], parts[1], ":".join(parts[2:])
    return {"tenantId": tenant.strip(), "id": int(user_id), "token": token}


def main():
    parser = argparse.ArgumentParser(description="手动导入 libseat 的 Authorization token")
    parser.add_argument("--token", help="直接给整行 Authorization，不填就交互式粘贴")
    args = parser.parse_args()

    cfg = load_config()
    raw = args.token
    if not raw:
        print("把浏览器里复制的整行粘进来（形如 junyue-server MTox...）：")
        raw = sys.stdin.readline()

    info = parse_header(raw)
    client = LibSeat(requests.Session(), info, cfg.base_url, cfg.timeout)
    print("解析出 userId=%s、tenantId=%s，正在验证…" % (info["id"], info["tenantId"]))
    try:
        detail = client.detail()
    except ApiError as exc:
        print("[失败] token 不可用：%s" % exc)
        return 1
    print("[成功] token 有效：%s" % json.dumps(detail, ensure_ascii=False)[:300])
    client.save(cfg.token_file)
    print("已写入 %s，book.py 会直接复用它（过期后会自动尝试重新登录）。" % cfg.token_file)
    print("提醒：这只是备份方案，token 过期后仍需再贴一次，建议尽快让 login_test.py 跑通。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
