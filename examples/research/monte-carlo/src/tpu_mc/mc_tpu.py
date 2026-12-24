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

"""Stage 2 (TPU v7x): High-Throughput Correlated Monte Carlo Risk Engine.

Reads a decoupled market_snapshot.npz from GCS, runs sharded correlated Monte Carlo
across all TPU v7x chiplets (single-host or multi-host JobSet), computes VaR/CVaR,
P&L histograms, and optional AAD Component CVaR on-device, writes bulk Parquet
results to GCS, and loads the summary row into BigQuery.
"""

from datetime import datetime, timezone
import io
import json
import os
import time

from absl import app, flags, logging
from google.cloud import bigquery, storage
import jax
import jax.numpy as jnp
from jax.sharding import Mesh
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from kernels import (
    build_aad_component_cvar_fn,
    build_sharded_mc_fn,
    compute_risk_metrics,
)
from kernels_fast import (
    DEFAULT_TAIL_GROUP,
    SAMPLERS,
    build_fast_component_cvar_fn,
    build_fast_mc_fn,
    mix_matrix,
    plan_chunks,
    prepare_inputs,
    risk_metrics_from_sorted_tails,
    risk_metrics_with_histogram,
)

FLAGS = flags.FLAGS

flags.DEFINE_string(
    "snapshot_uri", "", "GCS URI (gs://...) or local path to market_snapshot.npz."
)
flags.DEFINE_string(
    "output_gcs_prefix",
    "",
    "GCS prefix (gs://bucket/results/<run_id>) for Parquet outputs.",
)
flags.DEFINE_string(
    "local_out_dir", "", "Optional local directory to save Parquet/JSON outputs."
)
flags.DEFINE_string(
    "bq_table",
    "",
    "Optional BigQuery table (project.dataset.table) to append summary row.",
)
flags.DEFINE_string("run_id", "", "Run identifier.")
flags.DEFINE_integer(
    "num_paths", 1_000_000, "Total correlated Monte Carlo paths to simulate."
)
flags.DEFINE_integer("horizon_days", 252, "Simulation horizon in trading days.")
flags.DEFINE_integer("chunk_paths", 32768, "Paths per scan chunk per chiplet.")
flags.DEFINE_integer("step_block", 8, "Number of daily steps fused per MXU GEMM block.")
flags.DEFINE_enum(
    "matmul_precision",
    "bf16",
    ["bf16", "fp32"],
    "MXU matmul input precision (bf16 with FP32 accumulate, or pure fp32).",
)
flags.DEFINE_enum(
    "kernel",
    "daily",
    ["daily", "fast"],
    "Simulation kernel. 'daily' steps every trading day (kernels.py). 'fast' draws one exact "
    "step over the whole horizon (kernels_fast.py); valid when only terminal values are needed.",
)
flags.DEFINE_enum(
    "fast_sampler",
    "normal",
    list(SAMPLERS),
    "Sampler for --kernel=fast. 'normal' and 'box_muller' are exact ('box_muller' is the faster "
    "one on TPU). The '*_mix' samplers are faster "
    "approximations. 'popcount8_mix' is the fastest on TPU and the closest to 'normal' in the "
    "far tail; the sign and uniform samplers are slightly low there (VaR 99.9).",
)
flags.DEFINE_boolean(
    "antithetic",
    False,
    "With --kernel=fast, use every draw z also as -z: one draw and one matrix product for two "
    "paths. Paths are then pairwise dependent; --num_paths still counts all paths.",
)
flags.DEFINE_enum(
    "fast_metrics",
    "tail",
    ["tail", "sort"],
    "With --kernel=fast: 'tail' keeps each chunk's largest losses inside the simulation and sorts "
    "only those (exact, checked at run time); 'sort' sorts every terminal value.",
)
flags.DEFINE_enum(
    "daily_sampler",
    "normal",
    ["normal", "popcount8_mix"],
    "Sampler for --kernel=daily. 'popcount8_mix' is a faster approximation (see kernels_fast.py).",
)
flags.DEFINE_boolean(
    "daily_optimized",
    False,
    "With --kernel=daily: add each block's daily draws before the matrix product, compute the "
    "portfolio value as a float32 sum, and build the histogram from one sort. Same draws.",
)
flags.DEFINE_string(
    "compilation_cache_dir",
    "",
    "Directory for JAX's persistent compilation cache. On a volume that outlives the pod, later "
    "runs with the same shapes skip compilation.",
)
flags.DEFINE_enum(
    "rng_impl",
    "auto",
    ["auto", "threefry2x32", "rbg", "unsafe_rbg"],
    "Random number generator. 'auto': the fast kernel uses rbg on TPU and threefry2x32 elsewhere, "
    "the daily kernel keeps threefry2x32. An explicit value applies to either kernel.",
)
flags.DEFINE_integer("seed", 0, "Base PRNG seed offset.")
flags.DEFINE_string(
    "tpu_topology", "2x2x1", "TPU topology label recorded in telemetry."
)
flags.DEFINE_boolean(
    "multihost", False, "Initialize jax.distributed for multi-host JobSets."
)
flags.DEFINE_boolean(
    "compute_aad",
    True,
    "Compute Component CVaR 99. The daily kernel differentiates a small sample (--aad_paths) with "
    "jax.grad; the fast kernel averages per-asset losses over the tail of all paths.",
)
flags.DEFINE_integer("aad_paths", 16384, "Paths used for the AAD Component CVaR pass.")


