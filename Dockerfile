FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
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
