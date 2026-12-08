# QDII 额度雷达部署指南

生产环境运行 Web 与调度器两个进程，共享单机 SQLite。推荐一台靠近数据源的 Linux 主机；公网入口统一经过 Caddy HTTPS。普通基金页面公开，应用单独认证 `/analytics` 和 `/api/analytics/summary`。

## 通用准备

- Python 3.12+（systemd 方案）或 Docker Compose
- 域名 A/AAAA 记录已指向服务器
- 防火墙只开放 80/443，不开放 8000
- `data/` 位于本地持久磁盘；不要放在 NFS 或多主机共享卷

首次启动后执行一次清单与小批额度采集：

```bash
python scheduler.py fundlist
python scheduler.py quota --limit 20
```

确认结果后再运行完整 `quota`。官方公告可用 `python scheduler.py announcements --limit 20` 小批验证。

### 2 核 2G 采集参数

天天基金采集默认使用 4 个 HTTP worker、聚合 4 req/s，并由主线程每 50 条结果提交一个 SQLite 事务：

```dotenv
QDII_CONCURRENCY=4
QDII_RATE_LIMIT=4.0
QDII_DB_BATCH_SIZE=50
```

请求速率是所有 worker、两个页面和重试请求共享的总上限，不是每线程上限。建议先保持默认值观察至少 3 个完整采集轮次；确认无持续 429、超时或资源压力后，只把 `QDII_RATE_LIMIT` 调到 `5.0` 继续验证，不要同时提高线程数和速率。

需要回退时设置 `QDII_CONCURRENCY=1`。串行路径恢复逐只抓取和基金间 2 秒等待；环境变量修改后必须重启 scheduler 才生效。

## 方案一：systemd（推荐）

```bash
sudo ./deploy/systemd/install.sh /opt/qdii-radar
```

脚本创建低权限用户 `qdii`，启动 `qdii-web`、`qdii-scheduler` 和每日备份 timer。应用代码归 root，只允许 `qdii` 写 `data/` 与 `/var/backups/qdii-radar`。脚本不会覆盖服务器已有的 Caddy 主配置，而是写出 `/etc/caddy/qdii-radar.Caddyfile.example`。

配置 Caddy：

1. 将模板复制为 `/etc/caddy/qdii-radar.Caddyfile`，在主 `/etc/caddy/Caddyfile` 中加入 `import /etc/caddy/qdii-radar.Caddyfile`。
2. 创建 root 可写的 Caddy 环境文件并设置 `QDII_DOMAIN`；通过 Caddy systemd drop-in 的 `EnvironmentFile=` 加载它。
3. 执行 `sudo systemctl daemon-reload && sudo systemctl restart caddy`，再检查 `journalctl -u caddy`。

常用检查：

```bash
systemctl status qdii-web qdii-scheduler qdii-backup.timer
curl http://127.0.0.1:8000/health/live
curl http://127.0.0.1:8000/health/ready
journalctl -u qdii-scheduler -f
systemctl list-timers qdii-backup.timer
```

systemd 的 scheduler 会可选读取 `/etc/qdii-radar.env`。如需覆盖默认采集参数：

```bash
sudoedit /etc/qdii-radar.env
sudo chmod 0600 /etc/qdii-radar.env
sudo systemctl restart qdii-scheduler
journalctl -u qdii-scheduler -f
```

文件必须设置管理认证；缺少密码时普通页面仍可用，但管理接口会失败关闭并返回 503：

```dotenv
QDII_ADMIN_USERNAME=qdii
QDII_ADMIN_PASSWORD=<高强度随机密码>
```

采集参数非法时 scheduler 会启动失败并在日志中给出对应变量名。回到采集默认值可删除对应采集参数后重启服务。

Web 与 scheduler 都读取该文件。启用第一方访问统计时，使用至少 32 字节的随机密钥，并将合法取得的 GeoLite2 City MMDB 放到只允许管理员更新、`qdii` 可读的位置：

