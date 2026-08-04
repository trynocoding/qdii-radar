# QDII 额度雷达 - 部署指南

本项目需要长期运行两个进程：

| 进程 | 命令 | 作用 |
|---|---|---|
| Web 服务 | `python app.py` | FastAPI 查询服务，本机监听 `127.0.0.1:8000`，经 Caddy 反代对外 |
| 调度器 | `python scheduler.py serve` | APScheduler 定时采集，交易时段每小时跑 |

数据存储为本地 SQLite 文件 `data/qdii-radar.db`，需持久化。

> **服务器位置**：采集目标是天天基金 / 广发 / 博时 / 易方达等**中国基金网站**，
> 建议部署在**国内 VPS**（阿里云 / 腾讯云轻量，2C2G 即可），访问稳定。
> 海外服务器容易被源站风控限流。

两套方案均以**非 root** 身份运行，并内置 **Caddy** 反向代理终止 TLS（自动 Let's Encrypt 证书）。二选一即可。

---

## 前置准备

1. 一台国内 Linux 服务器（Ubuntu / Debian / CentOS 均可）。
2. 放行 `80`/`443` 端口（云厂商安全组 + 服务器防火墙）；`8000` 仅本机回环，**不要**放行。
3. 准备一个指向服务器的域名（Caddy 据此自动签发证书）。
4. 安装 Git：`apt install -y git`（或 `yum install -y git`）。
5. 拉取代码：
   ```bash
   git clone <你的仓库地址> /opt/qdii-radar
   cd /opt/qdii-radar
   ```
6. 系统时区可选设为北京时间（调度器代码已硬编码 `Asia/Shanghai`，不依赖系统时区，但设了日志更直观）：
   ```bash
   timedatectl set-timezone Asia/Shanghai
   ```

---

## 方案一：systemd（推荐，自用单机最省心）

systemd 是 Linux 原生服务管理器，崩溃自动重启、日志走 journald。

### 一键安装

```bash
cd /opt/qdii-radar
sudo ./deploy/systemd/install.sh
```

脚本会自动完成：拷贝代码 -> 创建虚拟环境 -> 安装依赖 -> 初始化数据库 -> 创建低权限用户 `qdii` 并接管目录 -> 注册并启动两个 systemd 服务 -> 配置 Caddy 反代。

服务以 `qdii` 身份运行（**非 root**），Web 仅监听 `127.0.0.1:8000`，公网经 Caddy 终止 TLS 后反代；unit 文件已带 `ProtectSystem=strict` / `NoNewPrivileges` 等硬化项。

> 若已把代码 clone 到 `/opt/qdii-radar`，脚本会原地安装；clone 到别处时可传参指定目录：
> `sudo ./deploy/systemd/install.sh /srv/qdii`

> 若脚本未检测到 Caddy，会打印对应发行版的安装命令；安装后把 `/etc/caddy/Caddyfile` 中的域名改为你的域名，`sudo systemctl reload caddy` 即可。

### 常用命令

```bash
# 查看状态
systemctl status qdii-web qdii-scheduler

# 实时查看日志
journalctl -u qdii-web -f
journalctl -u qdii-scheduler -f

# 重启 / 停止 / 启动
sudo systemctl restart qdii-web qdii-scheduler
sudo systemctl stop   qdii-web qdii-scheduler
sudo systemctl start  qdii-web qdii-scheduler

# 临时手动采集一次（不影响定时任务）
cd /opt/qdii-radar && sudo -u qdii .venv/bin/python scheduler.py quota
```

### 更新代码

```bash
cd /opt/qdii-radar
git pull
.venv/bin/pip install -r requirements.txt   # 依赖若有变更
sudo chown -R qdii:qdii .                   # 新文件归 qdii
sudo systemctl restart qdii-web qdii-scheduler
```

### 卸载

```bash
sudo systemctl disable --now qdii-web qdii-scheduler
sudo rm /etc/systemd/system/qdii-web.service /etc/systemd/system/qdii-scheduler.service
sudo systemctl daemon-reload
sudo userdel qdii   # 可选
```

---

## 方案二：Docker Compose（环境隔离、可移植）

把 Caddy、Web 与调度器拆成三个容器，共享同一 `data` 卷持久化 SQLite。

### 前置

安装 Docker 与 Docker Compose 插件：
```bash
curl -fsSL https://get.docker.com | sh
```

### 启动

