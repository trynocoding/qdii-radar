# 公网访问统计与地域分布方案

> 状态：已按“直接暴露 Caddy + 本地 MMDB”实现，待部署验证
>
> 适用部署：2 核 CPU、2 GiB 内存的单机公网服务
>
> 主要范围：Caddy、FastAPI、SQLite、首页埋点与独立访问统计页
>
> 核心目标：以最低资源和隐私成本统计真实页面访问量、近似独立访客、来源、设备及省级地域分布

---

## 1. 结论摘要

本项目不直接引入 GA4、Matomo 或自建 Umami。推荐在现有 FastAPI 与 SQLite 内实现第一方、无 Cookie、按日聚合的轻量访问统计：

1. 浏览器完成首页加载后，向同源 `POST /api/analytics/pageview` 发送一次不超过 1 KiB 的 beacon。
2. 服务端从可信代理取得客户端 IP，只在内存中完成地域推断和访客哈希，业务数据库不保存原始 IP 或完整 User-Agent。
3. 国内展示“IP 推测省份”，境外展示国家；不采集城市、经纬度和浏览器定位。
4. 访客标识使用服务端密钥和月度盐生成 HMAC，不使用 Cookie，不跨月稳定追踪。
5. 明细只保留“每天每个近似访客一行”35 天；长期仅保留按日、地域、来源和设备聚合的数据。
6. 访问统计放在独立受保护页面，不继续挤占基金业务首页。
7. Caddy 访问日志继续用于错误率、延迟和安全排查，不用其请求行数计算 PV；同时对日志 IP 做掩码并设置保留上限。

该方案复用现有 SQLite，不增加 Node.js、PostgreSQL 或新的常驻容器，符合当前 2 核 2G 资源边界。

---

## 2. 已确认的源码与部署事实

### 2.1 当前已有访问日志，但没有访问分析

- Docker 与 systemd 两套 Caddyfile 都启用了 `log`，Caddy 会记录首页、API、健康检查等每个 HTTP 请求。
- Caddy 是日志生产者，不负责聚合 PV、UV、地域或来源报表。
- 当前配置没有专用日志文件、项目级保留策略或 IP 掩码；Docker 下主要进入容器日志，systemd 下主要进入 journal。

因此“已经有日志”不等于“已经有用户统计”，而且原始日志的隐私和磁盘边界也需要同步治理。

### 2.2 请求数不能作为页面访问量

首页初始化会调用：

```text
GET /
GET /api/stats
GET /api/dashboard
GET /api/trends
GET /api/qdii
```

一次正常打开至少产生 5 个本站请求，后续筛选、排序、分页还会继续请求 `/api/qdii`。若直接统计 Caddy 日志行数，访问量会被明显放大。健康检查和机器人访问也会造成额外噪声。

### 2.3 应用已有真实 IP 提取路径

`app.py::_client_ip()` 优先读取 `X-Forwarded-For` 首段，否则使用连接 IP。当前生产约束是 Web 8000 不对公网开放，由 Caddy 统一反向代理，因此该路径可以复用。

若未来增加 Cloudflare 或云 CDN，必须先限制源站只接受受信代理流量并配置可信代理链；不能直接信任公网客户端自行提交的地域 Header 或 `X-Forwarded-For`。

### 2.4 当前不允许浏览器定位

Caddy 和 FastAPI 都返回：

```text
Permissions-Policy: geolocation=()
```

本方案保持该安全策略，不申请 GPS/浏览器地理位置权限。省份只能由公网 IP 粗略推断，不代表用户居住地或实际所在地。

### 2.5 资源与持久化边界

- Web、scheduler 共用单机 SQLite，数据库已使用 WAL 与 busy timeout。
- Docker 中 Web、scheduler 各限制 512 MiB，Caddy 限制 128 MiB。
- 容器根文件系统只读，只有 `data/` 可持久写入。
- 普通基金页面公开；应用在缓存之前校验 `/analytics` 与统计汇总 API 的独立管理员认证。

---

## 3. 指标定义

所有页面和 API 必须使用同一口径，避免展示数字彼此不一致。

