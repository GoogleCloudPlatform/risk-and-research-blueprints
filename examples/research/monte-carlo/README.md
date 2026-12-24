# High-Throughput Correlated Monte Carlo Risk Engine on TPU v7x (GKE + Kueue)

This blueprint implements a **decoupled, GKE-only, Kueue-orchestrated** portfolio risk engine targeting **Google Cloud TPU v7x (Ironwood)** with **DWS Flex-start** (`ProvisioningRequest`) autoscaling from `0 → N → 0`.

## Architecture

1. **Stage 1 — Market Data & Covariance Prep (`src/ingest/ingest.py`, CPU Spot Pool):**
   - Scheduled via Kueue `lq-cpu-ingest` (`cpu-spot-flavor`).
   - Loads historical returns (`--source=yfinance`) or generates a deterministic multi-factor correlated portfolio (`--source=synthetic`), computes the regularized covariance matrix $\Sigma$ and Cholesky factor $L$, pads asset dimensions to multiples of 256 for TPU7x MXU tiling, and uploads a compact `market_snapshot.npz` to GCS.
2. **Stage 2 — Correlated Monte Carlo Engine (`src/tpu_mc/mc_tpu.py` + `kernels.py`, TPU v7x Pool):**
   - Scheduled via Kueue `lq-tpu7x` (`tpu7x-flex-flavor` + DWS `ProvisioningRequestConfig`).
   - Defaults to `tpu7x-standard-4t` (`2x2x1` = 4 chips / **8 JAX chiplets**, 768 GiB HBM3e) with a `JobSet` template (`kubernetes/jobs/tpu7x-jobset.yaml`) for multi-host `2x2x2+` slices.
   - Saturates TPU7x **256×256 MXUs** with correlated shock GEMMs ($Z \cdot L^T$, BF16 inputs + FP32 accumulation), streams millions of paths via `jax.lax.scan`, computes **VaR (95%, 99%, 99.9%)**, **CVaR / Expected Shortfall**, **200-bin P&L histograms**, and **AAD Component CVaR** (`jax.grad`) directly on-device.
   - Writes bulk Snappy-compressed Parquet files to GCS and appends a summary row to BigQuery (`monte_carlo_tpu7x.portfolio_risk_summary`).

## Run it step by step

