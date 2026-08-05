# QDII 额度雷达部署指南

生产环境运行 Web 与调度器两个进程，共享单机 SQLite。推荐一台靠近数据源的 Linux 主机；Web 不应直接暴露，公网入口统一经过 Caddy HTTPS 与 Basic Auth。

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

## 方案一：systemd（推荐）

```bash
sudo ./deploy/systemd/install.sh /opt/qdii-radar
```

脚本创建低权限用户 `qdii`，启动 `qdii-web`、`qdii-scheduler` 和每日备份 timer。应用代码归 root，只允许 `qdii` 写 `data/` 与 `/var/backups/qdii-radar`。脚本不会覆盖服务器已有的 Caddy 主配置，而是写出 `/etc/caddy/qdii-radar.Caddyfile.example`。

配置 Caddy：

1. 运行 `caddy hash-password`，按提示输入访问密码并保存输出哈希；不要把明文密码写入配置或命令历史。
2. 将模板复制为 `/etc/caddy/qdii-radar.Caddyfile`，在主 `/etc/caddy/Caddyfile` 中加入 `import /etc/caddy/qdii-radar.Caddyfile`。
3. 创建 root 可写的 Caddy 环境文件，设置 `QDII_DOMAIN` 和 `QDII_PASSWORD_HASH`；通过 Caddy systemd drop-in 的 `EnvironmentFile=` 加载它，并限制文件权限。
4. 执行 `sudo systemctl daemon-reload && sudo systemctl restart caddy`，再检查 `journalctl -u caddy`。

常用检查：

```bash
systemctl status qdii-web qdii-scheduler qdii-backup.timer
curl http://127.0.0.1:8000/health/live
curl http://127.0.0.1:8000/health/ready
journalctl -u qdii-scheduler -f
systemctl list-timers qdii-backup.timer
```

更新时重新运行安装脚本即可。它排除现有数据库、WAL/SHM 文件，不会用代码目录中的空库覆盖运行数据。

## 方案二：Docker Compose

生成 Caddy 密码哈希并写入仅管理员可读的 `.env`：

```dotenv
QDII_DOMAIN=qdii.example.com
QDII_PASSWORD_HASH='$2a$14$replace_with_caddy_hash'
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

Compose 不映射 Web 的 8000 端口，Web 和 scheduler 使用非 root、只读根文件系统，并各自带健康检查。bcrypt 哈希必须像上例一样使用单引号，避免 `$` 被插值；用 `docker compose config` 检查时不要把输出贴到工单或聊天中。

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
- SQLite 适合当前单机部署。如果需要多副本 Web，可共享只读副本或先迁移 PostgreSQL；不要启动多个 scheduler 写同一 SQLite。
- 生产默认关闭 API 文档。本地调试可用 `QDII_DOCS=1 python app.py`。
