# syntax=docker/dockerfile:1
# Backend image: FastAPI + uvicorn, dependencies exactly from uv.lock.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /usr/local/bin/uv

ENV UV_LOCKED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first, so a code change doesn't reinstall them. Only the dependencies:
# the app runs from /app/app, it doesn't need to be installed as a package.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --no-dev --no-install-project

COPY app ./app
# the app's own bytecode too - at runtime /app is read-only for the app user
RUN python -m compileall -q app

# Unprivileged user with a fixed uid/gid: the host's data directory is owned by 10001
# (deploy/setup-server.sh creates it that way).
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid 10001 --no-create-home app \
    && mkdir /data && chown app:app /data
USER app

ENV PATH="/app/.venv/bin:$PATH" \
    DATABASE_URL=sqlite:////data/portfolio.db
VOLUME /data
EXPOSE 8000

# --start-interval: checked every 2 s while starting, so a deploy does not wait a full interval
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --start-interval=2s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"]

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
