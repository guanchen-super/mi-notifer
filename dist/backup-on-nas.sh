#!/bin/sh
# 在威联通 NAS 的 SSH 里运行：备份 / 恢复 mi-notifier 的数据。
#
#   sh backup-on-nas.sh            # 备份一次（DB + 米家 token + .env），并校验完整性
#   sh backup-on-nas.sh list       # 看现有备份
#   sh backup-on-nas.sh restore <stamp> [-y]
#
# 备份放在数据卷的 backups/ 下（同一块磁盘）。这只防"误删/库损坏"，
# 防不了"卷坏了/机器丢了"——请再用 Hybrid Backup Sync 把这个目录同步到另一块盘或异地。
set -eu
cd "$(dirname "$0")"

# 脚本可能放在项目根（分发包）也可能放在 dist/（仓库里），以 Dockerfile 定位项目根
if [ ! -f Dockerfile ] && [ -f ../Dockerfile ]; then
  cd ..
fi
if [ ! -f docker-compose.yml ]; then
  echo "未找到 docker-compose.yml（当前目录：$(pwd)）"
  echo "请把整个项目目录上传到 NAS 后再执行本脚本。"
  exit 1
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "未找到 docker：请先安装并启动 Container Station"
  exit 1
fi

MODE="${1:-backup}"
KEEP="${BACKUP_KEEP:-7}"

CONTAINER="$(sed -n 's/^[[:space:]]*container_name:[[:space:]]*//p' docker-compose.yml | head -1)"
IMAGE="$(sed -n 's/^[[:space:]]*image:[[:space:]]*//p' docker-compose.yml | head -1)"
# 锚定行首的列表短横：不加 ^ 时贪婪匹配会把 "mi-notifier" 里的 "-" 当分隔符，
# 结果截出 "notifier"（项目名带连字符后必现）
DATA_HOST="$(sed -n 's|^[[:space:]]*-[[:space:]]*\([^:]*\):/data.*|\1|p' docker-compose.yml | head -1)"
ENV_FILE="$(sed -n 's/^[[:space:]]*env_file:[[:space:]]*\([^[:space:]].*\)$/\1/p' docker-compose.yml | head -1)"
if [ -z "$ENV_FILE" ]; then
  # 列表写法：env_file: 的下一行才是 "      - /path/.env"
  ENV_FILE="$(awk '/^[[:space:]]*env_file:[[:space:]]*$/{getline; sub(/^[[:space:]]*-[[:space:]]*/, ""); print; exit}' docker-compose.yml)"
fi
ENV_FILE="${ENV_FILE%\"}"; ENV_FILE="${ENV_FILE#\"}"

[ -n "$CONTAINER" ] || CONTAINER="mi-notifier"
[ -n "$DATA_HOST" ] || DATA_HOST="./data"
[ -n "$ENV_FILE" ] || ENV_FILE="./.env"
[ -n "$IMAGE" ] || IMAGE="mi-notifier:latest"
BACKUP_HOST="$DATA_HOST/backups"

# 容器内 DB 路径以 .env 的 DB_PATH 为准，缺省用新命名
DB_NAME="mi-notifier.db"
if [ -f "$ENV_FILE" ]; then
  DB_PATH_LINE="$(sed -n 's/^DB_PATH=//p' "$ENV_FILE" | head -1 | tr -d '\r')"
  [ -n "$DB_PATH_LINE" ] && DB_NAME="$(basename "$DB_PATH_LINE")"
fi

running() {
  [ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null || echo false)" = "true" ]
}

