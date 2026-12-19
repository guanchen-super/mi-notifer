#!/bin/sh
# 容器启动入口：保证 /app/config/config.yaml 存在。
#
# 配置文件通过目录挂载进 /app/config（对应宿主机数据目录下的 config/）。
# 宿主机没建 config.yaml 时，这里从镜像内置的默认配置复制一份过去，
# 用户随后可以直接编辑；目录不可写（权限/挂载类型不对）时退回内置配置运行，
# 而不是让容器直接崩掉。
set -e

CONFIG="${CONFIG_PATH:-/app/config/config.yaml}"
DEFAULT="${DEFAULT_CONFIG:-/app/config.default.yaml}"

# 只对主程序做播种；`--entrypoint sh` 之类的场景直接透传
case "${1:-}" in
  python|python3) ;;
  *) exec "$@" ;;
esac

if [ -f "$CONFIG" ]; then
  exec "$@"
fi

# 旧的"挂文件"写法下，宿主机缺文件时 Docker 会把挂载点建成目录。
# 这里显式拦下来：cp 到目录会"成功"（把文件拷进去），掩盖真正的问题。
if [ -d "$CONFIG" ]; then
  echo "[entrypoint] 警告：$CONFIG 是目录而不是文件，本次使用内置默认配置运行"
  echo "[entrypoint] 修复：删除该目录并重建容器，或改用目录挂载（见 docker-compose.yml）"
  exec "$@" --config "$DEFAULT"
fi

# 挂载点通常已经存在；挂载漏配时补建，避免 cp 因为父目录不存在而失败
mkdir -p "$(dirname "$CONFIG")" 2>/dev/null || true

if cp "$DEFAULT" "$CONFIG" 2>/dev/null; then
  echo "[entrypoint] 已从内置默认配置生成 $CONFIG（在宿主机 config/ 目录下可见，可直接编辑）"
  exec "$@"
fi

# 常见原因：挂载点被 Docker 建成了目录、目录属主不是 UID 1000、或挂载是只读的
echo "[entrypoint] 警告：无法写入 $CONFIG（权限或挂载类型不对），本次使用内置默认配置运行"
echo "[entrypoint] 修复：mkdir -p <数据目录>/config && chown -R 1000:1000 <数据目录>/config"
exec "$@" --config "$DEFAULT"
