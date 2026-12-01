#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""第一步：验证「服务器上能不能全自动登录」。

跑法：
    python login_test.py

只做三件事：CAS 登录 → 换 token → 查一次自己的信息。
成功会打印昵称和 userId，并把 token 缓存到 token.json（下次直接复用，省一次 CAS 登录）。
失败会告诉你卡在哪一步，比如「密码错误」「没拿到 lt 字段」。
"""

import json
import sys

from seatbot.api import ApiError, LibSeat
from seatbot.cas import CasLoginError
from seatbot.config import load_config


def main():
    cfg = load_config()
    try:
        cfg.require_login()
    except SystemExit as exc:
        print(exc)
        return 2

    print("=" * 56)
    print("吉大图书馆 · 登录自检")
    print("=" * 56)
    try:
        client = LibSeat.login(cfg)
    except CasLoginError as exc:
        print("\n[失败] 统一身份认证过不去：%s" % exc)
        print("\n吉大 CAS 现在多了「微信验证码」二次认证，脚本拿不到验证码，这是已知限制。")
        print("解决办法（1 分钟）：")
        print("  1. 电脑浏览器登录 https://libseat.jlu.edu.cn")
        print("  2. F12 → Network → 筛 Fetch/XHR → 点任一 /v1/ 请求")
        print("  3. 右键该请求 → Copy → Copy as cURL，或者直接复制 Authorization 那一行")
        print("  4. 运行：python import_token.py")
        print("\n（如果浏览器登录时没要微信验证码，那多半是账号/密码不对，先确认一下。）")
        return 1
    except ApiError as exc:
        print("\n[失败] 换 token 失败：%s" % exc)
        print("       %s" % (json.dumps(exc.payload, ensure_ascii=False)[:400] if exc.payload else ""))
        return 1
    except Exception as exc:  # noqa: BLE001
        print("\n[失败] %s: %s" % (type(exc).__name__, exc))
        return 1

    try:
        detail = client.detail()
    except ApiError as exc:
        print("\n[警告] 登录成功但查用户信息失败：%s" % exc)
        detail = None

    print("\n[成功] 登录并换取 token 完成")
    if detail:
        print(json.dumps(detail, ensure_ascii=False, indent=2))
    client.save(cfg.token_file)
    print("\ntoken 已缓存到 %s" % cfg.token_file)
    print("下一步：python seats.py --grep 法学楼")
    return 0


if __name__ == "__main__":
    sys.exit(main())
