# Alpine, because its SQLite includes the 2026 fix for a rare WAL corruption bug.
FROM python:3.14-alpine@sha256:9d944bbbe74e157fd2489f44c5217fdf29c5edde90a11f1a99626570ae0ce193

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/app \
    ANGELIA_DB=/data/angelia.sqlite3 ANGELIA_HOST=0.0.0.0 ANGELIA_PORT=8765

WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements.lock
COPY angelia_post ./angelia_post
RUN printf '#!/bin/sh\nexec python -m angelia_post.cli "$@"\n' > /usr/local/bin/angelia \
    && chmod 755 /usr/local/bin/angelia \
    && adduser -D -H -u 10001 angelia \
    && install -d -o angelia -g angelia -m 700 /data

USER angelia
EXPOSE 8765
VOLUME /data
CMD ["angelia", "serve"]
