#!/usr/bin/env bash
# =============================================================
# 华为 4G CPE 短信 → 飞书转发器 一键部署脚本
# 适用于 Raspberry Pi OS / Debian / Ubuntu（systemd 环境）
#
# 用法：
#   bash deploy.sh        交互式部署（关键步骤前会询问）
#   bash deploy.sh -y     免交互，一路执行
#
# 说明：
#   - 请把本脚本放在与 main.py 同一目录下执行
#   - 脚本会自动探测当前用户与项目目录来生成 systemd 服务，
#     不会再出现 User=pi 找不到用户的问题
#   - 已存在的 config.ini 不会被覆盖
# =============================================================
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
RUN_USER="$(id -un)"
SERVICE_NAME="sms2feishu"
SERVICE_FILE="/etc/systemd/system/${SERVICE_NAME}.service"
ASSUME_YES=0
[ "${1:-}" = "-y" ] && ASSUME_YES=1

log()  { printf '\033[32m[部署]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[提示]\033[0m %s\n' "$*"; }
die()  { printf '\033[31m[错误]\033[0m %s\n' "$*" >&2; exit 1; }
confirm() {
    if [ "$ASSUME_YES" = 1 ]; then return 0; fi
    local ans
    read -r -p "$1 [y/N] " ans
    case "$ans" in [yY]|[yY][eE][sS]) return 0 ;; *) return 1 ;; esac
}

SUDO=""
if [ "$(id -u)" != 0 ]; then
    command -v sudo >/dev/null 2>&1 || die "当前不是 root 且没有 sudo，无法安装系统服务。请用 root 或 sudo bash deploy.sh 运行"
    SUDO="sudo"
fi

log "项目目录: $PROJECT_DIR"
log "运行用户: $RUN_USER"

# ---------- 1. 前置检查 ----------
[ -f "$PROJECT_DIR/main.py" ] || die "未找到 main.py，请把 deploy.sh 放到与 main.py 相同的目录再执行"
[ -f "$PROJECT_DIR/requirements.txt" ] || die "未找到 requirements.txt"
[ -f "$PROJECT_DIR/config.example.ini" ] || die "未找到 config.example.ini"
command -v python3 >/dev/null 2>&1 || die "未检测到 python3，请先安装：apt install -y python3"
command -v systemctl >/dev/null 2>&1 || die "未检测到 systemctl（systemd），无法注册开机自启服务"

# ---------- 2. 安装 Python 依赖 ----------
PYTHON_BIN="$(command -v python3)"
check_deps() { "$PYTHON_BIN" -c "import huawei_lte_api, requests, lark_oapi" >/dev/null 2>&1; }

install_via_venv() {
    warn "改用 venv 方式安装依赖（应对 externally-managed-environment 限制）..."
    python3 -m venv "$PROJECT_DIR/.venv"
    "$PROJECT_DIR/.venv/bin/pip" install -r "$PROJECT_DIR/requirements.txt"
    PYTHON_BIN="$PROJECT_DIR/.venv/bin/python"
}

if check_deps; then
    log "Python 依赖已安装，跳过"
else
    log "安装 Python 依赖..."
    if ! command -v pip3 >/dev/null 2>&1; then
        warn "未检测到 pip3，先安装 python3-pip / python3-venv..."
        $SUDO apt-get update -y
        $SUDO apt-get install -y python3-pip python3-venv
    fi
    if ! pip3 install -r "$PROJECT_DIR/requirements.txt" 2>&1; then
        install_via_venv
    fi
    check_deps || die "依赖安装失败，请查看上方报错后重试"
    log "依赖安装完成（解释器: $PYTHON_BIN）"
fi

# ---------- 3. 配置文件 ----------
if [ ! -f "$PROJECT_DIR/config.ini" ]; then
    cp "$PROJECT_DIR/config.example.ini" "$PROJECT_DIR/config.ini"
    chmod 600 "$PROJECT_DIR/config.ini"
    log "已生成 config.ini（权限 600），请填写 CPE 密码与飞书 webhook"
    if command -v nano >/dev/null 2>&1 && confirm "现在就用 nano 编辑 config.ini 吗？"; then
        nano "$PROJECT_DIR/config.ini"
    fi
else
    log "config.ini 已存在，保留不覆盖"
    chmod 600 "$PROJECT_DIR/config.ini"
fi

if grep -q "在这里填你的登录密码" "$PROJECT_DIR/config.ini" \
   || grep -q "hook/xxxxxxxx" "$PROJECT_DIR/config.ini"; then
    warn "config.ini 看起来还没填完（CPE 密码或飞书 webhook 仍是占位内容）"
    confirm "仍要继续部署吗？" || die "请先编辑 config.ini，再重新运行本脚本"
fi

# ---------- 4. 功能验证 ----------
if confirm "现在验证 CPE 连接与短信容量（--info）吗？"; then
    "$PYTHON_BIN" "$PROJECT_DIR/main.py" --config "$PROJECT_DIR/config.ini" --info \
        || warn "CPE 验证失败：请检查 config.ini 里的地址/用户名/密码，以及树莓派能否访问 CPE"
fi
if confirm "现在发送一条飞书测试消息（--test-feishu）吗？"; then
    "$PYTHON_BIN" "$PROJECT_DIR/main.py" --config "$PROJECT_DIR/config.ini" --test-feishu \
        || warn "飞书测试失败：请检查 webhook、签名密钥、自定义关键词设置"
fi

# ---------- 5. 注册 systemd 服务 ----------
log "写入服务文件 $SERVICE_FILE ..."
$SUDO tee "$SERVICE_FILE" >/dev/null <<EOF
[Unit]
Description=Huawei CPE SMS to Feishu forwarder
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$PROJECT_DIR
ExecStart=$PYTHON_BIN $PROJECT_DIR/main.py --config $PROJECT_DIR/config.ini
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

$SUDO systemctl daemon-reload
$SUDO systemctl enable "$SERVICE_NAME" >/dev/null 2>&1 || true
$SUDO systemctl restart "$SERVICE_NAME"
sleep 3

if $SUDO systemctl is-active --quiet "$SERVICE_NAME"; then
    log "服务已启动并设为开机自启 ✔"
else
    warn "服务状态异常，请用以下命令排查："
    echo "    $SUDO systemctl status $SERVICE_NAME"
    echo "    journalctl -u $SERVICE_NAME -n 50 --no-pager"
    exit 1
fi

# ---------- 6. 完成 ----------
echo
log "部署完成。常用命令："
echo "    journalctl -u $SERVICE_NAME -f          # 实时查看日志"
echo "    $SUDO systemctl stop $SERVICE_NAME      # 停止服务"
echo "    $SUDO systemctl start $SERVICE_NAME     # 启动服务"
echo "    $SUDO systemctl restart $SERVICE_NAME   # 重启服务"
echo "    python3 $PROJECT_DIR/main.py --clean-now   # 手动清理旧短信"
