#!/usr/bin/env bash
# QDII Radar - systemd 部署一键安装脚本
#
# 用法:
#   sudo ./deploy/systemd/install.sh              # 安装到 /opt/qdii-radar
#   sudo ./deploy/systemd/install.sh /srv/qdii    # 安装到指定目录
#
# 功能: 拷贝代码 -> 创建 venv -> 装依赖 -> 初始化库 -> 注册并启动 systemd 服务
set -euo pipefail

INSTALL_DIR="${1:-/opt/qdii-radar}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

echo "==> 项目源目录: $PROJECT_ROOT"
echo "==> 安装目录:   $INSTALL_DIR"

# ---- 0. 依赖检查 ----
command -v python3 >/dev/null 2>&1 || { echo "错误: 未找到 python3"; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' \
  || { echo "错误: 需要 Python >= 3.10"; exit 1; }

# ---- 1. 拷贝代码到安装目录（已在安装目录则跳过）----
if [ "$PROJECT_ROOT" != "$INSTALL_DIR" ]; then
  echo "==> 拷贝代码到 $INSTALL_DIR"
  command -v rsync >/dev/null 2>&1 || { echo "错误: 需要 rsync"; exit 1; }
  mkdir -p "$INSTALL_DIR"
  rsync -a \
    --exclude='.venv' --exclude='__pycache__' --exclude='*.pyc' \
    --exclude='.git' --exclude='.idea' --exclude='.claude' \
    --exclude='.codegraph' --exclude='.worktrees' --exclude='tests' \
    --exclude='data/*.db' --exclude='data/*.db-journal' \
    "$PROJECT_ROOT/" "$INSTALL_DIR/"
fi

cd "$INSTALL_DIR"

# ---- 2. 创建虚拟环境并安装依赖 ----
if command -v uv >/dev/null 2>&1; then
  echo "==> 使用 uv 创建虚拟环境"
  uv venv .venv
  uv pip install -r requirements.txt
else
  echo "==> 未检测到 uv，使用标准 venv"
  python3 -m venv .venv
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -r requirements.txt
fi

# ---- 3. 初始化数据库（CREATE TABLE IF NOT EXISTS，重复执行安全）----
echo "==> 初始化数据库"
.venv/bin/python db.py

# ---- 4. 安装 systemd 服务单元 ----
echo "==> 注册 systemd 服务"
cp "$SCRIPT_DIR/qdii-web.service" /etc/systemd/system/
cp "$SCRIPT_DIR/qdii-scheduler.service" /etc/systemd/system/

# 若安装目录非默认值，替换 unit 文件中的路径
if [ "$INSTALL_DIR" != "/opt/qdii-radar" ]; then
  sed -i "s|/opt/qdii-radar|$INSTALL_DIR|g" \
    /etc/systemd/system/qdii-web.service \
    /etc/systemd/system/qdii-scheduler.service
fi

systemctl daemon-reload
systemctl enable --now qdii-web qdii-scheduler

echo ""
echo "==> 部署完成！"
echo "    Web 服务:    http://<服务器IP>:8000"
echo "    查看日志:    journalctl -u qdii-web -f"
echo "                 journalctl -u qdii-scheduler -f"
echo "    查看状态:    systemctl status qdii-web qdii-scheduler"