| 指标 | 定义 | 备注 |
|---|---|---|
| PV | 成功接收并持久化的一次首页 pageview beacon | API 请求、健康检查不计入 |
| 今日 UV | 当日不同 `visitor_hash` 数量 | 近似值，不是实名用户数 |
| 本月 UV | 本月不同月度 `visitor_hash` 数量 | 月初轮换盐，不能跨月精确去重 |
| 7/30 日 PV | 对相应自然日 PV 求和 | 可准确累计 |
| 省份分布 | 国内访客按 IP 推测的一级行政区聚合 | 显示“未知”；不承诺精确 |
| 国家分布 | 非中国访客按国家代码聚合 | 港澳台单独展示，不并入省份 |
| 来源 | `direct/search/social/referral/internal/unknown` | 只存来源域名或分类，不存完整 URL |
| 设备 | `desktop/mobile/tablet/other` | 只存粗分类，不存完整 User-Agent |

下列内容不进入 P0：

- 城市、经纬度、运营商、精确网络位置；
- 姓名、账号、完整 IP、完整 User-Agent；
- 跨月稳定访客 ID、广告 ID、浏览器指纹；
- 基金搜索框原文；
- 跳出率、停留时间。当前是单页应用，只有一个 pageview 时这两个指标会失真；需要另行设计交互事件才能解释。

### 3.1 UV 的误差边界

`visitor_hash` 建议使用：

```text
HMAC-SHA256(server_secret, YYYY-MM + normalized_ip + coarse_user_agent)
```

- 同一 NAT 下、User-Agent 相同的多人可能被低估；
- 用户更换网络或设备可能被高估；
- VPN、代理和移动网络出口会影响 UV 与地域；
- 月度盐轮换会使跨月窗口的 UV 不能精确去重。

页面必须标注“近似 UV”，不能将其描述为真实用户或注册用户。

---

## 4. 总体架构

```text
浏览器加载首页
      |
      | navigator.sendBeacon，同源、一次
      v
POST /api/analytics/pageview
      |
      +--> 校验 Origin / Content-Type / 小于 1 KiB / 频率限制
      +--> 可信代理提取 IP
      +--> 地域提供者：当前为本地 MMDB；CDN Header 仅保留为未来方向
      +--> IP + 粗粒度 UA + 月度盐 -> visitor_hash
      +--> Referrer 仅保留域名并分类
      |
      v
analytics_visitor_day（35 天）
      |
      +--> 每日压缩
      v
analytics_daily + analytics_dimension_daily（长期聚合）
      |
      v
受保护的 /analytics 与 /api/analytics/summary

Caddy access log ----------------> 4xx/5xx、响应时间、安全排障
```

埋点失败、地域库缺失或统计库写入失败不得影响基金页面和业务 API。前端不等待 beacon 响应，服务端异常只记运维日志。

---

## 5. 地域提供者

地域解析设计为可插拔接口，避免绑定某一家公有云：

```python
class GeoProvider:
    def lookup(ip, headers) -> GeoResult:
        # country_code, region_code, region_name, source
```

### 5.1 Cloudflare/云 CDN Header

适用于域名已接入可信 CDN 的部署：

- 国家可读取 Cloudflare `CF-IPCountry`；
- 省/州读取受管 Visitor Location Headers 提供的 region 字段；
- 只有源站已限制为 CDN 回源，且代理会覆盖客户端同名 Header 时才能信任；
- 不读取或保存经纬度，即使 CDN 已提供。

优点是应用无需维护地域数据库；缺点是与 CDN 部署耦合。正式编码前需按实际云厂商文档确定 Header 名称和可信代理配置。

### 5.2 本地 MMDB

适用于公有云主机直接对外提供 Caddy 的部署：

- 将 GeoLite2 City 或经审核的同类 MMDB 以只读文件挂载；
- 使用一级 subdivision 的 ISO code/name 作为省份；
- 地域库缺失、过期或查不到时返回 `unknown`，不能调用在线 IP 查询接口兜底；
- 更新数据库必须走独立运维流程，记录数据版本和更新时间。

当前本地开发环境使用免费的 DB-IP City Lite MMDB。该数据库按月更新、
兼容 MaxMind DB 2.0 读取器，但覆盖率和精度低于商业版，并依据
CC BY 4.0 要求在展示地域结果的页面链接署名 DB-IP。数据库文件仍属于
运行时资产，不进入 Git。

