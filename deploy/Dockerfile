FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY pyproject.toml README.md LICENSE ./
COPY src/ ./src/
RUN pip install --no-cache-dir --no-deps . && rm -rf build
COPY .env.example ./
# Containers must bind all interfaces or published ports are unreachable; the example
# registry reads ${LOOM_HOST:-127.0.0.1}. .env is read from /app/.env (mount it, or
# create it with `loom init`).
ENV LOOM_HOST=0.0.0.0 \
    LOOM_ENV_FILE=/app/.env

EXPOSE 9000 9001 5140/udp
HEALTHCHECK --interval=15s --timeout=5s --start-period=20s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9001/health', timeout=4)"

CMD ["loom"]
