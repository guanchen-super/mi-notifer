#!/bin/sh
# 在威联通 NAS 的 SSH 终端运行；先安装 Container Station 并开启 SSH。
set -eu
cd "$(dirname "$0")"

# 脚本可能放在项目根（分发包）也可能放在 dist/（仓库里），统一以 Dockerfile 定位项目根。
# 否则在仓库根执行 sh dist/deploy-on-nas.sh 时，compose 会在 dist/ 里构建，
# 报 "open Dockerfile: no such file or directory"。
if [ ! -f Dockerfile ] && [ -f ../Dockerfile ]; then
  cd ..
fi
if [ ! -f docker-compose.yml ] || [ ! -f Dockerfile ]; then
  echo "未找到 docker-compose.yml 或 Dockerfile（当前目录：$(pwd)）"
  echo "请把整个项目目录上传到 NAS 后再执行本脚本；只上传 dist/ 里的脚本无法构建镜像。"
  exit 1
fi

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

# .env 的位置以 compose 的 env_file 为准：脚本写在项目目录、compose 却读另一个
# 路径时，生成的 WEB_SETUP_TOKEN / DB_PATH 根本不会生效（排查起来很费劲）。
ENV_FILE="$(sed -n 's/^[[:space:]]*env_file:[[:space:]]*\([^[:space:]].*\)$/\1/p' docker-compose.yml | head -1)"
if [ -z "$ENV_FILE" ]; then
  # 列表写法：env_file: 的下一行才是 "      - /path/.env"
  ENV_FILE="$(awk '/^[[:space:]]*env_file:[[:space:]]*$/{getline; sub(/^[[:space:]]*-[[:space:]]*/, ""); print; exit}' docker-compose.yml)"
fi
ENV_FILE="${ENV_FILE%\"}"; ENV_FILE="${ENV_FILE#\"}"
[ -n "$ENV_FILE" ] || ENV_FILE="./.env"
mkdir -p "$(dirname "$ENV_FILE")" 2>/dev/null \
  || echo "警告：无法创建 $(dirname "$ENV_FILE")，请手动创建并授权"

if [ ! -f "$ENV_FILE" ]; then
  cp .env.example "$ENV_FILE"
  echo "已从 .env.example 生成 $ENV_FILE"
fi

# 旧版 .env.example 里带着 CHECK_CRON，而环境变量优先级高于 config.yaml：
# 留着它，用户改 config/config.yaml 的周期永远"不生效"。升级时注释掉并保留原值。
if grep -q '^CHECK_CRON=' "$ENV_FILE" 2>/dev/null; then
  sed -i.bak 's/^CHECK_CRON=/# CHECK_CRON=/' "$ENV_FILE" && rm -f "$ENV_FILE.bak"
  echo "已注释 $ENV_FILE 中的 CHECK_CRON（它会覆盖 config.yaml 的检测周期）"
  echo "  周期请改 config/config.yaml，或在 Web「通知设置 → 检测周期」里设置"
fi

# WEB_SETUP_TOKEN 只能在启动前经环境变量注入：它用于首次设置 Web 密码，
# 而那时还没有账号，无法通过 Web 页面配置。缺就自动生成一个并写进 .env。
if ! grep -q '^WEB_SETUP_TOKEN=' "$ENV_FILE" 2>/dev/null; then
  TOKEN="$(gen_token)"
  printf '\nWEB_SETUP_TOKEN=%s\n' "$TOKEN" >> "$ENV_FILE"
  echo
  echo "已自动生成首次设置密码令牌（请保存）："
  echo "  WEB_SETUP_TOKEN=$TOKEN"
  echo
fi

echo "其余配置（数据源/HA Token/Bark Key）启动后都能在 Web 页面修改，无需编辑 $ENV_FILE"

# 从 compose 读取实际值，避免脚本提示与配置不一致
DATA_HOST="$(sed -n 's|^[[:space:]]*-[[:space:]]*\([^:]*\):/data.*|\1|p' docker-compose.yml | head -1)"
[ -n "$DATA_HOST" ] || DATA_HOST="./data"
mkdir -p "$DATA_HOST" 2>/dev/null || echo "警告：无法创建 $DATA_HOST，请手动创建并授权"

# 配置目录挂进容器；宿主机缺 config.yaml 时容器入口也会自己播种，
# 这里提前生成只是让首次部署少一次"要去日志里看"的情况。
# 缺失时 Docker 会建一个同名目录，应用启动直接报"配置路径是目录"。
CONFIG_FILE="$DATA_HOST/config/config.yaml"
if [ -d "$CONFIG_FILE" ]; then
  # Docker 在宿主机缺文件时会建同名目录。空目录直接删掉自愈；
  # 非空目录可能是用户自己放的，保留并报错——绝不递归删除。
  if rmdir "$CONFIG_FILE" 2>/dev/null; then
    echo "已删除 Docker 建出来的空目录：$CONFIG_FILE"
  else
    echo "错误：$CONFIG_FILE 是目录且非空（Docker 在文件缺失时建的同名目录）。"
    echo "      确认里面没有需要保留的文件后手动 rmdir，再重新运行本脚本。"
    exit 1
  fi
