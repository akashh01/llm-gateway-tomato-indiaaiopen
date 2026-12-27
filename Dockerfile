# The whole platform in one container. See src/tomato/server.py.

FROM node:22-alpine AS ui
WORKDIR /ui
COPY admin-ui/package.json admin-ui/package-lock.json ./
RUN npm ci
COPY admin-ui/ ./
RUN npm run build

FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache
COPY src/ src/
RUN uv sync --frozen --no-dev --no-editable --no-cache
COPY --from=ui /ui/dist admin-ui/dist
RUN useradd --no-create-home app
USER app
ENV PORT=8000
# "exec" lets the server receive the host's stop signal and finish running requests.
CMD ["sh", "-c", "exec uvicorn --factory tomato.server:create_app --host 0.0.0.0 --port $PORT --timeout-graceful-shutdown 20"]
