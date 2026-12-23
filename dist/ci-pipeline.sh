#!/bin/sh
# 共享发布流程：tag 与 release 两个 workflow 都调用本脚本，改逻辑只改这一处。
#
#   sh dist/ci-pipeline.sh test      仅静态检查 + 回归测试（不构建镜像）
#   sh dist/ci-pipeline.sh build     上面全部 + 验证镜像可构建（不登录、不推送）
#   sh dist/ci-pipeline.sh release   v* 标签：上面全部 + 登录并推送镜像
#
# 检出代码由调用方 workflow 完成（用 Gitea 内网地址克隆，避免 github 下载超时）。
# 本脚本在仓库根目录运行。
set -eu

MODE="${1:-test}"
case "$MODE" in
  test|build|release) ;;
  *) echo "用法: sh dist/ci-pipeline.sh [test|build|release]" >&2; exit 2 ;;
esac

echo "=== 检查 Python ==="
python3 --version

echo "=== 安装依赖 ==="
PIP_BREAK_SYSTEM_PACKAGES=1 python3 -m pip install --no-cache-dir -r requirements.txt pytest ruff

echo "=== 静态检查 ==="
ruff check src

echo "=== 回归测试 ==="
python3 -m pytest -q

if [ "$MODE" = "test" ]; then
  echo "=== ci 完成（普通提交不构建镜像）==="
  exit 0
fi

# NAS runner 直连 registry-1.docker.io 常因 IPv6 解析超时（i/o timeout），
# 优先复用本地镜像，其次从 docker.1ms.run 加速器拉取并打回原 tag；
# Dockerfile 的 FROM 必须与 BASE 一致。
ensure_base_image() {
  BASE="python:3.12-slim-bookworm"
  MIRROR="docker.1ms.run/library/python:3.12-slim-bookworm"
  if docker image inspect "$BASE" >/dev/null 2>&1; then
    echo "本地已有 $BASE，跳过拉取"
    return 0
  fi
  # 本地已有带加速器前缀的镜像时直接复用，不联网
  if docker image inspect "$MIRROR" >/dev/null 2>&1; then
    docker tag "$MIRROR" "$BASE"
    echo "复用本地镜像 $MIRROR → $BASE"
    return 0
  fi
  for src in \
    "$MIRROR" \
    docker.xuanyuan.me/library/python:3.12-slim-bookworm \
    "$BASE"; do
    echo "=== 拉取基础镜像：$src ==="
    if docker pull "$src"; then
      if [ "$src" != "$BASE" ]; then
        docker tag "$src" "$BASE"
        echo "已打回原 tag：$BASE"
      fi
      return 0
    fi
  done
  echo "基础镜像拉取失败：请在 runner 的 docker.json 配置 registry-mirrors" >&2
  return 1
}

ensure_base_image

if [ "$MODE" = "build" ]; then
  echo "=== 验证镜像可构建（不登录、不推送）==="
  # 构建失败或成功都清理临时验证镜像，避免本地/CI 留下无用镜像
  trap 'docker rmi mi-notifier:ci >/dev/null 2>&1 || true' EXIT
  docker build -t mi-notifier:ci .
  echo "=== 镜像构建验证完成，已清理临时镜像 mi-notifier:ci ==="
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
