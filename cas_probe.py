#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""CAS 登录诊断：失败时用来定位是「密码不对」还是「页面改版 / 要验证码」。

    python cas_probe.py

只打一次登录请求（避免触发风控），把返回的页面存到 debug/cas-fail.html，
并打印关键信息：HTTP 状态、跳转地址、页面里有没有验证码/锁定/二次验证的痕迹。
不会打印密码。
"""

import re
import sys

import requests

from seatbot.cas import DEFAULT_UA
from seatbot.config import ROOT, load_config
from seatbot.des import str_enc

SERVICE = "https://cas.jlu.edu.cn/tpass/login?service=" \
          "https%3A%2F%2Flibseat.jlu.edu.cn%2Fpages%2Fuser%2Fauth"

KEYWORDS = ["验证码", "captcha", "密码错误", "账号不存在", "用户不存在", "锁定",
            "请输入正确信息", "二次", "短信", "动态码", "停用", "禁用"]


def main():
    cfg = load_config()
    cfg.require_login()
    user = cfg.username.strip()
    password = cfg.password.strip()

    session = requests.Session()
    headers = {"User-Agent": DEFAULT_UA, "Accept-Language": "zh-CN,zh;q=0.9"}
    print("1) 打开登录页…")
    page = session.get(SERVICE, headers=headers, timeout=15)
    html = page.text
    lt = _pick(html, "lt")
    execution = _pick(html, "execution", default="e1s1")
    print("   HTTP %s，lt=%s…，execution=%s" % (page.status_code, (lt or "")[:14], execution))
    if not lt:
        print("   [x] 页面里没有 lt 字段，CAS 可能改版了")
        return 1

    print("2) 提交账号密码（只有这一次请求）…")
    form = {
        "rsa": str_enc(user + password + lt, "1", "2", "3"),
        "ul": str(len(user)),
        "pl": str(len(password)),
        "sl": "0",
        "lt": lt,
        "execution": execution,
        "_eventId": "submit",
    }
    resp = session.post(SERVICE, data=form, headers=dict(headers, Referer=SERVICE),
                        timeout=15, allow_redirects=False)

    body = resp.text or ""
    folder = ROOT / "debug"
    folder.mkdir(exist_ok=True)
    path = folder / "cas-fail.html"
    path.write_text(body, encoding="utf-8")

    print("   HTTP %s" % resp.status_code)
    location = resp.headers.get("Location", "")
    if location:
        print("   Location: %s" % location[:160])
        print("   [√] 有跳转，说明密码可能是对的，只是跳转里没带 ticket（需要看 Location 全文）")
    print("   响应长度：%d，已存到 %s" % (len(body), path))

    hits = [kw for kw in KEYWORDS if kw.lower() in body.lower()]
    print("3) 页面里命中的关键词：%s" % ("、".join(hits) if hits else "（无）"))
    msg = _errormsg(body)
    print("   errormsg: %s" % (msg or "（没有）"))

    has_captcha = bool(re.search(r'id="code"|captcha|验证码', body, re.I))
    if has_captcha and "请输入正确信息" in body:
        print("\n结论：账号密码被拒，且页面出现验证码相关元素 —— 可能已被风控。")
    elif "请输入正确信息" in body:
        print("\n结论：CAS 明确拒绝（通用提示）。最常见的原因是密码/账号不对；")
        print("      请先用浏览器确认能登进 libseat.jlu.edu.cn，再重试。")
        print("      注意：不要反复试，JLU 连续失败 5 次左右可能锁定账号。")
    return 0


def _pick(html, name, default=""):
    pattern = r'name="%s"[^>]*?value="([^"]*)"' % name
    alt = r'value="([^"]*)"[^>]*?name="%s"' % name
    match = re.search(pattern, html, re.I) or re.search(alt, html, re.I)
    return match.group(1) if match else default


def _errormsg(html):
    match = re.search(r'id="errormsg"[^>]*>([^<]{0,200})<', html)
    return match.group(1).strip() if match else ""


if __name__ == "__main__":
    sys.exit(main())
