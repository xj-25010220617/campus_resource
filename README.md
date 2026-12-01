# 校园虚拟资源智能管理系统 — 后端

Django 4.2 + DRF + Celery + 本地 Embedding + SQLite 向量库 + 阿里云 OSS / 百炼大模型。

> 本仓库只包含后端服务。前端为独立工程，需单独交付。
> 生产部署、数据迁移、更新与故障处理请阅读：[docs/交付与运维手册.md](docs/交付与运维手册.md)

## 目录结构

```
backend/
  apps/            # accounts / knowledge / chat / faq / resources / admin_panel 等业务模块
  config/          # settings、urls、celery、中间件
  utils/           # RAG、LLM、OSS、爬虫、向量库、ASR/OCR 等基础能力
  deploy/          # nginx.conf 与 systemd 单元
  scripts/         # 部署、备份、向量库重建等运维脚本
  docs/            # 接口与设计文档
docs/              # 数据库设计、接口文档、交付与运维手册
```

## 本地开发

1. 安装 Python 3.11、MySQL 8.0、Redis、ffmpeg。
2. 安装依赖：

```bash
cd backend
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/
```

3. 配置环境变量：

```bash
cp .env.example .env
# 本地开发至少设置 DEBUG=True、DB_*；其余按需填写
```

4. 初始化数据库并启动：

```bash
python manage.py migrate
python manage.py runserver 0.0.0.0:3000
```

接口文档：`http://127.0.0.1:3000/api/docs/`

## 生产部署

```bash
cd backend
bash scripts/deploy.sh          # 拉取式部署 / 更新
bash scripts/backup.sh          # 备份数据库、向量库、.env
```

systemd 单元位于 `deploy/systemd/`，Nginx 参考配置位于 `deploy/nginx.conf`（gunicorn 监听 3000）。

## 常用运维命令

```bash
sudo systemctl status campus-backend campus-celery campus-celerybeat
sudo systemctl reload campus-backend          # 平滑重载
journalctl -u campus-backend -n 200 --no-pager
python scripts/reindex_all.py                 # 全量重建向量库
```

## 已知限制

- 需要访问阿里云百炼 / OSS；纯内网需适配本地模型与对象存储。
- `LLM_PROVIDER=local` 尚未实现，仅支持 `qwen`。
- OSS 前端直传当前使用 300 秒签名 URL，Bucket 需配置 CORS。
