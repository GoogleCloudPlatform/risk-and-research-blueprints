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

"""High-throughput correlated Monte Carlo JAX kernels tuned for TPU v7x (Ironwood).

Key TPU v7x optimizations:
1. 256x256 MXU saturation: correlated normal shocks Z @ L^T executed as large dense
   GEMMs with asset dimension padded to multiples of 256 and BF16 inputs + FP32
   accumulation (or pure FP32 when requested).
2. HBM3e chunking via jax.lax.scan: streams millions of paths across chiplets
   with bounded on-chip memory and zero host spills.
3. Dual-chiplet & multi-host SPMD sharding: zero inter-chip communication during
   path generation; stateless PRNG key folding guarantees deterministic paths
   across arbitrary chip/slice counts.
4. On-device risk aggregation & AAD: VaR, CVaR (Expected Shortfall), P&L
   histograms, and Euler Component CVaR via jax.grad computed directly on TPU.
"""

from functools import partial
import inspect

import jax
import jax.numpy as jnp
from jax.sharding import Mesh, NamedSharding, PartitionSpec as P

try:
    from jax import shard_map
except ImportError:
    from jax.experimental.shard_map import shard_map


def _simulate_single_chunk(
    chunk_key: jax.Array,
    spot: jax.Array,
    drift_step: jax.Array,
    cholesky_lt: jax.Array,
    weights: jax.Array,
    local_chunk_paths: int,
    horizon_days: int,
    step_block: int,
    matmul_precision: str,
    sampler: str = "normal",
    sum_first: bool = False,
    fp32_value: bool = False,
) -> jax.Array:
    """Simulates `local_chunk_paths` correlated paths over `horizon_days` steps.

    Optional, all off by default (the defaults reproduce the original paths):
      sampler="popcount8_mix": daily shocks from bit-counts of random bytes (Binomial(8, 1/2) - 4);
        `cholesky_lt` must then be kernels_fast.mix_matrix(L^T, "popcount8_mix"). An approximation.
      sum_first: add the block's daily draws before the matrix product (same draws, one product
        per block instead of one per day; equal up to rounding because the product is linear).
      fp32_value: portfolio value as an explicit float32 sum. On TPU, jnp.dot at default precision
        runs in bfloat16 and rounds spot * weights.
    """
    n_pad = spot.shape[0]
    use_bf16 = matmul_precision == "bf16"
    in_dtype = jnp.bfloat16 if use_bf16 else jnp.float32
    dot_prec = jax.lax.Precision.DEFAULT if use_bf16 else jax.lax.Precision.HIGHEST
    chol_lt_cast = cholesky_lt.astype(in_dtype)

    num_full_blocks = horizon_days // step_block
    rem_steps = horizon_days % step_block

    def _draw(step_key, shape):
        if sampler == "normal":
            # Unbiased FP32 standard normals on VPU, cast later for the MXU GEMM.
            return jax.random.normal(step_key, shape=shape, dtype=jnp.float32)
        if sampler == "popcount8_mix":
            u = jax.random.bits(step_key, shape, dtype=jnp.uint8)
            return (jax.lax.population_count(u).astype(jnp.int8) - jnp.int8(4)).astype(
                jnp.float32
            )
        raise ValueError(f"Unsupported daily sampler: {sampler}")

    def _run_block(log_ret: jax.Array, block_idx: jax.Array, n_steps: int):
        step_key = jax.random.fold_in(chunk_key, block_idx)
        if sum_first:
            # (local_chunk_paths, N_pad) @ (N_pad, N_pad): one GEMM per block.
            z = jnp.sum(_draw(step_key, (local_chunk_paths, n_steps, n_pad)), axis=1)
            dw_sum = jax.lax.dot(
                z.astype(in_dtype),
                chol_lt_cast,
                precision=dot_prec,
                preferred_element_type=jnp.float32,
            )
        else:
            # (local_chunk_paths * n_steps, N_pad) @ (N_pad, N_pad) -> FP32 accumulate
            z = _draw(step_key, (local_chunk_paths * n_steps, n_pad))
            dw = jax.lax.dot(
                z.astype(in_dtype),
                chol_lt_cast,
                precision=dot_prec,
                preferred_element_type=jnp.float32,
            )
            dw_sum = jnp.sum(dw.reshape((local_chunk_paths, n_steps, n_pad)), axis=1)
        return log_ret + drift_step * n_steps + dw_sum

    log_ret_init = jnp.zeros((local_chunk_paths, n_pad), dtype=jnp.float32)

    if num_full_blocks > 0:

        def scan_body(carry, block_idx):
            return _run_block(carry, block_idx, step_block), None

        log_ret, _ = jax.lax.scan(
            scan_body,
            log_ret_init,
            jnp.arange(num_full_blocks, dtype=jnp.int32),
        )
    else:
        log_ret = log_ret_init

    if rem_steps > 0:
        log_ret = _run_block(log_ret, jnp.int32(num_full_blocks), rem_steps)

    # Terminal portfolio value in FP32
    terminal_prices = spot[None, :] * jnp.exp(log_ret)
    if fp32_value:
        return jnp.sum(terminal_prices * weights[None, :], axis=1)
    terminal_values = jnp.dot(terminal_prices, weights)
    return terminal_values


