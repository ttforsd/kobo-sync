FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    DATA_DIR=/app/data \
    HOST=0.0.0.0 \
    PORT=8083 \
    TWBOOK_FETCH_MODE=browser

WORKDIR /app

# Chromium system dependencies + Xvfb (headed Chromium on a virtual display)
# and a Traditional-capable CJK font for fallback covers.
RUN apt-get update && apt-get install -y --no-install-recommends \
        xvfb \
        x11-xkb-utils \
        xkb-data \
        libatomic1 \
        fonts-noto-cjk \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies first (better layer caching).
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# Install Playwright's headed Chromium build and its OS libraries.
RUN uv run --no-sync playwright install --with-deps chromium

COPY app ./app
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

RUN mkdir -p /app/data
VOLUME ["/app/data"]
EXPOSE 8083

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["uv", "run", "--no-sync", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8083", "--workers", "1"]
