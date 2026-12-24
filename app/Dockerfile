# Панель управления (control plane): Flask + docker SDK + FFmpeg (подслушка A/B).
# Оркестрирует воркеров через Docker API; аудиотракт станций — в воркерах.
# ВАЖНО: контекст сборки — корень репозитория (нужен worker/ для автосборки):
#   docker build -f app/Dockerfile -t audio-panel:2.2 .
FROM python:3.12-slim

LABEL org.opencontainers.image.title="audio-panel" \
      org.opencontainers.image.description="Control panel for Liquidsoap audio workers" \
      org.opencontainers.image.source="https://github.com/svaganov/Dynamics-stream-processing"

WORKDIR /app

# FFmpeg — только для подслушки A/B (MP3-мониторинг в браузер).
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY app/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app/app.py app/liq.py app/metadata_relay.py app/metrics.py app/entrypoint.py ./
COPY app/static ./static

# Контекст сборки образа воркера — зашит в образ панели, entrypoint
# скармливает его демону tar-потоком, если WORKER_IMAGE не найден.
COPY worker /worker_build

# То же для образа анализатора (ANALYZER_IMAGE): fallback-сборка, если
# реестр с ghcr.io/svaganov/audio-analyzer недоступен.
COPY analyzer /analyzer_build

# streams.json и рантайм-скрипты воркеров живут на смонтированном томе,
# чтобы конфиг переживал пересборку образа и был виден воркерам.
ENV HOST=0.0.0.0 \
    PORT=8770 \
    STREAMS_PATH=/data/streams.json \
    WORKER_RUNTIME_DIR=/data/runtime

VOLUME ["/data"]

EXPOSE 8770

CMD ["python", "entrypoint.py"]
