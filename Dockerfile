FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME_TV_DATA_DIR=/data \
    HOME_TV_HOST=0.0.0.0 \
    HOME_TV_PORT=8099

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY hometv ./hometv

RUN mkdir -p /data && useradd -u 1000 -m appuser && chown -R appuser:appuser /data /app
USER appuser

EXPOSE 8099
CMD ["sh", "-c", "uvicorn hometv.app:app --host ${HOME_TV_HOST:-0.0.0.0} --port ${HOME_TV_PORT:-8099}"]

