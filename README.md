# 吉大图书馆自动订座

每天 21:00（放次日号）自动抢吉大图书馆的固定座位、固定时段，结果推到微信。

```
20:59:48 预热 → 21:00:00.000 提交 → 失败重试（最多 20 分钟）→ 校验 → 微信推送
```

## 目录结构

```
自动订座/
├── book.py          # 入口：systemd 指向它，转交给 app/book.py
├── app/             # 运行程序
│   ├── book.py      # 主程序
│   ├── seatbot/     # 接口 / CAS / 解析 / 通知
│   ├── selftest.py  # 离线自测
│   ├── deploy/      # 部署脚本与 systemd 模板
│   └── *.py *.bat   # 抓 token、探测、座位查询等工具
├── secrets/         # 密钥：.env、token.json、.ssh（不进仓库）
├── seats/           # 座位集：seat_cache.json
├── logs/            # 日志：booking.log
└── venv/            # 运行环境
```

下面命令没特别说明时都在 `app/` 下执行；也可以直接在根目录用 `./venv/bin/python book.py`。

## 登录这块的现状（重要）

吉大统一身份认证在 2026 年已经改成 **「账号密码 + 微信验证码」二次认证**：

- 正常登录页（GET 到的那个）只有「扫码 / 密码 / 手机」三个 tab，密码 tab 只有账号密码框；
- 一旦提交账号密码，返回的是 **「二次认证」页**：账号密码框消失，只剩 `图形验证码` + `微信验证码`，页面还写着「认证调整为"账号密码+微信验证码"方式」。

也就是说：**微信验证码发到本人微信里，脚本拿不到，CAS 全自动登录走不通**。

所以本工具的运行模式是 **token 模式**：

1. 你用浏览器登录一次 `libseat.jlu.edu.cn`（微信验证码你手动输）；
2. 把请求头里的 `Authorization: junyue-server ...` 用 `import_token.py` 存进来；
3. 之后每天 21:00 都用这个 token 抢座，直到它过期；
4. 过期时程序会推微信提醒，你再导一次即可。

`login_test.py` 会先尝试全自动登录——哪天学校把二次认证放开（或者你的账号没有被要求），它就能自动续期，不用再管。

## 接口是怎么摸出来的

吉大这套系统（`libseat.jlu.edu.cn`）前端是 uni-app 的 SPA，背后是一套 REST 接口：

| 环节 | 做法 |
| --- | --- |
| 登录 | `cas.jlu.edu.cn/tpass/login` 表单，密码用 `des.js` 的 `strEnc` 加密后放进 `rsa` 字段 |
| 换 token | `POST /v1/third-party-auth/cas/auth`，body `{"type":"cas","certificate":"ST-..."}` |
| 鉴权头 | `junyue-server base64(tenantId:id:token)` |
| 查座位 | `GET /v1/reading-rooms/{roomId}/seats?startTime&endTime` |
| 下单 | `POST /v1/seat-applications`，body 见 `seatbot/api.py` |
| 校验 | `GET /v1/users/reservations/active`（旧）/ `/v1/reservation/current`（新） |

所以不需要无头浏览器，服务器上跑一个 Python 进程就够了。

## 「到点崩了」怎么办

放号瞬间全校一起刷，这套系统 502/504、超时、整站打不开都是常态（我在 22 点前后就抓到过一整串 `502 Bad Gateway`）。所以程序不按「打一发就结束」设计：

| 崩溃形态 | 程序怎么应对 |
| --- | --- |
| 502 / 504 / 网关错误 | 判为「结果未知」，**先查「我的预约」**确认没订上，再退避重试；间隔 0.3s → 0.5s → 0.8s → … → 最多 10s 一次 |
| 请求超时但服务端其实成功了 | 同样先查预约列表，查到就认，**绝不重复下单** |
| 一直不放号（提示未开放/不在可预约时间） | 归类为「等待」，继续留在窗口内，不换座位也不放弃 |
| 崩了几十分钟 | 时间窗默认 **20 分钟**（`BOOK_WINDOW_SECONDS`），崩多久等多久；超过 2 分钟没结果先推微信提醒你手动兜底 |
| 恢复后座位已被抢光 | 自动按 `FALLBACK_SEAT_IDS` 顺序换下一个候选 |
| 进程中途重启 | 启动先查「我的预约」，已经订上了就跳过，不会重复预约 |
| 账号被黑名单/限制 | 识别为 fatal，立刻停手，避免越打越糟 |