fi
if [ ! -f "$CONFIG_FILE" ]; then
  mkdir -p "$(dirname "$CONFIG_FILE")" 2>/dev/null || true
  if [ -f config/config.example.yaml ]; then
    cp config/config.example.yaml "$CONFIG_FILE"
    echo "已生成配置文件：$CONFIG_FILE（可编辑，改完 docker compose restart）"
  else
    echo "警告：缺少 config/config.example.yaml，无法生成 $CONFIG_FILE"
  fi
fi

# 访问端口：compose 里有 "宿主:容器" 映射就用左侧宿主端口；
# qnet 静态 IP 模式没有 ports，直接用容器内的 WEB_PORT（默认 80）。
# 容器内端口以 compose 的 environment 为准（它覆盖 env_file），
# 再把 .env 同步成同一个值，避免两处不一致导致提示与实际不符。
WEB_PORT="$(sed -n 's/^[[:space:]]*WEB_PORT:[[:space:]]*"\{0,1\}\([0-9][0-9]*\)"\{0,1\}.*/\1/p' docker-compose.yml | head -1)"
if [ -z "$WEB_PORT" ]; then
  WEB_PORT="$(sed -n 's/^WEB_PORT=//p' "$ENV_FILE" 2>/dev/null | head -1 | tr -d '\r')"
fi
[ -n "$WEB_PORT" ] || WEB_PORT=80
if grep -q '^WEB_PORT=' "$ENV_FILE" 2>/dev/null; then
  CURRENT_WEB_PORT="$(sed -n 's/^WEB_PORT=//p' "$ENV_FILE" | head -1 | tr -d '\r')"
  if [ "$CURRENT_WEB_PORT" != "$WEB_PORT" ]; then
    sed -i.bak "s/^WEB_PORT=.*/WEB_PORT=$WEB_PORT/" "$ENV_FILE" && rm -f "$ENV_FILE.bak"
    echo "已把 $ENV_FILE 的 WEB_PORT 同步为 $WEB_PORT（与 docker-compose.yml 一致）"
  fi
else
  printf '\nWEB_PORT=%s\n' "$WEB_PORT" >> "$ENV_FILE"
fi
ACCESS_PORT="$(sed -n 's|.*"\([0-9][0-9]*\):[0-9][0-9]*".*|\1|p' docker-compose.yml | head -1)"
[ -n "$ACCESS_PORT" ] || ACCESS_PORT="$WEB_PORT"
if [ "$ACCESS_PORT" = "80" ]; then PORT_SUFFIX=""; else PORT_SUFFIX=":$ACCESS_PORT"; fi

# 国内 NAS 直连 registry-1.docker.io 常因 IPv6 解析超时而构建失败。
# 优先用本地已有的基础镜像，找不到才从国内加速器拉取并打回原 tag，
# 这样 build 阶段不再访问 Docker Hub。
BASE="python:3.12-slim-bookworm"

ensure_base_image() {
  if docker image inspect "$BASE" >/dev/null 2>&1; then
    echo "本地已有 $BASE，跳过拉取"
    return 0
  fi
  # 仓库名可能带镜像站前缀（docker.1ms.run/library/python），只认 ^python: 会漏掉
  found="$(docker images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null \
    | grep -E '(^|/)python:3\.12(\.[0-9]+)?-slim(-bookworm)?$' | head -1 || true)"
  if [ -n "$found" ]; then
    echo "复用本地镜像 $found → $BASE（发行版以本地副本为准，不重新拉取）"
    docker tag "$found" "$BASE"
    return 0
  fi
  echo "本地没有可用的 python:3.12 slim 镜像，尝试从国内加速器预拉…"
  for src in \
    docker.1ms.run/library/python:3.12-slim-bookworm \
    docker.xuanyuan.me/library/python:3.12-slim-bookworm \
    docker.1ms.run/library/python:3.12-slim; do
    if docker pull "$src"; then
      docker tag "$src" "$BASE"
      echo "已从 $src 拉取并打 tag：$BASE"
      return 0
    fi
  done
  return 1
}

if ! ensure_base_image; then
  echo "预拉失败：请在 Container Station 的 docker.json 中配置 registry-mirrors 后重试"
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
    echo "      或把 $ENV_FILE 的 WEB_PORT 改回 8080（此时 ports 写 80:8080）。"
    $DC logs --tail 20 mi-notifier 2>/dev/null || true
  fi
fi

echo "首次设置密码需要下面的令牌（也在容器日志里）："
grep '^WEB_SETUP_TOKEN=' "$ENV_FILE" || true
$DC logs mi-notifier 2>/dev/null | grep WEB_SETUP_TOKEN || true
