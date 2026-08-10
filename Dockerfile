# QDII 额度雷达 - 运行镜像
# Web 服务与定时调度器共用此镜像，由 docker-compose 分别启动
FROM python:3.12-slim

# 时区与运行环境
ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# 安装时区数据并设置系统时区（调度器代码已硬编码 Asia/Shanghai，
# 此处仅为让容器内 date / 日志时间与北京时间一致）
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 先复制依赖清单单独安装，利用 Docker 层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 复制应用代码
COPY app.py analytics.py config.py db.py market_sessions.py quota_store.py \
    scheduler.py snapshots.py tracking_targets.py ./
COPY collectors/ ./collectors/
COPY templates/ ./templates/
COPY scripts/ ./scripts/
# GeoIP 地域库(DBIP/GeoLite2 兼容 MMDB): 只读静态资源, 打入镜像便于部署;
# 文件不进 Git(见 geoip/.gitignore), 缺失时地域降级为"未知", 不影响 PV/UV。
COPY geoip/ /app/geoip/

# data 目录由 compose 挂载卷持久化，此处仅占位
RUN mkdir -p data \
    && useradd --system --uid 1000 --no-create-home --shell /usr/sbin/nologin qdii \
    && chown -R qdii:qdii /app

# 以非 root 身份运行: 即便应用层被攻破, 容器内也无 root 权限
USER qdii

EXPOSE 8000

# 默认启动 Web 服务；scheduler 服务在 compose 中用 command 覆盖
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2", "--loop", "uvloop", "--http", "httptools", "--no-access-log", "--timeout-keep-alive", "5", "--backlog", "1024", "--limit-concurrency", "256"]
