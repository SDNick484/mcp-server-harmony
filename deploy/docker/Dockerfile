# Optional: the MCP server as a non-root container. The primary deploy is deploy/alpine/ (OpenRC).
#   docker build -f deploy/docker/Dockerfile -t mcp-server-harmony .
#   docker run --rm -v harmony-data:/data mcp-server-harmony check --host <hub ip>     # once per hub
#   docker run -d --name harmony -p 127.0.0.1:8713:8713 -v harmony-data:/data -e MCP_HTTP_BIND=0.0.0.0 \
#     -e CF_ACCESS_TEAM_DOMAIN=... -e CF_ACCESS_AUD=... mcp-server-harmony
# Binding 0.0.0.0 inside the container requires the Cloudflare Access settings (remote.py refuses otherwise).
# The container needs TCP 8088 to each hub. `discover` (SSDP) only works with --network host.
FROM python:3.12-alpine AS builder
RUN apk add --no-cache build-base linux-headers
WORKDIR /build
COPY . .
RUN pip wheel --no-cache-dir --wheel-dir=/wheels .

FROM python:3.12-alpine
RUN addgroup -S mcp && adduser -S -G mcp -u 10001 mcp \
    && mkdir /data && chown mcp:mcp /data
COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels
USER 10001
WORKDIR /home/mcp
# The hub list (config.json, written by `check`).
ENV HARMONY_CONFIG_DIR=/data
VOLUME /data
EXPOSE 8713
# 200 while at least one hub is connected, 503 while none is.
HEALTHCHECK --interval=30s --timeout=3s CMD wget -qO- http://127.0.0.1:8713/healthz || exit 1
ENTRYPOINT ["mcp-server-harmony"]
CMD ["serve", "--http"]
