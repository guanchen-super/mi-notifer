# 锁 Debian 发行版（bookworm）：裸 python:3.12-slim 会随上游从 bookworm 切到
# trixie，apt 源与 tzdata 路径都可能变，NAS 上重建镜像时就会莫名构建失败。
# 注意 dist/*.sh 的国内加速器预拉用的是同一个 tag，改这里必须同步改那两个脚本。
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# python:3.12-slim 基于 debian bookworm-slim，默认**不含** tzdata。
# 只设 TZ 环境变量没有用：glibc 需要 /usr/share/zoneinfo 才能解析时区，
# 否则容器内 datetime.now() 一律按 UTC 走，报告/事件/心跳时间全部早 8 小时。
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && ln -snf "/usr/share/zoneinfo/${TZ}" /etc/localtime \
    && echo "${TZ}" > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
COPY config/ ./config/
# 配置目录是挂载点，会遮住镜像里的 /app/config；内置默认配置另存一份，
# 供 entrypoint 在宿主机没有 config.yaml 时播种（否则 Docker 会把挂载点建成目录）。
COPY config/config.example.yaml /app/config.default.yaml
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# 以非 root 用户运行（UID 1000 与大多数宿主机首个用户一致，方便 ./data 挂载写权限）。
# /data 需要写权限：认证 token、Markdown 报告、SQLite 历史都落在里面。
# 若宿主机 ./data 属主不同，请先执行：mkdir -p data && chown -R 1000:1000 data
RUN groupadd -g 1000 mi-notifier \
    && useradd -u 1000 -g mi-notifier -d /app -s /usr/sbin/nologin mi-notifier \
    && mkdir -p /data/auth /data/reports \
    && chown -R mi-notifier:mi-notifier /data

USER mi-notifier

EXPOSE 80 8080

# Web 后台默认随主进程启动（--no-web 模式下健康检查会失败，属预期）。
# 端口由 WEB_PORT 决定（默认 80）；绑不上低端口时应用会回退 8080，
# 所以探测脚本按 80 → 8080 依次尝试。
# 探测的是 /healthz：除了端口，还要求最近一次检测没有超过两个周期——
# 调度线程卡死时 docker ps 会直接显示 unhealthy，不必等 24 小时心跳。
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD ["python", "-m", "src.healthcheck"]

# 目录挂载下宿主机缺 config.yaml 时，entrypoint 会先从内置默认配置播种再启动
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["python", "-m", "src.main"]
