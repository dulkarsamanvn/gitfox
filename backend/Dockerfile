# GitFox API: applies database migrations, then serves FastAPI on port 8001.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install -r requirements.txt

COPY alembic.ini ./
COPY alembic ./alembic
COPY app ./app

# Run as an unprivileged user. /app/data holds saved LLM settings (API keys); mount a
# volume there so they survive rebuilds.
RUN useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin gitfox \
    && mkdir -p /app/data && chown gitfox /app/data && chmod 700 /app/data
USER gitfox

EXPOSE 8001
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=5 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8001/health', timeout=2)"]

# Listen on all container interfaces; publish the port only on the host's loopback.
CMD ["sh", "-c", "python -m alembic upgrade head && exec python -m uvicorn app.main:app --host 0.0.0.0 --port 8001 --no-server-header"]
