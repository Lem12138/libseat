#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""每天定时抢座：到点提交次日座位预约，校验结果，微信推送。

常用命令：
    python book.py --now --dry-run    # 演练：真的登录、真的查，但不提交预约
    python book.py --now              # 立刻提交一次（测试用，会真的下单）
    python book.py --once             # 等到下一个放号时间，抢一次就退出
    python book.py --test-push        # 测微信推送
    python book.py                    # 常驻：每天到点抢一次（服务器上跑这个）

时间线：T-12s 预热（刷新 token、建好 TLS 连接）→ T+0 提交 → 失败重试 → 校验 → 推送。

关于「到点就崩」：放号瞬间全校一起刷，图书馆网关经常 502/504 或者干脆超时几十分钟。
所以这里不是「到点打一发就结束」，而是：
  * 在 T+0 ~ T+WINDOW 之间持续重试，退避间隔逐次拉长（最多 10s 一次），
    崩多久就等多久，服务一恢复立刻能打进去；
  * 502/超时这种「结果未知」的失败，先查「我的预约」再决定要不要重发，绝不重复下单；
  * 「还没开放」和「已被抢走」分开处理，前者继续等，后者换备选座位；
  * 崩得太久（默认 2 分钟还没结果）推一条微信提醒你手动兜底，但程序不放弃。
