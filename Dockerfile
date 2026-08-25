FROM python:3.12-slim

WORKDIR /app
COPY src /app/src
COPY config.example.toml /app/config.toml

ENV PYTHONPATH=/app/src


CMD ["python", "-m", "arbitrage_scanner", "run", "--config", "/app/config.toml"]
