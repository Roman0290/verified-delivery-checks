# The harness as a container for the Sim Hours sandbox (linux/amd64).
# Entrypoint: the HTTPS front door on $PORT. Models through SIMHOURS_MODEL_* (see harness/factory/models.py),
# product repos pushed to SIMHOURS_GIT_REMOTE, working files in SIMHOURS_WORKDIR.
FROM --platform=linux/amd64 python:3.12-slim

ARG CLAUDE_CODE_VERSION=2.1.352
RUN apt-get update \
 && apt-get install -y --no-install-recommends git nodejs npm ca-certificates tini \
 && npm install -g @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION} \
 && npm cache clean --force \
 && apt-get purge -y npm && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 harness
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY harness/ harness/
COPY apps/ apps/
COPY scripts/ scripts/
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh \
 && mkdir -p /app/data /app/ledger /app/deliveries /app/conversations /app/gates /app/mutation /app/transcripts \
 && chown -R harness:harness /app

USER harness
ENV PYTHONUNBUFFERED=1 PORT=8080 HARNESS_BUILD=agent DISABLE_AUTOUPDATER=1 DISABLE_TELEMETRY=1
EXPOSE 8080
ENTRYPOINT ["tini", "--", "docker-entrypoint.sh"]
