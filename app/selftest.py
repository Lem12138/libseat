#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""离线自测：不连图书馆服务器，用假接口验证「到点崩溃」时的重试逻辑。

跑法：python selftest.py

覆盖的场景：
  1. 开局连续 502，第 4 次恢复 → 应该继续重试并最终订上
  2. 主座位被抢走 → 自动切到备选座位
  3. 系统提示「还没开放」→ 继续等，不放弃、不换座位
  4. 账号被限制（黑名单）→ 立刻停手，不无脑重试
  5. 提交超时但服务端其实成功了 → 校验到预约，不重复下单
  6. 所有候选都被抢光 → 窗口内持续失败，不误报成功
  7. 网关 502 但后端已落单 → 查到预约，绝不重复下单
  8. 一直「未开放」→ 整体退避，不能把候选座位连发打穿
  9. 21:00~21:20 之间进程重启 → 立刻续抢，而不是白等一天
"""

import sys
from datetime import datetime, timedelta, timezone

import requests

import book
from seatbot.api import ApiError

TZ = timezone(timedelta(hours=8))
START = datetime(2026, 11, 24, 13, 30, tzinfo=TZ)
END = datetime(2026, 11, 24, 22, 0, tzinfo=TZ)

# 自测绝不能往生产日志里写，也别真的等待
book.LOG_TO_FILE = False
book.VERIFY_RETRY_DELAY = 0.0
book.MIN_REQUEST_GAP = 0.0
_LOGS = []
book.log = _LOGS.append


class FakeConfig(object):
    def __init__(self, **kwargs):
        self.dry_run = False
        self.retries = 6
        self.retry_interval = 0.0
        self.manual_alert_after = 0
        self.book_window_seconds = 20
        for key, value in kwargs.items():
            setattr(self, key, value)


class FakeClient(object):
    """按脚本依次抛出/返回结果的假客户端。"""

    def __init__(self, script, already_booked=None):
        self.script = list(script)
        self.calls = []
        self.already_booked = already_booked or set()
        self._booked = set(already_booked or set())

    def create_application(self, seat_id, start_dt, end_dt):
        self.calls.append(seat_id)
        action = self.script.pop(0) if self.script else ("error", "已被预约")
        kind, value = action
        if kind == "raise":
            raise value
        if kind == "raise_but_book":
            # 模拟「网关返回 502，但后端其实已经落单」
            self._booked.add(seat_id)
            raise value
        if kind == "request_error":
            # 模拟「请求发出去了但没收到响应」：服务端其实成功了
            self._booked.add(seat_id)
            raise requests.ConnectionError(value)
        if kind == "timeout":
            # 模拟「超时但服务端没建单」：纯结果未知，可安全换座位
            raise requests.ConnectionError(value)
        if kind == "ok":
            self._booked.add(seat_id)
            return {"id": 1, "seatId": seat_id}
        if kind == "error":
            raise ApiError(value)
        raise AssertionError("未知动作 %r" % (action,))

    def active_reservations(self):
        if not self._booked:
            return []
        return [{"seatId": seat, "startTime": START.strftime("%Y-%m-%d %H:%M:%S")}
                for seat in self._booked]

    def current_reservation(self):
        return self.active_reservations()


def run_case(name, script, candidates, expect_ok, expect_seat=None,
             already_booked=None, window=20, backoff=0.0, max_calls=None,
             expect_calls=None):
    cfg = FakeConfig()
    client = FakeClient(script, already_booked)
    deadline = datetime.now(TZ).timestamp() + window
    original = book.backoff_delay
    book.backoff_delay = lambda round_index, elapsed: backoff  # 测试里不真的等
    try:
        ok, message, seat = book.do_submit(
            cfg, client, candidates, START, END, deadline, 0.0, alert=lambda m: None)
    finally:
        book.backoff_delay = original

    passed = ok == expect_ok and (expect_seat is None or seat == expect_seat)
    if max_calls is not None and len(client.calls) > max_calls:
        passed = False
    if expect_calls is not None and client.calls != expect_calls:
        passed = False
    print("%s %-34s ok=%s seat=%s 调用%s  %s" % (
        "[PASS]" if passed else "[FAIL]", name, ok, seat, client.calls, message))
    return passed


def check_find_existing():
    """启动时只查一次「我的预约」，能在候选里认出已经订上的座位。"""
    client = FakeClient([], already_booked={4001})
    got = book.find_existing(client, [(3421, "主座位"), (4001, "备选1")], START)
    ok = got == (4001, "备选1")
    print("%s %-34s %s" % ("[PASS]" if ok else "[FAIL]", "启动时识别已有预约", got))
    return ok


def check_trigger():
    """崩溃恢复：21:00~21:20 之间重启应立刻续抢，而不是等明天。"""
    day = datetime(2026, 11, 24, tzinfo=TZ)
    cases = [
        ("20:55 正常等待", day.replace(hour=20, minute=55), False),
        ("21:05 窗口内恢复", day.replace(hour=21, minute=5), True),
        ("21:19 窗口末尾恢复", day.replace(hour=21, minute=19), True),
        ("21:25 窗口已过", day.replace(hour=21, minute=25), False),
    ]
    passed = True
    for name, now, expect_recovery in cases:
        trigger, recovery = book.due_trigger(now, "21:00", 1200)
        want = day.replace(hour=21, minute=0) if (expect_recovery or now.hour < 21) else (
            day + timedelta(days=1)).replace(hour=21, minute=0)
        ok = recovery == expect_recovery and trigger == want
        passed = passed and ok
        print("%s %-34s trigger=%s recovery=%s" % (
            "[PASS]" if ok else "[FAIL]", name,
            trigger.strftime("%m-%d %H:%M"), recovery))
    return passed


def check_resolution():
    """座位名字解析：不联网，纯匹配逻辑。"""
    from seatbot import resolve

    rooms = [
        {"id": 11, "name": "法学楼二楼阅览室", "parentNamePath": "法学楼 2层"},
        {"id": 12, "name": "中图一楼阅览室", "parentNamePath": "中心馆 1层"},
        {"id": 13, "name": "鼎新三楼阅览室", "parentNamePath": "鼎新馆 3层"},
    ]
    hits = resolve.match_rooms(rooms, "法学楼")
    ok1 = len(hits) == 1 and hits[0]["id"] == 11
    print("%s %-34s 命中 %s" % ("[PASS]" if ok1 else "[FAIL]", "按名字找阅览室", [h["id"] for h in hits]))

    rooms2 = [r for r in rooms if r["id"] in (11, 12)]
    hits2 = resolve.match_rooms(rooms2, "中图")
    ok1b = len(hits2) == 1 and hits2[0]["id"] == 12
    print("%s %-34s 命中 %s" % ("[PASS]" if ok1b else "[FAIL]", "按名字找阅览室（中图）", [h["id"] for h in hits2]))

    seats = [{"id": 900 + n, "name": "%02d" % n} for n in range(1, 41)]
    for name in ("03", "3", "3号"):
        seat = resolve.find_seat(seats, name)
        ok = seat is not None and seat["id"] == 903
        print("%s %-34s %s" % ("[PASS]" if ok else "[FAIL]", "座位号 %s" % name,
                               seat["id"] if seat else None))

    picked = resolve.seats_in_range(seats, 30, None, 3)
    numbers = [resolve.seat_number(s["name"]) for s in picked]
    ok2 = numbers == [30, 31, 32]
    print("%s %-34s %s" % ("[PASS]" if ok2 else "[FAIL]", "中图30往后取3个", numbers))

    picked2 = resolve.seats_in_range(seats, 30, 33, 10)
    numbers2 = [resolve.seat_number(s["name"]) for s in picked2]
    ok3 = numbers2 == [30, 31, 32, 33]
    print("%s %-34s %s" % ("[PASS]" if ok3 else "[FAIL]", "30~33 区间", numbers2))

    return ok1 and ok1b and ok2 and ok3


def check_token_import():
    """Authorization 头解析：造一个和真机一样的头，走一遍解析。"""
    import base64
    from urllib.parse import quote

    import import_token
    from seatbot.api import build_auth_header

    info = {"tenantId": "1", "id": 24545, "token": "abc-123_xyz"}
    header = build_auth_header(info)
    parsed = import_token.parse_header("Authorization: " + header)
    ok = parsed["id"] == 24545 and parsed["tenantId"] == "1" and parsed["token"] == "abc-123_xyz"
    print("%s %-34s %s" % ("[PASS]" if ok else "[FAIL]", "Authorization 头解析", parsed))
    return ok


def check_resolver():
    """Resolver 端到端：假接口 → 解析出主座位和备选，并写缓存。"""
    import tempfile
    from pathlib import Path

    from seatbot.resolve import Resolver

    rooms = [
        {"id": 11, "name": "法学楼二楼阅览室", "parentNamePath": "法学楼 2层"},
        {"id": 12, "name": "中图一楼阅览室", "parentNamePath": "中心馆 1层"},
    ]
    seat_map = {
        # 故意混入同名的书架/墙，验证 resolver 只认 type=SEAT（上次订到书架就是这个坑）
        11: [{"id": 2998, "name": "03", "type": "BOOKSHELF"},
             {"id": 2999, "name": "10", "type": "WALL"}]
            + [{"id": 3000 + n, "name": "%02d" % n, "type": "SEAT"} for n in range(1, 21)],
        12: [{"id": 4000 + n, "name": "%02d" % n, "type": "SEAT"} for n in range(1, 41)],
    }

    class FakeClient(object):
        def reading_rooms(self, limit=200, offset=0, parent_id_path=None):
            return {"list": rooms}

        def reading_room_seats(self, room_id, start_dt, end_dt):
            return seat_map[int(room_id)]

    class FakeCfg(object):
        room_name = "法学楼"
        seat_name = "03"
        fallback_room_name = "中图一楼"
        fallback_seat_min = 30
        fallback_seat_max = None
        fallback_limit = 3
        seat_id = 0
        fallback_seat_ids = []

        def __init__(self, path):
            self.seat_cache_file = Path(path)

        def candidates(self):
            return []

    tmpdir = tempfile.mkdtemp()
    cache = tmpdir + "/seat_cache.json"
    cfg = FakeCfg(cache)
    resolver = Resolver(cfg, FakeClient(), log=lambda m: None)
    got = resolver.resolve(START, END, use_cache=False)
    expected = [(3003, "法图 03号"), (4030, "中图 30号"), (4031, "中图 31号"), (4032, "中图 32号")]
    ok = got == expected
    print("%s %-34s %s" % ("[PASS]" if ok else "[FAIL]", "Resolver 解析主座位+备选", got))

    # 第二次应该走缓存，不再请求接口
    class Boom(object):
        def reading_rooms(self, **kwargs):
            raise AssertionError("不该再请求接口")

        def reading_room_seats(self, *args, **kwargs):
            raise AssertionError("不该再请求接口")

    cached = Resolver(cfg, Boom(), log=lambda m: None).resolve(START, END, use_cache=True)
    ok2 = cached == expected
    print("%s %-34s %s" % ("[PASS]" if ok2 else "[FAIL]", "第二次走缓存", cached))
    return ok and ok2


def check_cleanup():
    """抢到后清理：同一时段多出来的预约要撤掉，且只撤多出来的那个。"""
    class CleanClient(FakeClient):
        def __init__(self):
            FakeClient.__init__(self, [], already_booked={3421, 4001})
            self.cancelled = []

        def active_reservations(self):
            stamp = START.strftime("%Y-%m-%d %H:%M:%S")
            return [{"id": 9001, "seatId": 3421, "startTime": stamp},
                    {"id": 9002, "seatId": 4001, "startTime": stamp}]

        def cancel_application(self, app_id):
            self.cancelled.append(app_id)

    client = CleanClient()
    removed = book.cleanup_extra_reservations(
        client, [(3421, "主座位"), (4001, "备选1")], START, 3421)
    ok = removed == 1 and client.cancelled == [9002]
    print("%s %-34s 撤销%s" % ("[PASS]" if ok else "[FAIL]", "清理多余预约", client.cancelled))
    return ok


def main():
    results = []

    # 1. 连续 502 后恢复（模拟到点崩溃，几分钟后才好）
    gateway = ApiError("服务端 502（网关或后端故障，稍后重试）", code=502)
    results.append(run_case(
        "开局 502 四次后恢复",
        [("raise", gateway)] * 4 + [("ok", None)],
        [(3421, "主座位")], True, 3421))

    # 2. 主座位被别人抢走，切备选
    results.append(run_case(
        "主座位被抢 → 切备选",
        [("error", "该座位已被预约"), ("ok", None)],
        [(3421, "主座位"), (4001, "备选1")], True, 4001))

    # 3. 还没开放
    results.append(run_case(
        "提示未开放 → 继续等",
        [("error", "不在可预约时间范围内")] * 3 + [("ok", None)],
        [(3421, "主座位")], True, 3421))

    # 3b. 服务器换了说法（11-26 实际返回），也要认成「还没开放」，而不是「结果未知」
    results.append(run_case(
        "口径变了：不在允许范围 → 继续等",
        [("error", "当前时间不在允许的范围内")] * 3 + [("ok", None)],
        [(3421, "主座位")], True, 3421))

    # 4. 黑名单
    results.append(run_case(
        "黑名单 → 立刻停手",
        [("error", "账号在黑名单中，无法预约")],
        [(3421, "主座位")], False, None))

    # 5. 超时但其实成功
    results.append(run_case(
        "提交超时但服务端已成功",
        [("request_error", "Read timed out")],
        [(3421, "主座位")], True, 3421))

    # 6. 所有候选都被抢光，时间窗内一直失败
    results.append(run_case(
        "候选全被抢光",
        [("error", "该座位已被预约")] * 30,
        [(3421, "主座位"), (4001, "备选1")], False, None, window=3))

    # 7. 网关报 502 但后端其实落单了 → 查到预约，绝不再下第二单
    results.append(run_case(
        "502 但其实已订上 → 不重复下单",
        [("raise_but_book", gateway), ("ok", None)],
        [(3421, "主座位"), (4001, "备选1")], True, 3421, max_calls=1))

    # 8. 一直「未开放」时不能把候选座位连发打穿，要整体退避
    results.append(run_case(
        "未开放 → 整体退避不刷屏",
        [("error", "不在可预约时间范围内")] * 200,
        [(3421, "主座位"), (4001, "备选1")], False, None,
        window=2, backoff=0.1, max_calls=40))

    # 9. 连续超时（服务端没建单）→ 换下一个候选，别整场死磕第一个座位
    results.append(run_case(
        "连续超时 → 轮换候选",
        [("timeout", "Read timed out")] * 4 + [("ok", None)],
        [(3421, "主座位"), (4001, "备选1")], True, 3421,
        expect_calls=[3421, 3421, 4001, 4001, 3421]))

    print()
    results.append(check_find_existing())
    results.append(check_cleanup())
    results.append(check_trigger())
    results.append(check_resolution())
    results.append(check_resolver())
    results.append(check_token_import())

    print("\n%d/%d 通过" % (sum(results), len(results)))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
