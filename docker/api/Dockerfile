# 主服务镜像（compose 里 profile: app 才会用到）
# 依赖 uv.lock 做可复现安装：镜像里的版本必须和本地一致
FROM node:22-slim AS web-build
WORKDIR /web
COPY apps/web/package.json apps/web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY apps/web ./
RUN npm run build

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1

COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/uv

WORKDIR /srv

# 先只拷依赖清单，让依赖层可缓存
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY alembic.ini ./
COPY apps ./apps
COPY --from=web-build /web/dist ./apps/web/dist
COPY core ./core
COPY migrations ./migrations
COPY policies ./policies
COPY data/policies ./data/policies
COPY scripts ./scripts
# 评测看板只读 eval/（不加 --extra dev，不会带进测试依赖）
COPY eval ./eval

# 非 root 运行
RUN useradd --create-home --uid 10001 caseflow && chown -R caseflow:caseflow /srv
USER caseflow

EXPOSE 8000
CMD ["uv", "run", "--no-sync", "uvicorn", "apps.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