Steps 3 to 6 were run as written on a single-chip Spot TPU v7x pool on 2026-12-16; the times
and expected values are from that run. Steps 1 and 2 describe how that cluster was built; they
were checked with [32m[1mSuccess![0m The configuration is valid.
[0m, not re-applied for this guide. The Terraform defaults target a four-chip Flex-start pool; the variables in step 1 select the
single-chip Spot configuration that the job manifests and Kueue flavours in this directory expect.

**You need:** a Google Cloud project with billing and TPU v7x quota in the chosen zones, and
`gcloud`, `terraform`, `kubectl` and Python 3.11 or later on your machine.

### 1. Create the cluster, bucket and results table (about 15 minutes)

```bash
cd examples/research/monte-carlo
export PROJECT_ID=your-project-id
terraform init
terraform apply \
  -var="project_id=${PROJECT_ID}" \
  -var="tpu_machine_type=tpu7x-standard-1t" \
  -var="tpu_topology=1x1x1" \
  -var="tpu_provisioning_mode=spot" \
  -var="tpu_max_nodes=4"
```

### 2. Connect `kubectl` and install the queues

```bash
$(terraform output -raw gke_credentials_command)
kubectl apply --server-side -k kubernetes
kubectl rollout status deployment/kueue-controller-manager -n kueue-system --timeout=180s
kubectl apply --server-side -k kubernetes   # second pass creates the queues once Kueue is up
kubectl get localqueue -n team-b            # expect lq-cpu-ingest and lq-tpu7x
```

### 3. Build the three images (about 10 minutes)

```bash
gcloud builds submit . --project="${PROJECT_ID}" --region=us-central1 --config=cloudbuild.yaml
```

This builds `mc-ingest` (CPU), `mc-tpu` (TPU v7x and v6e) and `mc-gpu` (NVIDIA GPUs).

### 4. Prepare a market snapshot (about 2 minutes)

```bash
export GCS_BUCKET=$(terraform output -raw gcs_bucket)
export BQ_TABLE=$(terraform output -raw bigquery_summary_table)
export AR_URL=$(terraform output -raw artifact_registry_url)
export RUN_ID="demo-$(date -u +%Y%m%d-%H%M%S)"

python3 src/submit.py --stage=ingest \
  --gcs_bucket="$GCS_BUCKET" --run_id="$RUN_ID" \
  --ingest_image="${AR_URL}/mc-ingest:latest" \
  --source=synthetic --num_assets=1024

kubectl get jobs -n team-b -w        # wait for mc-ingest-... to show Complete, then Ctrl-C
```

### 5. Run the simulation on TPU v7x (2 to 3 minutes once a node is up)

```bash
python3 src/submit.py --stage=simulate \
  --gcs_bucket="$GCS_BUCKET" --bq_table="$BQ_TABLE" --run_id="$RUN_ID" \
  --tpu_image="${AR_URL}/mc-tpu:latest" \
  --num_paths=100000000 --chunk_paths=250000 \
  --kernel=fast --fast_sampler=box_muller

kubectl get jobs -n team-b -w        # wait for mc-tpu7x-... to show Complete
```

A new Spot node takes several minutes to start; the job waits in the queue until then.

### 6. Read the results

```bash
kubectl logs -n team-b -l app=mc-tpu7x --tail=40          # the JSON summary
gcloud storage ls "gs://${GCS_BUCKET}/results/${RUN_ID}/"   # summary, histogram, component CVaR
bq query --use_legacy_sql=false \
  "SELECT run_id, num_paths, execute_sec, var_99, cvar_99 FROM \`${BQ_TABLE}\` WHERE run_id = '${RUN_ID}'"
```

If the node has already been removed, the pod log is gone; the same summary is in Cloud Logging
and in `summary.parquet` in the bucket.

**What to expect** with the synthetic 1,024-asset snapshot (portfolio value 10,000,000) and the
command of step 5, on one TPU v7x chip:

| Field | Value in the test run | Comment |
| :--- | :--- | :--- |
| `execute_sec` | 0.70 | 100 million paths, including VaR, CVaR and histogram |
| `compile_sec` | 20 | first run of a pod; see `--compilation_cache_dir` |
| `mean_terminal_value` | 10,787,789 | closed form: 10,787,924 |
| `std_terminal_value` | 1,742,677 | closed form: 1,742,872 |
| `var_99` | 2,625,561 | changes by a few hundred with the seed |
| `cvar_99` | 2,993,830 | |
| `aad_component_var_sec` | 0.72 | component CVaR 99 over all paths |

Mean and standard deviation should be within about 0.002 and 0.02 percent of the closed form.

### 7. Faster settings

| Add to step 5 | Time for 100 million paths | Trade-off |
| :--- | :--- | :--- |
| nothing (as above) | 0.70 s | exact sampler, independent paths |
| `--antithetic=true` | 0.40 s | paths are pairwise dependent |
| `--fast_sampler=popcount8_mix` | 0.21 s | approximate sampler; CVaR 99.9 about 0.02 percent low |
| `--fast_sampler=popcount8_mix --antithetic=true --chunk_paths=500000` | 0.14 s | both of the above |
| `--matmul_precision=fp32` | slower | matches double precision to six digits (see below) |

### 8. Clean up

```bash
kubectl delete jobs -n team-b -l kueue.x-k8s.io/queue-name=lq-tpu7x
kubectl delete jobs -n team-b -l kueue.x-k8s.io/queue-name=lq-cpu-ingest
terraform destroy -var="project_id=${PROJECT_ID}"
```

### If something goes wrong

- **The TPU job stays pending.** Spot TPU capacity comes and goes. `kubectl describe pod` shows
  the scale-up events. Try the other zone in `tpu_zones`, or a reservation
  (`tpu_provisioning_mode=reservation`).
- **The job restarts.** A Spot node was reclaimed; the job retries up to twice. A run takes
  under a minute of TPU time, so retries are cheap.
- **`Project was not passed` or permission errors in the first seconds of a pod.** Workload
  identity can lag on a new node; the job retries.
- **Compilation takes 20 seconds every time.** Point `--compilation_cache_dir` at a volume that
  outlives the pod.

## How results were checked against double precision

The kernel computes in single precision, with a bfloat16 matrix product by default. To measure
what that costs, the same random numbers were valued twice: by the kernel on the accelerator, and
in float64 with NumPy on the host. Two million paths, 1,024 assets, TPU v7x and H100:

| Setting | Difference per path | Mean / standard deviation | VaR and CVaR, 95 to 99.9 percent |
| :--- | :--- | :--- | :--- |
| Default (bfloat16 matrix product) | 0.027 percent, unbiased | within 0.004 percent | within 0.02 percent |
| `--matmul_precision=fp32` | 0.00004 percent | within 0.00004 percent | within 0.0001 percent |
| `--fast_sampler=popcount8_mix` | 0.0016 percent | within 0.0003 percent | within 0.003 percent |
| Daily kernel, `--matmul_precision=fp32` | 0.000005 percent | below 0.00001 percent | below 0.00001 percent |

TPU v7x and H100 give the same differences. The approximate samplers differ from the exact one
by design; that difference is separate from this table and is described below.
`test_kernels_fast.py` repeats the comparison on CPU on every run, and checks the risk metrics
against an independent float64 computation.

## Fast kernel for terminal-value risk (`--kernel=fast`)

VaR and CVaR at the horizon depend only on terminal values. With constant drift and
covariance, 252 daily steps have the same terminal distribution as one step with the
drift scaled by 252 and the Cholesky factor by √252. `--kernel=fast` draws that single
step, so it does about 1/252 of the work for the same answer. Use the default
`--kernel=daily` when a product depends on the path.

```bash
python3 src/submit.py \
  --stage=simulate \
  --gcs_bucket="$GCS_BUCKET" \
  --bq_table="$BQ_TABLE" \
  --run_id="$RUN_ID" \
  --tpu_image="${AR_URL}/mc-tpu:latest" \
  --num_paths=100000000 \
  --chunk_paths=250000 \
  --kernel=fast
```

| Flag | Values | Notes |
| :--- | :--- | :--- |
| `--kernel` | `daily` (default), `fast` | `fast` is exact for terminal values. |
| `--fast_sampler` | `normal` (default), `box_muller`, `popcount8_mix`, `popcount16_mix`, `rademacher_mix`, `rademacher_bits_mix`, `uniform_mix` | `normal` and `box_muller` are exact; `box_muller` is the faster of the two on TPU. The `*_mix` samplers draw cheap variates and rely on the matrix multiply to make them Gaussian; they are approximations. `popcount8_mix` (bit-count of a random byte per variate) is the fastest on TPU and stays closest to `normal` in the tails; `popcount16_mix` is closer still and slightly slower. The sign and uniform samplers came out 0.1–0.2% low at VaR / CVaR 99.9 in testing. |
| `--antithetic` | `false` (default), `true` | Uses every draw `z` also as `-z`, so two paths share one draw and one matrix multiply. `--num_paths` still counts all paths, but they are pairwise dependent. |
| `--fast_metrics` | `tail` (default), `sort` | `tail` keeps each chunk's largest losses during the simulation, sorts them on each device and selects the quantiles across devices; `sort` sorts every terminal value. Both give the same VaR / CVaR and histogram. `tail` checks at run time that nothing above VaR 95 was dropped and falls back to `sort` otherwise. It needs the paths per device to be a multiple of 2,000 (4,000 with `--antithetic`); if they are not, `sort` is used. |
| `--rng_impl` | `auto` (default), `threefry2x32`, `rbg`, `unsafe_rbg` | `auto`: the fast kernel uses `rbg` on TPU, where it is faster, and `threefry2x32` elsewhere; the daily kernel keeps `threefry2x32`. Changing it changes the random streams. |
| `--compilation_cache_dir` | path (default: off) | JAX persistent compilation cache. On a volume that outlives the pod, later runs with the same shapes skip most of the compile time. |

Notes:

- The summary's `total_asset_day_steps` counts steps actually simulated, so with
  `--kernel=fast` it is paths × assets. Compare kernels on `paths_per_sec`.
- With `--kernel=fast`, `--compute_aad` does not differentiate. Component CVaR 99 is the
  per-asset loss averaged over the paths at or beyond VaR 99, computed on every path in a
  second pass over the same draws. The components add up to CVaR 99.
- `--kernel=fast` has not been run on multi-host slices.

## Options for the daily kernel

The defaults reproduce the original paths. These options keep daily stepping:

| Flag | Values | Notes |
| :--- | :--- | :--- |
| `--rng_impl` | `auto` (default, `threefry2x32`), `rbg` | `rbg` is about twice as fast on TPU. Different random streams. |
| `--daily_optimized` | `false` (default), `true` | Adds each block's daily draws before the matrix multiply (same draws, one multiply per block), computes the portfolio value as a float32 sum, and builds the histogram from one sort. Larger `--step_block` values then cost no extra memory in the multiply. |
| `--daily_sampler` | `normal` (default), `popcount8_mix` | Bit-count sampler for the daily shocks; an approximation, as above. |

## Local Unit Tests (CPU)

```bash
python3 src/tpu_mc/test_kernels.py
python3 src/tpu_mc/test_kernels_fast.py
```
