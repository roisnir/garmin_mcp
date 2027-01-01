# Use Python 3.12 slim image for smaller size
FROM python:3.12-slim

# Set working directory
WORKDIR /app

# Install uv for faster dependency management
# https://github.com/astral-sh/uv
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Everything the server writes goes under /data, the one writable volume. The
# root filesystem can be read-only (see docker-compose.yml).
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_SYSTEM_PYTHON=1 \
    HOME=/data \
    GARMINTOKENS=/data/tokens \
    GARMINTOKENS_BASE64=/data/tokens_base64 \
    GARMIN_MCP_DATA_DIR=/data \
    GARMIN_MCP_USER_TOKENS_DIR=/data/users \
    GARMIN_MCP_OAUTH_DB=/data/oauth.db \
    GARMIN_MCP_INVITE_FILE=/config/invites.txt

COPY pyproject.toml README.md ./
COPY src/ ./src/

RUN uv pip install --no-cache .

# A fixed non-root user owns the data folder; a new volume inherits that.
RUN groupadd --gid 10001 garmin \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /data garmin \
    && mkdir /data /config \
    && chown 10001:10001 /data \
    && chmod 700 /data

USER 10001:10001

# The image defaults to stdio (Claude Desktop, Inspector); docker-compose.yml
# serves HTTP on this port.
EXPOSE 8000

ENTRYPOINT ["garmin-mcp"]
