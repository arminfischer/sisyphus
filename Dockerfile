FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY agent/ ./agent/

# Persistent data directory (mounted as a volume)
RUN mkdir -p /data

# Ensure Docker always uses /data regardless of Python default
ENV DB_PATH=/data/sisyphus.db

CMD ["python", "-m", "agent.main"]
