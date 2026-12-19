#!/bin/sh
# 在威联通 TS-464C 的 SSH 里运行：构建镜像并导出为 mi-notifier.tar
# 用法：把本脚本放到项目目录（与 Dockerfile 同级），执行 sh build-image-on-nas.sh
set -eu
cd "$(dirname "$0")"

# 脚本可能放在项目根（分发包）也可能放在 dist/（仓库里），统一以 Dockerfile 定位项目根。
# 原来只 cd 到脚本所在目录：在仓库根执行 sh dist/build-image-on-nas.sh 时会在 dist/
# 里构建，BuildKit 直接报 "open Dockerfile: no such file or directory"。
if [ ! -f Dockerfile ] && [ -f ../Dockerfile ]; then
  cd ..
fi
if [ ! -f Dockerfile ]; then
  echo "未找到 Dockerfile（当前目录：$(pwd)）"
  echo "请把整个项目目录上传到 NAS（至少包含 Dockerfile、docker-compose.yml、src/、config/），"
  echo "然后进入该目录执行本脚本，而不是只上传脚本文件。"
  exit 1
fi

IMAGE="mi-notifier:latest"
# 必须与 Dockerfile 的 FROM 完全一致，否则预拉的基础镜像不会被用到，
# 构建时仍会去 Docker Hub 拉取（国内经常卡在 IPv6 解析超时）。
BASE="python:3.12-slim-bookworm"
OUT="mi-notifier.tar"

if ! command -v docker >/dev/null 2>&1; then
  echo "未找到 docker：请先安装并启动 Container Station"
  exit 1
fi

echo "=== 1/4 检查/预拉基础镜像 ==="
# 优先用本地已有的基础镜像，找不到才拉取。
# NAS 上往往早就有 python:3.12-slim（旧 tag），为它重新拉一次既慢又容易超时；
# 同一 Python 版本的 slim 镜像可以直接 retag 成 Dockerfile 需要的 tag。
ensure_base_image() {
  if docker image inspect "$BASE" >/dev/null 2>&1; then
    echo "本地已有 $BASE，跳过拉取"
    return 0
  fi
  # 仓库名可能带镜像站前缀（docker.1ms.run/library/python），
  # 只认 ^python: 会漏掉它，导致"明明有镜像还重新拉 100MB"。
  found="$(docker images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null \
    | grep -E '(^|/)python:3\.12(\.[0-9]+)?-slim(-bookworm)?$' | head -1 || true)"
  if [ -n "$found" ]; then
    echo "复用本地镜像 $found → $BASE（发行版以本地副本为准，不重新拉取）"
    docker tag "$found" "$BASE"
    return 0
  fi
  echo "本地没有可用的 python:3.12 slim 镜像，从国内加速器预拉…"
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
  echo "预拉失败。请在 Container Station 的 docker.json 配置 registry-mirrors 后重试："
  echo '  "registry-mirrors": ["https://docker.1ms.run", "https://docker.xuanyuan.me"]'
  exit 1
fi

echo
echo "=== 2/4 构建镜像（不强制 pull，使用本地基础镜像）==="
docker build -t "$IMAGE" .

echo
echo "=== 3/4 导出镜像为 tar ==="
rm -f "$OUT"
docker save -o "$OUT" "$IMAGE"

echo
echo "=== 4/4 完成 ==="
echo "镜像文件：$(pwd)/$OUT"
echo "大小：$(du -h "$OUT" | cut -f1)"
echo
echo "导入方式：Container Station -> 映像 -> 导入 -> 选择 $OUT"
echo "导入后启动容器时请配置："
echo "  端口：容器内 80（qnet 静态 IP 模式直接访问 http://<静态IP>/）"
echo "  卷：  宿主 /share/Container/mi-notifier -> 容器 /data"
echo "  环境变量：TZ=Asia/Shanghai, WEB_PORT=80, WEB_SETUP_TOKEN=<你的令牌>"