```bash
cd /opt/qdii-radar
# 设置域名(Caddy 据此自动签发 Let's Encrypt 证书)
export QDII_DOMAIN=qdii.example.com
# 容器内 web/scheduler 以非 root(uid 1000)运行, 需授权 data 卷
sudo chown -R 1000:1000 ./data
docker compose up -d --build      # 构建并后台启动 caddy + web + scheduler
```

> 公网仅暴露 Caddy 的 80/443，`web` 的 8000 不映射到宿主机。
> 未设 `QDII_DOMAIN` 时默认 localhost，Caddy 用内部 CA 自签（浏览器告警，仅本地验证）。

### 首次初始化数据库

镜像内 `db.py` 会自动建表（`CREATE TABLE IF NOT EXISTS`），首次启动即完成。
如需显式初始化或重置，可：
```bash
docker compose exec web python db.py
```

### 常用命令

```bash
# 查看运行状态
docker compose ps

# 实时查看日志
docker compose logs -f web
docker compose logs -f scheduler
docker compose logs -f caddy

# 重启 / 停止 / 启动
docker compose restart
docker compose down
docker compose up -d

# 临时手动采集一次
docker compose exec scheduler python scheduler.py quota
```

### 更新代码

```bash
cd /opt/qdii-radar
git pull
docker compose up -d --build
```

---

## 运维说明

### 备份与恢复

数据库已开启 WAL 模式（读不阻塞写，改善 web 读 + scheduler 写并发）。SQLite 为单文件，停服后直接复制即可冷备份：
```bash
# systemd 方案
cp /opt/qdii-radar/data/qdii-radar.db /backup/qdii-radar-$(date +%F).db

# Docker 方案
cp ./data/qdii-radar.db /backup/qdii-radar-$(date +%F).db
```
恢复时停掉服务，替换文件后重启即可。**不要在服务运行时直接复制**（可能拿到写一半的文件）；如需热备份可用 `sqlite3 data/qdii-radar.db ".backup '/backup/x.db'"`（WAL 模式下推荐此方式，自动 checkpoint，无需关心 `-wal`/`-shm` 附属文件）。

### 首次数据采集

部署完成后，看板与列表为空，需等调度器在交易时段自动采集，或手动触发一次全量：
```bash
# systemd
sudo -u qdii .venv/bin/python scheduler.py fundlist && sudo -u qdii .venv/bin/python scheduler.py quota

# Docker
docker compose exec scheduler python scheduler.py fundlist
docker compose exec scheduler python scheduler.py quota
```
全量代销采集约 25 分钟（739 只 × 2s）。

### HTTPS / 反向代理（已内置 Caddy）

两套方案均已内置 Caddy 作为 TLS 反向代理，自动签发并续期 Let's Encrypt 证书，无需手动 certbot：

- **Docker**：`docker compose` 自带 `caddy` 服务，设 `QDII_DOMAIN` 即可。
- **systemd**：`install.sh` 自动写入 `/etc/caddy/Caddyfile`；未装 Caddy 时打印安装命令。

Caddy 配置见 `Caddyfile`（根目录用于 Docker、`deploy/systemd/Caddyfile` 用于裸机），把域名改为你的即可。公网仅放行 80/443，Web 的 8000 仅本机回环，不直接暴露。

### 开发时开启接口文档

生产默认关闭 `/docs`、`/redoc`、`/openapi.json`（避免接口结构泄露）。本地开发需要 Swagger 时：
```bash
QDII_DOCS=1 python app.py          # 裸机
docker compose exec -e QDII_DOCS=1 web sh -c 'python app.py'   # 容器(临时)
```

---

## 两种方案对比

| 维度 | systemd | Docker Compose |
|---|---|---|
| 依赖 | 仅 Python（系统自带） + Caddy | 需装 Docker（Caddy 走容器） |
| 启动速度 | 快 | 略慢（首次构建镜像） |
| 环境隔离 | 弱（依赖系统 Python） | 强（容器封闭） |
| 迁移复现 | 需重装依赖 | 换机器直接 `compose up` |
| 运行权限 | 非 root(qdii) + systemd 硬化 | 非 root(uid 1000) + cap_drop |
| TLS | Caddy（systemd 服务） | Caddy（容器） |
| 日志 | journald | `docker compose logs` |
| 适合 | 长期自用、求简 | 重环境隔离 / 频繁迁移 |

自用单机推荐 **systemd**；若服务器上还跑别的项目、想隔离环境，用 **Docker Compose**。
