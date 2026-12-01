#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""诊断用：把关键接口的原始返回全部抓下来，存到 debug/ 目录。

第一次部署、或者某天突然报错时跑一下，把 debug/ 里的文件发出来就能定位问题。

    python probe.py
    python probe.py --room 1234
"""

import argparse
import json
import sys
from datetime import datetime, timedelta

from seatbot.api import ApiError, LibSeat
from seatbot.config import ROOT, load_config


def save(name, data):
    folder = ROOT / "debug"
    folder.mkdir(exist_ok=True)
    path = folder / ("%s.json" % name)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    size = path.stat().st_size
    print("  -> %s（%d 字节）" % (path.name, size))


def brief(data):
    text = json.dumps(data, ensure_ascii=False)
    return text[:300] + ("…" if len(text) > 300 else "")


def main():
    parser = argparse.ArgumentParser(description="接口诊断")
    parser.add_argument("--room", type=int, help="额外抓某个阅览室的详情和座位")
    args = parser.parse_args()

    cfg = load_config()
    cfg.require_login()
    stamp = datetime.now().strftime("%m%d-%H%M")

    print("1) 登录…")
    client = LibSeat.load(cfg)
    print("   userId=%s" % client.user_id)

    print("2) 用户详情 /v1/users/{id}/detail")
    try:
        detail = client.detail()
        print("   " + brief(detail))
        save("detail-%s" % stamp, detail)
    except ApiError as exc:
        print("   失败：%s" % exc)

    print("3) 场馆 /v1/venues")
    try:
        venues = client.venues()
        print("   " + brief(venues))
        save("venues-%s" % stamp, venues)
    except ApiError as exc:
        print("   失败：%s" % exc)
        venues = None

    print("4) 阅览室 /v1/reading-rooms?limit=500")
    rooms = []
    try:
        body = client.reading_rooms(limit=500)
        rooms = body if isinstance(body, list) else (body or {}).get("list", [])
        print("   共 %d 个" % len(rooms))
        save("reading-rooms-%s" % stamp, body)
    except ApiError as exc:
        print("   失败：%s" % exc)

    print("5) 生效预约 /v1/users/reservations/active")
    for name, getter in (("active", client.active_reservations),
                         ("current", client.current_reservation)):
        try:
            data = getter()
            print("   %s: %s" % (name, brief(data)))
            save("reservations-%s-%s" % (name, stamp), data)
        except ApiError as exc:
            print("   %s 失败：%s" % (name, exc))

    room_id = args.room
    if room_id or rooms:
        if not room_id:
            room_id = rooms[0].get("id")
            print("\n6) 用第一个阅览室做样本：id=%s" % room_id)
        else:
            print("\n6) 指定的阅览室：id=%s" % room_id)
        try:
            rule = client.reading_room(room_id)
            print("   with-rule: " + brief(rule))
            save("room-%s-rule-%s" % (room_id, stamp), rule)
        except ApiError as exc:
            print("   with-rule 失败：%s" % exc)

        date_str = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        start = datetime.strptime("%s %s" % (date_str, cfg.start_time), "%Y-%m-%d %H:%M")
        end = datetime.strptime("%s %s" % (date_str, cfg.end_time), "%Y-%m-%d %H:%M")
        try:
            seats = client.reading_room_seats(room_id, start, end)
            print("   seats: " + brief(seats))
            save("room-%s-seats-%s" % (room_id, stamp), seats)
        except ApiError as exc:
            print("   seats 失败：%s" % exc)

    print("\n完成。debug/ 目录里的 json 可以直接发给我分析。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
