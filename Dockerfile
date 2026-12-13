# claude-bridge in a container: Claude Code and the bridge, run as a normal user.
# Login: a long-lived token from `claude setup-token` in CLAUDE_CODE_OAUTH_TOKEN (see .env.example).
FROM node:22-bookworm-slim

ARG CLAUDE_CODE_VERSION=2.1.337
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
 && npm cache clean --force

WORKDIR /app
COPY bridge.py index.html ./

# The bridge token: CLAUDE_BRIDGE_TOKEN from .env if set, otherwise the token file
# in the /data volume (made on the first start), so it survives restarts.
ENV CLAUDE_BRIDGE_TOKEN_FILE=/data/token \
    DISABLE_AUTOUPDATER=1 \
    PYTHONUNBUFFERED=1
RUN mkdir -p /data && chown node:node /data
USER node
VOLUME /data
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/', timeout=4)"

# Inside the container it listens on all interfaces; compose publishes it on the host's 127.0.0.1 only.
CMD ["python3", "bridge.py", "--host", "0.0.0.0", "--port", "8787"]
