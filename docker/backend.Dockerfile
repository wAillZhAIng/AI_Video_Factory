FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    APP_MODE=integration INTEGRATION_DRY_RUN=true \
    PRODUCTION_RECOVERY_ENABLED=false EXTERNAL_RECOVERY_ENABLED=false \
    DATABASE_URL=sqlite:////app/data/factory.db STORAGE_ROOT=/app/storage
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 factory \
    && useradd --uid 10001 --gid factory --create-home factory
WORKDIR /app/backend
COPY backend/requirements.txt ./requirements.txt
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY backend/alembic.ini ./alembic.ini
COPY backend/migrations ./migrations
COPY backend/app ./app
COPY workflows /app/workflows
COPY docker/backend_entrypoint.py /app/docker/backend_entrypoint.py
RUN mkdir -p /app/data /app/storage && chown -R factory:factory /app/data /app/storage
USER factory
EXPOSE 8000
ENTRYPOINT ["python", "/app/docker/backend_entrypoint.py"]
