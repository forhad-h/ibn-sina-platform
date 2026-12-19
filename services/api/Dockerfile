# Ibn Sina API, chat UI and briefings. Build from the repository root:
#   docker build -f services/api/Dockerfile -t ibn-sina-api .
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    FASTEMBED_CACHE_PATH=/models \
    IBN_SINA_DATA_DIR=/data

# Pango and a font for PDF briefings (WeasyPrint).
RUN apt-get update && apt-get install -y --no-install-recommends libpango-1.0-0 libpangoft2-1.0-0 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY services/api/pyproject.toml services/api/README.md ./
COPY services/api/src ./src
# The "local" extra adds fastembed so local embeddings / re-ranking only need an env change.
RUN pip install ".[local]"

COPY samples ./samples
COPY eval ./eval

RUN useradd --create-home --uid 1000 ibnsina && mkdir -p /models /data && chown ibnsina /models /data
VOLUME /data
USER ibnsina

EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=5 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health')"
CMD ["uvicorn", "ibn_sina.main:app", "--host", "0.0.0.0", "--port", "8000"]
