# The Porchlight server: one image for both parts. The command picks the
# part, `porchlight api` (the default) or `porchlight worker`, so each ECS
# service sets its own; `porchlight mint`, the doorbell factory, is run by
# hand in a running api (infra/README.md, step 10).
#
# Built for linux/arm64 in CI (Fargate on Graviton). It builds unchanged
# for amd64 on a laptop, since uv picks each library's wheel for the
# platform it builds on.
#
# The images are pinned by digest: the same commit always builds on the
# same base. Dependabot opens a PR when a
# tag moves, which is how security fixes still arrive.
FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv

FROM python:3.15-slim-trixie@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f AS build

COPY --from=uv /uv /usr/local/bin/uv
# Bytecode compiled at build time, so a new copy starts without writing
# .pyc files. The image's own Python only: uv downloads nothing.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app

# The libraries first, in their own layer, so a code-only change reuses
# them. --locked: the exact versions in uv.lock, or the build fails.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY src ./src
RUN uv sync --locked --no-dev --no-editable

# What runs: the same Python, plus the environment with the server
# installed in it. No uv, no source tree, no build tools.
FROM python:3.15-slim-trixie@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f

# Nothing here needs root. A compromised process that isn't root can't
# rewrite its own code in the image.
RUN useradd --system --no-create-home --uid 10001 porchlight

COPY --from=build /app/.venv /app/.venv
# AWS's CA bundle (truststore.pki.rds.amazonaws.com/global), which signs
# DocumentDB's TLS certificate. At the same path as in Node's image, so
# both servers read the one MONGODB_URI (tlsCAFile=/app/certs/...).
COPY certs /app/certs
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0

USER porchlight
EXPOSE 8000

# No HEALTHCHECK. ECS doesn't read it: the load balancer checks
# /api/health itself, and the task definition carries any container check.

ENTRYPOINT ["porchlight"]
CMD ["api"]
