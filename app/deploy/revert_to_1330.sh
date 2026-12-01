#!/bin/bash
# 一次性任务：把 START_TIME 从临时的 08:30 改回 13:30，并重启 seatbot。
#
# 背景：11-29 晚临时把抢座时段从 13:30 改成 08:30，只订 11-30 这一天。
# 放在 11-30 09:00 执行，是因为 08:10 还有一条签到提醒在进程内存里，
# 提前重启会把它弄丢；09:00 已经发完提醒，又远早于下一个 21:00 放号。
set -u
cd /home/apde/pde_project/libseat/自动订座 || exit 1
exec >> logs/revert.log 2>&1
export TZ=Asia/Shanghai
export XDG_RUNTIME_DIR=/run/user/1002

echo "$(date '+%F %T') 开始执行：把抢座时段改回 13:30"

if [ "${1:-}" = "--check" ]; then
    echo "$(date '+%F %T') check: 当前 $(grep '^START_TIME=' .env)，服务 $(systemctl --user is-active seatbot.service)"
    exit 0
fi

current=$(grep '^START_TIME=' .env)
if [ "$current" = "START_TIME=13:30" ]; then
    echo "$(date '+%F %T') 已经是 13:30，跳过"
else
    sed -i 's/^START_TIME=.*/START_TIME=13:30/' .env
    echo "$(date '+%F %T') START_TIME 已改回 13:30（原来：$current）"
fi

if systemctl --user restart seatbot.service; then
    sleep 2
    echo "$(date '+%F %T') seatbot 已重启：$(systemctl --user is-active seatbot.service)"
else
    echo "$(date '+%F %T') 重启失败，请手动执行 systemctl --user restart seatbot.service"
fi
