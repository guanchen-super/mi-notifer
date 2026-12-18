#!/bin/sh
# 在威联通 NAS 的 SSH 终端运行；先安装 Container Station 并开启 SSH。
set -eu
cd "$(dirname "$0")"

if ! command -v docker >/dev/null 2>&1; then
  echo "未找到 docker：请先在 QTS 安装并启动 Container Station，并开启 NAS SSH 服务"
  exit 1
fi
if docker compose version >/dev/null 2>&1; then
  DC="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
  DC="docker-compose"
else
  echo "未找到 docker compose / docker-compose，请升级 Container Station"
  exit 1
fi

gen_token() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 12
  else
    dd if=/dev/urandom bs=12 count=1 2>/dev/null | od -An -tx1 | tr -d ' \n'
  fi
}

if [ ! -f .env ]; then
  cp .env.example .env
  echo "已从 .env.example 生成 .env"
fi

# WEB_SETUP_TOKEN 只能在启动前经环境变量注入：它用于首次设置 Web 密码，
# 而那时还没有账号，无法通过 Web 页面配置。缺就自动生成一个并写进 .env。
if ! grep -q '^WEB_SETUP_TOKEN=' .env 2>/dev/null; then
  TOKEN="$(gen_token)"
  printf '\nWEB_SETUP_TOKEN=%s\n' "$TOKEN" >> .env
  echo
  echo "已自动生成首次设置密码令牌（请保存）："
  echo "  WEB_SETUP_TOKEN=$TOKEN"
  echo
fi

echo "其余配置（数据源/HA Token/Bark Key）启动后都能在 Web 页面修改，无需编辑 .env"

# 从 compose 读取实际值，避免脚本提示与配置不一致
DATA_HOST="$(sed -n 's|.*-[[:space:]]*\([^:]*\):/data.*|\1|p' docker-compose.yml | head -1)"
[ -n "$DATA_HOST" ] || DATA_HOST="./data"
mkdir -p "$DATA_HOST" 2>/dev/null || echo "警告：无法创建 $DATA_HOST，请手动创建并授权"

# 访问端口：compose 里有 "宿主:容器" 映射就用左侧宿主端口；
# qnet 静态 IP 模式没有 ports，直接用容器内的 WEB_PORT（默认 80）。
# 容器内端口以 compose 的 environment 为准（它覆盖 env_file），
# 再把 .env 同步成同一个值，避免两处不一致导致提示与实际不符。
WEB_PORT="$(sed -n 's/^[[:space:]]*WEB_PORT:[[:space:]]*"\{0,1\}\([0-9][0-9]*\)"\{0,1\}.*/\1/p' docker-compose.yml | head -1)"
if [ -z "$WEB_PORT" ]; then
  WEB_PORT="$(sed -n 's/^WEB_PORT=//p' .env 2>/dev/null | head -1 | tr -d '\r')"
fi
[ -n "$WEB_PORT" ] || WEB_PORT=80
if grep -q '^WEB_PORT=' .env 2>/dev/null; then
  CURRENT_WEB_PORT="$(sed -n 's/^WEB_PORT=//p' .env | head -1 | tr -d '\r')"
  if [ "$CURRENT_WEB_PORT" != "$WEB_PORT" ]; then
    sed -i.bak "s/^WEB_PORT=.*/WEB_PORT=$WEB_PORT/" .env && rm -f .env.bak
    echo "已把 .env 的 WEB_PORT 同步为 $WEB_PORT（与 docker-compose.yml 一致）"
  fi
else
  printf '\nWEB_PORT=%s\n' "$WEB_PORT" >> .env
fi
ACCESS_PORT="$(sed -n 's|.*"\([0-9][0-9]*\):[0-9][0-9]*".*|\1|p' docker-compose.yml | head -1)"
[ -n "$ACCESS_PORT" ] || ACCESS_PORT="$WEB_PORT"
if [ "$ACCESS_PORT" = "80" ]; then PORT_SUFFIX=""; else PORT_SUFFIX=":$ACCESS_PORT"; fi

# 国内 NAS 直连 registry-1.docker.io 常因 IPv6 解析超时而构建失败。
# 若本地没有基础镜像，先从国内加速器拉取并打回原 tag，build 就不再访问 Docker Hub。
if ! docker image inspect python:3.12-slim >/dev/null 2>&1; then
  echo "本地缺少 python:3.12-slim，尝试从国内加速器预拉…"
  if docker pull docker.1ms.run/library/python:3.12-slim; then
    docker tag docker.1ms.run/library/python:3.12-slim python:3.12-slim
    echo "已从毫秒镜像拉取基础镜像"
  elif docker pull docker.xuanyuan.me/library/python:3.12-slim; then
    docker tag docker.xuanyuan.me/library/python:3.12-slim python:3.12-slim
    echo "已从轩辕镜像拉取基础镜像"
  else
    echo "预拉失败：请在 Container Station 的 docker.json 中配置 registry-mirrors 后重试"
  fi
fi

$DC up -d --build
echo
echo "部署完成，访问 http://<NAS-IP>$PORT_SUFFIX"
echo "若日志报 /data 无权限，执行： chown -R 1000:1000 $DATA_HOST"

# 端口自检：容器以 UID 1000 运行，绑定 80 依赖 compose 里的 sysctls。
# 不生效时应用会回退 8080，这里直接把情况打出来，省得用户对着空白页猜。
if command -v curl >/dev/null 2>&1; then
  echo
  echo "等待服务启动…"
  sleep 5
  if curl -fsS -o /dev/null "http://127.0.0.1:$ACCESS_PORT/login"; then
    echo "自检通过：Web 已在 $ACCESS_PORT 端口监听"
  else
    echo "警告：$ACCESS_PORT 端口无响应。若日志出现「无法绑定端口 80」，"
    echo "      说明 sysctls 未生效：改用 ports 映射 80:80，"
    echo "      或把 .env 的 WEB_PORT 改回 8080（此时 ports 写 80:8080）。"
    $DC logs --tail 20 minotifier 2>/dev/null || true
  fi
fi

echo "首次设置密码需要下面的令牌（也在容器日志里）："
grep '^WEB_SETUP_TOKEN=' .env || true
$DC logs minotifier 2>/dev/null | grep WEB_SETUP_TOKEN || true
