# Multi-arch image (works on both OCI Ampere A1 ARM64 and E2/VM x86_64)
FROM python:3.12-slim

ARG INSTALL_PLAYWRIGHT=false

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PIP_NO_CACHE_DIR=1 \
    JOBRADAR_HOST=0.0.0.0 \
    JOBRADAR_PORT=8765

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    libpq5 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

RUN if [ "$INSTALL_PLAYWRIGHT" = "true" ]; then \
        python -m playwright install --with-deps chromium; \
    fi

COPY . .

RUN mkdir -p /app/resumes

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"JOBRADAR_PORT\", \"8765\")}/api/statuses', timeout=3)" || exit 1

CMD ["sh", "-c", "uvicorn jobradar.web.server:app --host \"${JOBRADAR_HOST:-0.0.0.0}\" --port \"${JOBRADAR_PORT:-8765}\""]
