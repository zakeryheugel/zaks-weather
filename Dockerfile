# Single image, single process: Flask serves the static page, exposes the cached
# JSON, and does the weather.gov fetches itself. No nginx, no supervisor, no cron.
#
# Deliberately no "# syntax=docker/dockerfile:1" line. Nothing here needs a
# BuildKit-only feature, and that directive makes BuildKit pull an external
# builder image before it reads anything else -- which turns a plain build into
# a registry round-trip that fails outright on a broken credential helper or an
# offline machine. Keeping the build local also means it works during an outage.
FROM python:3.13-slim

# Unbuffered logs + no .pyc noise: this is a long-running single-purpose process.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080

# Minimal dependency set. Flask only; the weather.gov client uses urllib from the
# standard library, so there is no requests/httpx layer to keep patched.
RUN pip install --no-cache-dir "flask==3.1.3"

RUN useradd --create-home --uid 10001 weather

WORKDIR /app
COPY server.py /app/server.py
COPY static/ /app/static/

# The cache directory is a mount point in docker-compose; chown it so the
# non-root user can write the cache file and its transient .tmp sibling.
RUN mkdir -p /data && chown -R weather:weather /data /app
USER weather

ENV CACHE_FILE=/data/weather-cache.json

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:%s/api/health' % os.environ.get('PORT','8080'), timeout=4)" || exit 1

CMD ["python", "/app/server.py"]
