#!/bin/sh
# Starts as root only long enough to hand /data to the unprivileged user.
set -eu
mkdir -p /data
if [ "$(id -u)" = "0" ]; then
  chown vor:vor /data
  if command -v runuser >/dev/null 2>&1; then
    exec runuser -u vor -- python -m uvicorn app.main:app --host 0.0.0.0 --port 8741 --proxy-headers --forwarded-allow-ips=127.0.0.1
  fi
  exec su -s /bin/sh vor -c "exec python -m uvicorn app.main:app --host 0.0.0.0 --port 8741 --proxy-headers --forwarded-allow-ips=127.0.0.1"
fi
exec python -m uvicorn app.main:app --host 0.0.0.0 --port 8741 --proxy-headers --forwarded-allow-ips=127.0.0.1
