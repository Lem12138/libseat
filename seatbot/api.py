# -*- coding: utf-8 -*-
"""libseat.jlu.edu.cn 的客户端。

鉴权头是 `junyue-server base64(tenantId:id:token)`，token 由 CAS 票据换来的，
存在浏览器 localStorage.info 里。这里全程在服务器上完成，不用手工抓包。

接口（都是 https://libseat.jlu.edu.cn/v1 下的 REST）：
  GET    /users/{id}/detail                       用户信息，也用来探活 token
  GET    /venues                                  场馆（哪个馆）
  GET    /venues/{id}/floors                      楼层
  GET    /reading-rooms?limit&offset&longTerm     阅览室列表（分页）
  GET    /reading-rooms/{id}/with-rule            阅览室详情 + 预约规则
  GET    /reading-rooms/{id}/seats?startTime&endTime   座位列表（含状态）
  GET    /seats/{id}/slots?date                   某座位当天可约时段
  POST   /seat-applications                        下预约单  ← 核心
  DELETE /seat-applications/{id}                   撤销申请
  GET    /users/reservations/active                我的生效预约
  POST   /seat-reservations/{id}/check-in          签到
"""

import base64
import json
import time
from datetime import datetime
from urllib.parse import quote

import requests

from . import cas

# 登录前用的匿名 token（前端代码里写死的那个），只有换 token、登录相关接口能用到
ANON_TOKEN = "junyue-server MToxOjIyZDJlNTdmNGNmZTc2NWQwMTM3MjFlNGQ4YWI1MzE5"

_SUCCESS_CODES = {"0", "200", "20000", "success"}


class ApiError(RuntimeError):
    def __init__(self, message, code=None, payload=None):
        super(ApiError, self).__init__(message)
        self.code = code
        self.payload = payload


class TokenExpired(ApiError):
    pass


# 前端用的是 encodeURI：它**不转义** : ; , / ? : @ & = + $ # 这些，
# 所以这里也要照抄，把冒号原样保留（写成 %3A 服务端会当成未登录）。
_ENCODE_URI_SAFE = "!~*'()-._;,/?:@&=+$#"


def build_auth_header(info):
    """把登录返回的 info 拼成 Authorization 头：junyue-server base64(tenantId:id:token)。"""
    tenant = info.get("tenantId") or info.get("tenantID") or 1
    user_id = info.get("id") or info.get("userId")
    token = info.get("token") or info.get("accessToken") or info.get("authToken")
    if not user_id or not token:
        raise ApiError("登录返回里没有 id/token，无法构造鉴权头：%s" % json.dumps(info, ensure_ascii=False)[:200])
    raw = "%s:%s:%s" % (tenant, user_id, token)
    encoded = quote(raw, safe=_ENCODE_URI_SAFE)
    return "junyue-server " + base64.b64encode(encoded.encode("utf-8")).decode("ascii")


def unwrap(body):
    """接口外层一般是 {code, data, message}，里面才是真数据；有的接口直接返回数组。"""
    if isinstance(body, dict) and "data" in body and ("code" in body or "message" in body):
        return body["data"]
    return body


def _looks_like_error(body):
    """判断返回体是不是错误封装。

    坑：`/v1/users/{id}/detail` 这类数据接口自己也带 `code` 字段，值是**学号**
    （比如 10240326），不能拿它当错误码。所以只在「带 message，且 code 不是
    学号那种长数字」时才认定是错误。
    """
    if not isinstance(body, dict):
        return None
    if "code" not in body:
        return None
    code = str(body.get("code"))
    if code.lower() in _SUCCESS_CODES:
        return None
    if code.isdigit() and len(code) >= 6:
        return None  # 学号/工号，不是错误码
    # 有些错误封装只给 code 不给 message，把常见 HTTP 错误码也认出来
    if code in ("400", "401", "403", "404", "408", "429", "500", "502", "503", "504"):
        return body
    if "message" not in body and "msg" not in body:
        return None  # 纯数据对象，code 只是业务字段
    return body