```dotenv
ANALYTICS_ENABLED=1
ANALYTICS_SECRET=<至少32字节随机值>
ANALYTICS_GEO_PROVIDER=maxmind
ANALYTICS_MMDB_PATH=/opt/qdii-radar/data/GeoLite2-City.mmdb
ANALYTICS_DETAIL_RETENTION_DAYS=35
ANALYTICS_AGGREGATE_RETENTION_DAYS=365
```

修改后执行 `sudo systemctl restart qdii-web qdii-scheduler`。MMDB 不存在时服务仍可启动，PV/UV、来源和设备照常统计，地域会显示为“未知”。数据库文件受供应商许可约束，不提交到 Git。

更新时重新运行安装脚本即可。它排除现有数据库、WAL/SHM 文件，不会用代码目录中的空库覆盖运行数据。

## 方案二：Docker Compose

创建仅管理员可读的 `.env`，其中管理密码由应用用于保护访问统计页面：

```dotenv
QDII_DOMAIN=qdii.example.com
QDII_ADMIN_USERNAME=qdii
QDII_ADMIN_PASSWORD=<高强度随机密码>
QDII_CONCURRENCY=4
QDII_RATE_LIMIT=4.0
QDII_DB_BATCH_SIZE=50
ANALYTICS_ENABLED=1
ANALYTICS_SECRET=<至少32字节随机值>
ANALYTICS_GEO_PROVIDER=maxmind
ANALYTICS_MMDB_PATH=/app/data/GeoLite2-City.mmdb
```

随后执行：

```bash
chmod 600 .env
mkdir -p data
sudo chown -R 1000:1000 data
docker compose up -d --build
docker compose ps
docker compose logs -f scheduler
```

修改采集参数后执行 `docker compose up -d scheduler` 重新创建 scheduler 容器。串行回退时将 `.env` 中的 `QDII_CONCURRENCY` 改为 `1` 后执行同一命令。

将合法取得的 GeoLite2 City 数据库保存为 `data/GeoLite2-City.mmdb`，确保容器内 UID 1000 可读。访问统计页为 `/analytics`，隐私说明为 `/privacy`。正式公开运营前应在隐私说明中补充处理者名称和联系方式。

Compose 不映射 Web 的 8000 端口，Web 和 scheduler 使用非 root、只读根文件系统，并各自带健康检查。不要把包含管理密码的 `docker compose config` 输出贴到工单或聊天中。

## 备份与恢复

systemd timer 使用 SQLite Online Backup API 创建一致性备份、执行 `quick_check`，默认保留 14 天：

```bash
sudo systemctl start qdii-backup.service
ls -l /var/backups/qdii-radar
```

Docker 方案可由宿主机 cron/systemd timer 定期执行：

```bash
docker compose exec -T scheduler python scripts/backup_db.py \
  --output-dir /app/data/backups --keep-days 14
```

不要在服务运行时直接 `cp` WAL 模式数据库。恢复前停止 Web 和调度器，保留当前文件，再用已通过完整性检查的备份替换数据库并恢复属主。

## 运维边界

- `/health/ready` 只证明 Web 可访问数据库；调度器健康检查还会识别卡住批次及长期无成功采集。
- `collect_log.no_data` 与 `fail` 含义不同：前者通常是源页面缺字段，后者是请求或解析失败。突然大幅升高时应暂停自动结论并检查源站契约。
- 外部定时器调整场内行情采集时刻时，给采集和静态导出任务设置相同的 `QDII_ETF_QUOTE_TIMES`（北京时间，如 `11:00,14:00`），以同步页面提示和快照时效判定。
- SQLite 适合当前单机部署。如果需要多副本 Web，可共享只读副本或先迁移 PostgreSQL；不要启动多个 scheduler 写同一 SQLite。
- 生产默认关闭 API 文档。本地调试可用 `QDII_DOCS=1 python app.py`。
- 生产默认关闭重复的 Uvicorn access log，由 Caddy 输出已掩码且删除搜索词的访问日志；本地调试如确需逐请求日志可设置 `QDII_ACCESS_LOG=1`。
