# Foreman: keyless demo by default; mount a real FOREMAN_HOME to use your own workspace.
# `--target full` adds the GitHub CLI and a browser for the `real` compose profile.
# Pinned by digest; dependabot proposes the updates.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS base

RUN apt-get update && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 foreman

WORKDIR /app
COPY pyproject.toml README.md ./
COPY foreman ./foreman
RUN pip install --no-cache-dir . && rm -rf /root/.cache

ENV FOREMAN_HOME=/home/foreman/.foreman \
    PYTHONUNBUFFERED=1
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz',timeout=2).read()==b'ok' else 1)"

FROM base AS full
# Mounted repos belong to the host's user, and git refuses those unless told otherwise.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright \
    GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0=*
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl libatomic1 \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      -o /usr/share/keyrings/githubcli.gpg \
 && chmod a+r /usr/share/keyrings/githubcli.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/githubcli.gpg]\
 https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update && apt-get install -y --no-install-recommends gh \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir ".[browser,postgres]" \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/* /root/.cache
USER foreman
CMD ["foreman", "serve", "--bind", "0.0.0.0", "--port", "8765"]

FROM base AS demo
USER foreman
# --bind 0.0.0.0 is required inside a container; the Host allowlist + per-launch token
# still guard the API. Publish to the host's loopback only: -p 127.0.0.1:8765:8765
CMD ["foreman", "demo", "--home", "/home/foreman/demo", "--bind", "0.0.0.0", "--port", "8765"]