建议配置：

```dotenv
ANALYTICS_ENABLED=0
ANALYTICS_SECRET=<至少32字节随机值>
ANALYTICS_GEO_PROVIDER=none       # none / maxmind
ANALYTICS_MMDB_PATH=/app/data/GeoLite2-City.mmdb
ANALYTICS_DETAIL_RETENTION_DAYS=35
```

`ANALYTICS_ENABLED=1` 时若密钥缺失必须启动失败；地域提供者不可用时可以继续统计 PV/UV，但地域统一记为“未知”并在管理页告警。

### 5.3 展示原则

- 页面标题使用“IP 推测地域分布”，不能写成“用户所在地”；
- 国内按省级展示，境外按国家展示；
- VPN、代理、移动运营商出口可能导致跨省偏差；
- 默认使用横向条形图，不急于引入中国地图和额外 GeoJSON；
- UV 小于 5 的地域合并为“其他”，同时保留“未知”占比作为数据质量指标。

---

## 6. 数据模型草案

### 6.1 近期待去重数据

```sql
CREATE TABLE analytics_visitor_day (
    day             TEXT NOT NULL,
    visitor_hash    TEXT NOT NULL,
    country_code    TEXT NOT NULL DEFAULT 'unknown',
    region_code     TEXT NOT NULL DEFAULT 'unknown',
    region_name     TEXT NOT NULL DEFAULT '未知',
    referrer_group  TEXT NOT NULL DEFAULT 'unknown',
    referrer_domain TEXT,
    device_type     TEXT NOT NULL DEFAULT 'other',
    pageviews       INTEGER NOT NULL DEFAULT 1,
    first_seen_at   TEXT NOT NULL,
    last_seen_at    TEXT NOT NULL,
    PRIMARY KEY(day, visitor_hash)
);
CREATE INDEX idx_analytics_visitor_day_region
    ON analytics_visitor_day(day, country_code, region_code);
```

同一访客当日再次访问时只更新 `pageviews` 和 `last_seen_at`，不新增逐请求事件行。地域、来源和设备使用该访客当天首次观测值，口径保持稳定。

### 6.2 长期日聚合

```sql
CREATE TABLE analytics_daily (
    day TEXT PRIMARY KEY,
    pageviews INTEGER NOT NULL,
    visitors INTEGER NOT NULL
);

CREATE TABLE analytics_dimension_daily (
    day TEXT NOT NULL,
    dimension TEXT NOT NULL,       -- region / country / referrer / device
    value TEXT NOT NULL,
    pageviews INTEGER NOT NULL,
    visitors INTEGER NOT NULL,
    PRIMARY KEY(day, dimension, value)
);
```

每次成功 pageview 在同一 SQLite 事务内更新访客日表、日总计和维度日聚合；首次出现的日访客才增加 UV，重复访问只增加 PV。每日低峰执行保留清理。明细保留 35 天，聚合默认保留 365 天；后续如需更长趋势，只调整聚合保留期，不延长访客哈希保留期。

表结构由 `db.py` 按当前 schema 直接创建，不另建第二个 SQLite 文件。开发期结构变更后重建数据库，不维护旧库迁移；备份脚本随主库自动覆盖这些表。

---

## 7. 采集接口与防滥用

### 7.1 Beacon 请求

建议负载只包含：

```json
{
  "path": "/",
  "referrer": "https://example.com/"
}
```

服务端规则：

1. 只接受 `POST`、同源 Origin 和 JSON/Beacon 支持的固定 Content-Type；
2. 请求体上限 1 KiB，字段长度和枚举严格限制；
3. `path` P0 只接受 `/`；
4. referrer 解析后只保存规范化 hostname，立即丢弃 path、query、fragment；
5. IP 和 User-Agent 只能取服务器收到的请求信息，不能接受客户端上传；
6. 复用并收紧现有 API 限流，单 IP 每分钟 pageview 上限建议 10；
7. 已知健康检查、预览工具、无头探测和主流机器人不计入；无法可靠识别的机器人作为误差披露；
8. 成功与重复访问均返回 `204 No Content`，不向客户端返回访客 ID。

### 7.2 访问来源