case "$MODE" in
  list)
    if [ ! -d "$BACKUP_HOST" ]; then
      echo "还没有备份（$BACKUP_HOST 不存在）"
      exit 0
    fi
    ls -lh "$BACKUP_HOST" 2>/dev/null | sed '1d' || true
    ;;

  restore)
    STAMP="${2:-}"
    ASSUME_YES="${3:-}"
    if [ -z "$STAMP" ]; then
      echo "用法：sh backup-on-nas.sh restore <stamp> [-y]"
      echo "可用备份："
      ls -1 "$BACKUP_HOST"/mi-notifier-*.db 2>/dev/null | sed 's/.*mi-notifier-//; s/\.db$//' || true
      exit 1
    fi
    if [ ! -f "$BACKUP_HOST/mi-notifier-$STAMP.db" ]; then
      echo "备份不存在：$BACKUP_HOST/mi-notifier-$STAMP.db"
      exit 1
    fi
    if [ "$ASSUME_YES" != "-y" ]; then
      echo "将用 $STAMP 的备份覆盖当前数据库与米家 token，并重启容器。"
      printf "输入 yes 继续："
      read -r ANSWER
      [ "$ANSWER" = "yes" ] || { echo "已取消"; exit 1; }
    fi
    echo "停止容器…"
    docker stop "$CONTAINER" >/dev/null 2>&1 || true
    echo "恢复数据…"
    # 容器已停，用应用镜像起一个临时容器挂载同一数据卷做文件替换
    docker run --rm -v "$DATA_HOST:/data" --entrypoint sh "$IMAGE" -c "
      set -e
      cp /data/backups/mi-notifier-$STAMP.db /data/$DB_NAME
      rm -f /data/$DB_NAME-wal /data/$DB_NAME-shm
      if [ -f /data/backups/auth-$STAMP.json ]; then
        mkdir -p /data/auth
        cp /data/backups/auth-$STAMP.json /data/auth/mijia.json
        chmod 600 /data/auth/mijia.json
      fi
      if [ -f /data/backups/env-$STAMP ]; then
        cp /data/backups/env-$STAMP /data/.env
      fi
      if [ -f /data/backups/config-$STAMP ]; then
        mkdir -p /data/config
        cp /data/backups/config-$STAMP /data/config/config.yaml
      fi
    "
    echo "启动容器…"
    docker start "$CONTAINER" >/dev/null
    echo "已恢复 $STAMP（DB、token、.env、config.yaml）。config 有变化时执行 docker compose restart 生效。"
    ;;

  backup)
    running || {
      echo "容器 $CONTAINER 没有运行：sqlite 一致性快照需要在容器内做（docker start $CONTAINER）"
      exit 1
    }
    STAMP="$(date +%Y%m%d-%H%M%S)"
    mkdir -p "$BACKUP_HOST" 2>/dev/null || true

    # .env 在宿主机上（compose 的 env_file），容器读不到，先拷进数据卷
    if [ -f "$ENV_FILE" ]; then
      cp "$ENV_FILE" "$BACKUP_HOST/env-$STAMP"
      chmod 600 "$BACKUP_HOST/env-$STAMP" 2>/dev/null || true
    else
      echo "提示：没找到 $ENV_FILE，本次备份不含 .env"
    fi

    # config.yaml 现在是可编辑的活配置，必须一起备份，否则恢复后参数回到默认值
    CONFIG_FILE="$DATA_HOST/config/config.yaml"
    if [ -f "$CONFIG_FILE" ]; then
      cp "$CONFIG_FILE" "$BACKUP_HOST/config-$STAMP"
      chmod 600 "$BACKUP_HOST/config-$STAMP" 2>/dev/null || true
    fi

    echo "=== 生成一致性快照（sqlite backup API）==="
    docker exec -i -e STAMP="$STAMP" -e KEEP="$KEEP" -e DB_PATH="/data/$DB_NAME" \
      "$CONTAINER" python - <<'PY'
import glob
import os
import sqlite3
import shutil
import sys

stamp = os.environ["STAMP"]
keep = max(1, int(os.environ.get("KEEP", "7")))
data = os.environ.get("DATA_DIR") or "/data"
db = os.environ.get("DB_PATH") or os.path.join(data, "mi-notifier.db")
bdir = os.path.join(data, "backups")
os.makedirs(bdir, exist_ok=True)

# 路径写错时 sqlite3.connect 会静默创建一个空库，备份看起来"成功"但其实是空的
if not os.path.exists(db):
    print("数据库不存在：%s（检查 .env 的 DB_PATH 与卷挂载）" % db, file=sys.stderr)
    sys.exit(1)

out_db = os.path.join(bdir, "mi-notifier-%s.db" % stamp)
src = sqlite3.connect(db)
dst = sqlite3.connect(out_db)
try:
    with dst:
        src.backup(dst)
finally:
    src.close()
    dst.close()

check = sqlite3.connect(out_db)
try:
    status = check.execute("PRAGMA integrity_check").fetchone()[0]
    tables = check.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
finally:
    check.close()
if status != "ok":
    os.remove(out_db)
    print("备份校验失败：%s" % status, file=sys.stderr)
    sys.exit(1)

auth_src = os.path.join(data, "auth", "mijia.json")
if os.path.exists(auth_src):
    auth_out = os.path.join(bdir, "auth-%s.json" % stamp)
    shutil.copy2(auth_src, auth_out)
    os.chmod(auth_out, 0o600)

dbs = sorted(glob.glob(os.path.join(bdir, "mi-notifier-*.db")))
removed = 0
for old in dbs[:-keep]:
    s = os.path.basename(old)[len("mi-notifier-"):-3]
    for path in (old,
                 os.path.join(bdir, "auth-%s.json" % s),
                 os.path.join(bdir, "env-%s" % s),
                 os.path.join(bdir, "config-%s" % s)):
        if os.path.exists(path):
            os.remove(path)
            removed += 1

print("数据库 %s，表 %d 个，%.1f KB" % (
    os.path.basename(out_db), tables, os.path.getsize(out_db) / 1024))
if removed:
    print("已清理旧备份文件 %d 个（保留最近 %d 份）" % (removed, keep))
PY

    echo
    echo "备份完成：$BACKUP_HOST/mi-notifier-$STAMP.db"
    echo "提醒：backups/ 与数据在同一块盘上，请再用 Hybrid Backup Sync 同步到别处。"
    ;;

  *)
    echo "未知模式：$MODE（可用：backup / list / restore <stamp> [-y]）"
    exit 1
    ;;
esac
