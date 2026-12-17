# One image for every service and agent; APP selects which one runs. Slim base, non-root user, pinned deps, health check.
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt && useradd -m -u 10001 app && mkdir -p /data /broker && chown app /data /broker
COPY --chown=app . .
USER app
ENV DATA_DIR=/data PORT=8000 APP=services.gateway.app:app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/health')"
CMD ["sh", "-c", "uvicorn $APP --host 0.0.0.0 --port $PORT --log-level warning"]
