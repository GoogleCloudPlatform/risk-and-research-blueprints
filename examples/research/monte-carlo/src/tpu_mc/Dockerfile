# Copyright 2024 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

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
