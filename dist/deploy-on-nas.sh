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
HOST_PORT="$(sed -n 's|.*"\([0-9][0-9]*\):8080".*|\1|p' docker-compose.yml | head -1)"
[ -n "$DATA_HOST" ] || DATA_HOST="./data"
[ -n "$HOST_PORT" ] || HOST_PORT=8080
mkdir -p "$DATA_HOST" 2>/dev/null || echo "警告：无法创建 $DATA_HOST，请手动创建并授权"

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
echo "部署完成，访问 http://<NAS-IP>:$HOST_PORT"
echo "若日志报 /data 无权限，执行： chown -R 1000:1000 $DATA_HOST"
echo "首次设置密码需要下面的令牌（也在容器日志里）："
grep '^WEB_SETUP_TOKEN=' .env || true
$DC logs minotifier 2>/dev/null | grep WEB_SETUP_TOKEN || true
