# Site Visit Copilot API (FastAPI + pipeline).
# Keys come from .env at run time and data/ is mounted as a volume: nothing secret or from Reonic is built in.
FROM ghcr.io/astral-sh/uv:0.12.3 AS uv

FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/server/.venv
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin app
WORKDIR /app
COPY --from=uv /uv /usr/local/bin/uv
COPY server/pyproject.toml server/uv.lock server/
RUN uv sync --frozen --no-dev --project server --no-install-project
COPY server/ server/
RUN mkdir -p /app/data && chown -R app:app /app
USER app
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
    CMD ["/app/server/.venv/bin/python", "-c", "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status == 200 else 1)"]
CMD ["/app/server/.venv/bin/uvicorn", "server.main:app", "--host", "0.0.0.0", "--port", "8000"]
