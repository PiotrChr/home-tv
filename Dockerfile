ARG PYTHON_BASE_IMAGE=python:3.12-slim
FROM ${PYTHON_BASE_IMAGE} AS app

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
RUN if ! command -v python3 >/dev/null 2>&1; then \
      apt-get update \
      && apt-get install -y --no-install-recommends python3 python3-venv \
      && rm -rf /var/lib/apt/lists/*; \
    fi \
    && if ! python3 -m venv /opt/venv >/tmp/home-tv-venv.log 2>&1; then \
      apt-get update \
      && apt-get install -y --no-install-recommends python3-venv \
      && rm -rf /var/lib/apt/lists/* \
      && python3 -m venv /opt/venv; \
    fi \
    && /opt/venv/bin/pip install --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt
ENV PATH="/opt/venv/bin:$PATH"

COPY hometv ./hometv

FROM app AS test
COPY pyproject.toml ./
COPY .env.example ./
COPY Makefile docker-compose.yml ./
COPY tests ./tests
COPY deploy ./deploy
COPY scripts ./scripts
COPY .gitea/workflows/deploy.yml ./.gitea/workflows/deploy.yml
RUN /opt/venv/bin/pip install -e ".[test]" \
    && /opt/venv/bin/python -m pytest -q

FROM app AS runtime
RUN mkdir -p /data && chown -R 1000:1000 /data /app /opt/venv
USER 1000:1000

EXPOSE 8099
CMD ["sh", "-c", "uvicorn hometv.app:app --host ${HOME_TV_HOST:-0.0.0.0} --port ${HOME_TV_PORT:-8099}"]
