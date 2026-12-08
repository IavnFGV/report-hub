# Codex triager: Codex CLI that reads the reported version's code for Report Hub.
# No hub secrets, no database; see triager.py for the shared-folder protocol.
FROM node:22-slim

# infra-vps requirement: a per-build value re-runs the upgrade layer.
ARG SECURITY_REFRESH=unset
RUN echo "security refresh: ${SECURITY_REFRESH}" \
    && apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends python3 ca-certificates ripgrep \
    && rm -rf /var/lib/apt/lists/*

# Codex version: package.json + package-lock.json. npm/corepack are removed
# after install (as in EnglishBot's heroine-artist) to drop their dependencies.
WORKDIR /opt/codex-triager
COPY package.json package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund \
    && npm cache clean --force \
    && rm -rf /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/corepack \
              /usr/local/bin/npm /usr/local/bin/npx /usr/local/bin/corepack /root/.npm
ENV PATH=/opt/codex-triager/node_modules/.bin:$PATH

COPY triager.py /opt/codex-triager/triager.py

USER node
ENV HOME=/home/node \
    CODEX_TRIAGE_DIR=/work

CMD ["python3", "-u", "/opt/codex-triager/triager.py"]
