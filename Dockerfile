FROM node:24-bookworm-slim AS node-runtime
FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
RUN apt-get update && apt-get install -y --no-install-recommends libstdc++6 libatomic1 \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.lock ./requirements.lock
RUN pip install --no-cache-dir -r requirements.lock \
    && groupadd --gid 10001 pandora \
    && useradd --uid 10001 --gid pandora --no-create-home pandora \
    && mkdir /data && chown pandora:pandora /data
COPY pandora ./pandora
USER 10001:10001
ENV DATABASE_PATH=/data/pandora.db
VOLUME ["/data"]
CMD ["python", "-m", "pandora"]