三层保险：

1. **T-12s 预热**：提前确认 token 有效、建好 TLS 连接，崩溃恢复的瞬间不用再花 300ms 握手；
2. **重试上限**：一个窗口最多 600 次，防止退避逻辑出 bug 时把接口打穿；
3. **人工兜底**：崩太久会推微信让你去小程序手动试，而不是默默失败。

`python selftest.py` 可离线验证这套逻辑：用假接口模拟「连续 502 后恢复」「超时但其实成功」「主座位被抢」「黑名单」「全被抢光」等 6 个场景，不联网、不下单。

## 快速开始

```bash
# 1. 装依赖（只有 requests）
pip install -r app/requirements.txt

# 2. 配置：复制模板，填座位目标（账号密码留着，哪天二次认证放开就能用）
cp .env.example secrets/.env        # Windows: copy .env.example secrets\.env

# 3. 拿 token（当前必做，三选一）
#    A. 最省事：在 Edge 里正常登录图书馆网站，关掉浏览器，然后
python grab_token_from_edge.py
#    B. 让脚本弹个浏览器窗口，你在里面登录
python grab_token.py
#    C. 自己按 F12 从 Network 里复制 Authorization，再粘贴
python import_token.py

# 4. 解析座位：按名字查出 seatId，结果缓存进 seats/seat_cache.json
python book.py --resolve-only

# 5. 演练一次（真的查、真的算，但不提交）
python book.py --now --dry-run

# 6. 测一下微信推送能不能收到
python book.py --test-push

# 7. 一键部署成常驻服务（自动建 venv、检查登录、装 systemd）
bash app/deploy/deploy.sh
```

座位不用手填 id：`.env` 里写 `ROOM_NAME=法学楼二楼阅览室`、`SEAT_NAME=03` 就行，程序自己查。
想手动查也可以：`python seats.py --grep 法学楼 --seats`。

抢座顺序：**主座位 → 备选 1（中图一楼 30 号往后）→ 备选 2 …**，一轮没中就换下一轮，持续到时间窗结束。

不想等 21:00 的话，`python book.py --now` 会立刻提交一次（**会真的下单**）。

## 目录

| 文件 | 作用 |
| --- | --- |
| `login_test.py` | 登录自检：CAS → token → 查用户信息 |
| `grab_token_from_edge.py` | 从 Edge 本地存储直接读登录态（不用 F12） |
| `grab_token.py` | 弹出浏览器窗口，登录后自动抓 token |
| `import_token.py` | 手动粘贴浏览器里的 Authorization 整行 |
| `cas_probe.py` | CAS 登录诊断：判断是密码错、还是要微信验证码 |
| `seats.py` | 列阅览室 / 列座位，找出 seatId |
| `probe.py` | 接口诊断，把原始 JSON 存到 `debug/` |
| `book.py` | 主程序：解析座位 + 定时抢座 + 校验 + 推送 |
| `selftest.py` | 离线自测：假接口验证重试逻辑、座位匹配、token 解析 |
| `seatbot/des.py` | TPASS 用的 DES 变种（已和官网 `des.js` 逐字节对齐） |
| `seatbot/cas.py` | 统一身份认证登录 |
| `seatbot/api.py` | 图书馆接口客户端 |
| `seatbot/resolve.py` | 按名字解析 seatId（带缓存） |
| `seatbot/notify.py` | 微信推送（Server酱 / PushPlus） |
| `seatbot/config.py` | 读 `.env` |

## 配置项

