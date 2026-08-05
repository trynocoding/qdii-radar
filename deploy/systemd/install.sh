#!/usr/bin/env bash
# QDII Radar - systemd 部署一键安装脚本
#
# 用法:
#   sudo ./deploy/systemd/install.sh              # 安装到 /opt/qdii-radar
#   sudo ./deploy/systemd/install.sh /srv/qdii    # 安装到指定目录
#
# 功能: 拷贝代码 -> 创建 venv -> 装依赖 -> 初始化库 -> 创建低权限运行用户
#       -> 注册并启动 systemd 服务 -> 配置 Caddy 反代(终止 TLS)
set -euo pipefail

INSTALL_DIR="${1:-/opt/qdii-radar}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"

echo "==> 项目源目录: $PROJECT_ROOT"
echo "==> 安装目录:   $INSTALL_DIR"

# ---- 0. 依赖检查 ----
command -v python3 >/dev/null 2>&1 || { echo "错误: 未找到 python3"; exit 1; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,12) else 1)' \
  || { echo "错误: 需要 Python >= 3.12"; exit 1; }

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
    --exclude='data/*.db-wal' --exclude='data/*.db-shm' \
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

# ---- 4. 创建低权限运行用户；代码 root 只读，仅 data/备份目录可写 ----
if ! id -u qdii >/dev/null 2>&1; then
  echo "==> 创建系统用户 qdii"
  useradd --system --no-create-home --shell /usr/sbin/nologin qdii
fi
chown -R root:root "$INSTALL_DIR"
install -d -o qdii -g qdii -m 0750 "$INSTALL_DIR/data" /var/backups/qdii-radar
chown -R qdii:qdii "$INSTALL_DIR/data"

# ---- 5. 安装 systemd 服务单元 ----
echo "==> 注册 systemd 服务"
cp "$SCRIPT_DIR/qdii-web.service" /etc/systemd/system/
cp "$SCRIPT_DIR/qdii-scheduler.service" /etc/systemd/system/
cp "$SCRIPT_DIR/qdii-backup.service" /etc/systemd/system/
cp "$SCRIPT_DIR/qdii-backup.timer" /etc/systemd/system/

# 若安装目录非默认值，替换 unit 文件中的路径
if [ "$INSTALL_DIR" != "/opt/qdii-radar" ]; then
  sed -i "s|/opt/qdii-radar|$INSTALL_DIR|g" \
    /etc/systemd/system/qdii-web.service \
    /etc/systemd/system/qdii-scheduler.service \
    /etc/systemd/system/qdii-backup.service
fi

systemctl daemon-reload
systemctl enable --now qdii-web qdii-scheduler qdii-backup.timer

# ---- 6. 配置 Caddy 反向代理 (终止 TLS, 自动 Let's Encrypt) ----
echo "==> 配置 Caddy 反向代理"
CADDYFILE_DST="/etc/caddy/qdii-radar.Caddyfile.example"
if command -v caddy >/dev/null 2>&1; then
  mkdir -p /etc/caddy
  cp "$SCRIPT_DIR/Caddyfile" "$CADDYFILE_DST"
  echo "    未覆盖现有 /etc/caddy/Caddyfile；安全模板写入 $CADDYFILE_DST"
  echo "    设置 QDII_DOMAIN 后导入模板并校验配置，再 reload Caddy"
  echo "    在 /etc/qdii-radar.env 设置 QDII_ADMIN_PASSWORD 保护 /analytics"
else
  # 未装 caddy: 复制配置到安装目录备查, 并按发行版打印安装指引
  cp "$SCRIPT_DIR/Caddyfile" "$INSTALL_DIR/Caddyfile"
  echo "    未检测到 caddy, 已把 Caddyfile 复制到 $INSTALL_DIR/Caddyfile"
  echo "    公网 HTTPS 需先安装 caddy:"
  if command -v dnf >/dev/null 2>&1; then
    echo "      sudo dnf install -y 'dnf-command(copr)' && sudo dnf copr enable @caddy/caddy && sudo dnf install -y caddy"
  elif command -v apt >/dev/null 2>&1; then
    echo "      sudo apt install -y debian-keyring debian-archive-keyring apt-transport-https curl"
    echo "      curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg"
    echo "      curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.sh' | sudo bash"
    echo "      sudo apt install -y caddy"
  else
    echo "      参考: https://caddyserver.com/docs/install"
  fi
  echo "    安装后请按 deploy/README.md 配置域名、密码哈希并导入 Caddy 模板"
fi

echo ""
echo "==> 部署完成！"
echo "    Web 服务(本机):  http://127.0.0.1:8000  (仅本机回环, 不对外)"
echo "    公网访问:        经 Caddy 反代 https://<你的域名>"
echo "    查看日志:        journalctl -u qdii-web -f"
echo "                     journalctl -u qdii-scheduler -f"
echo "    查看状态:        systemctl status qdii-web qdii-scheduler"
echo "    Caddy 安全模板:  $CADDYFILE_DST (不会覆盖服务器现有站点配置)"
echo "    防火墙:          放行 80/443, 无需放行 8000"
