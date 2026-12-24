# Copyright 2024 Google LLC
FROM python:3.13-slim

WORKDIR /app
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

COPY ingest.py /app/
ENTRYPOINT ["python3", "/app/ingest.py"]
