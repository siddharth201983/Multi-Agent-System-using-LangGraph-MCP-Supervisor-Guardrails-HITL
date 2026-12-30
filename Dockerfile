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

# Install the pinned third-party MCP server now (it needs Python 3.13, which
# uv fetches here), so nothing is downloaded and run when the container starts.
RUN uv tool install --python 3.13 aviationstack-mcp==1.8.1
ENV PATH="/home/tripmate/.local/bin:${PATH}"

EXPOSE 8000

# Secrets and AWS credentials come from the environment at run time
# (docker run --env-file, or a task role when deployed), never from the image.
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
