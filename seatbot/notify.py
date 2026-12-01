# -*- coding: utf-8 -*-
"""微信推送：Server酱（Turbo / Server酱³）或 PushPlus。

推送失败只打日志，绝不让抢座流程挂在这上面。
"""

import json
import re

import requests

DEFAULT_TITLE = "吉大图书馆订座"


def _classic_server_chan(key, title, body, timeout=8.0):
    url = "https://sctapi.ftqq.com/%s.send" % key
    resp = requests.post(url, data={"title": title[:32], "desp": body}, timeout=timeout)
    try:
        data = resp.json()
    except ValueError:
        return False, "返回不是 JSON：%s" % resp.text[:120]
    if data.get("code") == 0:
        return True, "ok"
    return False, json.dumps(data, ensure_ascii=False)[:200]


def _server_chan_v3(key, title, body, timeout=8.0):
    # Server酱³ 的 SendKey 形如 sctp12345tXXXXXXXXXXXXXXXX
    m = re.match(r"^sctp(\d+)t", key)
    if not m:
        return False, "不是 Server酱³ 的 SendKey 格式"
    url = "https://%s.push.ft07.com/send/%s.send" % (m.group(1), key)
    resp = requests.post(url, json={"title": title[:32], "desp": body}, timeout=timeout)
    try:
        data = resp.json()
    except ValueError:
        return False, "返回不是 JSON：%s" % resp.text[:120]
    if str(data.get("code")) in ("0", "200"):
        meta = (data.get("data") or {}).get("meta") or {}
        channels = ",".join(sorted(meta.keys())) if isinstance(meta, dict) else ""
        return True, ("ok(%s)" % channels) if channels else "ok"
    return False, json.dumps(data, ensure_ascii=False)[:200]


def _pushplus(token, title, body, timeout=8.0):
    resp = requests.post(
        "https://www.pushplus.plus/send",
        json={"token": token, "title": title, "content": body, "template": "txt"},
        timeout=timeout,
    )
    try:
        data = resp.json()
    except ValueError:
        return False, "返回不是 JSON：%s" % resp.text[:120]
    if str(data.get("code")) == "200":
        return True, "ok"
    if str(data.get("code")) == "905":
        return False, "PushPlus 账号未实名认证，去 https://verify.pushplus.plus 认证后才能发"
    return False, json.dumps(data, ensure_ascii=False)[:200]


def send(cfg, title, body="", log=print):
    """按配置里的渠道发一条微信消息；返回是否至少成功一个渠道。"""
    channels = []
    if cfg.pushplus_token:
        channels.append(("PushPlus", lambda: _pushplus(cfg.pushplus_token, title, body)))
    if cfg.server_chan_key:
        key = cfg.server_chan_key.strip()
        if key.startswith("sctp"):
            channels.append(("Server酱³", lambda: _server_chan_v3(key, title, body)))
        else:
            channels.append(("Server酱", lambda: _classic_server_chan(key, title, body)))

    if not channels:
        log("[push] 没配推送渠道（SERVER_CHAN_KEY / PUSHPLUS_TOKEN），跳过通知")
        return False

    ok_any = False
    for name, fn in channels:
        try:
            ok, detail = fn()
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, str(exc)
        log("[push] %s：%s" % (name, "成功（%s）" % detail if ok else "失败（%s）" % detail))
        ok_any = ok_any or ok
    return ok_any
