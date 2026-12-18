FROM python:3.12-slim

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

# 以非 root 用户运行（UID 1000 与大多数宿主机首个用户一致，方便 ./data 挂载写权限）。
# /data 需要写权限：认证 token、Markdown 报告、SQLite 历史都落在里面。
# 若宿主机 ./data 属主不同，请先执行：mkdir -p data && chown -R 1000:1000 data
RUN groupadd -g 1000 minotifier \
    && useradd -u 1000 -g minotifier -d /app -s /usr/sbin/nologin minotifier \
    && mkdir -p /data/auth /data/reports \
    && chown -R minotifier:minotifier /data

USER minotifier

EXPOSE 8080

# Web 后台默认随主进程启动（--no-web 模式下健康检查会失败，属预期）
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('WEB_PORT','8080')+'/login',timeout=4)" || exit 1

CMD ["python", "-m", "src.main"]
