# Stage 1: build
# python:3.13-slim
FROM python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90 AS build

WORKDIR /app
COPY . /app

# Build backend pinned by hash: docker/requirements-build.in lists the pin,
# docker/requirements-build.txt is its compiled, hashed resolution.
RUN pip install --no-cache-dir --require-hashes -r docker/requirements-build.txt && \
    python -m hatchling build

# Stage 2: runtime
# python:3.13-slim
FROM python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90

LABEL org.opencontainers.image.title="bernstein" \
      org.opencontainers.image.description="An open-source governance layer for AI agents (runs Claude Code, Codex, Gemini CLI and others). No model in the coordination loop, so replaying a plan reproduces its task graph byte-identically." \
      org.opencontainers.image.source="https://github.com/sipyourdrink-ltd/bernstein" \
      io.modelcontextprotocol.server.name="io.github.sipyourdrink-ltd/bernstein"

# Install git (required for git_ops) and curl (healthcheck)
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /workspace

COPY --from=build /app/dist/*.whl /tmp/

RUN pip install --no-cache-dir /tmp/*.whl && rm /tmp/*.whl && \
    useradd -m -u 1000 bernstein && chown bernstein:bernstein /workspace
USER bernstein

# Commit this image was built from. The image has no .git, so the web UI's
# build chip ("GH · v<version> · <sha>", /gui-meta) reads it from here:
#   docker build --build-arg BERNSTEIN_BUILD_SHA=$(git rev-parse HEAD) .
# Declared after the install layers so a new commit does not invalidate them.
ARG BERNSTEIN_BUILD_SHA=""
ENV BERNSTEIN_BUILD_SHA=${BERNSTEIN_BUILD_SHA}
LABEL org.opencontainers.image.revision="${BERNSTEIN_BUILD_SHA}"

# Bernstein state lives in /workspace/.sdd. For persistence, bind-mount your
# project directory at /workspace (the documented default) or mount an explicit
# volume at /workspace/.sdd.
#
# Deliberately NOT declared as a VOLUME: an anonymous volume at this path is
# created root-owned (0755) by the daemon while the container runs as uid 1000,
# so every first run failed with "Permission denied" when creating the
# worktree under /workspace/.sdd. Do not re-add a VOLUME line here.

# Task server HTTP + gRPC ports
EXPOSE 8052 50051

# Probe the task server health endpoint. Override via docker-compose / Helm for
# components that do not expose HTTP (e.g. worker-only deployments) by passing
# `--health-cmd=NONE` or replacing this with the component-specific check.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD curl --fail --silent --show-error http://127.0.0.1:8052/health || exit 1

# Default: run the task server in the foreground so PID 1 stays alive and the
# container can host a long-lived central/coordinator node whose /health
# endpoint (probed above) stays reachable. Bind all interfaces and enable
# cluster endpoints via env, e.g.:
#   docker run -e BERNSTEIN_BIND_HOST=0.0.0.0 -e BERNSTEIN_CLUSTER_ENABLED=1 \
#     -p 8052:8052 ghcr.io/sipyourdrink-ltd/bernstein
# Override CMD in docker-compose / Helm to run other components, e.g.:
#   Orchestrated run: bernstein run plan.yaml --remote
ENTRYPOINT ["bernstein"]
CMD ["serve"]
