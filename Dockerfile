# Foreman: keyless demo by default; mount a real FOREMAN_HOME to use your own workspace.
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 foreman

WORKDIR /app
COPY pyproject.toml README.md ./
COPY foreman ./foreman
RUN pip install --no-cache-dir . && rm -rf /root/.cache

USER foreman
ENV FOREMAN_HOME=/home/foreman/.foreman \
    PYTHONUNBUFFERED=1
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz',timeout=2).read()==b'ok' else 1)"

# --bind 0.0.0.0 is required inside a container; the Host allowlist + per-launch token
# still guard the API. Publish to the host's loopback only: -p 127.0.0.1:8765:8765
CMD ["foreman", "demo", "--home", "/home/foreman/demo", "--bind", "0.0.0.0", "--port", "8765"]
