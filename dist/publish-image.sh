#!/bin/sh
# 构建并推送预构建镜像（发布用）。
#
#   IMAGE_REPO=ghcr.io/<owner>/mi-notifier TAG=v1.0.0 sh dist/publish-image.sh
#   IMAGE_REPO=git.example.com/<owner>/mi-notifier TAG=v1.0.0 sh dist/publish-image.sh
#
# 推送前请确认镜像里没有你的 config/.env（.dockerignore 已排除 .env）。
set -eu
cd "$(dirname "$0")"

if [ ! -f Dockerfile ] && [ -f ../Dockerfile ]; then
  cd ..
fi
if [ ! -f Dockerfile ]; then
  echo "未找到 Dockerfile（当前目录：$(pwd)）"
  exit 1
fi

REPO="${IMAGE_REPO:-}"
if [ -z "$REPO" ]; then
  echo "用法：IMAGE_REPO=<仓库地址>/<owner>/mi-notifier [TAG=v1.0.0] sh dist/publish-image.sh"
  echo "例如：IMAGE_REPO=ghcr.io/yourname/mi-notifier TAG=v1.0.0 sh dist/publish-image.sh"
  exit 1
fi
TAG="${TAG:-latest}"

echo "=== 构建 $REPO:$TAG ==="
docker build -t "$REPO:$TAG" .
echo "=== 推送 ==="
docker push "$REPO:$TAG"
echo
echo "完成：$REPO:$TAG"
echo "用户安装时把 docker-compose.yml 的 image 改成这个地址即可。"