| 键 | 说明 |
| --- | --- |
| `JLU_USERNAME` / `JLU_PASSWORD` | 统一身份认证账号密码（token 模式下可以不填） |
| `ROOM_NAME` / `SEAT_NAME` | 阅览室名 + 座位号，如 `法学楼二楼阅览室` / `03`（推荐） |
| `SEAT_ANCHOR` / `SEAT_LABELS` | 用锚点座位定位同一排，再按标签挑：`03` / `10,15,22,27,34` |
| `SEAT_ID` | 也可以直接写死 seatId（名字解析不出来时兜底） |
| `FALLBACK_ROOM_NAME` | 备选阅览室，如 `中图一楼阅览室` |
| `FALLBACK_SEAT_MIN` / `MAX` | 备选取座位号区间，只填 `30` = 30 号往后 |
| `FALLBACK_LIMIT` | 最多取几个备选，默认 6（防一轮试太多次） |
| `FALLBACK_SEAT_IDS` | 也可以直接写死备选 id，逗号分隔 |
| `START_TIME` / `END_TIME` | 时段，如 `13:30` / `22:00` |
| `BOOK_AT` | 放号时间，默认 `21:00` |
| `BOOK_FOR_NEXT_DAY` | `true` = 抢次日号（吉大默认） |
| `SUBMIT_EARLY_MS` | 提前多少毫秒提交，默认 0；建议 `200` 抵消网络 RTT |
| `BOOK_WINDOW_SECONDS` | 放号后持续重试多久，默认 `1200`（20 分钟） |
| `MANUAL_ALERT_AFTER` | 崩了多久推「手动兜底」提醒；`0` = 关闭，只在最终结果时通知 |
| `TOKEN_CHECK_HOURS` | 常驻时每隔几小时探一次 token，默认 `6` |
| `SERVER_CHAN_KEY` | Server酱 SendKey，抢到/没抢到都推微信 |
| `PUSHPLUS_TOKEN` | 或者用 PushPlus，二选一（需实名） |
| `SERVER_SSH` / `SERVER_PATH` | Windows 更新 token 后自动 scp + 重启用 |
| `DRY_RUN` | `true` = 只演练不提交 |

## 万一 CAS 登录走不通

如果 `login_test.py` 提示密码错误之外的失败（比如要短信二次验证、服务器 IP 被风控），用备份方案：

1. 浏览器登录 `libseat.jlu.edu.cn`；
2. F12 → Network → 筛 Fetch/XHR → 点任一 `/v1/` 请求 → 复制 `Authorization: junyue-server ...` 整行；
3. `python import_token.py`，粘贴，回车。

token 会写进 `token.json`，程序直接复用。缺点是过期后要再贴一次（届时会推微信提醒），所以优先还是把全自动登录跑通。

`SEAT_ID`、`.env` 里的密码都属于敏感信息，`.gitignore` 已经排掉了。

## 部署到云服务器

把目录传上去后，一条命令即可（会自动建 venv、装依赖、检查 token、解析座位、装服务）：

```bash
cd 自动订座
bash app/deploy/deploy.sh
```

脚本会自动判断：

| 服务器情况 | 装成什么 | 日常命令 |
| --- | --- | --- |
| 有 root / 免密 sudo | 系统级 systemd 服务 | `sudo systemctl restart seatbot` |
| 普通用户、没有 sudo（本机就是这种） | `systemctl --user` 用户服务 + linger | `systemctl --user restart seatbot` |

本机当前就是用户级服务，常用命令：

```bash
systemctl --user status seatbot          # 在不在跑
systemctl --user restart seatbot         # 改完 .env / 更新 token 后重启
systemctl --user stop seatbot            # 停
journalctl --user -u seatbot -f          # 实时日志
tail -f logs/booking.log                 # 抢座日志
```

服务已 `enable`，并且用户 `Linger=yes`，退出 SSH / 关掉终端也会继续跑。服务器重启后会自动拉起。

时间同步（提交精度靠它）：

```bash
sudo timedatectl set-ntp true
timedatectl status | grep -i synchronize
```

