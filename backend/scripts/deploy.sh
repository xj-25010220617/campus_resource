#!/usr/bin/env bash
# 校园虚拟资源管理系统 - 学校服务器部署/更新脚本（拉取式，不依赖 GitHub Actions）
#
# 用法：
#   bash scripts/deploy.sh                  # 更新到 origin/main
#   bash scripts/deploy.sh v1.2.0           # 部署指定 tag / 分支 / commit
#   bash scripts/deploy.sh v1.2.0 --reindex # 同时重建向量库（停服 20~40 分钟）
#
# 前置条件：
#   1. 已按 docs/交付与运维手册.md 完成首次部署
#   2. 部署用户对 campus-* 服务有免密 sudo 权限
#   3. backend/.env 已配置且不会被 git 覆盖（.env 已在 .gitignore 中）
set -euo pipefail

BACKEND_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_DIR="$(cd "$BACKEND_DIR/.." && pwd)"
VENV="$BACKEND_DIR/venv"
SERVICE_BACKEND="${SERVICE_BACKEND:-campus-backend}"
SERVICE_CELERY="${SERVICE_CELERY:-campus-celery}"
SERVICE_BEAT="${SERVICE_BEAT:-campus-celerybeat}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:3000/api/docs/}"
REINDEX_MARKER="/tmp/campus_reindex_incomplete"

REF="${1:-origin/main}"
DO_REINDEX=0
if [[ "${2:-}" == "--reindex" ]]; then
    DO_REINDEX=1
fi

if [[ ! -f "$BACKEND_DIR/.env" ]]; then
    echo "缺少 $BACKEND_DIR/.env，请先复制 .env.example 并填写" >&2
    exit 1
fi
if [[ ! -x "$VENV/bin/python" ]]; then
    echo "缺少虚拟环境 $VENV，请先按手册创建" >&2
    exit 1
fi
if ! sudo -n true >/dev/null 2>&1; then
    echo "部署用户缺少免密 sudo，无法重启服务。请配置后重试。" >&2
    exit 1
fi

cd "$APP_DIR"

echo "===== 1/8 记录当前版本 ====="
OLD_COMMIT="$(git rev-parse HEAD)"
echo "OLD_COMMIT=$OLD_COMMIT"

echo "===== 2/8 备份数据库 / 向量库 / .env ====="
bash "$BACKEND_DIR/scripts/backup.sh"

echo "===== 3/8 拉取代码 ====="
git fetch --all --tags --prune
git reset --hard "$REF"
NEW_COMMIT="$(git rev-parse HEAD)"
echo "NEW_COMMIT=$NEW_COMMIT"

echo "===== 4/8 依赖检查 ====="
REQ_CHANGED=0
if [[ "$OLD_COMMIT" != "$NEW_COMMIT" ]] && \
   ! git diff --quiet "$OLD_COMMIT" "$NEW_COMMIT" -- backend/requirements.txt; then
    REQ_CHANGED=1
fi
# shellcheck disable=SC1091
source "$VENV/bin/activate"
if [[ "$REQ_CHANGED" == "1" ]]; then
    echo "requirements.txt 已变化，安装依赖..."
    pip install -r "$BACKEND_DIR/requirements.txt" \
        -i https://mirrors.aliyun.com/pypi/simple/ \
        --prefer-binary
else
    echo "requirements.txt 未变化，跳过 pip install"
fi

echo "===== 5/8 数据库迁移与静态文件 ====="
cd "$BACKEND_DIR"
python manage.py migrate --noinput
python manage.py collectstatic --noinput

echo "===== 6/8 应用新版本 ====="
if [[ "$DO_REINDEX" == "1" || -e "$REINDEX_MARKER" ]]; then
    echo "需要重建向量库：停止 beat / worker / backend（预计停服 20~40 分钟）"
    sudo -n systemctl stop "$SERVICE_BEAT" "$SERVICE_CELERY" "$SERVICE_BACKEND" || true
    sleep 3

    echo "开始全量重建..."
    set +e
    python scripts/reindex_all.py
    REINDEX_EXIT=$?
    set -e

    echo "恢复服务..."
    sudo -n systemctl start "$SERVICE_CELERY" "$SERVICE_BEAT" "$SERVICE_BACKEND" || true

    if [[ "$REINDEX_EXIT" -ne 0 ]]; then
        echo "向量库重建失败（exit=$REINDEX_EXIT）。服务已恢复，旧向量可能不完整。" >&2
        echo "处理：修复原因后重新执行 bash scripts/deploy.sh $REF --reindex" >&2
        exit 1
    fi
else
    echo "平滑重载 gunicorn（不中断端口）"
    if sudo -n systemctl is-active "$SERVICE_BACKEND" >/dev/null 2>&1; then
        # reload 依赖服务单元的 ExecReload，效果等同向 master 发 HUP
        sudo -n systemctl reload "$SERVICE_BACKEND" \
            || sudo -n systemctl restart "$SERVICE_BACKEND"
    else
        sudo -n systemctl start "$SERVICE_BACKEND"
    fi

    # 只有任务代码变化时才重启 worker，避免无谓地重新加载本地模型
    if [[ "$OLD_COMMIT" != "$NEW_COMMIT" ]] && \
       ! git diff --quiet "$OLD_COMMIT" "$NEW_COMMIT" \
            -- backend/apps/knowledge/tasks.py backend/config/celery.py 2>/dev/null; then
        echo "Celery 任务代码有变化，重启 worker / beat"
        sudo -n systemctl restart "$SERVICE_CELERY" || true
        sudo -n systemctl restart "$SERVICE_BEAT" || true
    fi
fi

echo "===== 7/8 健康检查 ====="
for i in $(seq 1 24); do
    if curl -fsS "$HEALTH_URL" >/dev/null 2>&1; then
        echo "===== 8/8 部署成功：$NEW_COMMIT ====="
        exit 0
    fi
    echo "等待后端就绪 $i/24 ..."
    sleep 5
done

echo "部署失败：后端 120 秒内未就绪" >&2
echo "查看日志：journalctl -u $SERVICE_BACKEND -n 100 --no-pager" >&2
echo "代码回滚：cd $APP_DIR && git reset --hard $OLD_COMMIT && sudo systemctl restart $SERVICE_BACKEND" >&2
echo "数据库回滚：使用 /var/backups/campus_resource 下本次部署前的 db_*.sql.gz" >&2
exit 1