P0 分类：

- 空 referrer：`direct`；
- 与本站同域：`internal`；
- 已知搜索引擎域名：`search`；
- 已知社交域名：`social`；
- 其他合法外部域名：`referral`；
- 无法解析：`unknown`。

只展示来源分类与 Top 域名。暂不保存 UTM term、搜索词或任意查询参数。

---

## 8. 查询 API 与页面原型

访问统计不放进现有基金业务首页，新增独立页面：

```text
GET /analytics
GET /api/analytics/summary?range=7d|30d|month
```

页面结构：

```text
[今日 PV] [今日近似 UV] [本月近似 UV] [未知地域占比]

[近 30 日 PV / 日 UV 趋势]

[IP 推测省份 Top 10 横向条形图] [境外国家分布]

[访问来源分类 / Top 域名] [设备分布]

数据说明：无 Cookie；省份来自 IP 粗略推断；详细访客哈希保留 35 天。
```

接口只返回聚合数字，不返回 `visitor_hash`、单访客时间、IP 或 User-Agent。应用只对 `/analytics` 和查询 API 执行 HTTP Basic 管理认证，采集 POST 保持公开但限流；缺少管理密码时两个查询入口失败关闭并返回 503。

---

## 9. Caddy 日志治理

业务数据库不保存 IP 并不代表系统没有保存 IP；当前 Caddy access log 仍包含连接地址。P0 必须同时处理：

- 对日志中的 `remote_ip`、`client_ip` 使用 Caddy `ip_mask`；
- 从 Caddy URI 日志删除基金检索参数 `q`，并关闭重复的 Uvicorn access log，避免搜索内容进入容器日志或 journal；
- 保持 Authorization、Cookie 等敏感 Header 的默认脱敏，不启用 credential logging；
- Docker 配置日志 `max-size` / `max-file`，systemd 部署确认 journald 保留上限；
- 访问日志只用于 4xx/5xx、时延、安全与容量分析；
- 不把 access log 导入访问统计表，不长期保存原始日志做用户画像。

日志脱敏后仍能进行错误率和接口性能分析；地域解析发生在应用请求处理时，不依赖脱敏后的日志。

---

## 10. 隐私与合规边界

完整 IP 和可持续访客标识按个人信息风险进行保守治理：

- 新增公开、易访问的隐私说明，告知处理目的、信息种类、处理方式、保存期限和联系渠道；
- 只为访问统计处理 IP，不用于广告、推荐、画像或与基金行为关联；
- 原始 IP 仅在单次请求内存中使用，随后丢弃；
- HMAC 是去标识化而非绝对匿名，仍需限制访问和保留期；
- 统计管理页面与 API 不公开；
- 详细哈希 35 天后删除，长期只保留无法回溯个人的聚合数字；
- 可配置尊重 `Sec-GPC: 1` 或项目自有退出开关，退出后不发送 beacon；
- 若采用境外 SaaS/CDN，需要另行评估委托处理和跨境提供，不能沿用本地自建结论。

《个人信息保护法》第十七条要求告知目的、方式、种类和保存期限，第十九条要求保存期限为实现目的所必要的最短时间。本设计不替代正式法律意见，但实现和部署不得绕过这些最低边界。

---

## 11. 资源与性能预算

P0 不新增常驻服务：

- 每次真实页面访问最多一次小型 SQLite UPSERT；
- 不为 `/api/*` 请求写访问统计；
- 不保存逐请求事件流，表行数上限约为 `日 UV × 35`；
- 地域数据库只读挂载，查询失败时降级为 `unknown`；
- beacon 异步发送，不增加首页关键渲染路径；
- 统计失败不影响基金查询；
- Web 容器 512 MiB 限额保持不变，真实部署验证 RSS 增量、SQLite busy 和写延迟后再决定是否调优。

若访问量上升到持续每秒数十个 pageview 或需要多副本 Web，应停止向共享 SQLite 直接写统计，迁移到独立分析服务或消息队列；这不属于当前 2 核 2G 单机范围。

---

## 12. 分阶段实施

### P0：基础访问统计

