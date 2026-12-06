FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    STRATA_IN_DOCKER=1 \
    STRATA_DATA_DIR=/data \
    HOME=/home/vor

# Playwright's driver is a Node binary that needs libatomic before
# `playwright install --with-deps` can start and install Chromium.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates libatomic1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 vor \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin vor \
    && mkdir -p /data \
    && chown -R vor:vor /data /ms-playwright /home/vor

COPY --chown=vor:vor app ./app
COPY --chown=vor:vor static ./static
COPY --chown=vor:vor cursor ./cursor
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod 0755 /entrypoint.sh

EXPOSE 8741
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8741/health', timeout=3)"

ENTRYPOINT ["/entrypoint.sh"]
