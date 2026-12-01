# -*- coding: utf-8 -*-
"""把「法学楼二楼阅览室 03」这种人类描述，解析成真实的 seatId。

为什么要这层：
  * seatId 是系统内部编号，跟座位号没有对应关系，只能查一次记下来；
  * 手动查一次、填进 .env 也能用，但换座位/换学期就得再来一遍；
  * 所以这里做成「配置里写名字，程序自己查」，查到的结果缓存到 seat_cache.json，
    每天复用，避免放号前那几分钟还要多打几次接口。

匹配规则（都做了容错，因为接口字段名不一定老一样）：
  * 阅览室：名称或层级路径里包含关键字即可（"法学楼" 能匹配 "法学楼 二楼 法学楼二楼阅览室"）
  * 座位：座位号按数字比较，"03" / "3" / "3号" 视为同一个
  * 备选：按座位号区间取，例如中图一楼 30 号往后
"""

import json
import re
from datetime import datetime, timedelta, timezone

from .api import ApiError, TokenExpired, unwrap

TZ = timezone(timedelta(hours=8))


def norm(text):
    return re.sub(r"\s+", "", str(text or "")).lower()


def seat_number(name):
    digits = re.sub(r"\D", "", str(name or ""))
    return int(digits) if digits else -1


def room_title(room):
    path = room.get("parentNamePath") or room.get("parentPath") or ""
    name = room.get("name") or room.get("roomName") or ""
    return ("%s %s" % (path, name)).strip()


def as_list(body):
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        for key in ("list", "records", "content", "items", "rows"):
            value = body.get(key)
            if isinstance(value, list):
                return value
    return []


def match_rooms(rooms, keyword):
    key = norm(keyword)
    if not key:
        return list(rooms)
    return [room for room in rooms if key in norm(room_title(room))]


def find_seat(seats, name):
    """按座位号找座位。name 可以是 "03"、"3"、"3号"。"""
    target = seat_number(name)
    for seat in seats:
        seat_name = seat.get("name") or seat.get("seatName") or ""
        if norm(seat_name) == norm(name):
            return seat
        if target > 0 and seat_number(seat_name) == target:
            return seat
    return None


def seats_in_range(seats, low=None, high=None, limit=6):
    picked = []
    for seat in seats:
        number = seat_number(seat.get("name") or seat.get("seatName") or "")
        if number < 0:
            continue
        if low is not None and number < low:
            continue
        if high is not None and number > high:
            continue
        picked.append((number, seat))
    picked.sort(key=lambda item: item[0])
    # 同一层可能分好几个区，每个区都从 1 编到 60，名字会重复
    # 这里按座位号去重，取第一次出现的那个（保证候选是 30、31、32… 而不是 30、30、30…）
    unique = []
    seen = set()
    for number, seat in picked:
        if number in seen:
            continue
        seen.add(number)
        unique.append(seat)
        if len(unique) >= limit:
            break
    return unique


def seats_by_labels(seats, labels):
    """按标签原样匹配（区分 "03" 和 "3"）。"""
    picked = []
    for label in labels:
        for seat in seats:
            if str(seat.get("name")).strip() == str(label).strip():
                picked.append(seat)
                break
    return picked


def seats_by_numbers(seats, numbers):
    """按「32、33、40、41、48」这种点名顺序挑座位。

    同一层可能有多个区，每个区都有 32 号，所以每个号取 id 最小的那个，
    保证候选数量 = 你点名的个数，顺序也跟你写的一致。
    """
    ordered = []
    for number in numbers:
        candidates = [seat for seat in seats if seat_number(seat.get("name")) == number]
        if not candidates:
            continue
        candidates.sort(key=lambda seat: int(seat.get("id") or 0))
        ordered.append(candidates[0])
    return ordered


