# -*- coding: utf-8 -*-
"""配置读取：优先环境变量，其次 secrets/.env 文件。

目录约定（本文件在 app/seatbot/ 下）：
    项目根/app/        运行程序
    项目根/secrets/    密钥（.env、token.json、.ssh）
    项目根/seats/      座位集（seat_cache.json）
    项目根/logs/       日志

不依赖 python-dotenv，手写一个够用的小解析器，避免服务器上多装一个包。
"""

import os
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
ROOT = APP_DIR.parent
ENV_FILE = ROOT / "secrets" / ".env"


def _strip_inline_comment(value):
    """去掉行尾的 ` # 注释`（引号内的 # 不动）。"""
    quote = None
    for index, char in enumerate(value):
        if char in ("'", '"'):
            quote = None if quote == char else (char if quote is None else quote)
        elif char == "#" and quote is None:
            if index == 0 or value[index - 1].isspace():
                return value[:index].rstrip()
    return value


def _parse_env_file(path):
    data = {}
    if not path.exists():
        return data
    raw = path.read_text(encoding="utf-8-sig")
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = _strip_inline_comment(value.strip())
        # 去掉成对引号
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        data[key] = value.strip()
    return data


def _as_bool(value, default=False):
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on", "y")


def _as_int(value, default):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_float(value, default):
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


class Config(object):
    """一份配置。字段名与 .env 里的键一一对应（小写）。"""

    def __init__(self, values=None):
        values = dict(values or {})

        def get(key, default=None):
            if key in os.environ and os.environ[key].strip():
                return os.environ[key].strip()
            if key in values and str(values[key]).strip() != "":
                return str(values[key]).strip()
            return default

        self.username = get("JLU_USERNAME", "")
        self.password = get("JLU_PASSWORD", "")

        self.base_url = get("LIBSEAT_BASE_URL", "https://libseat.jlu.edu.cn").rstrip("/")
        self.cas_base = get("CAS_BASE_URL", "https://cas.jlu.edu.cn").rstrip("/")

        self.seat_id = _as_int(get("SEAT_ID"), 0)
        # 抢不到主座位时的备选，按顺序尝试（逗号分隔的 seatId）
        self.fallback_seat_ids = self._parse_id_list(get("FALLBACK_SEAT_IDS", ""))

        # 也可以不写 id，直接写名字，程序自己去查（查到会缓存）
        self.room_name = get("ROOM_NAME", "")
        # 锚点座位：用它定位"哪一排"，标签要原样写（"03" 和 "3" 是两张不同的座位）
        self.seat_anchor = get("SEAT_ANCHOR", "")
        # 同一排里还要哪几个，按标签原样写，顺序即优先级
        self.seat_labels = self._parse_text_list(get("SEAT_LABELS", ""))
        # 主阅览室里可接受的座位号，按优先级：「03,10,15,22,27,34」
        self.seat_numbers = self._parse_id_list(get("SEAT_NUMBERS", ""))
        self.seat_name = get("SEAT_NAME", "")
        if not self.seat_numbers and self.seat_name:
            self.seat_numbers = self._parse_id_list(self.seat_name)
        self.fallback_room_name = get("FALLBACK_ROOM_NAME", "")
        # 备选按座位号点名：「32,33,40,41,48」，按这个顺序优先，有哪个算哪个
        self.fallback_seat_numbers = self._parse_id_list(get("FALLBACK_SEAT_NUMBERS", ""))
        self.fallback_seat_min = _as_int(get("FALLBACK_SEAT_MIN"), None)
        self.fallback_seat_max = _as_int(get("FALLBACK_SEAT_MAX"), None)
        self.fallback_limit = _as_int(get("FALLBACK_LIMIT"), 6)
        self.seat_cache_file = Path(get("SEAT_CACHE_FILE", str(ROOT / "seats" / "seat_cache.json")))

        self.start_time = get("START_TIME", "13:30")
        self.end_time = get("END_TIME", "22:00")
        self.book_at = get("BOOK_AT", "21:00")
        # 21:00 放的是次日的号；如果你的目标时段是当天放号，把 BOOK_FOR_NEXT_DAY 设成 false
        self.book_for_next_day = _as_bool(get("BOOK_FOR_NEXT_DAY"), True)

        self.timeout = _as_float(get("HTTP_TIMEOUT"), 10.0)
        self.retries = _as_int(get("BOOK_RETRIES"), 6)
        self.retry_interval = _as_float(get("RETRY_INTERVAL"), 0.4)
        self.submit_early_ms = _as_int(get("SUBMIT_EARLY_MS"), 0)
        # 放号后继续尝试多久（秒）。学校系统到点常崩，20 分钟内恢复都还能抢
        self.book_window_seconds = _as_int(get("BOOK_WINDOW_SECONDS"), 1200)
        # 崩了多久还没出结果，就推一条「手动兜底」提醒
        self.manual_alert_after = _as_int(get("MANUAL_ALERT_AFTER"), 120)
        # 常驻时每隔几小时探一次 token，过期能提前提醒，而不是等到 21:00 才发现
        self.token_check_hours = _as_float(get("TOKEN_CHECK_HOURS"), 6.0)

        self.server_chan_key = get("SERVER_CHAN_KEY", "")
        self.pushplus_token = get("PUSHPLUS_TOKEN", "")

        # 部署到服务器后，更新 token 时可自动 scp 过去
        self.server_ssh = get("SERVER_SSH", "")      # 形如 root@1.2.3.4
        self.server_path = get("SERVER_PATH", "/opt/seatbot")

        self.dry_run = _as_bool(get("DRY_RUN"), False)
        self.token_file = Path(get("TOKEN_FILE", str(ROOT / "secrets" / "token.json")))

    @staticmethod
    def _parse_text_list(text):
        """逗号分隔的文本列表，保留原样（"03" 不会被转成 3）。"""
        items = []
        for chunk in (text or "").replace("，", ",").split(","):
            chunk = chunk.strip()
            if chunk and chunk not in items:
                items.append(chunk)
        return items

    @staticmethod
    def _parse_id_list(text):
        ids = []
        for chunk in (text or "").replace("，", ",").split(","):
            chunk = chunk.strip()
            if chunk.isdigit():
                value = int(chunk)
                if value and value not in ids:
                    ids.append(value)
        return ids

    def candidates(self):
        """按优先级返回 [(seat_id, 标签)]，第一个是主座位。"""
        result = []
        if self.seat_id:
            result.append((self.seat_id, "主座位"))
        for index, seat in enumerate(self.fallback_seat_ids, 1):
            if not self.seat_id or seat != self.seat_id:
                result.append((seat, "备选%d" % index))
        return result

    def require_login(self):
        # token 模式下不需要账号密码：有 token.json 就能跑
        if self.token_file.exists():
            return
        missing = [k for k, v in (("JLU_USERNAME", self.username), ("JLU_PASSWORD", self.password)) if not v]
        if missing:
            raise SystemExit("缺少配置：%s，请写进 .env（参考 .env.example）" % "、".join(missing))

    def require_seat(self):
        if self.candidates():
            return
        if self.room_name and (self.seat_numbers or self.seat_anchor or self.seat_labels):
            return
        if self.fallback_room_name:
            return
        raise SystemExit(
            "还没有目标座位。两种写法二选一：\n"
            "  A. 写名字（推荐，程序自己查 id）：ROOM_NAME=法学2楼阅览室、SEAT_NUMBERS=03,10,15\n"
            "  B. 写 id：先跑 `python seats.py --grep 法学 --seats`，把 seatId 填进 SEAT_ID"
        )


def load_config():
    return Config(_parse_env_file(ENV_FILE))
