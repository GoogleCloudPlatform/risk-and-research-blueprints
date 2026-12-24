#!/usr/bin/env python3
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
"""GKE + Kueue CLI to submit decoupled Stage 1 (CPU Ingest) & Stage 2 (TPU v7x MC) jobs."""

import argparse
from datetime import datetime, timezone
import os
import subprocess


def render_and_apply(
    template_path: str, env_vars: dict[str, str], dry_run: bool
) -> str:
    with open(template_path, "r") as f:
        content = f.read()
    for k, v in env_vars.items():
        # Support both ${VAR} and ${VAR:-default}
        content = content.replace(f"${{{k}}}", v)
        import re

        content = re.sub(rf"\$\{{{k}:-[^}}]*\}}", v, content)
    if dry_run:
        print(content)
        return ""
    res = subprocess.run(
        ["kubectl", "create", "-f", "-"],
        input=content.encode("utf-8"),
        capture_output=True,
        check=True,
    )
    out = res.stdout.decode("utf-8").strip()
    print(out)
    return out


def main():
    parser = argparse.ArgumentParser(
        description="Submit decoupled Monte Carlo jobs to GKE + Kueue."
    )
    parser.add_argument(
        "--stage", choices=["ingest", "simulate", "multihost"], required=True
    )
    parser.add_argument("--gcs_bucket", required=True)
    parser.add_argument(
        "--run_id", default=datetime.now(timezone.utc).strftime("run-%Y%m%d-%H%M%S")
    )
    parser.add_argument("--ingest_image", default="")
    parser.add_argument("--tpu_image", default="")
    parser.add_argument("--bq_table", default="")
    parser.add_argument(
        "--source", default="synthetic", choices=["synthetic", "yfinance"]
    )
    parser.add_argument("--num_assets", default="1024")
    parser.add_argument("--num_paths", default="1000000")
    parser.add_argument("--horizon_days", default="252")
    parser.add_argument("--chunk_paths", default="65536")
    parser.add_argument("--matmul_precision", default="bf16", choices=["bf16", "fp32"])
    parser.add_argument("--compute_aad", default="true", choices=["true", "false"])
    parser.add_argument("--kernel", default="daily", choices=["daily", "fast"])
    parser.add_argument(
        "--fast_sampler",
        default="normal",
        choices=[
            "normal",
            "box_muller",
            "rademacher_mix",
            "rademacher_bits_mix",
            "uniform_mix",
            "popcount8_mix",
            "popcount16_mix",
        ],
    )
    parser.add_argument(
        "--rng_impl",
        default="auto",
        choices=["auto", "threefry2x32", "rbg", "unsafe_rbg"],
    )
    parser.add_argument("--antithetic", default="false", choices=["true", "false"])
    parser.add_argument("--fast_metrics", default="tail", choices=["tail", "sort"])
    parser.add_argument(
        "--daily_sampler", default="normal", choices=["normal", "popcount8_mix"]
    )
    parser.add_argument("--daily_optimized", default="false", choices=["true", "false"])
    parser.add_argument("--dry_run", action="store_true")
    args = parser.parse_args()

    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    tpl_map = {
        "ingest": os.path.join(base_dir, "kubernetes", "jobs", "ingest-job.yaml"),
        "simulate": os.path.join(base_dir, "kubernetes", "jobs", "tpu7x-job.yaml"),
        "multihost": os.path.join(base_dir, "kubernetes", "jobs", "tpu7x-jobset.yaml"),
    }
    env_vars = {
        "GCS_BUCKET": args.gcs_bucket,
        "RUN_ID": args.run_id,
        "INGEST_IMAGE": args.ingest_image,
        "TPU_IMAGE": args.tpu_image,
        "BQ_TABLE": args.bq_table,
        "SOURCE": args.source,
        "NUM_ASSETS": str(args.num_assets),
        "NUM_PATHS": str(args.num_paths),
        "HORIZON_DAYS": str(args.horizon_days),
        "CHUNK_PATHS": str(args.chunk_paths),
        "MATMUL_PRECISION": args.matmul_precision,
        "COMPUTE_AAD": args.compute_aad,
        "KERNEL": args.kernel,
        "FAST_SAMPLER": args.fast_sampler,
        "RNG_IMPL": args.rng_impl,
        "ANTITHETIC": args.antithetic,
        "FAST_METRICS": args.fast_metrics,
        "DAILY_SAMPLER": args.daily_sampler,
        "DAILY_OPTIMIZED": args.daily_optimized,
    }
    render_and_apply(tpl_map[args.stage], env_vars, args.dry_run)


if __name__ == "__main__":
    main()
