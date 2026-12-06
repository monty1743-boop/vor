FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    STRATA_IN_DOCKER=1 \
    STRATA_DATA_DIR=/data \
    HOME=/home/strata

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 strata \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin strata \
    && mkdir -p /data \
    && chown -R strata:strata /data /ms-playwright /home/strata

COPY --chown=strata:strata app ./app
COPY --chown=strata:strata static ./static
COPY --chown=strata:strata cursor ./cursor
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod 0755 /entrypoint.sh

EXPOSE 8741
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8741/health', timeout=3)"

ENTRYPOINT ["/entrypoint.sh"]
