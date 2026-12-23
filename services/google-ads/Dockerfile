# syntax=docker/dockerfile:1
# Google Ads : AdLoop (PyPI adloop) et un accès au reste de l'API Google Ads (ads_server/),
# lancés en stdio avec les connexions Google de /setup, et exposés en Streamable HTTP par le
# multiplexeur services/mux sur /google-ads/mcp : un processus partagé par toutes les sessions.
# Image linux/arm64 uniquement.

# --- multiplexeur MCP (Node) -------------------------------------------------
FROM node:24-trixie-slim AS mux
WORKDIR /opt/mux
COPY services/mux/package.json services/mux/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund
COPY services/mux/mux.mjs services/mux/accounts.mjs ./

# --- serveur MCP (Python) ----------------------------------------------------
FROM python:3.13-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp \
    DATA_DIR=/data \
    REQUIRES=google-ads \
    ADS_AUDIT_LOG=/var/log/google-ads/changes.jsonl \
    PYTHONPATH=/opt/google-ads \
    MUX_STDERR=1 \
    PATH=/opt/venv/bin:$PATH

# libstdc++ est nécessaire au binaire node copié depuis l'étape précédente.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libstdc++6 ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=mux /usr/local/bin/node /usr/local/bin/node
COPY --from=mux /opt/mux /opt/mux

COPY services/google-ads/requirements.txt /tmp/requirements.txt
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --require-hashes -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY --chmod=755 services/common/entrypoint.sh /usr/local/bin/entrypoint.sh

COPY services/google-ads/ads_server /opt/google-ads/ads_server

RUN mkdir -p /data /var/log/google-ads && chown 10001:10001 /data /var/log/google-ads
USER 10001:10001

EXPOSE 8000
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["node", "/opt/mux/mux.mjs", \
     "--port", "8000", \
     "--path", "/google-ads/mcp", \
     "--health", "/google-ads/healthz", \
     "--", "/opt/venv/bin/python", "-m", "ads_server"]
