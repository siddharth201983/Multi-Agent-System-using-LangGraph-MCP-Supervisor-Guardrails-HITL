FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt .

# uv provides uvx, which launches the AviationStack MCP server.
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt uv==0.14.0

COPY . .

# Run as an unprivileged user, not root.
RUN useradd --create-home --uid 10001 tripmate && chown -R tripmate /app
USER tripmate

EXPOSE 8000

# Secrets and AWS credentials come from the environment at run time
# (docker run --env-file, or a task role when deployed), never from the image.
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
