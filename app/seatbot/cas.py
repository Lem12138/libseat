# -*- coding: utf-8 -*-
"""吉大统一身份认证（TPASS / cas.jlu.edu.cn）登录，只做一件事：拿到 ST-xxx 票据。

协议要点（从 cas.jlu.edu.cn 的 login10.js + des.js 逆出来的，2026-11 实测有效）：

  1. GET  https://cas.jlu.edu.cn/tpass/login?service=<libseat 的 auth 页>
     页面里带三个隐藏域：lt / execution / _eventId
  2. 把 学号 + 密码 + lt 拼起来，用 des.js 的 strEnc(..., '1','2','3') 加密成 rsa 字段；
     ul = 学号长度，pl = 密码长度，sl = 0
  3. POST 同一个 URL（form 表单），成功会 302 到 service 地址并带上 ?ticket=ST-xxx
  4. 这一步拿到的 ticket 再拿去 libseat 换 token（见 api.py）

账号密码这个入口没有图形验证码；手机号登录那个 tab 才有，我们不碰。
"""

import re

import requests

from .des import str_enc

TICKET_RE = re.compile(r"ticket=(ST-[A-Za-z0-9._\-]+)")
LT_RE = re.compile(r'name=["\']lt["\'][^>]*?value=["\']([^"\']+)["\']', re.I)
LT_RE_ALT = re.compile(r'value=["\']([^"\']+)["\'][^>]*?name=["\']lt["\']', re.I)
EXECUTION_RE = re.compile(r'name=["\']execution["\'][^>]*?value=["\']([^"\']*)["\']', re.I)
EXECUTION_RE_ALT = re.compile(r'value=["\']([^"\']*)["\'][^>]*?name=["\']execution["\']', re.I)

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)


class CasLoginError(RuntimeError):
    """登录失败，message 里带能看懂的失败原因。"""


def _first(pattern, alt, html, default=""):
    m = pattern.search(html) or alt.search(html)
    return m.group(1) if m else default


def _error_text(html):
    """从 CAS 返回的页面里抠出报错文案，方便排查。"""
    m = re.search(r'id=["\']errormsg["\'][^>]*>([^<]{1,200})<', html)
    if m and m.group(1).strip():
        return m.group(1).strip()
    for phrase in ("密码错误", "用户名或密码", "账号或密码", "账号不存在", "用户不存在",
                   "密码已过期", "请输入验证码", "验证码", "账号已被锁定", "登录失败"):
        if phrase in html:
            return phrase
    return ""


def login(session, cas_base, service_url, username, password, timeout=10.0, log=print):
    """走完 CAS 表单登录，返回 ticket 字符串；失败抛 CasLoginError。"""
    username = (username or "").strip()
    password = (password or "").strip()
    if not username or not password:
        raise CasLoginError("学号或密码为空")

    headers = {"User-Agent": DEFAULT_UA, "Accept-Language": "zh-CN,zh;q=0.9"}

    # 1. 打开登录页，拿 lt / execution
    log("[cas] 打开统一身份认证登录页…")
    resp = session.get(service_url, headers=headers, timeout=timeout)
    if resp.status_code != 200:
        raise CasLoginError("打不开统一身份认证登录页，HTTP %s" % resp.status_code)
    html = resp.text

    lt = _first(LT_RE, LT_RE_ALT, html)
    execution = _first(EXECUTION_RE, EXECUTION_RE_ALT, html)
    if not lt:
        raise CasLoginError("登录页里没找到 lt 字段，页面结构可能变了（需要重新抓包确认）")
    log("[cas] 拿到 lt=%s… execution=%s" % (lt[:14], execution or "-"))

    # 2. 拼 rsa 并提交表单
    rsa = str_enc(username + password + lt, "1", "2", "3")
    form = {
        "rsa": rsa,
        "ul": str(len(username)),
        "pl": str(len(password)),
        "sl": "0",
        "lt": lt,
        "execution": execution or "e1s1",
        "_eventId": "submit",
    }
    post_headers = dict(headers)
    post_headers["Content-Type"] = "application/x-www-form-urlencoded"
    post_headers["Referer"] = service_url

    log("[cas] 提交账号密码…")
    resp = session.post(
        service_url, data=form, headers=post_headers, timeout=timeout, allow_redirects=False
    )

    # 3. 找 ticket：可能在 302 的 Location 里，也可能在页面脚本里
    ticket = None
    location = resp.headers.get("Location", "")
    if location:
        m = TICKET_RE.search(location)
        if m:
            ticket = m.group(1)

    if not ticket:
        m = TICKET_RE.search(resp.text or "")
        if m:
            ticket = m.group(1)

    if not ticket and resp.status_code in (301, 302, 303, 307):
        # 有些部署会先跳一个中转页，再带 ticket
        for _ in range(4):
            try:
                resp = session.get(resp.headers["Location"], headers=headers,
                                   timeout=timeout, allow_redirects=False)
            except Exception as exc:  # noqa: BLE001
                raise CasLoginError("跟随 CAS 跳转失败：%s" % exc)
            m = TICKET_RE.search(resp.headers.get("Location", "")) or TICKET_RE.search(resp.text or "")
            if m:
                ticket = m.group(1)
                break

    if not ticket:
        reason = _error_text(resp.text or "")
        if reason:
            raise CasLoginError("登录被拒绝：%s" % reason)
        raise CasLoginError(
            "没有拿到 ticket（HTTP %s）。可能是密码错误、账号被限制，或 CAS 要求额外验证。"
            % resp.status_code
        )

    log("[cas] 拿到 ticket：%s…" % ticket[:12])
    return ticket
