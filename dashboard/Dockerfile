FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends iputils-ping \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
# Build context is the repo root (see docker-compose.yml), so the agent can be
# bundled for hosts marked `local = true`.
COPY dashboard/collector.py dashboard/import_plan.py ./
COPY dashboard/web/ web/
COPY agent/agent.py agent/agent.py
ENV HOMELAB_DASH_CONFIG=/config/config.toml \
    HOMELAB_DASH_DATA=/data \
    PYTHONUNBUFFERED=1
VOLUME ["/config", "/data"]
EXPOSE 8088
HEALTHCHECK --interval=60s --timeout=5s CMD python3 -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8088/healthz',timeout=4)" || exit 1
CMD ["python3", "collector.py"]