def parse_gcs_uri(uri: str) -> tuple[str, str]:
    assert uri.startswith("gs://"), f"Expected gs:// URI, got {uri}"
    rest = uri[5:]
    bucket, _, blob = rest.partition("/")
    return bucket, blob


def load_snapshot(uri: str) -> dict:
    if uri.startswith("gs://"):
        bucket_name, blob_name = parse_gcs_uri(uri)
        client = storage.Client()
        raw = client.bucket(bucket_name).blob(blob_name).download_as_bytes()
        npz = np.load(io.BytesIO(raw), allow_pickle=True)
    else:
        npz = np.load(uri, allow_pickle=True)
    return {k: npz[k] for k in npz.files}


def upload_bytes(gcs_prefix: str, filename: str, data: bytes, content_type: str) -> str:
    bucket_name, prefix = parse_gcs_uri(gcs_prefix.rstrip("/"))
    blob_path = f"{prefix}/{filename}" if prefix else filename
    client = storage.Client()
    client.bucket(bucket_name).blob(blob_path).upload_from_string(
        data, content_type=content_type
    )
    return f"gs://{bucket_name}/{blob_path}"


def write_parquet_bytes(table: pa.Table) -> bytes:
    buf = io.BytesIO()
    pq.write_table(table, buf, compression="snappy")
    return buf.getvalue()


