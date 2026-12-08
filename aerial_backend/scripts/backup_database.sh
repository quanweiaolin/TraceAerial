#!/usr/bin/env bash
# 每日PostgreSQL备份：pg_dump自定义压缩格式(-Fc，支持pg_restore选择性恢复/
# 并行恢复，比纯SQL文本dump小也更快)，按日期命名，只保留最近RETENTION_DAYS天
# (默认7天)——是"7个滚动文件各自独立"而不是单文件覆写：某一天备份本身
# 过程中出问题(进程被杀/磁盘满)，前几天的备份文件不会被这次写坏，还能用。
#
# 从aerial_backend/.env读AERIAL_DATABASE_URL，去掉SQLAlchemy专用的
# "+asyncpg"驱动后缀(pg_dump不认这个，只认标准postgresql://)。
#
# 用法(建议用绝对路径，因为cron不会按交互shell的方式设置PATH/cwd)：
#   /path/to/backup_database.sh [备份目录，默认/mnt/Expansion2/pg_backups] [保留天数，默认7]
#
# crontab里加两行(日志都追加写入同目录下的backup.log)：
#   0 3 * * * /home/quanwei/Workspace/TraceAerial/aerial_backend/scripts/backup_database.sh >> /mnt/Expansion2/pg_backups/backup.log 2>&1
#   @reboot /home/quanwei/Workspace/TraceAerial/aerial_backend/scripts/backup_database.sh >> /mnt/Expansion2/pg_backups/backup.log 2>&1
# 加@reboot是因为普通cron在机器关机的那个时间点(比如周末)不会"补跑"，
# 直接跳过那一天——@reboot在每次开机时额外触发一次，下面"今天已经备份过
# 就跳过"的检查保证开机补跑和正常凌晨3点跑不会同一天重复备份两次。

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="$SCRIPT_DIR/../.env"
BACKUP_DIR="${1:-/mnt/Expansion2/pg_backups}"
RETENTION_DAYS="${2:-7}"

if [ ! -f "$ENV_FILE" ]; then
    echo "找不到.env: $ENV_FILE" >&2
    exit 1
fi

RAW_URL=$(grep -m1 '^AERIAL_DATABASE_URL=' "$ENV_FILE" | cut -d= -f2- | tr -d '"')
if [ -z "$RAW_URL" ]; then
    echo "没在.env里找到AERIAL_DATABASE_URL" >&2
    exit 1
fi
# postgresql+asyncpg://... -> postgresql://...  (pg_dump只认标准scheme)
DB_URL="${RAW_URL/postgresql+asyncpg:\/\//postgresql:\/\/}"

mkdir -p "$BACKUP_DIR"

TODAY="$(date +%Y%m%d)"
if ls "$BACKUP_DIR"/aerial_db_"${TODAY}"_*.dump >/dev/null 2>&1; then
    echo "[$(date -Is)] 今天($TODAY)已经备份过，跳过(这次大概率是@reboot触发的，当天凌晨3点那次已经跑过了)"
    exit 0
fi

TIMESTAMP="$(date +%Y%m%d_%H%M%S)"
OUT_FILE="$BACKUP_DIR/aerial_db_${TIMESTAMP}.dump"

echo "[$(date -Is)] 开始备份到 $OUT_FILE"
# -n只指定aerial/public两个schema：这个Postgres实例上还跑着别的团队的
# schema(比如mlflow_schema)，这个DB用户没权限读，不加-n限定的话pg_dump
# 默认尝试dump它看得到的全部schema，会在LOCK TABLE那一步直接报权限错误
# 失败退出(2026-12-08生产端实测确认)。我们的表都在aerial这个schema里
# (见各处迁移文件开头的SET search_path TO aerial, public)，只备份这两个
# 既够用也避免了权限问题。
pg_dump -Fc -n aerial -n public -d "$DB_URL" -f "$OUT_FILE"
echo "[$(date -Is)] 备份完成，大小: $(du -h "$OUT_FILE" | cut -f1)"

# 清理超过RETENTION_DAYS天的旧备份——按文件mtime判断，这些文件只由这个
# 脚本自己创建、从不会被挪动/改动，mtime就是备份发生的时间，足够可靠
find "$BACKUP_DIR" -maxdepth 1 -name 'aerial_db_*.dump' -mtime "+${RETENTION_DAYS}" -print -delete \
    | sed "s/^/[$(date -Is)] 删除过期备份: /"

echo "[$(date -Is)] 当前保留的备份文件:"
ls -la "$BACKUP_DIR"/aerial_db_*.dump 2>/dev/null || echo "  (无)"
