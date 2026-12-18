#!/bin/sh
# 在威联通 TS-464C 的 SSH 里运行：构建镜像并导出为 minotifier.tar
# 用法：把本脚本放到项目目录（与 Dockerfile 同级），执行 sh build-image-on-nas.sh
set -eu
cd "$(dirname "$0")"

IMAGE="minotifier:latest"
BASE="python:3.12-slim"
OUT="minotifier.tar"

if ! command -v docker >/dev/null 2>&1; then
  echo "未找到 docker：请先安装并启动 Container Station"
  exit 1
fi

echo "=== 1/4 检查/预拉基础镜像 ==="
if docker image inspect "$BASE" >/dev/null 2>&1; then
  echo "本地已有 $BASE，跳过拉取"
else
  echo "本地缺少 $BASE，从国内加速器预拉…"
  if docker pull docker.1ms.run/library/python:3.12-slim; then
    docker tag docker.1ms.run/library/python:3.12-slim "$BASE"
    echo "已从毫秒镜像拉取并打 tag：$BASE"
  elif docker pull docker.xuanyuan.me/library/python:3.12-slim; then
    docker tag docker.xuanyuan.me/library/python:3.12-slim "$BASE"
    echo "已从轩辕镜像拉取并打 tag：$BASE"
  else
    echo "预拉失败。请在 Container Station 的 docker.json 配置 registry-mirrors 后重试："
    echo '  "registry-mirrors": ["https://docker.1ms.run", "https://docker.xuanyuan.me"]'
    exit 1
  fi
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
echo "  卷：  宿主 /share/Container/minotifier -> 容器 /data"
echo "  环境变量：TZ=Asia/Shanghai, WEB_PORT=80, WEB_SETUP_TOKEN=<你的令牌>"