def main(argv):
    del argv
    t_e2e_start = time.perf_counter()

    if FLAGS.compilation_cache_dir:
        os.makedirs(FLAGS.compilation_cache_dir, exist_ok=True)
        jax.config.update("jax_compilation_cache_dir", FLAGS.compilation_cache_dir)
        jax.config.update("jax_persistent_cache_min_entry_size_bytes", -1)
        jax.config.update("jax_persistent_cache_min_compile_time_secs", 0)

    if FLAGS.multihost:
        jax.distributed.initialize()

    proc_idx = jax.process_index()
    num_devices = jax.device_count()
    local_devices = jax.local_device_count()
    platform = jax.default_backend()
    device_kind = jax.devices()[0].device_kind if jax.devices() else platform

    if proc_idx == 0:
        logging.info(
            "JAX initialized: backend=%s device_kind=%s global_devices=%d local_devices=%d process=%d/%d",
            platform,
            device_kind,
            num_devices,
            local_devices,
            proc_idx,
            jax.process_count(),
        )

    run_id = FLAGS.run_id or datetime.now(timezone.utc).strftime("run-%Y%m%d-%H%M%S")
    snap = load_snapshot(FLAGS.snapshot_uri)
    num_assets = int(snap["num_assets"])
    num_assets_padded = int(snap["num_assets_padded"])

    spot = jnp.asarray(snap["spot"], dtype=jnp.float32)
    mu_daily = jnp.asarray(snap["mu_daily"], dtype=jnp.float32)
    sigma_daily = jnp.asarray(snap["sigma_daily"], dtype=jnp.float32)
    # GBM log-return drift per day: (mu - 0.5 * sigma^2)
    drift_step = mu_daily - 0.5 * (sigma_daily**2)
    cholesky_lt = jnp.asarray(snap["cholesky_l"].T, dtype=jnp.float32)
    weights = jnp.asarray(snap["weights"], dtype=jnp.float32)
    initial_value = jnp.dot(spot, weights)

    # Align num_paths to be divisible by num_devices
    num_paths = (FLAGS.num_paths // num_devices) * num_devices
    if num_paths == 0:
        num_paths = num_devices

    mesh = Mesh(np.array(jax.devices()), ("paths",))
    antithetic = False
    metrics_mode = "histogram"
    fast_component_fn = None
    if FLAGS.kernel == "fast":
        if FLAGS.daily_sampler != "normal" or FLAGS.daily_optimized:
            logging.warning(
                "--daily_sampler and --daily_optimized only apply with --kernel=daily; ignored."
            )
        rng_impl = FLAGS.rng_impl
        if rng_impl == "auto":
            rng_impl = "rbg" if platform == "tpu" else "threefry2x32"
        sampler = FLAGS.fast_sampler
        antithetic = FLAGS.antithetic
        f_spot, f_drift, f_m, f_weights = (
            jnp.asarray(a) for a in prepare_inputs(snap, FLAGS.horizon_days, sampler)
        )
        tail_group = DEFAULT_TAIL_GROUP if FLAGS.fast_metrics == "tail" else 0
        if tail_group:
            try:
                plan_chunks(
                    num_paths, num_devices, FLAGS.chunk_paths, antithetic, tail_group
                )
            except ValueError as e:
                logging.warning(
                    "--fast_metrics=tail not possible (%s); sorting every value instead.",
                    e,
                )
                tail_group = 0
        metrics_mode = "tail" if tail_group else "sort"
        fast_kwargs = dict(
            rng_impl=rng_impl,
            sampler=sampler,
            rng_dtype=jnp.bfloat16,
            mm_bf16=FLAGS.matmul_precision == "bf16",
            antithetic=antithetic,
            tail_group=tail_group,
            # exp(x) * spot * weight == exp(x + log(spot * weight)); only when every term is positive.
            fold_weights=bool(np.all(np.asarray(f_spot) * np.asarray(f_weights) > 0)),
        )
        fast_mc, local_chunk, num_chunks = build_fast_mc_fn(
            mesh,
            num_paths,
            FLAGS.chunk_paths,
            sorted_tails=bool(tail_group),
            **fast_kwargs,
        )
        if FLAGS.compute_aad:
            fast_component_fn = build_fast_component_cvar_fn(
                mesh, num_paths, FLAGS.chunk_paths, **fast_kwargs
            )
        steps_per_path = 1  # one exact step covers the whole horizon

        if tail_group:

            def simulate(seed):
                return fast_mc(
                    jnp.int32(seed), f_spot, f_drift, f_m, f_weights, initial_value
                )

            def compute_metrics(sim_out):
                # Each chunk kept only its largest losses and each device sorted its own, so VaR /
                # CVaR are selected across devices without a global sort. The histogram counts
                # values below each edge.
                m = risk_metrics_from_sorted_tails(
                    *sim_out, initial_value, num_shards=int(num_devices)
                )
                if not bool(m["tail_complete"]):
                    logging.warning(
                        "A chunk held more tail losses than it kept; sorting every value instead."
                    )
                    m = risk_metrics_with_histogram(sim_out[0], initial_value)
                return m
        else:

            def simulate(seed):
                return fast_mc(jnp.int32(seed), f_spot, f_drift, f_m, f_weights)

            def compute_metrics(sim_out):
                # Same outputs as compute_risk_metrics, from one sort. jnp.histogram bins every value
                # separately, which on TPU costs several times the simulation at 100M paths.
                return risk_metrics_with_histogram(sim_out, initial_value)

    else:
        if (
            FLAGS.fast_sampler != "normal"
            or FLAGS.antithetic
            or FLAGS.fast_metrics != "tail"
        ):
            logging.warning(
                "--fast_sampler, --antithetic and --fast_metrics only apply with --kernel=fast; ignored."
            )
        daily_rng = None if FLAGS.rng_impl == "auto" else FLAGS.rng_impl
        rng_impl = daily_rng or "threefry2x32"
        sampler = FLAGS.daily_sampler
        daily_lt = cholesky_lt
        if sampler != "normal":
            daily_lt = jnp.asarray(
                mix_matrix(np.asarray(snap["cholesky_l"]).T, sampler), dtype=jnp.float32
            )
        run_mc, local_chunk, num_chunks = build_sharded_mc_fn(
            mesh=mesh,
            num_paths=num_paths,
            horizon_days=FLAGS.horizon_days,
            chunk_paths=FLAGS.chunk_paths,
            step_block=FLAGS.step_block,
            matmul_precision=FLAGS.matmul_precision,
            rng_impl=daily_rng,
            sampler=sampler,
            sum_first=FLAGS.daily_optimized,
            fp32_value=FLAGS.daily_optimized,
        )
        steps_per_path = FLAGS.horizon_days
        metrics_mode = "sort" if FLAGS.daily_optimized else "histogram"

        def simulate(seed):
            return run_mc(jnp.int32(seed), spot, drift_step, daily_lt, weights)

        def compute_metrics(sim_out):
            if FLAGS.daily_optimized:
                return risk_metrics_with_histogram(sim_out, initial_value)
            return compute_risk_metrics(sim_out, initial_value)

    if proc_idx == 0:
        logging.info(
            "Config: kernel=%s sampler=%s antithetic=%s metrics=%s rng=%s assets=%d (padded=%d) paths=%d horizon=%d local_chunk=%d chunks/device=%d precision=%s",
            FLAGS.kernel,
            sampler,
            antithetic,
            metrics_mode,
            rng_impl,
            num_assets,
            num_assets_padded,
            num_paths,
            FLAGS.horizon_days,
            local_chunk,
            num_chunks,
            FLAGS.matmul_precision,
        )

    # 1. Warmup / XLA compile pass (timed separately from steady-state execution)
    t_comp_start = time.perf_counter()
    warmup_metrics = compute_metrics(simulate(FLAGS.seed + 10000))
    jax.block_until_ready(warmup_metrics["var_99"])
    compile_sec = time.perf_counter() - t_comp_start

    # 2. Steady-state timed benchmark execution
    t_exec_start = time.perf_counter()
    metrics = compute_metrics(simulate(FLAGS.seed))
    jax.block_until_ready(metrics["var_99"])
    execute_sec = time.perf_counter() - t_exec_start

    # 3. Optional AAD Component CVaR pass
    aad_sec = None
    aad_component_cvar = None
    if fast_component_fn is not None:
        # Component CVaR 99 on the same paths as the timed run: per-asset loss averaged over the
        # paths at or beyond VaR 99. Equals weight * dCVaR/dweight; needs no differentiation.
        comp_args = (f_spot, f_drift, f_m, f_weights, initial_value)
        jax.block_until_ready(
            fast_component_fn(
                jnp.int32(FLAGS.seed + 10000), *comp_args, warmup_metrics["var_99"]
            )
        )
        t_aad = time.perf_counter()
        tail_count, comp_sum = fast_component_fn(
            jnp.int32(FLAGS.seed), *comp_args, metrics["var_99"]
        )
        jax.block_until_ready(comp_sum)
        aad_sec = time.perf_counter() - t_aad
        aad_component_cvar = (
            np.asarray(comp_sum, dtype=np.float64) / max(int(tail_count), 1)
        )[:num_assets]
    elif FLAGS.compute_aad and proc_idx == 0:
        aad_fn = build_aad_component_cvar_fn(
            horizon_days=FLAGS.horizon_days,
            aad_paths=FLAGS.aad_paths,
            step_block=FLAGS.step_block,
            matmul_precision=FLAGS.matmul_precision,
        )
        # Compile + run AAD
        _, _, comp = aad_fn(FLAGS.seed + 999, spot, drift_step, cholesky_lt, weights)
        jax.block_until_ready(comp)
        t_aad = time.perf_counter()
        _, _, comp = aad_fn(FLAGS.seed, spot, drift_step, cholesky_lt, weights)
        jax.block_until_ready(comp)
        aad_sec = time.perf_counter() - t_aad
        aad_component_cvar = np.asarray(comp)[:num_assets]

    end_to_end_sec = time.perf_counter() - t_e2e_start
    # Steps actually simulated: the fast kernel takes one step per path, not one per day.
    total_steps = int(num_paths) * int(num_assets) * int(steps_per_path)
    paths_per_sec = float(num_paths) / max(execute_sec, 1e-9)
    steps_per_sec = float(total_steps) / max(execute_sec, 1e-9)

    if proc_idx == 0:
        summary = {
            "run_id": run_id,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "snapshot_uri": FLAGS.snapshot_uri,
            "accelerator": f"{platform}:{device_kind}",
            "tpu_topology": FLAGS.tpu_topology,
            "num_devices": int(num_devices),
            "matmul_precision": FLAGS.matmul_precision,
            "kernel": FLAGS.kernel,
            "sampler": sampler,
            "rng_impl": rng_impl,
            "antithetic": bool(antithetic),
            "metrics_mode": metrics_mode,
            "num_assets": num_assets,
            "num_assets_padded": num_assets_padded,
            "num_paths": int(num_paths),
            "horizon_days": int(FLAGS.horizon_days),
            "total_asset_day_steps": total_steps,
            "compile_sec": round(compile_sec, 4),
            "execute_sec": round(execute_sec, 4),
            "end_to_end_sec": round(end_to_end_sec, 4),
            "paths_per_sec": round(paths_per_sec, 2),
            "asset_day_steps_per_sec": round(steps_per_sec, 2),
            "initial_portfolio_value": float(initial_value),
            "mean_terminal_value": float(metrics["mean_terminal_value"]),
            "std_terminal_value": float(metrics["std_terminal_value"]),
            "var_95": float(metrics["var_95"]),
            "var_99": float(metrics["var_99"]),
            "var_999": float(metrics["var_999"]),
            "cvar_95": float(metrics["cvar_95"]),
            "cvar_99": float(metrics["cvar_99"]),
            "cvar_999": float(metrics["cvar_999"]),
            "aad_component_var_sec": round(aad_sec, 4) if aad_sec is not None else None,
            "results_gcs_uri": FLAGS.output_gcs_prefix or None,
        }

        summary_table = pa.Table.from_pylist([summary])
        summary_parquet = write_parquet_bytes(summary_table)

        counts = np.asarray(metrics["hist_counts"])
        edges = np.asarray(metrics["hist_edges"])
        hist_table = pa.Table.from_pydict(
            {
                "run_id": [run_id] * len(counts),
                "bin_left": edges[:-1].astype(np.float64),
                "bin_right": edges[1:].astype(np.float64),
                "count": counts.astype(np.int64),
            }
        )
        hist_parquet = write_parquet_bytes(hist_table)

        if FLAGS.local_out_dir:
            os.makedirs(FLAGS.local_out_dir, exist_ok=True)
            with open(os.path.join(FLAGS.local_out_dir, "summary.parquet"), "wb") as f:
                f.write(summary_parquet)
            with open(
                os.path.join(FLAGS.local_out_dir, "histogram.parquet"), "wb"
            ) as f:
                f.write(hist_parquet)
            with open(os.path.join(FLAGS.local_out_dir, "summary.json"), "w") as f:
                json.dump(summary, f, indent=2)

        if FLAGS.output_gcs_prefix:
            s_uri = upload_bytes(
                FLAGS.output_gcs_prefix,
                "summary.parquet",
                summary_parquet,
                "application/octet-stream",
            )
            upload_bytes(
                FLAGS.output_gcs_prefix,
                "histogram.parquet",
                hist_parquet,
                "application/octet-stream",
            )
            if aad_component_cvar is not None:
                tickers = [str(t) for t in snap["tickers"][:num_assets]]
                aad_table = pa.Table.from_pydict(
                    {
                        "run_id": [run_id] * num_assets,
                        "ticker": tickers,
                        "component_cvar_99": aad_component_cvar.astype(np.float64),
                    }
                )
                upload_bytes(
                    FLAGS.output_gcs_prefix,
                    "aad_component_cvar.parquet",
                    write_parquet_bytes(aad_table),
                    "application/octet-stream",
                )
            logging.info("Uploaded Parquet results to %s", s_uri)

        if FLAGS.bq_table:
            bq_client = bigquery.Client()
            row = dict(summary)
            # Send only the columns the table has, so a table created before a field was
            # added keeps accepting rows.
            try:
                columns = {f.name for f in bq_client.get_table(FLAGS.bq_table).schema}
                dropped = sorted(set(row) - columns)
                if dropped:
                    logging.warning(
                        "BigQuery table has no column for %s; not stored there.",
                        dropped,
                    )
                    row = {k: v for k, v in row.items() if k in columns}
            except Exception as e:  # pylint: disable=broad-except
                logging.warning(
                    "Could not read the BigQuery table schema (%s); sending all fields.",
                    e,
                )
            errors = bq_client.insert_rows_json(FLAGS.bq_table, [row])
            if errors:
                logging.error("BigQuery insert errors: %s", errors)
            else:
                logging.info(
                    "Inserted summary row into BigQuery table %s", FLAGS.bq_table
                )

        print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    app.run(main)
