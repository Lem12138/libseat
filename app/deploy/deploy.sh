#!/usr/bin/env bash
# 一键部署：建 venv、装依赖、检查登录/座位、装成常驻服务。
#
# 用法（在项目根目录下，普通用户即可）：
#   bash app/deploy/deploy.sh
#
# 目录约定：
#   app/      运行程序
#   secrets/  密钥（.env、token.json）
#   seats/    座位集（seat_cache.json）
#   logs/     日志
#
# 有 root 或免密 sudo 时装系统级服务；否则装成当前用户的 systemd 用户服务
# （配合 loginctl enable-linger，退出 SSH 也不会停）。
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ROOT_DIR="$(cd "$APP_DIR/.." && pwd)"
SERVICE_NAME="seatbot"
PYTHON="${PYTHON:-python3}"
RUN_USER="$(id -un)"
RUN_GROUP="$(id -gn)"

cd "$ROOT_DIR"
mkdir -p logs seats

echo "== 1/7 检查文件 =="
[ -f secrets/.env ] || { echo "缺少 secrets/.env"; exit 1; }
[ -f secrets/token.json ] || { echo "缺少 secrets/token.json"; exit 1; }
chmod 600 secrets/.env secrets/token.json 2>/dev/null || true
echo "   ok：$ROOT_DIR"

echo "== 2/7 检查 Python =="
if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "   没装 python3，先执行： sudo apt install -y python3 python3-venv   （CentOS 用 yum install -y python3）"
  exit 1
fi
$PYTHON -c "import sys; assert sys.version_info >= (3,7), sys.version; print('   python', sys.version.split()[0])"

echo "== 3/7 建虚拟环境、装依赖 =="
if [ ! -d venv ]; then
  $PYTHON -m venv venv || { echo "   venv 创建失败，Ubuntu 需要先： sudo apt install -y python3-venv"; exit 1; }
fi
./venv/bin/pip install --quiet --upgrade pip || true
./venv/bin/pip install --quiet -r app/requirements.txt
echo "   ok"

echo "== 4/7 登录检查（用包里的 token）=="
PYTHONPATH="$APP_DIR" ./venv/bin/python -c "
from seatbot.api import LibSeat
from seatbot.config import load_config
cfg = load_config()
c = LibSeat.load(cfg)
d = c.detail()
print('   登录正常：', d.get('nickname'), d.get('code'))
"

echo "== 5/7 座位解析检查 =="
./venv/bin/python book.py --resolve-only || echo "   （解析失败不影响部署，稍后看日志）"

echo "== 6/7 安装常驻服务 =="
if [ "$(id -u)" -eq 0 ] || sudo -n true 2>/dev/null; then
  # 系统级服务
  if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi
  sed -e "s#/opt/seatbot#$ROOT_DIR#g" \
      -e "s#%APP_DIR%#$ROOT_DIR#g" \
      -e "s#%RUN_USER%#$RUN_USER#g" \
      -e "s#%RUN_GROUP%#$RUN_GROUP#g" \
      "$APP_DIR/deploy/seatbot.service" \
    | $SUDO tee /etc/systemd/system/${SERVICE_NAME}.service >/dev/null
  $SUDO systemctl daemon-reload
  $SUDO systemctl enable ${SERVICE_NAME} >/dev/null
  $SUDO systemctl restart ${SERVICE_NAME}
  sleep 2
  $SUDO systemctl --no-pager --lines=15 status ${SERVICE_NAME} || true
  echo
  echo "   已安装系统级服务：/etc/systemd/system/${SERVICE_NAME}.service"
  echo "   看日志： journalctl -u ${SERVICE_NAME} -f"
  echo "   重启：   sudo systemctl restart ${SERVICE_NAME}"
else
  # 用户级服务：没有 sudo 的服务器/容器也能长期挂着
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
  if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -S "$XDG_RUNTIME_DIR/bus" ]; then
    export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
  fi
  if ! systemctl --user show-environment >/dev/null 2>&1; then
    echo "   systemctl --user 不可用；可以先用 nohup 常驻："
    echo "     nohup ${ROOT_DIR}/venv/bin/python ${ROOT_DIR}/book.py >> ${ROOT_DIR}/logs/console.log 2>&1 &"
    exit 1
  fi

  UNIT_DIR="${HOME}/.config/systemd/user"
  mkdir -p "$UNIT_DIR"
  cat > "$UNIT_DIR/${SERVICE_NAME}.service" <<EOF
[Unit]
Description=JLU Library Seat Booking Bot
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=${ROOT_DIR}
ExecStart=${ROOT_DIR}/venv/bin/python ${ROOT_DIR}/book.py
Environment=PYTHONIOENCODING=utf-8
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
EOF

  # 退出 SSH 后用户服务也要继续跑
  if command -v loginctl >/dev/null 2>&1; then
    if ! loginctl show-user "$RUN_USER" -p Linger 2>/dev/null | grep -q 'Linger=yes'; then
      loginctl enable-linger "$RUN_USER" 2>/dev/null || \
        echo "   提示：无法自动开启 linger，若退出 SSH 后服务停了，执行 sudo loginctl enable-linger $RUN_USER"
    fi
  fi

  systemctl --user daemon-reload
  systemctl --user enable ${SERVICE_NAME} >/dev/null
  systemctl --user restart ${SERVICE_NAME}
  sleep 2
  systemctl --user --no-pager --lines=15 status ${SERVICE_NAME} || true
  echo
  echo "   已安装用户级服务：${UNIT_DIR}/${SERVICE_NAME}.service"
  echo "   看日志： journalctl --user -u ${SERVICE_NAME} -f"
  echo "   重启：   systemctl --user restart ${SERVICE_NAME}"
  echo "   停止：   systemctl --user stop ${SERVICE_NAME}"
fi

echo
echo "== 7/7 测试推送 =="
./venv/bin/python book.py --test-push || \
  echo "   推送没发出去：去 secrets/.env 配 SERVER_CHAN_KEY（推荐），或把 PushPlus 账号实名"

echo
echo "===== 部署完成 ====="
echo "对时（重要）：sudo timedatectl set-ntp true"
echo "手动演练：    ./venv/bin/python book.py --now --dry-run"
echo "测试推送：    ./venv/bin/python book.py --test-push"
