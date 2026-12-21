FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /usr/local/bin/uv

WORKDIR /opt/litellm-gateway
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CONFIG_FILE_PATH=/opt/litellm-gateway/config.yaml \
    LITELLM_OFFLINE_MODE=true \
    GATEWAY_HOST=127.0.0.1 \
    GATEWAY_PORT=8002

COPY requirements.txt .
RUN uv pip install --system --no-cache -r requirements.txt \
    && useradd --create-home --uid 10001 gateway

COPY gateway.py ollama_proxy.py ./
USER gateway
CMD ["/bin/sh", "-ec", "exec python -m uvicorn gateway:app --host \"$GATEWAY_HOST\" --port \"$GATEWAY_PORT\" --lifespan on --no-proxy-headers"]