"""

import argparse
import json
import random
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import requests

from seatbot import notify
from seatbot.api import (
    ApiError,
    LibSeat,
    TokenExpired,
    parse_dt,
    server_time_offset,
)
from seatbot.cas import CasLoginError
from seatbot.config import ROOT, load_config
from seatbot.resolve import Resolver

TZ = timezone(timedelta(hours=8))

# 提前多少秒开始预热
PREWARM_SECONDS = 12
# 常驻模式下提前多少秒进入下一轮（留时间实时刷新座位图，别卡在 T-12s）
REFRESH_LEAD_SECONDS = 180
# 两次提交之间至少隔这么久，避免「未开放」时把 11 个候选座位打成连发
MIN_REQUEST_GAP = 0.2
# 提交结果未知时，隔多久再查一次「我的预约」
VERIFY_RETRY_DELAY = 0.5
# 放号前后这几秒，如果系统还提示「未开放」，用 0.2s 的密集重试，
# 覆盖「本机 21:00」和「服务器 21:00」相差几秒的情况
FAST_WAIT_SECONDS = 6
FAST_WAIT_DELAY = 0.2
# 连续几次「结果未知」（超时/502）后换下一个候选座位。
# 之前是整场死磕第一个座位（11-26 打了 9 分钟 1337），别的候选一次没碰。
ROTATE_AFTER_UNKNOWN = 2

# 座位被抢走：换下一个候选，不用等太久
TAKEN_HINTS = ("已被", "被占", "占用", "已预约", "已订", "手慢", "已满", "无空位")
# 还没到放号时间 / 系统没放开：继续等，但拉长间隔
WAIT_HINTS = ("未开放", "不在可预约", "不在允许", "未到", "超出可预约", "暂未", "未开始")
# 系统繁忙 / 网关故障 / 超时：这一轮先停下，整体退避
BUSY_HINTS = ("频繁", "稍后", "繁忙", "请求过多", "限流", "过于频繁")
DOWN_HINTS = ("502", "503", "504", "网关", "超时", "timeout", "timed out",
              "connection", "网络", "服务端", "系统异常")
# 重试也没用，直接停手（账号层面被限制）
FATAL_HINTS = ("黑名单", "违规", "封禁", "禁用", "无权限", "账号异常")

# 自测时关掉，别把测试记录写进生产日志
LOG_TO_FILE = True


def log(message):
    stamp = datetime.now(TZ).strftime("%m-%d %H:%M:%S.%f")[:-3]
    line = "[%s] %s" % (stamp, message)
    print(line, flush=True)
    if not LOG_TO_FILE:
        return
    try:
        folder = ROOT / "logs"
        folder.mkdir(exist_ok=True)
        path = folder / "booking.log"
        # 小服务器磁盘有限，超过 5MB 就滚一份
        if path.exists() and path.stat().st_size > 5 * 1024 * 1024:
            backup = folder / "booking.log.1"
            try:
                if backup.exists():
                    backup.unlink()
                path.rename(backup)
            except OSError:
                pass
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def parse_hm(text):
    hour, _, minute = text.partition(":")
    return int(hour), int(minute or 0)


def next_trigger(now, hhmm):
    """严格返回「现在之后」的下一个放号时刻。"""
    hour, minute = parse_hm(hhmm)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def due_trigger(now, hhmm, window_seconds):
    """返回应该处理的那一轮放号时刻，以及是不是「窗口内重启恢复」。

    正常情况（20:55 启动）返回今天 21:00；
    如果进程在 21:00~21:20 之间重启，返回的仍是今天 21:00 并标记恢复，
    这样不会因为一次崩溃就白等一整天。
    """
    hour, minute = parse_hm(hhmm)
    today = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if today <= now < today + timedelta(seconds=max(1, window_seconds)):
        return today, True
    return next_trigger(now, hhmm), False


def sleep_until(deadline_ts, offset=0.0):
    """睡到指定时间戳（已含服务器时钟补偿），最后 40ms 忙等。"""
    while True:
        remaining = deadline_ts - (time.time() + offset)
        if remaining <= 0:
            return
        if remaining > 1.0:
            time.sleep(min(remaining - 0.5, 5.0))
        elif remaining > 0.04:
            time.sleep(0.02)
        else:
            while time.time() + offset < deadline_ts:
                pass
            return


TOKEN_HELP = (
    "token 已失效，自动重登也走不通（吉大 CAS 现在要「账号密码+微信验证码」，脚本拿不到验证码）。\n"
    "请在电脑浏览器登录 libseat.jlu.edu.cn 后更新 token：\n"
    "  · 日常最省事：双击「更新token.bat」（会自动上传到服务器）\n"
    "  · 或者：python import_token.py\n"
    "更新后执行 systemctl --user restart seatbot 即可恢复。"
)


def load_client(cfg):
    cfg.require_login()
    try:
        return LibSeat.load(cfg)
    except CasLoginError as exc:
        raise TokenExpired("%s\n（登录失败：%s）" % (TOKEN_HELP, exc))


def relogin(cfg, old_client=None):
    """token 过期时自动重登。CAS 现在可能要求微信验证码，登不上就给出可执行的提示。"""
    log("token 失效，尝试重新走统一身份认证登录…")
    try:
        client = LibSeat.login(cfg)
    except CasLoginError as exc:
        raise TokenExpired("%s\n（登录失败：%s）" % (TOKEN_HELP, exc))
    client.save(cfg.token_file)
    return client


def find_record(records, seat_id, start_dt):
    """在生效预约里找我们那一单。字段名不统一，所以宽松匹配。"""
    stack = [records]
    seen = 0
    while stack and seen < 2000:
        item = stack.pop()
        seen += 1
        if isinstance(item, list):
            stack.extend(item)
            continue
        if not isinstance(item, dict):
            continue
        stack.extend(item.values())

        seat = item.get("seatId") or item.get("resourceId")
        if seat is None:
            # 线上格式：座位信息在 resource 里，resource.id 才是 seatId
            for key in ("seat", "resource"):
                value = item.get(key)
                if isinstance(value, dict) and value.get("id") is not None:
                    seat = value.get("id")
                    break
        start = item.get("startTime") or item.get("time") or item.get("beginTime")
        if seat is None or not start:
            continue
        try:
            if int(seat) != int(seat_id):
                continue
        except (TypeError, ValueError):
            continue
        start_dt_record = parse_dt(str(start)) or _parse_cn(str(start))
        if start_dt_record and start_dt_record.tzinfo is None:
            start_dt_record = start_dt_record.replace(tzinfo=TZ)
        if start_dt_record and abs((start_dt_record - start_dt).total_seconds()) <= 120:
            return item
    return None


def _parse_cn(text):
    """接口里时间可能是「2026年11月24日 13:30-22:00」这种。"""
    import re

    match = re.search(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})\D+(\d{1,2}):(\d{2})", text)
    if not match:
        return None
    year, month, day, hour, minute = (int(x) for x in match.groups())
    return datetime(year, month, day, hour, minute, tzinfo=TZ)


def fetch_active(client):
    """新版/旧版接口都试一遍，哪个通用哪个。"""
    errors = []
    for getter in (client.active_reservations, client.current_reservation):
        try:
            return getter()
        except TokenExpired:
            raise
        except ApiError as exc:
            errors.append(str(exc))
    raise ApiError("查询生效预约失败：%s" % "；".join(errors))


def find_existing(client, candidates, start_dt):
    """一次拉取「我的预约」，看看候选座位里有没有已经订上的。"""
    records = fetch_active(client)
    for seat_id, label in candidates:
        if find_record(records, seat_id, start_dt):
            return seat_id, label
    return None


def verify(client, seat_id, start_dt):
    """查生效预约，确认是否真的订上了。返回记录或 None。"""
    try:
        records = fetch_active(client)
    except TokenExpired:
        raise
    except ApiError as exc:
        log("校验失败（接口报错）：%s" % exc)
        return None
    record = find_record(records, seat_id, start_dt)
    if record:
        log("校验通过：预约已在「我的预约」里")
    return record


def verify_confirmed(client, seat_id, start_dt, tries=2, delay=None):
    """提交结果未知时，多查几次「我的预约」，避免把已经成功的单当成失败重下。"""
    delay = VERIFY_RETRY_DELAY if delay is None else delay
    for index in range(max(1, tries)):
        try:
            if verify(client, seat_id, start_dt):
                return True
        except TokenExpired:
            raise
        except requests.RequestException as exc:
            log("校验时网络异常：%s" % exc)
        if index < tries - 1:
            time.sleep(delay)
    return False


def cleanup_extra_reservations(client, candidates, start_dt, keep_seat):
    """订上之后清点：同一时段如果名下不止一单，保留 keep_seat，其余撤掉。

    崩溃期连续换座、或「结果未知」的单子延后生效，都可能让服务端受理不止一单。
    一个人占两个座不去签到就是两次违约，所以抢到后立刻按「我的预约」里的
    申请 id 把多出来的 DELETE 掉。
    """
    try:
        records = fetch_active(client)
    except TokenExpired:
        raise
    except (ApiError, requests.RequestException) as exc:
        log("清理多余预约：查询失败：%s" % exc)
        return 0

    extras = []
    for seat_id, label in candidates:
        if seat_id == keep_seat:
            continue
        record = find_record(records, seat_id, start_dt)
        if not record:
            continue
        app_id = (record.get("id") or record.get("applicationId")
                  or record.get("reservationId"))
        if app_id is None or str(app_id) == str(seat_id):
            log("发现多余预约 seatId=%s（%s），但记录里没有可用的申请 id，跳过" % (seat_id, label))
            continue
        extras.append((app_id, seat_id, label))

    removed = 0
    for app_id, seat_id, label in extras:
        try:
            client.cancel_application(app_id)
            removed += 1
            log("已撤销多余预约：%s（seatId=%s，申请 id=%s）" % (label, seat_id, app_id))
        except (ApiError, requests.RequestException) as exc:
            log("撤销多余预约失败：seatId=%s（申请 id=%s）：%s" % (seat_id, app_id, exc))
    return removed


def classify(error):
    """提交失败的类型。

    retry   座位被抢走 → 换下一个候选
    wait    系统还没放开 → 整体等一会儿再探
    busy    被限流/系统繁忙 → 整体退避
    unknown 网关 5xx/超时 → 结果未知，先查「我的预约」
    fatal   账号被限制 → 立刻停手
    """
    text = str(error)
    if any(hint in text for hint in FATAL_HINTS):
        return "fatal"
    if any(hint in text for hint in WAIT_HINTS):
        return "wait"
    # 网关错误优先于「稍后重试」这种模糊措辞：502 的结果是未知的，必须去核对
    if any(hint in text for hint in DOWN_HINTS):
        return "unknown"
    if any(hint in text for hint in BUSY_HINTS):
        return "busy"
    if any(hint in text for hint in TAKEN_HINTS):
        return "retry"
    # 没见过的报错按「结果未知」处理，宁可多查一次预约，也不重复下单
    return "unknown"


def try_seat(cfg, client, seat_id, start_dt, end_dt):
    """对单个座位提交一次。

    返回 (状态, 说明)，状态取值：
      won     抢到了
      retry   座位被抢走，换下一个候选
      wait    系统还没放开这个时段，整体等一会儿
      busy    限流/繁忙，整体退避
      unknown 结果未知（网关/超时），调用方先核对再决定
      fatal   账号层面被限制，别再打了
      relogin token 过期
    """
    log("提交：seatId=%s %s ~ %s" % (seat_id, start_dt.strftime("%m-%d %H:%M"),
                                     end_dt.strftime("%H:%M")))
    if cfg.dry_run:
        log("[dry-run] 不真的提交，跳过")
        return "dry", "演练完成（未提交）"

    try:
        result = client.create_application(seat_id, start_dt, end_dt)
        log("提交返回：%s" % json.dumps(result, ensure_ascii=False)[:300])
        if verify_confirmed(client, seat_id, start_dt):
            return "won", "预约成功"
        if result:
            # 接口明确返回了受理结果，只是预约列表还没刷新。
            # 这时绝不能再换座位重下，否则可能一个人占两个座。
            log("接口已受理，但「我的预约」暂时没查到；按成功处理，不再重复提交")
            return "won", "接口已受理（预约列表暂未刷新）"
        log("接口返回空内容，无法确认是否成功")
        return "unknown", "提交返回为空，结果未知"
    except TokenExpired:
        return "relogin", "token 失效"
    except requests.RequestException as exc:
        # 结果未知：不在这里核对。崩溃期核对也是白等 2 秒，
        # 交给 do_submit 在下一轮开头统一核对一次，省下的时间多发一枪。
        log("网络异常：%s（结果未知，下一轮先核对）" % exc)
        return "unknown", "网络异常，结果未知：%s" % exc
    except ApiError as exc:
        level = classify(exc)
        log("接口报错：%s（%s）" % (exc, level))
        return level, str(exc)


def backoff_delay(round_index, elapsed):
    """越来越慢的重试节奏：前面密集试探，后面 5~10 秒一次，崩多久等多久。"""
    schedule = [0.3, 0.5, 0.8, 1.2, 1.8, 2.5, 3.5]
    if round_index < len(schedule):
        base = schedule[round_index]
    else:
        base = min(10.0, 3.5 + (round_index - len(schedule)) * 0.5)
    # 抖动一点点，别和全校其他人踩同一个毫秒
    return max(0.15, base * (0.85 + random.random() * 0.3))


def attempt_budget(cfg):
    """兜底闸门：正常节奏下时间窗内根本用不到这么多，只防退避逻辑出 bug。"""
    return max(120, int(cfg.book_window_seconds) * 3)


def do_submit(cfg, client, candidates, start_dt, end_dt, deadline_ts, offset,
              alert=None):
    """在时间窗内持续尝试所有候选座位，直到订上或超时。

    「到点崩」是常态，所以这里的关键不是打得多快，而是：
      * 窗口内一直在（崩 20 分钟也等），退避逐步拉长；
      * 被抢走 → 立刻换下一个候选；没开放 → 整轮停下退避；
      * 超时/502 结果未知时，下一轮先查「我的预约」；连续两次仍未知就换座位；
      * 「尝试次数」只当防失控闸门，不会在 20 分钟窗口里提前耗尽。
    """
    alert = alert or (lambda message: None)
    last_error = "没有可用的候选座位"
    round_index = 0
    attempts = 0
    max_attempts = attempt_budget(cfg)
    started = time.time() + offset
    started_wall = time.time()
    waited_for_open = False
    pending_verify = None
    last_request_ts = 0.0
    # 候选轮转：连续 ROTATE_AFTER_UNKNOWN 次「结果未知」就把起点挪到下一个候选
    cursor = 0
    unknown_streak = 0

    def remaining():
        return deadline_ts - (time.time() + offset)

    def pace():
        """座位与座位之间留一点间隔，避免「未开放」时瞬间打出一串请求。"""
        nonlocal last_request_ts
        wait = MIN_REQUEST_GAP - (time.time() - last_request_ts)
        if wait > 0:
            time.sleep(wait)
        last_request_ts = time.time()

    while remaining() > 0:
        round_index += 1

        for step in range(len(candidates)):
            seat_id, label = candidates[(cursor + step) % len(candidates)]
            if remaining() <= 0:
                break
            if attempts >= max_attempts:
                log("已提交 %d 次，达到防失控上限，停止重试" % attempts)
                return False, last_error, None

            # 上一轮结果未知（网关 5xx/超时）：先核对，确认没订上再重发
            if pending_verify is not None:
                p_seat, p_label = pending_verify
                pending_verify = None
                try:
                    if verify_confirmed(client, p_seat, start_dt, tries=1):
                        return True, "%s（%s）结果未知但预约已生效" % (p_label, p_seat), p_seat
                except TokenExpired:
                    client = relogin(cfg)
                except requests.RequestException as exc:
                    log("核对上一单时网络仍异常：%s" % exc)
                if remaining() <= 0:
                    break

            pace()
            attempts += 1
            status, message = try_seat(cfg, client, seat_id, start_dt, end_dt)
            last_error = message or last_error

            if status == "won":
                return True, "%s（%s）%s" % (label, seat_id, message), seat_id

            if status == "dry":
                return True, message, seat_id

            if status == "relogin":
                client = relogin(cfg)
                # 重登前那次提交可能其实已经成功，先核对再继续，避免重复下单
                try:
                    if verify_confirmed(client, seat_id, start_dt, tries=1):
                        return True, "%s（%s）重登后确认预约已生效" % (label, seat_id), seat_id
                except (TokenExpired, requests.RequestException) as exc:
                    log("重登后核对失败：%s" % exc)
                continue

            if status == "fatal":
                # 账号被限制，继续打只会更糟
                return False, message, None

            if status == "wait":
                waited_for_open = True
                unknown_streak = 0
                break

            if status in ("busy", "unknown"):
                if status == "unknown":
                    pending_verify = (seat_id, label)
                    unknown_streak += 1
                    if unknown_streak >= ROTATE_AFTER_UNKNOWN:
                        unknown_streak = 0
                        if len(candidates) > 1:
                            cursor = (cursor + 1) % len(candidates)
                            next_seat, next_label = candidates[cursor]
                            log("连续 %d 次结果未知，换下一个候选：%s（%s）" % (
                                ROTATE_AFTER_UNKNOWN, next_seat, next_label))
                else:
                    unknown_streak = 0
                break

            # retry：这个座位被抢走了，立刻换下一个候选，不在这里等
            unknown_streak = 0

        if waited_for_open and round_index == 3:
            log("系统看起来还没放开这个时段，继续等（不放弃）")

        # 一轮结束，整体退避；但放号前后几秒「未开放」时用密集重试，
        # 覆盖本机 21:00 与服务器 21:00 相差几秒的情况
        if waited_for_open and (time.time() - started_wall) < FAST_WAIT_SECONDS:
            delay = FAST_WAIT_DELAY
        else:
            delay = backoff_delay(round_index, (time.time() + offset) - started)
        delay = min(delay, max(0.0, remaining()))
        if delay > 0:
            time.sleep(delay)

    # 窗口耗尽前最后核对一次：可能某一单其实已经生效，只是回执丢了。
    # 不核对就报失败，容易把「其实已订上」误判成失败。
    try:
        existing = find_existing(client, candidates, start_dt)
    except TokenExpired:
        log("窗口结束前核对预约：token 已失效，无法确认，按失败处理")
    except (ApiError, requests.RequestException) as exc:
        log("窗口结束前核对预约失败：%s" % exc)
    else:
        if existing is not None:
            seat_id, label = existing
            return True, "%s（%s）窗口结束前核对，预约已生效" % (label, seat_id), seat_id

    return False, last_error, None


def resolve_candidates(cfg, client, start_dt, end_dt, use_cache=True):
    """把配置里的名字解析成 seatId；解析不出来就退回 .env 里写死的 id。"""
    resolver = Resolver(cfg, client, log=log)
    try:
        return resolver.resolve(start_dt, end_dt, use_cache=use_cache)
    except TokenExpired:
        raise
    except ApiError as exc:
        log("[座位] 解析失败：%s（改用写死的 SEAT_ID）" % exc)
        return cfg.candidates()


def schedule_checkin_reminder(cfg, start_dt, seat_id):
    """订上之后，在开始前 20 分钟推一条「该去签到了」。

    订到座位不去 = 违约，违约攒够会停预约权限，所以这个提醒比抢座本身还重要。
    """
    if not (cfg.server_chan_key or cfg.pushplus_token):
        return
    remind_at = start_dt - timedelta(minutes=20)
    delay = (remind_at - datetime.now(TZ)).total_seconds()
    if delay <= 0 or delay > 86400:
        return

    def fire():
        notify.send(
            cfg,
            "【该去图书馆了】%s %s" % (start_dt.strftime("%m-%d"), start_dt.strftime("%H:%M")),
            "座位 %s，%s 开始。\n到馆后记得在「我的预约」里签到，"
            "超过开始后 15 分钟没签到会被自动取消并记违约。" % (
                seat_id, start_dt.strftime("%H:%M")),
            log=log,
        )

    timer = threading.Timer(delay, fire)
    timer.daemon = True
    timer.start()
    log("已设定签到提醒：%s" % remind_at.strftime("%m-%d %H:%M"))


def run_once(cfg, trigger=None, manual=False, recovery=False):
    """跑一轮：算日期 → 解析座位 → 查是否已有 → 等到点 → 候选轮询 → 推送。

    trigger/manual/recovery 一般由 main() 算好传进来：
      * 正常情况是下一个 21:00；
      * 如果进程在 21:00~21:20 之间重启，recovery=True，立即接着抢；
      * manual=True（--now）则立刻提交，窗口缩短到 60 秒。
    """
    cfg.require_login()
    cfg.require_seat()

    client = load_client(cfg)

    session = requests.Session()
    offset = server_time_offset(session, cfg.base_url)
    if abs(offset) > 2:
        log("本机与服务器时钟差 %.1f 秒（提交时会自动补偿）" % offset)
    else:
        log("本机与服务器时钟差 %.2f 秒" % offset)

    now = datetime.now(TZ)
    window = 60 if manual else cfg.book_window_seconds
    if manual:
        trigger = now
        recovery = False
    elif trigger is None:
        trigger, recovery = due_trigger(now, cfg.book_at, window)

    trigger_ts = trigger.timestamp()
    deadline_ts = trigger_ts + window
    # trigger/deadline 是「服务器时间轴」上的目标点；本机时钟差由 offset 补偿
    if now.timestamp() + offset >= deadline_ts:
        log("这一轮放号窗口已经结束（%s），等下一次" % trigger.strftime("%m-%d %H:%M:%S"))
        return False

    reserve_date = trigger.date() + timedelta(days=1) if cfg.book_for_next_day else trigger.date()
    start_dt = datetime.combine(reserve_date, datetime.strptime(cfg.start_time, "%H:%M").time(), TZ)
    end_dt = datetime.combine(reserve_date, datetime.strptime(cfg.end_time, "%H:%M").time(), TZ)

    log("放号时间 %s，目标日期 %s，%s ~ %s" % (
        trigger.strftime("%m-%d %H:%M:%S"), reserve_date,
        start_dt.strftime("%H:%M"), end_dt.strftime("%H:%M")))
    if recovery:
        left = max(0, int(deadline_ts - (now.timestamp() + offset)))
        log("检测到本轮放号还在窗口内（之前可能崩过），立即续抢，剩余 %d 秒" % left)

    # 解析座位：用「今天」的时段去查（座位 id 与日期无关，明天没放号时查不到座位）
    today = datetime.now(TZ)
    query_start = datetime.combine(today.date(), datetime.strptime(cfg.start_time, "%H:%M").time(), TZ)
    query_end = datetime.combine(today.date(), datetime.strptime(cfg.end_time, "%H:%M").time(), TZ)
    # 每天都按实时座位图重新解析一遍（type=SEAT 过滤），避免旧缓存把书架/墙当成座位
    candidates = resolve_candidates(cfg, client, query_start, query_end, use_cache=False)
    if not candidates:
        raise ApiError("没能确定要订哪个座位：名字没匹配上，也没有写死的 SEAT_ID")
    log("候选座位：%s" % "、".join("%s(%s)" % (sid, label) for sid, label in candidates))

    # 防重复下单：进程重启、或者上一轮其实已经成功，就别再打了。
    # 只查一次「我的预约」，比逐个座位查快得多（窗口内重启时尤其重要）。
    existing = None
    try:
        existing = find_existing(client, candidates, start_dt)
    except TokenExpired:
        client = relogin(cfg)
        try:
            existing = find_existing(client, candidates, start_dt)
        except (ApiError, requests.RequestException) as exc:
            log("启动时查已有预约失败（继续尝试抢座）：%s" % exc)
    except (ApiError, requests.RequestException) as exc:
        log("启动时查已有预约失败（继续尝试抢座）：%s" % exc)

    if existing is not None:
        seat_id, label = existing
        log("已经订上了（seatId=%s），今天不用再抢" % seat_id)
        notify.send(cfg, "【已订】%s %s" % (reserve_date.strftime("%m-%d"), cfg.start_time),
                    "座位 %s（%s），%s ~ %s\n（检测到已有预约，本轮跳过）" % (
                        seat_id, label, start_dt.strftime("%H:%M"), end_dt.strftime("%H:%M")),
                    log=log)
        if not cfg.dry_run:
            # 进程如果在订上之后重启过，这里要把签到提醒补回来
            schedule_checkin_reminder(cfg, start_dt, seat_id)
        return True

    # 下面统一用「服务器时间轴」判断，避免本机快/慢几秒导致跳过预热
    now_ts = time.time() + offset
    if not manual and now_ts < trigger_ts - PREWARM_SECONDS:
        log("距离放号还有 %d 秒，先等着；%d 秒前开始预热" % (
            max(0, int(trigger_ts - now_ts)), PREWARM_SECONDS))
        sleep_until(trigger_ts - PREWARM_SECONDS, offset)

    if not manual and time.time() + offset < trigger_ts:
        # 预热：重新读一次 token.json（用户可能刚更新），并握好 TLS
        log("预热：重新读取本地 token 并检查登录态…")
        try:
            client = load_client(cfg)
        except TokenExpired:
            raise
        except Exception as exc:  # noqa: BLE001
            log("重新读取 token 失败（继续用当前连接）：%s" % exc)
            try:
                client.detail()
            except TokenExpired:
                client = relogin(cfg)
            except Exception as exc2:  # noqa: BLE001
                log("预热时接口异常（忽略）：%s" % exc2)

        # 距离上次对时可能已经过了十几个小时，提交前再校一次时钟
        offset = server_time_offset(session, cfg.base_url)
        # 服务器 Date 头可能比本机慢几秒（也可能是网关时钟差），
        # 两种时钟都覆盖：从「本机 21:00」和「服务器 21:00」中较早的那个开始，
        # 先用密集重试探「未开放」，等真正放开时立刻打进去。
        early_ms = cfg.submit_early_ms
        if abs(offset) > 0.5:
            early_ms = max(early_ms, int(abs(offset) * 1000) + 300)
        early_ms = min(early_ms, (PREWARM_SECONDS - 1) * 1000)
        log("预热完成（时钟差 %.2f 秒），提前 %d ms 进入密集重试…" % (offset, early_ms))
        sleep_until(trigger_ts - early_ms / 1000.0, offset)

    # 只提醒一次，别刷屏
    alerted = {"manual": False}

    def alert(message):
        if alerted["manual"]:
            return
        alerted["manual"] = True
        notify.send(cfg, "【订座提醒】%s" % reserve_date.strftime("%m-%d"),
                    message, log=log)

    left = max(0, int(deadline_ts - (time.time() + offset)))
    log("开始抢座，时间窗到本机 %s（服务器时间轴剩余 %d 分 %d 秒）" % (
        datetime.fromtimestamp(deadline_ts - offset, TZ).strftime("%H:%M:%S"),
        left // 60, left % 60))

    timer = None
    if cfg.manual_alert_after > 0 and not cfg.dry_run:
        timer = threading.Timer(
            cfg.manual_alert_after,
            lambda: alert("已经试了 %d 分钟还没结果，系统可能崩了。程序继续重试，"
                          "你也可以打开手机上的预约小程序手动试一下。" % max(1, cfg.manual_alert_after // 60)),
        )
        timer.daemon = True
        timer.start()

    try:
        ok, message, won_seat = do_submit(cfg, client, candidates, start_dt, end_dt,
                                          deadline_ts, offset, alert=alert)
    finally:
        if timer is not None:
            timer.cancel()

    # 兜底：崩溃期换座可能让不止一单生效，留优先级最高的，其余立刻撤掉
    if ok and won_seat and not cfg.dry_run:
        try:
            cleanup_extra_reservations(client, candidates, start_dt, won_seat)
        except TokenExpired:
            try:
                client = relogin(cfg)
                cleanup_extra_reservations(client, candidates, start_dt, won_seat)
            except Exception as exc:  # noqa: BLE001
                log("清理多余预约失败（不影响本次抢座）：%s" % exc)
        except (ApiError, requests.RequestException) as exc:
            log("清理多余预约失败（不影响本次抢座）：%s" % exc)

    if cfg.dry_run:
        title = "演练结果"
    else:
        title = "订座成功" if ok else "订座失败"
    detail_lines = [
        "日期：%s" % reserve_date,
        "时段：%s ~ %s" % (start_dt.strftime("%H:%M"), end_dt.strftime("%H:%M")),
    ]
    if ok and won_seat:
        label = next((lab for sid, lab in candidates if sid == won_seat), "")
        detail_lines.append("座位：%s（%s）" % (won_seat, label))
    else:
        detail_lines.append("候选：%s" % "、".join(str(s) for s, _ in candidates))
    detail_lines.append("结果：%s" % message)
    if ok and not cfg.dry_run:
        detail_lines.append("记得开始后 15 分钟内到馆签到，爽约会记违约。")
    if cfg.dry_run:
        log("演练完成，不发送推送：%s" % message)
    else:
        notify.send(cfg, "【%s】%s %s" % (title, reserve_date.strftime("%m-%d"), cfg.start_time),
                    "\n".join(detail_lines), log=log)
    if ok and won_seat and not cfg.dry_run:
        schedule_checkin_reminder(cfg, start_dt, won_seat)
    log("本轮结束：%s（%s）" % ("成功" if ok else "失败", message))
    return ok


def check_token_health(cfg, notified):
    """后台探一次 token（不触发 CAS 登录），过期时提前提醒。

    否则 token 在白天过期，要等到 21:00 预热才发现，当天就白等了。
    """
    try:
        data = json.loads(cfg.token_file.read_text(encoding="utf-8"))
        info = data.get("info") or {}
        client = LibSeat(requests.Session(), info, cfg.base_url, cfg.timeout, log)
        client.detail()
        log("token 健康检查：正常（保存于 %s）" % data.get("saved_at", "?"))
        return True
    except TokenExpired:
        log("token 健康检查：已失效")
        today = datetime.now(TZ).date()
        if notified.get("token") != today:
            notified["token"] = today
            notify.send(cfg, "【需要更新 token】", TOKEN_HELP, log=log)
        return False
    except Exception as exc:  # noqa: BLE001
        log("token 健康检查失败（网络或接口问题，稍后再试）：%s" % exc)
        return False


def idle_until_next(cfg):
    """睡到下一轮开始前（提前 3 分钟），留时间实时解析座位、查已有预约。"""
    target = next_trigger(datetime.now(TZ), cfg.book_at)
    log("下一轮：%s（%d 秒后；提前 %d 秒进入）" % (
        target.strftime("%m-%d %H:%M:%S"),
        max(0, int((target - datetime.now(TZ)).total_seconds())),
        PREWARM_SECONDS + REFRESH_LEAD_SECONDS))
    last_token_check = time.time()
    notified = {}
    while True:
        now = datetime.now(TZ)
        remaining = ((next_trigger(now, cfg.book_at) - now).total_seconds()
                     - PREWARM_SECONDS - REFRESH_LEAD_SECONDS)
        if remaining <= 0:
            return
        if cfg.token_check_hours > 0 and time.time() - last_token_check >= cfg.token_check_hours * 3600:
            check_token_health(cfg, notified)
            last_token_check = time.time()
        time.sleep(min(remaining, 300))


def main():
    parser = argparse.ArgumentParser(description="吉大图书馆自动订座")
    parser.add_argument("--once", action="store_true", help="只跑一轮（等到下一个放号时间）")
    parser.add_argument("--now", action="store_true", help="立刻提交一次，不等放号时间")
    parser.add_argument("--dry-run", action="store_true", help="只演练，不真的提交预约")
    parser.add_argument("--resolve-only", action="store_true",
                        help="只解析座位（登录 → 查 seatId → 打印），不下单")
    parser.add_argument("--test-push", action="store_true", help="发一条测试推送后退出")
    parser.add_argument("--loop", action="store_true", help="常驻模式（默认）")
    args = parser.parse_args()

    cfg = load_config()
    if args.dry_run:
        cfg.dry_run = True

    if args.test_push:
        ok = notify.send(cfg, "【测试】吉大图书馆订座",
                         "这是一条测试推送。收到就说明抢座结果能正常通知到你。",
                         log=log)
        print("推送成功" if ok else "推送失败：检查 SERVER_CHAN_KEY / PUSHPLUS_TOKEN")
        return 0 if ok else 1

    if args.resolve_only:
        cfg.require_login()
        cfg.require_seat()
        client = load_client(cfg)
        now = datetime.now(TZ)
        start = datetime.combine(now.date(), datetime.strptime(cfg.start_time, "%H:%M").time(), TZ)
        end = datetime.combine(now.date(), datetime.strptime(cfg.end_time, "%H:%M").time(), TZ)
        resolver = Resolver(cfg, client, log=log)
        candidates = resolver.resolve(start, end, use_cache=False)
        if not candidates:
            print("\n没有解析出任何座位，检查 .env 里的 ROOM_NAME / SEAT_NAME / FALLBACK_ROOM_NAME")
            return 1
        print("\n解析结果：")
        for seat_id, label in candidates:
            print("  seatId=%-7s %s" % (seat_id, label))
        print("\n结果已写入 %s，之后每天直接复用。" % cfg.seat_cache_file)
        return 0

    if args.now:
        return 0 if run_once(cfg, manual=True) else 1

    if args.once:
        now = datetime.now(TZ)
        trigger, recovery = due_trigger(now, cfg.book_at, cfg.book_window_seconds)
        return 0 if run_once(cfg, trigger=trigger, recovery=recovery) else 1

    log("常驻模式启动：每天 %s 抢%s %s-%s（每轮开始前重新核对座位图）" % (
        cfg.book_at, "次日" if cfg.book_for_next_day else "当天",
        cfg.start_time, cfg.end_time))

    failures = 0
    while True:
        now = datetime.now(TZ)
        trigger, recovery = due_trigger(now, cfg.book_at, cfg.book_window_seconds)
        try:
            run_once(cfg, trigger=trigger, recovery=recovery)
            failures = 0
        except KeyboardInterrupt:
            log("手动退出")
            return 0
        except TokenExpired as exc:
            # 这种错重试多少次都没用，别在放号窗口里空转、也别反复登录触发风控
            failures += 1
            log("登录态失效：%s" % exc)
            if failures == 1:
                try:
                    notify.send(cfg, "【需要更新 token】", str(exc)[:500], log=log)
                except Exception:  # noqa: BLE001
                    pass
            # 不要空转着反复登录：至少等 60 秒；如果是在 21:00 前失效，
            # 60 秒后正好落在窗口内，用户这时更新 token 还能被接住。
            now = datetime.now(TZ)
            target = next_trigger(now, cfg.book_at)
            wait = max(60.0, (target - now).total_seconds()
                       - PREWARM_SECONDS - REFRESH_LEAD_SECONDS)
            log("登录态不可用，等待 %d 秒后再试（避免反复登录触发风控）" % int(wait))
            time.sleep(wait)
            continue
        except Exception as exc:  # noqa: BLE001
            failures += 1
            log("本轮异常（连续第 %d 次）：%s: %s" % (failures, type(exc).__name__, exc))
            if failures in (1, 5):
                try:
                    notify.send(cfg, "【订座异常】%s" % type(exc).__name__,
                                str(exc)[:500], log=log)
                except Exception:  # noqa: BLE001
                    pass
            if failures < 5:
                # 不要一觉睡过 21:00：离放号越近，重试间隔越短
                now = datetime.now(TZ)
                target = next_trigger(now, cfg.book_at)
                wait = min(30 * failures, max(1.0, (target - now).total_seconds() - 5))
                time.sleep(wait)
                continue
            time.sleep(min(600, 60 * failures))

        idle_until_next(cfg)


if __name__ == "__main__":
    sys.exit(main())