class LibSeat(object):
    def __init__(self, session, info, base_url, timeout=10.0, log=print):
        self.session = session
        self.info = info
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        # 放号瞬间网关经常是「连上了但不回包」，10 秒超时会把整个窗口拖死。
        # 提交和查预约用更短的超时（2 秒），失败就快速退避/换座位。
        # 4 秒时一轮「提交+核对」要 8~12 秒，2 秒能把出手频率翻一倍。
        self.submit_timeout = min(float(timeout or 10.0), 2.0)
        self.verify_timeout = min(float(timeout or 10.0), 2.0)
        self.log = log
        self.auth = build_auth_header(info)
        self.user_id = info.get("id") or info.get("userId")

    # ---------------- 基础设施 ----------------

    def _headers(self, with_body=False, auth=None):
        headers = {
            "Accept": "*/*",
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
            "SPACE": "LIBRARY",
            "User-Agent": cas.DEFAULT_UA,
        }
        headers["Authorization"] = auth or self.auth
        if with_body:
            headers["Content-Type"] = "application/json"
        return headers

    def request(self, method, path, params=None, body=None, timeout=None):
        url = self.base_url + path
        resp = self.session.request(
            method,
            url,
            params=params,
            json=body,
            headers=self._headers(with_body=body is not None),
            timeout=timeout or self.timeout,
        )
        if resp.status_code == 401:
            raise TokenExpired("登录态失效（401）", code=401)
        if resp.status_code == 403:
            raise ApiError("没有权限（403）", code=403)
        if resp.status_code == 429:
            raise ApiError("请求过于频繁（429），需要退避", code=429)
        if resp.status_code >= 500:
            # 放号那会儿网关很容易 502/504，这种属于「结果未知」，调用方会先校验再重试
            raise ApiError("服务端 %s（网关或后端故障，稍后重试）" % resp.status_code,
                           code=resp.status_code)
        try:
            payload = resp.json() if resp.text.strip() else None
        except ValueError:
            raise ApiError("接口返回的不是 JSON：%s" % resp.text[:160].replace("\n", " "),
                           code=resp.status_code)

        err = _looks_like_error(payload)
        if err is not None:
            message = err.get("message") or err.get("msg") or ("接口返回 code=%s" % err.get("code"))
            raise ApiError(message, code=err.get("code"), payload=payload)
        if resp.status_code >= 400:
            raise ApiError("HTTP %s" % resp.status_code, code=resp.status_code, payload=payload)
        return payload

    def get(self, path, params=None, timeout=None):
        return unwrap(self.request("GET", path, params=params, timeout=timeout))

    # ---------------- 登录 / token ----------------

    @classmethod
    def login(cls, cfg, log=print):
        """完整登录：CAS 拿票据 → 换 token。"""
        session = requests.Session()
        service = cls.cas_service_url(session, cfg)
        ticket = cas.login(session, cfg.cas_base, service, cfg.username, cfg.password,
                           timeout=cfg.timeout, log=log)
        log("[seat] 用票据换 token…")
        resp = session.post(
            cfg.base_url + "/v1/third-party-auth/cas/auth",
            json={"type": "cas", "certificate": ticket},
            headers={
                "Accept": "*/*",
                "Content-Type": "application/json",
                "SPACE": "LIBRARY",
                "User-Agent": cas.DEFAULT_UA,
                "Authorization": ANON_TOKEN,
            },
            timeout=cfg.timeout,
        )
        try:
            body = resp.json()
        except ValueError:
            raise ApiError("换 token 失败，返回不是 JSON：%s" % resp.text[:200], code=resp.status_code)
        if resp.status_code != 200:
            raise ApiError("换 token 失败：HTTP %s %s" % (resp.status_code, resp.text[:200]),
                           code=resp.status_code)
        info = unwrap(body)
        if not isinstance(info, dict) or not (info.get("token") or info.get("accessToken")):
            raise ApiError("换 token 失败：%s" % json.dumps(body, ensure_ascii=False)[:300])
        log("[seat] 登录成功：%s（userId=%s）" % (info.get("nickname") or info.get("name") or "?", info.get("id")))
        return cls(session, info, cfg.base_url, cfg.timeout, log)

    @staticmethod
    def cas_service_url(session, cfg):
        """问服务器要 CAS 登录地址；拿不到就按已知规则拼一个。"""
        try:
            resp = session.get(
                cfg.base_url + "/v1/third-party-auth/cas/url",
                headers={"Accept": "*/*", "SPACE": "LIBRARY", "Authorization": ANON_TOKEN,
                         "User-Agent": cas.DEFAULT_UA},
                timeout=cfg.timeout,
            )
            text = (resp.text or "").strip().strip('"')
            if resp.status_code == 200 and text.startswith("http"):
                return text
        except requests.RequestException:
            pass
        service = cfg.base_url + "/pages/user/auth"
        return cfg.cas_base + "/tpass/login?service=" + quote(service, safe="")

    def save(self, path):
        data = {"info": self.info, "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        try:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            self.log("[seat] token 保存失败（不影响运行）：%s" % exc)

    @classmethod
    def load(cls, cfg, log=print):
        """读本地 token；没有就登录；读到再用用户信息探一次活。

        注意：token 探活遇到 5xx/网络抖动时**不能**当成 token 失效去走 CAS——
        那样放号前一个临时 502 就会把当天机会浪费掉。只有明确的 401 才重登。
        """
        cfg.require_login()
        data = None
        if cfg.token_file.exists():
            try:
                data = json.loads(cfg.token_file.read_text(encoding="utf-8"))
            except (ValueError, OSError) as exc:
                log("[seat] 本地 token 文件读不出来（%s），尝试重新登录" % exc)

        if data:
            info = data.get("info") or {}
            try:
                client = cls(requests.Session(), info, cfg.base_url, cfg.timeout, log)
            except ApiError as exc:
                log("[seat] 本地 token 内容不完整（%s），尝试重新登录" % exc)
            else:
                try:
                    client.detail()
                except TokenExpired as exc:
                    log("[seat] 本地 token 已失效（%s），尝试重新登录" % exc)
                except ApiError as exc:
                    # 接口暂时 5xx/403：token 本身可能没问题，先拿它去抢，别重登
                    log("[seat] token 校验接口暂时异常（%s），保留本地 token 继续" % exc)
                    return client
                else:
                    log("[seat] 复用本地 token（保存于 %s）" % data.get("saved_at", "?"))
                    return client

        client = cls.login(cfg, log=log)
        client.save(cfg.token_file)
        return client

    # ---------------- 查询 ----------------

    def detail(self):
        return self.get("/v1/users/%s/detail" % self.user_id, timeout=self.verify_timeout)

    def venues(self):
        return self.get("/v1/venues")

    def floors(self, venue_id):
        return self.get("/v1/venues/%s/floors" % venue_id)

    def reading_rooms(self, limit=200, offset=0, parent_id_path=None):
        params = {"limit": limit, "offset": offset, "longTerm": "false"}
        if parent_id_path:
            params["parentIdPath"] = parent_id_path
        return self.get("/v1/reading-rooms", params)

    def reading_room(self, room_id):
        return self.get("/v1/reading-rooms/%s/with-rule" % room_id)

    def reading_room_seats(self, room_id, start_dt, end_dt):
        params = {"startTime": fmt(start_dt), "endTime": fmt(end_dt)}
        return self.get("/v1/reading-rooms/%s/seats" % room_id, params)

    def seat_slots(self, seat_id, date_str):
        return self.get("/v1/seats/%s/slots" % seat_id, {"date": date_str})

    def active_reservations(self):
        return self.get("/v1/users/reservations/active", timeout=self.verify_timeout)

    def current_reservation(self):
        """新版本接口：当前生效的预约（覆盖 /reservation/current）。"""
        return self.get("/v1/reservation/current", timeout=self.verify_timeout)

    # ---------------- 预约 ----------------

    def create_application(self, seat_id, start_dt, end_dt, need_material=False, scan=False, use=False):
        body = {
            "seatId": int(seat_id),
            "startTime": fmt(start_dt),
            "endTime": fmt(end_dt),
            "needMaterial": bool(need_material),
            "scan": bool(scan),
            "use": bool(use),
        }
        return unwrap(self.request("POST", "/v1/seat-applications", body=body,
                                   timeout=self.submit_timeout))

    def cancel_application(self, application_id):
        return self.request("DELETE", "/v1/seat-applications/%s" % application_id)


def fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M")


def parse_dt(text):
    for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(text.strip(), pattern)
        except (ValueError, AttributeError):
            continue
    return None


def server_time_offset(session, base_url, timeout=5.0, samples=8, budget=2.5):
    """用响应头 Date 估一下本机与服务器的时钟差（秒）。

    Date 头只精确到秒（向下截断），所以单次测量的误差最大接近 1 秒。
    关键点：同一秒内连发多次，读数几乎一样，只有跨过整秒边界那次才跳变、
    才接近真值。所以这里把 8 次采样铺开在 budget 内（约 0.3 秒一次），
    保证跨过至少一个整秒边界，再取最大值。实测服务器比本机快约 1 秒，
    铺开采样后估计值稳定在 0.95~1.0，单秒内连采则会在 0.3~0.9 之间随机跳。

    但预热阶段不能在这上面卡太久（放号瞬间网关可能正挂着），
    所以整个测量最多花 budget 秒，超时就退回已采到的样本。
    """
    import email.utils

    budget = max(0.5, budget)
    values = []
    deadline = time.time() + budget
    gap = (budget - 0.4) / (samples - 1) if samples > 1 else 0.0
    for index in range(max(1, samples)):
        left = deadline - time.time()
        if left <= 0:
            break
        start = time.time()
        try:
            resp = session.get(base_url + "/v1/venues",
                               headers={"Authorization": ANON_TOKEN, "SPACE": "LIBRARY",
                                        "User-Agent": cas.DEFAULT_UA},
                               timeout=min(timeout, max(0.5, left)))
            end = time.time()
        except Exception:  # noqa: BLE001
            continue
        date_header = resp.headers.get("Date")
        if not date_header:
            continue
        try:
            server = email.utils.parsedate_to_datetime(date_header)
        except (TypeError, ValueError):
            continue
        if server is None:
            continue
        values.append(server.timestamp() - (start + end) / 2.0)
        if index < samples - 1:
            nap = min(gap, max(0.0, deadline - time.time()))
            if nap > 0:
                time.sleep(nap)
    return max(values) if values else 0.0
