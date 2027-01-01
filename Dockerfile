# syntax=docker/dockerfile:1.7
# TripMate API and worker (local runs and Plan A on ECS Fargate).
#   API:    the default command
#   worker: the same image, command `python -m tripmate.worker`
#
# Build for Fargate ARM64 (Graviton, cheaper):
#   docker buildx build --platform linux/arm64 -t tripmate .
# Behind a TLS-inspecting proxy, pass its CA as a build secret. It is used only
# while installing packages and never stored in the image:
#   docker buildx build --secret id=extra_ca,src="$REQUESTS_CA_BUNDLE" ...
FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

COPY requirements.txt .
RUN --mount=type=secret,id=extra_ca,required=false \
    if [ -s /run/secrets/extra_ca ]; then export PIP_CERT=/run/secrets/extra_ca; fi; \
    pip install --no-cache-dir -r requirements.txt uv==0.14.0

# Run as an unprivileged user, not root.
RUN useradd --create-home --uid 10001 tripmate
USER tripmate

# The pinned third-party MCP server, installed now (it needs Python 3.13, which
# uv fetches here), so nothing is downloaded and run when the container starts.
RUN --mount=type=secret,id=extra_ca,required=false,uid=10001 \
    if [ -s /run/secrets/extra_ca ]; then export SSL_CERT_FILE=/run/secrets/extra_ca; fi; \
    uv tool install --python 3.13 aviationstack-mcp==1.8.1
ENV PATH="/home/tripmate/.local/bin:${PATH}"

COPY --chown=tripmate tripmate ./tripmate
COPY --chown=tripmate ui ./ui
# The eval harness: Plan A runs it as a one-off task through the LLM gateway.
COPY --chown=tripmate evals ./evals

EXPOSE 8000

# Secrets and AWS credentials come from the environment at run time (ECS task
# definition secrets and the task role), never from the image.
CMD ["uvicorn", "--factory", "tripmate.api:create_app", "--host", "0.0.0.0", "--port", "8000"]
