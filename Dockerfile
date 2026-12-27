FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UDB_ENVIRONMENT=prod \
    UDB_ALLOW_LOCAL_NO_AUTH=false \
    UDB_DASHBOARD_DEBUG=0

WORKDIR /app

COPY pyproject.toml README.md LICENSE alembic.ini ./
COPY src ./src

RUN pip install --no-cache-dir ".[api,cli,sdk,dashboard,agent,mcp,postgres,mysql]" \
    && useradd --create-home --shell /usr/sbin/nologin appuser \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

CMD ["uvicorn", "rad_sdb.apps.api.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
