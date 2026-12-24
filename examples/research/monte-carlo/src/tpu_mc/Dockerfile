# Copyright 2024 Google LLC
# JAX TPU image for the Monte Carlo kernels (TPU v7x and TPU v6e).
# Built on a plain Python base because the Google TPU base image
# (us-docker.pkg.dev/cloud-tpu-images/jax-ai-image/tpu) stops at JAX 0.9.0.
# jax[tpu] pins the matching libtpu runtime.
FROM python:3.13-slim

WORKDIR /app
COPY requirements.txt /app/
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir "jax[tpu]==0.12.1" -r requirements.txt

COPY kernels.py kernels_fast.py mc_tpu.py /app/
ENTRYPOINT ["python3", "/app/mc_tpu.py"]
