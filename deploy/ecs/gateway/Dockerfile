# Plan A's private LLM gateway: LiteLLM 1.110.4 (litellm-database, pinned by
# digest; has linux/arm64), our config and a small entrypoint.
#   docker buildx build --platform linux/arm64 -t <repo>:v1 --push deploy/ecs/gateway
FROM ghcr.io/berriai/litellm-database@sha256:d8cd8c5b8bde7e3959b22f5adbd5492d5a12be143173ebb1c7a4f30d07028005

# Use the price list bundled in the image: no download from GitHub at start-up.
# Admin UI sign-in off (LiteLLM 1.110.4 still serves the static page; the admin API
# stays, behind the master key, for the bootstrap task).
ENV LITELLM_LOCAL_MODEL_COST_MAP=True \
    DISABLE_ADMIN_UI=True

COPY config.yaml /app/config.yaml
COPY entrypoint.py /app/gateway_entrypoint.py

# Run as an unprivileged user, like the app image (checked: migrations and start-up work).
USER 10001:10001
ENV HOME=/tmp

EXPOSE 4000
ENTRYPOINT ["/app/.venv/bin/python", "/app/gateway_entrypoint.py"]
