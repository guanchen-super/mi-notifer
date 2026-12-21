#!/bin/sh
# 共享发布流程：tag 与 release 两个 workflow 都调用本脚本，改逻辑只改这一处。
#
#   sh dist/ci-pipeline.sh test      仅静态检查 + 回归测试（不构建镜像）
#   sh dist/ci-pipeline.sh release   release 分支提交或 v* 标签：上面全部 + 构建并推送镜像
#
# 检出代码由调用方 workflow 完成（用 Gitea 内网地址克隆，避免 github 下载超时）。
# 本脚本在仓库根目录运行。
set -eu

MODE="${1:-test}"
case "$MODE" in
  test|release) ;;
  *) echo "用法: sh dist/ci-pipeline.sh [test|release]" >&2; exit 2 ;;
esac

echo "=== 检查 Python ==="
python3 --version

echo "=== 安装依赖 ==="
PIP_BREAK_SYSTEM_PACKAGES=1 python3 -m pip install --no-cache-dir -r requirements.txt pytest ruff

echo "=== 静态检查 ==="
ruff check src

echo "=== 回归测试 ==="
python3 -m pytest -q

if [ "$MODE" != "release" ]; then
  echo "=== ci 完成（普通提交不构建镜像）==="
  exit 0
fi

echo "=== 校验 registry 配置 ==="
if [ -z "${REGISTRY_TOKEN:-}" ]; then
  echo "缺少 secret REGISTRY_TOKEN（GitHub PAT，需 write:packages 权限）" >&2
  echo "到仓库 Settings → Actions → Secrets 配置后重新推送 release 分支" >&2
  exit 1
fi
if [ -z "${TAG:-}" ]; then
  echo "缺少 TAG（应为 github.ref_name，如 release）" >&2
  exit 1
fi

# 镜像仓库与登录用户名写死在这里，避免 secret 配错 owner 导致
# "denied: not_found: owner not found"；换地址只改这两行。
IMAGE_REPO="ghcr.io/guanchen-super/mi-notifier"
REGISTRY_USER="guanchen-super"
REGISTRY="${IMAGE_REPO%%/*}"

echo "=== 登录 $REGISTRY ==="
printf '%s' "$REGISTRY_TOKEN" | docker login "$REGISTRY" -u "$REGISTRY_USER" --password-stdin

echo "=== 构建并推送 $IMAGE_REPO:$TAG ==="
docker build -t "$IMAGE_REPO:$TAG" -t "$IMAGE_REPO:latest" .
docker push "$IMAGE_REPO:$TAG"
docker push "$IMAGE_REPO:latest"

echo "=== release 完成：$IMAGE_REPO:$TAG ==="
