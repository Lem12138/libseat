#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""第二步：找到「法学楼二楼阅览室 03 号」的真实 seatId。

用法：
    python seats.py                          # 列出所有阅览室
    python seats.py --grep 法学楼            # 只看名字里带“法学楼”的阅览室
    python seats.py --room 1234              # 列出某个阅览室的全部座位
    python seats.py --grep 法学楼 --seats     # 直接列出匹配阅览室里的座位
    python seats.py --grep 法学楼 --date 2026-11-24 --start 13:30 --end 22:00

座位查询是带时间段的（不同时段可用状态不同），默认查明天 13:30-22:00。
找到座位后，把它的 id 填进 .env 的 SEAT_ID。
"""

import argparse
import json
import re
import sys
from datetime import datetime, timedelta

from seatbot.api import ApiError, LibSeat
from seatbot.config import ROOT, load_config


def as_list(body):
    """接口返回可能是数组，也可能包一层 list/records/content。"""
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        for key in ("list", "records", "content", "items", "rows"):
            value = body.get(key)
            if isinstance(value, list):
                return value
    return []


def room_title(room):
    path = room.get("parentNamePath") or ""
    name = room.get("name") or room.get("roomName") or "?"
    return ("%s %s" % (path, name)).strip()


def seat_name(seat):
    return str(seat.get("name") or seat.get("seatName") or seat.get("code") or "?")


def seat_number(seat):
    """座位名里的数字，比如 "03" -> 3、"A30" -> 30；解析不出来返回 -1。"""
    digits = re.sub(r"\D", "", seat_name(seat))
    return int(digits) if digits else -1


def main():
    parser = argparse.ArgumentParser(description="列出吉大图书馆阅览室与座位，拿到 seatId")
    parser.add_argument("--grep", help="按名称过滤阅览室（子串匹配，忽略大小写）")
    parser.add_argument("--room", type=int, help="直接列出该阅览室 id 的座位")
    parser.add_argument("--seats", action="store_true", help="对过滤出的阅览室逐个列座位")
    parser.add_argument("--date", help="查座位的日期，默认明天")
    parser.add_argument("--start", default=None, help="开始时间 HH:MM，默认取 .env")
    parser.add_argument("--end", default=None, help="结束时间 HH:MM，默认取 .env")
    parser.add_argument("--dump", action="store_true", help="把原始 JSON 存到 debug/ 下方便排查")
    parser.add_argument("--min-num", type=int, default=None,
                        help="只显示座位号 >= 这个数的座位（中图一楼要 30 往后的就填 30）")
    parser.add_argument("--ids", action="store_true",
                        help="最后打印一行逗号分隔的 seatId，可直接粘到 .env 的 FALLBACK_SEAT_IDS")
    args = parser.parse_args()

    cfg = load_config()
    start_hm = args.start or cfg.start_time
    end_hm = args.end or cfg.end_time
    date_str = args.date or (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    start_dt = datetime.strptime("%s %s" % (date_str, start_hm), "%Y-%m-%d %H:%M")
    end_dt = datetime.strptime("%s %s" % (date_str, end_hm), "%Y-%m-%d %H:%M")

    client = LibSeat.load(cfg)
    print("查询时段：%s ~ %s\n" % (start_dt, end_dt))

    if args.room:
        show_room(client, args.room, start_dt, end_dt, args.dump,
                  min_num=args.min_num, ids_only=args.ids)
        return 0

    rooms = as_list(client.reading_rooms(limit=500))
    if args.dump:
        dump("reading-rooms", rooms)
    if not rooms:
        print("没拿到阅览室列表，原始返回见 debug/reading-rooms.json")
        return 1

    keyword = (args.grep or "").strip().lower()
    matched = [r for r in rooms if not keyword or keyword in room_title(r).lower()]

    print("共 %d 个阅览室，匹配 %d 个：\n" % (len(rooms), len(matched)))
    print("%-8s %-46s %s" % ("roomId", "名称", "座位"))
    for room in matched:
        total = room.get("total") or room.get("seatCount") or "-"
        print("%-8s %-46s %s" % (room.get("id"), room_title(room)[:44], total))

    if (args.seats or keyword) and matched:
        for room in matched:
            try:
                show_room(client, room.get("id"), start_dt, end_dt, args.dump, brief=True,
                          min_num=args.min_num, ids_only=args.ids)
            except ApiError as exc:
                print("  [跳过] %s：%s" % (room.get("id"), exc))
    return 0


def show_room(client, room_id, start_dt, end_dt, do_dump=False, brief=False,
              min_num=None, ids_only=False):
    print("\n" + "=" * 60)
    try:
        detail = client.reading_room(room_id)
    except ApiError as exc:
        print("阅览室 %s 详情拿不到：%s" % (room_id, exc))
        detail = None
    if do_dump and detail is not None:
        dump("reading-room-%s" % room_id, detail)
    if isinstance(detail, dict) and not brief:
        print("阅览室：%s" % room_title(detail))
        print("开放时间：%s ~ %s" % (detail.get("openTime"), detail.get("closeTime")))
        rule = detail.get("rule") or {}
        if rule:
            print("规则：%s" % json.dumps(rule, ensure_ascii=False))
        total = detail.get("total") or detail.get("seatCount")
        if total:
            print("座位数：%s" % total)

    try:
        seats = as_list(client.reading_room_seats(room_id, start_dt, end_dt))
    except ApiError as exc:
        print("座位列表拿不到：%s" % exc)
        return
    if do_dump:
        dump("seats-%s" % room_id, seats)
    if not seats:
        print("这个时段没有可用座位（或接口没返回）")
        return

    if min_num is not None:
        seats = [s for s in seats if seat_number(s) >= min_num]
        if not seats:
            print("没有座位号 >= %d 的座位" % min_num)
            return

    print("\n%-8s %-10s %s" % ("seatId", "座位名", "状态"))
    for seat in seats:
        status = seat.get("status") or seat.get("state") or ""
        flag = ""
        if isinstance(seat.get("reservation"), dict):
            flag = "（有预约）"
        print("%-8s %-10s %s%s" % (seat.get("id"), seat_name(seat)[:8], status, flag))

    if ids_only:
        print("\nFALLBACK_SEAT_IDS=%s" % ",".join(str(s.get("id")) for s in seats))


def dump(name, data):
    folder = ROOT / "debug"
    folder.mkdir(exist_ok=True)
    path = folder / ("%s.json" % name)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n[debug] 原始返回已存到 %s" % path)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ApiError as exc:
        print("\n[接口错误] %s（code=%s）" % (exc, exc.code))
        sys.exit(1)