class Resolver(object):
    def __init__(self, cfg, client, log=print):
        self.cfg = cfg
        self.client = client
        self.log = log
        self._rooms = None

    # ---------------- 基础查询 ----------------

    def rooms(self):
        if self._rooms is None:
            self._rooms = as_list(self.client.reading_rooms(limit=500))
            self.log("[座位] 拉到 %d 个阅览室" % len(self._rooms))
        return self._rooms

    def seats_of(self, room_id, start_dt, end_dt):
        """取阅览室的座位。

        注意：这个接口返回的是**整层地图元素**，不只是座位。实测法学院2楼 825 个
        元素里只有 114 个是真座位，其余是 CORRIDOR / WALL / BOOKSHELF / DOOR。
        不按 type 过滤就会订到墙上/书架上（血的教训）。
        """
        seats = as_list(self.client.reading_room_seats(room_id, start_dt, end_dt))
        typed = [s for s in seats if s.get("type")]
        if not typed:
            # 宁可当轮不订，也不能在分不清书架/墙的情况下瞎选
            self.log("[座位] 警告：阅览室 %s 的座位图没有 type 字段，无法区分座位和书架，已跳过"
                     % room_id)
            return []
        real = [s for s in seats if str(s.get("type")).upper() == "SEAT"]
        dropped = len(seats) - len(real)
        if dropped and self.log:
            self.log("[座位] 阅览室 %s：过滤掉 %d 个非座位元素（墙/书架/走廊），剩 %d 个座位"
                     % (room_id, dropped, len(real)))
        return real

    # ---------------- 缓存 ----------------

    def _cache_key(self):
        return "|".join(str(x) for x in (
            self.cfg.room_name,
            getattr(self.cfg, "seat_anchor", ""),
            ",".join(getattr(self.cfg, "seat_labels", None) or []),
            ",".join(str(n) for n in (getattr(self.cfg, "seat_numbers", None) or [])),
            self.cfg.fallback_room_name,
            ",".join(str(n) for n in (getattr(self.cfg, "fallback_seat_numbers", None) or [])),
            self.cfg.fallback_seat_min, self.cfg.fallback_seat_max, self.cfg.fallback_limit,
            self.cfg.seat_id,
        ))

    def _load_cache(self):
        path = self.cfg.seat_cache_file
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if data.get("key") != self._cache_key():
            return None
        pairs = data.get("candidates") or []
        result = [(int(item[0]), str(item[1])) for item in pairs if item]
        if not result:
            return None
        self.log("[座位] 用缓存：%s（%s 解析）" % (
            "、".join("%s" % sid for sid, _ in result), data.get("saved_at", "?")))
        return result

    def _save_cache(self, candidates):
        path = self.cfg.seat_cache_file
        data = {
            "key": self._cache_key(),
            "candidates": [[sid, label] for sid, label in candidates],
            "saved_at": datetime.now(TZ).strftime("%Y-%m-%d %H:%M"),
        }
        try:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            self.log("[座位] 缓存写入失败（不影响运行）：%s" % exc)

    # ---------------- 主流程 ----------------

    def resolve(self, start_dt, end_dt, use_cache=True):
        """返回 [(seat_id, 标签)]，第一个是主座位。解析不出来就退回 .env 里写死的 id。"""
        if use_cache:
            cached = self._load_cache()
            if cached:
                return cached

        candidates = []
        try:
            candidates = self._resolve_by_name(start_dt, end_dt)
        except TokenExpired:
            raise
        except ApiError as exc:
            self.log("[座位] 按名称解析失败（%s），改用 .env 里写死的 SEAT_ID" % exc)

        # 在线解析失败/没命中时，缓存是最后的兜底；反过来，能用在线结果就不用旧缓存
        if not candidates:
            cached = self._load_cache()
            if cached:
                self.log("[座位] 在线解析没有结果，改用缓存候选")
                return cached

        # 显式配置的 id 永远优先/兜底
        explicit = self.cfg.candidates()
        if candidates:
            have = set(sid for sid, _ in candidates)
            candidates += [(sid, label) for sid, label in explicit if sid not in have]
        else:
            candidates = explicit

        if candidates:
            self._save_cache(candidates)
        return candidates

    def _resolve_by_name(self, start_dt, end_dt):
        candidates = []

        anchor = str(getattr(self.cfg, "seat_anchor", "") or "")
        primary_labels = list(getattr(self.cfg, "seat_labels", None) or [])
        primary_numbers = list(getattr(self.cfg, "seat_numbers", None) or [])
        if not primary_numbers and not primary_labels and getattr(self.cfg, "seat_name", ""):
            digits = re.sub(r"\D", "", str(self.cfg.seat_name))
            if digits:
                primary_numbers = [int(digits)]

        if self.cfg.room_name and (primary_numbers or primary_labels or anchor):
            seats = self._find_primary(start_dt, end_dt, primary_numbers, primary_labels, anchor)
            if seats:
                have = set()
                for seat in seats:
                    seat_id = int(seat.get("id"))
                    if seat_id in have:
                        continue
                    have.add(seat_id)
                    candidates.append((seat_id, "法图 %s号" % seat.get("name")))
            else:
                self.log("[座位] 没在「%s」里找到目标座位" % self.cfg.room_name)

        if self.cfg.fallback_room_name:
            try:
                fallbacks = self._find_fallbacks(start_dt, end_dt)
            except ApiError as exc:
                self.log("[座位] 备选解析失败：%s" % exc)
                fallbacks = []
            have = set(sid for sid, _ in candidates)
            for seat_id, number in fallbacks:
                if seat_id not in have:
                    candidates.append((seat_id, "中图 %d号" % number))
                    have.add(seat_id)

        return candidates

    def _find_primary(self, start_dt, end_dt, numbers, labels=None, anchor=""):
        """主阅览室取座位。

        有 anchor 时（比如 "03"）：先找到这张座位，**只在这一排里**按标签挑，
        因为这一层的座位标签是人工打的，同号在不同排都有，光按数字会挑错排。
        """
        rooms = match_rooms(self.rooms(), self.cfg.room_name)
        if not rooms:
            self.log("[座位] 没有名字包含「%s」的阅览室" % self.cfg.room_name)
            return []
        for room in rooms[:3]:
            try:
                seats = self.seats_of(room.get("id"), start_dt, end_dt)
            except ApiError as exc:
                self.log("[座位] 阅览室 %s 查座位失败：%s" % (room.get("id"), exc))
                continue

            picked = []
            if anchor:
                anchors = [s for s in seats if str(s.get("name")).strip() == anchor]
                if not anchors:
                    self.log("[座位] 「%s」里没有标签为 %s 的座位" % (room_title(room), anchor))
                    continue
                anchor_seat = anchors[0]
                row = anchor_seat.get("y")
                same_row = [s for s in seats if s.get("y") == row]
                picked = [anchor_seat]
                for label in (labels or []):
                    for seat in same_row:
                        if str(seat.get("name")).strip() == str(label):
                            picked.append(seat)
                            break
                # 没配 labels 时，同排里按数字往上补
                if not labels and numbers:
                    picked += [s for s in seats_by_numbers(same_row, numbers)
                               if s not in picked]
            else:
                if labels:
                    picked = seats_by_labels(seats, labels)
                else:
                    picked = seats_by_numbers(seats, numbers)

            if picked:
                self.log("[座位] 主座位命中 %d 个：%s（%s）" % (
                    len(picked),
                    "、".join(str(s.get("name")) for s in picked),
                    room_title(room)))
                return picked
        return []

    def _find_fallbacks(self, start_dt, end_dt):
        rooms = match_rooms(self.rooms(), self.cfg.fallback_room_name)
        if not rooms:
            self.log("[座位] 没有名字包含「%s」的阅览室" % self.cfg.fallback_room_name)
            return []
        wanted_numbers = list(getattr(self.cfg, "fallback_seat_numbers", None) or [])
        result = []
        for room in rooms[:2]:
            try:
                seats = self.seats_of(room.get("id"), start_dt, end_dt)
            except ApiError as exc:
                self.log("[座位] 备选阅览室 %s 查座位失败：%s" % (room.get("id"), exc))
                continue

            if wanted_numbers:
                picked = seats_by_numbers(seats, wanted_numbers)
                detail = "、".join("%d号" % number for number in wanted_numbers)
            else:
                picked = seats_in_range(seats, self.cfg.fallback_seat_min,
                                        self.cfg.fallback_seat_max, self.cfg.fallback_limit)
                detail = "%s~%s" % (self.cfg.fallback_seat_min or "-", self.cfg.fallback_seat_max or "-")

            if picked:
                self.log("[座位] 备选命中 %d 个（%s）：%s（%s）" % (
                    len(picked), detail,
                    "、".join(str(seat_number(s.get("name"))) for s in picked),
                    room_title(room)))
                result = [(int(seat.get("id")), seat_number(seat.get("name"))) for seat in picked]
            if result:
                break  # 第一个匹配的阅览室够用就别再翻别的
        return result