1. 增加配置、幂等 schema 与 35 天清理。
2. 实现 pageview beacon、月度 HMAC、限流和机器人排除。
3. 实现 `none` 与本地 MMDB 地域提供者；CDN Header 适配保留接口。
4. 实现 PV、今日/本月 UV、省份/国家、来源和设备聚合。
5. 新增受保护的 `/analytics` 页面与汇总 API。
6. 同步修改 Docker/systemd Caddy 日志脱敏和保留策略。
7. 新增隐私说明。

### P1：可选增强

- 按实际公有云/CDN接入可信地域 Header；
- 首页增加访问统计入口，但只对管理员可见；
- 增加省份图形化地图；
- 增加经明确评审的匿名交互事件，例如“使用快捷指数筛选”“展开基金详情”，不记录基金搜索原文；
- 导出按日聚合 CSV。

### P2：规模化边界

当 SQLite 写入或单机部署不再满足时，评估 Umami Cloud、独立自建分析服务或云日志分析。自建 Umami 需要 Node.js 与 PostgreSQL，不应直接叠加到当前 2G 主机。

---

## 13. 验收标准

### 功能

- 首次打开页面只增加 1 PV，初始化的 4 个 API 请求不增加 PV；
- 同一月度盐、同一天、相同测试 IP/UA 多次访问只增加 1 UV，PV 正确累加；
- 不同测试省份、国家、来源和设备进入正确分组；
- 地域库不可用时 PV/UV 正常，地域进入“未知”；
- `/analytics` 不返回任何访客级字段；
- 35 天明细清理和长期日聚合幂等；
- 页面、API、Caddy 日志均不出现完整测试 IP、完整 User-Agent 或完整 referrer URL。

### 安全与隐私

- 伪造 CDN 地域 Header 在非可信代理模式下无效；
- beacon 超长负载、非法 Origin、非法 path、超频请求被拒绝；
- 统计查询保持管理员保护；
- `ANALYTICS_ENABLED=1` 且密钥缺失时启动失败；
- 统计写入异常不影响基金页面和核心 API。

### 性能

- 现有完整单元测试全部通过；
- 真实低流量验证无持续 `database is locked`；
- 首页无同步等待统计请求；
- Web RSS 保持在容器 512 MiB 限额内并留有明确余量；
- 数据库明细行数随保留清理稳定，不无限增长。

---

## 14. 已确认的实现决策与部署待办

1. 已通过 SSH 确认正式域名由 Docker Caddy 直接监听公网 80/443，Web 8000 未发布，因此实现选择本地 MMDB，不信任 CDN 地域 Header。
2. 普通页面不认证；访问统计页和汇总 API 使用应用层独立管理认证，只返回聚合结果。
3. 页面展示今日近似 UV、本月近似 UV，并为 7 日、30 日和本月提供聚合查询。
4. 详细访客哈希默认保留 35 天，按日聚合默认保留 365 天。
5. 本地开发环境使用 DB-IP City Lite；远端当前没有 MMDB。稳定版部署前需合法取得 GeoLite2 City 或 DB-IP City Lite，并通过 `ANALYTICS_MMDB_PATH` 指向该文件。缺库时 PV/UV、来源和设备仍正常，地域统一记为未知。
6. 正式公开运营前仍需在 `/privacy` 补充处理者名称与联系渠道。

---

## 15. 参考资料

- Caddy access log 与 IP 掩码：<https://caddyserver.com/docs/caddyfile/directives/log>
- Caddy 结构化日志与消费边界：<https://caddyserver.com/docs/logging>
- Umami 指标、地域来源与不保存 IP 的说明：<https://docs.umami.is/docs/metric-definitions>
- Umami 自建依赖：<https://docs.umami.is/docs/install>
- Cloudflare IP Geolocation：<https://developers.cloudflare.com/network/ip-geolocation/>
- Google 关于 IP 地域为近似值的说明：<https://support.google.com/analytics/answer/6160484?hl=en>
- DB-IP Lite 下载与 CC BY 4.0 署名要求：<https://db-ip.com/db/lite.php>
- DB-IP City Lite MMDB 格式：<https://db-ip.com/db/format/ip-to-city-lite/mmdb.html>
- 《中华人民共和国个人信息保护法》：<https://www.npc.gov.cn/npc/c2/c30834/202108/t20210820_313088.html>
