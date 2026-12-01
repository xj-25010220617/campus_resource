#!/usr/bin/env bash
# 校园虚拟资源管理系统 - 备份脚本
# 备份内容：MySQL 全量、SQLite 向量库、.env
# 用法：bash scripts/backup.sh
# 可覆盖的环境变量：
#   BACKUP_DIR  备份目录（默认 /var/backups/campus_resource）
#   KEEP_DAYS   保留天数（默认 14）
set -euo pipefail

BACKEND_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_DIR="$(cd "$BACKEND_DIR/.." && pwd)"
VENV="$BACKEND_DIR/venv"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/campus_resource}"
KEEP_DAYS="${KEEP_DAYS:-14}"
ENV_FILE="$BACKEND_DIR/.env"

if [[ ! -f "$ENV_FILE" ]]; then
    echo "未找到 $ENV_FILE，无法读取数据库配置" >&2
    exit 1
fi
if [[ ! -x "$VENV/bin/python" ]]; then
    echo "未找到虚拟环境 $VENV/bin/python" >&2
    exit 1
fi

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
STAMP="$(date +%Y%m%d_%H%M%S)"

# 从 backend/.env 读取配置（python-decouple 会向上查找 .env）
get_conf() {
    (cd "$BACKEND_DIR" && CONF_KEY="$1" CONF_DEFAULT="$2" "$VENV/bin/python" -c \
        "import os; from decouple import config; print(config(os.environ['CONF_KEY'], default=os.environ['CONF_DEFAULT']))")
}

DB_NAME="$(get_conf DB_NAME campus_resource)"
DB_USER="$(get_conf DB_USER root)"
DB_PASSWORD="$(get_conf DB_PASSWORD '')"
DB_HOST="$(get_conf DB_HOST 127.0.0.1)"
DB_PORT="$(get_conf DB_PORT 3306)"
VECTOR_DB="$(get_conf VECTOR_STORE_PATH "$HOME/.campus_vectors.db")"

echo "== 备份 MySQL：$DB_NAME =="
DB_FILE="$BACKUP_DIR/db_${DB_NAME}_${STAMP}.sql.gz"
export MYSQL_PWD="$DB_PASSWORD"
mysqldump \
    --single-transaction --quick --routines --triggers \
    --default-character-set=utf8mb4 \
    -h "$DB_HOST" -P "$DB_PORT" -u "$DB_USER" "$DB_NAME" | gzip > "$DB_FILE"
unset MYSQL_PWD
echo "   已生成 $DB_FILE"

echo "== 备份向量库：$VECTOR_DB =="
if [[ -f "$VECTOR_DB" ]]; then
    VEC_FILE="$BACKUP_DIR/vectors_${STAMP}.db.gz"
    if command -v sqlite3 >/dev/null 2>&1; then
        TMP_SQLITE="$(mktemp)"
        sqlite3 "$VECTOR_DB" ".backup '$TMP_SQLITE'"
        gzip -c "$TMP_SQLITE" > "$VEC_FILE"
        rm -f "$TMP_SQLITE"
    else
        # 没有 sqlite3 时退化为直接复制；向量库可重建，此备份仅作快速恢复用
        echo "   警告：未安装 sqlite3，直接复制文件（WAL 模式下可能不是严格一致快照）" >&2
        gzip -c "$VECTOR_DB" > "$VEC_FILE"
    fi
    echo "   已生成 $VEC_FILE"
else
    echo "   向量库不存在，跳过（首次部署尚未重建时属正常）"
fi

echo "== 备份 .env =="
ENV_BAK="$BACKUP_DIR/env_${STAMP}.bak"
cp "$ENV_FILE" "$ENV_BAK"
chmod 600 "$ENV_BAK"
echo "   已生成 $ENV_BAK"

echo "== 清理 $KEEP_DAYS 天前的备份 =="
find "$BACKUP_DIR" -type f -mtime "+$KEEP_DAYS" -delete
echo "备份完成：$BACKUP_DIR"
