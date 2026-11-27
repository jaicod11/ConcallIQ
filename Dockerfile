# ConcallIQ in one container: pipeline (watcher + workers) + REST API + WebSocket + UI.
#   docker compose up --build        (see docker-compose.yml: .env, ./data volume, port 8000)

# ---- Stage 1: build the React app. Node 26, as frontend/ was built with (node --version).
FROM node:26-slim AS frontend
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# ---- Stage 2: the Python service. 3.12, as in .python-version.
FROM python:3.12-slim
# Tesseract for OCR of scanned transcripts (pytesseract calls the binary; English data included).
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1
WORKDIR /app
# uv installs exactly the versions in uv.lock (the same uv as in development). The uv binary
# and its download cache are only mounted for these steps, so neither ends up in the image.
# Dependencies first: that layer is reused as long as uv.lock doesn't change.
COPY pyproject.toml uv.lock .python-version README.md ./
RUN --mount=from=ghcr.io/astral-sh/uv:0.11.19,source=/uv,target=/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project
COPY concalliq ./concalliq
RUN --mount=from=ghcr.io/astral-sh/uv:0.11.19,source=/uv,target=/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable
COPY config ./config
# The WebSocket example client: `docker compose exec concalliq python examples/ws_client.py`.
COPY examples ./examples
COPY --from=frontend /frontend/dist ./frontend/dist
# Not root: the service only needs to write to /app/data (mounted from ./data by compose).
RUN useradd --create-home --uid 1000 concalliq \
    && mkdir -p /app/data \
    && chown concalliq:concalliq /app/data
USER concalliq
# Inside a container the server must listen on every interface (the port is mapped);
# `run` outside Docker keeps the safe default, 127.0.0.1 (API_HOST).
ENV PATH="/app/.venv/bin:${PATH}" \
    API_HOST=0.0.0.0 \
    API_PORT=8000
EXPOSE 8000
CMD ["python", "-m", "concalliq", "run"]