程序自己也会读服务器响应头 `Date` 补偿时钟差（本机实测差 3~4 秒也会自动补），但 NTP 对齐是底线。

## 抢座时序（为什么这么设计）

- **座位图校验**：每轮开始前 3 分钟按实时座位图重新解析，只保留 `type=SEAT`；同名墙/书架先被过滤。若接口连 `type` 字段都没有，直接放弃本轮，绝不瞎猜
- **T-12s 预热**：确认 token 有效、建好 TLS 连接；提交前再校一次服务器时钟
- **T+0 提交**：用 `Date` 头算出与服务器的时钟差，触发点校到 `21:00:00.000`
- **窗口内持续重试**：默认 20 分钟；被抢走立刻换下一个候选；连续 2 次「结果未知」（超时/502）也换座，不再整场死磕第一个；未开放则整体退避（0.3s → 10s）
- **崩溃恢复**：进程在 21:00~21:20 之间重启，会识别出还在本轮窗口内，**立刻续抢**，不会白等一天（启动第一件事是查「我的预约」，已订上就跳过）
- **提交后校验**：网关 502/超时不敢当作失败——每轮先查生效预约；接口已受理但列表没刷新时按成功处理。换座只在连续 2 次未知后发生，且抢到后会清点「我的预约」，多出来的单子立刻撤销
- **限速**：候选座位之间至少间隔 0.2s，不并发狂打；提交/核对超时压到 2s，崩的时候快速换手

## 推送（重要）

`./venv/bin/python book.py --test-push` 会立刻发一条测试消息。本机已配置 **Server酱³**，测试通过。

换渠道时：

- Server酱：https://sct.ftqq.com 扫码拿 SendKey（`sctp...` 开头），填到 `.env` 的 `SERVER_CHAN_KEY`，重启服务；
- PushPlus：需要先在 https://verify.pushplus.plus 实名，否则会返回 **905**。

推送失败不影响抢座，但「订座成功 / 需要更新 token」这些提醒就收不到。

## 常见问题

**登录失败，提示「没拿到 ticket」**
先在浏览器里确认能正常登进 `libseat.jlu.edu.cn`。如果浏览器也要验证码，说明账号被风控了，等一会儿再试。若提示缺 `lt` 字段，说明 CAS 页面改版，跑 `python probe.py` 把输出发我。

**`seats.py` 报「接口错误」**
跑 `python probe.py`，把 `debug/` 里的 json 发出来——多半是接口字段又改了，改一处映射就行。

**抢到了但没去**
开始后 15 分钟内要在馆内签到，否则系统自动取消并记违约，违约累计会停预约权限。程序推送里会提醒，别当没看见。

**推送报 `905 未实名认证`**
PushPlus 现在要求实名。去 https://verify.pushplus.plus 认证，或改用 Server酱（不用实名）：
https://sct.ftqq.com 扫码拿 SendKey，填 `SERVER_CHAN_KEY`，重启服务。

**token 过期了**
日志/推送会出现「需要更新 token」。在电脑上双击「更新token.bat」重新登录并上传，然后
`systemctl --user restart seatbot`。即使不重启，下一轮预热（20:59:48）也会重新读取
`token.json`；程序不会在窗口里反复尝试登录、触发风控。

**`sudo` 用不了**
本机就是没有 sudo 的环境，部署脚本会自动装 `systemctl --user` 用户服务。管理命令都要带
`--user`；`journalctl -u seatbot` 要写成 `journalctl --user -u seatbot`。

**服务器时区不是东八区**
没关系，程序内部固定用 `UTC+8` 计算，不依赖系统时区。本机是 UTC，日志里显示的是北京时间。

**安全**
`.env` 里是明文密码，务必 `chmod 600`、不要把服务器给别人用、不要提交到 git。程序和官方 App 走同一套接口，不绕过鉴权，只是把「人点」换成「脚本点」。

## 免责

仅限本人账号、本人使用。按学校规定预约和签到，恶意占座、刷号造成的影响自行承担。