def build_sharded_mc_fn(
    mesh: Mesh,
    num_paths: int,
    horizon_days: int,
    chunk_paths: int,
    step_block: int,
    matmul_precision: str,
    rng_impl: str | None = None,
    sampler: str = "normal",
    sum_first: bool = False,
    fp32_value: bool = False,
):
    """Compiles a sharded multi-chiplet / multi-host correlated Monte Carlo function.

    rng_impl=None keeps the default generator (threefry2x32); "rbg" is XLA's native generator,
    about twice as fast on TPU. See _simulate_single_chunk for sampler, sum_first and fp32_value.
    """
    num_devices = mesh.size
    if num_paths % num_devices != 0:
        raise ValueError(
            f"num_paths ({num_paths}) must be divisible by num_devices ({num_devices})."
        )
    local_paths = num_paths // num_devices
    local_chunk = min(chunk_paths, local_paths)
    # Round local_chunk down so local_paths is divisible by local_chunk
    while local_paths % local_chunk != 0 and local_chunk > 1:
        local_chunk -= 1
    num_chunks = local_paths // local_chunk

    smap_kwargs = {}
    smap_params = inspect.signature(shard_map).parameters
    if "check_vma" in smap_params:
        smap_kwargs["check_vma"] = False
    elif "check_rep" in smap_params:
        smap_kwargs["check_rep"] = False

    @partial(
        shard_map,
        mesh=mesh,
        in_specs=(P("paths"), P(), P(), P(), P()),
        out_specs=P("paths"),
        **smap_kwargs,
    )
    def _sharded_body(shard_ids, spot, drift_step, cholesky_lt, weights):
        shard_id = shard_ids[0]
        root_key = (
            jax.random.PRNGKey(0)
            if rng_impl is None
            else jax.random.key(0, impl=rng_impl)
        )
        base_key = jax.random.fold_in(root_key, shard_id)

        def chunk_body(_, chunk_idx):
            c_key = jax.random.fold_in(base_key, chunk_idx)
            vals = _simulate_single_chunk(
                c_key,
                spot,
                drift_step,
                cholesky_lt,
                weights,
                local_chunk_paths=local_chunk,
                horizon_days=horizon_days,
                step_block=step_block,
                matmul_precision=matmul_precision,
                sampler=sampler,
                sum_first=sum_first,
                fp32_value=fp32_value,
            )
            return None, vals

        _, all_chunks = jax.lax.scan(
            chunk_body,
            None,
            jnp.arange(num_chunks, dtype=jnp.int32),
        )
        return all_chunks.reshape((local_paths,))

    @jax.jit
    def run_mc(seed_offset, spot, drift_step, cholesky_lt, weights):
        shard_ids = jnp.arange(num_devices, dtype=jnp.int32) + seed_offset
        shard_ids = jax.lax.with_sharding_constraint(
            shard_ids, NamedSharding(mesh, P("paths"))
        )
        return _sharded_body(shard_ids, spot, drift_step, cholesky_lt, weights)

    return run_mc, local_chunk, num_chunks


@jax.jit
def compute_risk_metrics(terminal_values: jax.Array, initial_value: jax.Array):
    """Computes VaR, CVaR (Expected Shortfall), and a 200-bin P&L histogram on-device."""
    pnl = terminal_values - initial_value
    losses = -pnl  # Positive = loss

    mean_val = jnp.mean(terminal_values)
    std_val = jnp.std(terminal_values)

    var_95, var_99, var_999 = jnp.quantile(losses, jnp.array([0.95, 0.99, 0.999]))

    def _cvar(threshold):
        mask = losses >= threshold
        return jnp.sum(jnp.where(mask, losses, 0.0)) / jnp.maximum(jnp.sum(mask), 1.0)

    cvar_95 = _cvar(var_95)
    cvar_99 = _cvar(var_99)
    cvar_999 = _cvar(var_999)

    hist_counts, hist_edges = jnp.histogram(pnl, bins=200)
    return {
        "mean_terminal_value": mean_val,
        "std_terminal_value": std_val,
        "var_95": var_95,
        "var_99": var_99,
        "var_999": var_999,
        "cvar_95": cvar_95,
        "cvar_99": cvar_99,
        "cvar_999": cvar_999,
        "hist_counts": hist_counts,
        "hist_edges": hist_edges,
    }


def build_aad_component_cvar_fn(
    horizon_days: int,
    aad_paths: int = 16384,
    step_block: int = 8,
    matmul_precision: str = "bf16",
):
    """Builds a reverse-mode AAD function computing d(CVaR_99)/d(weights) on TPU."""

    @jax.jit
    def cvar_and_grad(
        seed: int,
        spot: jax.Array,
        drift_step: jax.Array,
        cholesky_lt: jax.Array,
        weights: jax.Array,
    ):
        key = jax.random.PRNGKey(seed)

        def loss_cvar99(w):
            v0 = jnp.dot(spot, w)
            vt = _simulate_single_chunk(
                key,
                spot,
                drift_step,
                cholesky_lt,
                w,
                local_chunk_paths=aad_paths,
                horizon_days=horizon_days,
                step_block=step_block,
                matmul_precision=matmul_precision,
            )
            losses = v0 - vt
            q99 = jax.lax.stop_gradient(jnp.quantile(losses, 0.99))
            mask = losses >= q99
            return jnp.sum(jnp.where(mask, losses, 0.0)) / jnp.maximum(
                jnp.sum(mask), 1.0
            )

        cvar_val, grad_w = jax.value_and_grad(loss_cvar99)(weights)
        component_cvar = weights * grad_w
        return cvar_val, grad_w, component_cvar

    return cvar_and_grad
