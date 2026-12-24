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

"""Faster correlated Monte Carlo kernel for terminal-value risk measures (VaR / CVaR).

Differences from kernels.py:
1. One exact step over the whole horizon (drift * H, Cholesky * sqrt(H)) when only terminal
   values are needed. Daily stepping adds nothing to a terminal-value distribution.
2. Random number generator is selectable; `rbg` is XLA's native generator.
3. Normal and uniform variates are drawn in float32 and cast for the matrix multiply
   (drawing them directly in bfloat16 is biased); small integers are exact in bfloat16.
4. Large chunks, so each matrix multiply fills the matrix units.
5. Optional "mix" samplers: draw cheap zero-mean variates (signs, uniforms, or bit-counts of
   random bytes) and let the matrix multiply with Q @ L^T (Q random orthogonal) produce
   correlated shocks that are Gaussian by the central limit theorem. This is an approximation;
   validate it. `popcount8_mix` (Binomial(8, 1/2) - 4 per variate) is the fastest on TPU and
   the closest to the exact sampler in the tails; `popcount16_mix` is closer still.
6. Seeds do not overlap: key = fold_in(fold_in(key(seed), shard), chunk).
7. Optional antithetic pairs: every draw z is also used as -z (one draw and one matrix
   multiply for two paths). The paths are then pairwise dependent.
8. Optional tail selection inside the scan: each chunk keeps only its largest losses, so VaR and
   CVaR need a sort of a few percent of the paths instead of all of them. The result is exact,
   and `tail_complete` reports that no chunk group dropped a value above VaR 95.
9. With sorted_tails each device sorts its own kept losses and the quantiles are selected across
   devices by bisection, so no sort spans devices.
10. `box_muller` is a second exact normal sampler, faster on TPU than the default transform.
"""

from functools import partial
import inspect
import math

import jax
import jax.numpy as jnp
from jax.sharding import Mesh, NamedSharding, PartitionSpec as P
import numpy as np

try:
    from jax import shard_map
except ImportError:
    from jax.experimental.shard_map import shard_map

SAMPLERS = (
    "normal",
    "box_muller",
    "rademacher_mix",
    "rademacher_bits_mix",
    "uniform_mix",
    "popcount8_mix",
    "popcount16_mix",
)
EXACT_SAMPLERS = ("normal", "box_muller")
# Variance of the bit-count variates; folded into the mixing matrix on the host.
_POPCOUNT = {"popcount8_mix": (8, jnp.uint8), "popcount16_mix": (16, jnp.uint16)}
DEFAULT_TAIL_GROUP = 2000
DEFAULT_TAIL_FRAC = 0.085


def mix_matrix(cholesky_lt, sampler: str = "normal", mix_seed: int = 1234):
    """Returns the float64 matrix that turns unit draws of `sampler` into correlated shocks."""
    m_t = np.asarray(cholesky_lt, dtype=np.float64)
    if sampler in EXACT_SAMPLERS:
        return m_t
    n = m_t.shape[0]
    q, r = np.linalg.qr(np.random.default_rng(mix_seed).standard_normal((n, n)))
    q = q * np.sign(np.diag(r))  # Haar-distributed orthogonal matrix
    m_t = q @ m_t
    if sampler in _POPCOUNT:
        m_t = m_t / math.sqrt(
            _POPCOUNT[sampler][0] / 4.0
        )  # Binomial(b, 1/2) has variance b / 4
    return m_t


def prepare_inputs(
    snap, horizon_days: int, sampler: str = "normal", mix_seed: int = 1234
):
    """Host-side preparation: collapse the horizon and (for mix samplers) fold Q into L^T."""
    spot = np.asarray(snap["spot"], dtype=np.float32)
    mu = np.asarray(snap["mu_daily"], dtype=np.float64)
    sig = np.asarray(snap["sigma_daily"], dtype=np.float64)
    drift_h = ((mu - 0.5 * sig**2) * horizon_days).astype(np.float32)
    m_t = mix_matrix(
        np.asarray(snap["cholesky_l"], dtype=np.float64).T * math.sqrt(horizon_days),
        sampler,
        mix_seed,
    )
    weights = np.asarray(snap["weights"], dtype=np.float32)
    return spot, drift_h, m_t.astype(np.float32), weights


def _draw(key, rows: int, n: int, sampler: str, rng_dtype):
    if sampler == "normal":
        # Always float32: normal variates drawn directly in bfloat16 are biased (mean off by ~1%).
        return jax.random.normal(key, (rows, n), dtype=jnp.float32)
    if sampler == "box_muller":
        # Exact normals from pairs of uniforms: r = sqrt(-2 ln u1), angle = 2 pi u2. Same distribution
        # as "normal" with a different stream; measured about 12% faster on TPU v7x.
        if n % 2:
            raise ValueError("box_muller needs an even number of assets")
        u = jax.random.bits(key, (rows, n), dtype=jnp.uint32)
        u1 = (u[:, : n // 2] >> 8).astype(jnp.float32) * jnp.float32(
            2.0**-24
        ) + jnp.float32(2.0**-25)  # in (0, 1)
        u2 = (u[:, n // 2 :] >> 8).astype(jnp.float32) * jnp.float32(2.0**-24)
        radius = jnp.sqrt(-2.0 * jnp.log(u1))
        angle = jnp.float32(2.0 * math.pi) * u2
        return jnp.concatenate(
            [radius * jnp.cos(angle), radius * jnp.sin(angle)], axis=1
        )
    if sampler == "uniform_mix":
        s3 = math.sqrt(3.0)  # uniform on [-sqrt(3), sqrt(3)] has unit variance
        # Draw in float32: a bfloat16 uniform has too few levels and distorts the variance.
        return jax.random.uniform(
            key, (rows, n), dtype=jnp.float32, minval=-s3, maxval=s3
        )
    if sampler in _POPCOUNT:
        # Binomial(b, 1/2) - b/2 from the bit-count of b random bits: small integers, exact in bfloat16.
        bits, dtype = _POPCOUNT[sampler]
        u = jax.random.bits(key, (rows, n), dtype=dtype)
        return (
            jax.lax.population_count(u).astype(jnp.int8) - jnp.int8(bits // 2)
        ).astype(jnp.bfloat16)
    if sampler == "rademacher_mix":
        words = jax.random.bits(key, (rows, n // 32), dtype=jnp.uint32)
        bit = (words[:, :, None] >> jnp.arange(32, dtype=jnp.uint32)) & jnp.uint32(1)
        return (bit.reshape((rows, n)).astype(jnp.int8) * 2 - 1).astype(rng_dtype)
    if sampler == "rademacher_bits_mix":
        # +/-1.0 written directly as bfloat16 bit patterns (0x3F80 / 0xBF80): no arithmetic or conversion.
        words = jax.random.bits(key, (rows, n // 32), dtype=jnp.uint32)
        bit = (words[:, :, None] >> jnp.arange(32, dtype=jnp.uint32)) & jnp.uint32(1)
        pattern = (bit.astype(jnp.uint16) << 15) | jnp.uint16(0x3F80)
        return jax.lax.bitcast_convert_type(pattern, jnp.bfloat16).reshape((rows, n))
    raise ValueError(sampler)


def plan_chunks(
    num_paths: int,
    num_devices: int,
    chunk_rows: int,
    antithetic: bool = False,
    tail_group: int = 0,
):
    """Returns (paths per device, paths per chunk, chunks per device)."""
    if num_paths % num_devices:
        raise ValueError("num_paths must be divisible by the device count")
    local = num_paths // num_devices
    step = math.lcm(2 if antithetic else 1, tail_group if tail_group else 1)
    if local % step:
        raise ValueError(f"paths per device ({local}) must be a multiple of {step}")
    rows = max(step, (min(chunk_rows, local) // step) * step)
    while local % rows:
        rows -= step
    return local, rows, local // rows


def _smap_kwargs():
    params = inspect.signature(shard_map).parameters
    if "check_vma" in params:
        return {"check_vma": False}
    if "check_rep" in params:
        return {"check_rep": False}
    return {}


def _chunk_prices(
    key, rows, n, sampler, rng_dtype, antithetic, m_cast, mm_dtype, prec, shift, scale
):
    """Weighted terminal prices as a list of (rows, n) arrays: one, or two with antithetic pairs.

    shift is the drift (scale = spot * weights), or drift + log(spot * weights) with scale None.
    The portfolio value is an explicit FP32 sum over these terms. On TPU, jnp.dot at default
    precision runs in bfloat16, which rounds spot * weights (9765.625 here rounds to 9792, +0.27%).
    """
    z = _draw(key, rows // 2 if antithetic else rows, n, sampler, rng_dtype)
    x = jax.lax.dot(
        z.astype(mm_dtype), m_cast, precision=prec, preferred_element_type=jnp.float32
    )
    halves = [jnp.exp(shift[None, :] + x)]
    if antithetic:  # the mirrored draw -z reuses the same matrix product
        halves.append(jnp.exp(shift[None, :] - x))
    if scale is not None:
        halves = [h * scale[None, :] for h in halves]
    return halves


def _shift_and_scale(drift_h, sw, fold_weights):
    if (
        fold_weights
    ):  # exp(drift + x) * sw == exp(drift + log(sw) + x) when sw > 0: one multiply less
        return drift_h + jnp.log(sw), None
    return drift_h, sw


def build_fast_mc_fn(
    mesh: Mesh,
    num_paths: int,
    chunk_rows: int,
    *,
    rng_impl: str = "rbg",
    sampler: str = "normal",
    rng_dtype=jnp.bfloat16,
    mm_bf16: bool = True,
    antithetic: bool = False,
    tail_group: int = 0,
    tail_frac: float = DEFAULT_TAIL_FRAC,
    fold_weights: bool = False,
    sorted_tails: bool = False,
):
    """Returns (run_mc, rows_per_chunk, chunks_per_device).

    sorted_tails: each device sorts its own kept losses (ascending) before returning them, so the
    sorting runs on all devices at once; use risk_metrics_from_sorted_tails on the result.

    tail_group == 0: run_mc(seed, spot, drift_h, m_t, w) -> terminal values.
    tail_group > 0:  run_mc(seed, spot, drift_h, m_t, w, initial_value) -> (terminal values,
                     largest losses of every group of `tail_group` paths, per-chunk maximum of the
                     smallest kept loss); feed them to risk_metrics_from_tails.
    rng_dtype only applies to the sign samplers; normal and uniform draws are always float32.
    fold_weights moves spot * weights into the exponent; only valid when every spot * weight > 0.
    """
    num_devices = mesh.size
    local, rows, nchunks = plan_chunks(
        num_paths, num_devices, chunk_rows, antithetic, tail_group
    )
    mm_dtype = jnp.bfloat16 if mm_bf16 else jnp.float32
    prec = jax.lax.Precision.DEFAULT if mm_bf16 else jax.lax.Precision.HIGHEST
    groups = rows // tail_group if tail_group else 0
    keep = max(1, int(tail_group * tail_frac)) if tail_group else 0
    out_specs = (P("paths"), P("paths"), P("paths")) if tail_group else P("paths")

    @partial(
        shard_map,
        mesh=mesh,
        in_specs=(P("paths"), P(), P(), P(), P(), P(), P()),
        out_specs=out_specs,
        **_smap_kwargs(),
    )
    def body(shard_ids, seed, spot, drift_h, m_t, weights, initial_value):
        n = spot.shape[0]
        base = jax.random.fold_in(jax.random.key(seed, impl=rng_impl), shard_ids[0])
        m_cast = m_t.astype(mm_dtype)
        shift, scale = _shift_and_scale(drift_h, spot * weights, fold_weights)

        def chunk(_, idx):
            halves = _chunk_prices(
                jax.random.fold_in(base, idx),
                rows,
                n,
                sampler,
                rng_dtype,
                antithetic,
                m_cast,
                mm_dtype,
                prec,
                shift,
                scale,
            )
            vals = jnp.concatenate([jnp.sum(h, axis=1) for h in halves])
            if not tail_group:
                return None, vals
            top, _ = jax.lax.top_k(
                (initial_value - vals).reshape((groups, tail_group)), keep
            )
            return None, (vals, top.reshape((groups * keep,)), jnp.max(top[:, -1]))

        _, out = jax.lax.scan(chunk, None, jnp.arange(nchunks, dtype=jnp.int32))
        if not tail_group:
            return out.reshape((local,))
        tails = out[1].reshape((nchunks * groups * keep,))
        return (
            out[0].reshape((local,)),
            (jnp.sort(tails) if sorted_tails else tails),
            out[2],
        )

    def _ids():
        return jax.lax.with_sharding_constraint(
            jnp.arange(num_devices, dtype=jnp.int32), NamedSharding(mesh, P("paths"))
        )

    if tail_group:

        @jax.jit
        def run_mc(seed, spot, drift_h, m_t, weights, initial_value):
            return body(_ids(), seed, spot, drift_h, m_t, weights, initial_value)
    else:

        @jax.jit
        def run_mc(seed, spot, drift_h, m_t, weights):
            return body(_ids(), seed, spot, drift_h, m_t, weights, jnp.float32(0.0))

    return run_mc, rows, nchunks


def build_fast_component_cvar_fn(
    mesh: Mesh,
    num_paths: int,
    chunk_rows: int,
    *,
    rng_impl: str = "rbg",
    sampler: str = "normal",
    rng_dtype=jnp.bfloat16,
    mm_bf16: bool = True,
    antithetic: bool = False,
    tail_group: int = 0,
    fold_weights: bool = False,
):
    """Component CVaR (Euler allocation) on the same paths as build_fast_mc_fn with the same arguments.

    run(seed, spot, drift_h, m_t, w, initial_value, threshold) -> (tail path count, per-asset sum of
    weighted losses over paths with loss >= threshold). Component CVaR_i = sum_i / count; it equals
    w_i * dCVaR/dw_i and the components add up to CVaR. No differentiation is needed, so it runs on
    every path instead of a small sample.
    """
    num_devices = mesh.size
    local, rows, nchunks = plan_chunks(
        num_paths, num_devices, chunk_rows, antithetic, tail_group
    )
    mm_dtype = jnp.bfloat16 if mm_bf16 else jnp.float32
    prec = jax.lax.Precision.DEFAULT if mm_bf16 else jax.lax.Precision.HIGHEST

    @partial(
        shard_map,
        mesh=mesh,
        in_specs=(P("paths"), P(), P(), P(), P(), P(), P(), P()),
        out_specs=(P("paths"), P("paths")),
        **_smap_kwargs(),
    )
    def body(shard_ids, seed, spot, drift_h, m_t, weights, initial_value, threshold):
        n = spot.shape[0]
        base = jax.random.fold_in(jax.random.key(seed, impl=rng_impl), shard_ids[0])
        m_cast = m_t.astype(mm_dtype)
        sw = spot * weights
        shift, scale = _shift_and_scale(drift_h, sw, fold_weights)

        def chunk(carry, idx):
            halves = _chunk_prices(
                jax.random.fold_in(base, idx),
                rows,
                n,
                sampler,
                rng_dtype,
                antithetic,
                m_cast,
                mm_dtype,
                prec,
                shift,
                scale,
            )
            count, comp = carry
            for prices in halves:
                in_tail = (initial_value - jnp.sum(prices, axis=1)) >= threshold
                count = count + jnp.sum(in_tail, dtype=jnp.int32)
                comp = comp + jnp.sum(
                    jnp.where(in_tail[:, None], sw[None, :] - prices, 0.0), axis=0
                )
            return (count, comp), None

        (count, comp), _ = jax.lax.scan(
            chunk,
            (jnp.int32(0), jnp.zeros((n,), jnp.float32)),
            jnp.arange(nchunks, dtype=jnp.int32),
        )
        return count[None], comp[None, :]

    @jax.jit
    def run(seed, spot, drift_h, m_t, weights, initial_value, threshold):
        ids = jax.lax.with_sharding_constraint(
            jnp.arange(num_devices, dtype=jnp.int32), NamedSharding(mesh, P("paths"))
        )
        count, comp = body(
            ids, seed, spot, drift_h, m_t, weights, initial_value, threshold
        )
        return jnp.sum(count), jnp.sum(comp, axis=0)

    return run


def _quantile_position(q: float, n: int):
    """Index, interpolation weight and tail size for quantile q of n values, computed exactly on the host.

    The quantile interpolates linearly between ascending order statistics lo and lo + 1 (as
    numpy.quantile). `tail` is the number of values at or above the quantile: those above index lo,
    plus index lo itself when the quantile falls exactly on it. Expected shortfall averages exactly
    these `tail` values. Selecting them with a float32 threshold instead can let one extra value in,
    because the interpolated quantile can round down onto order statistic lo.
    """
    pos = q * (n - 1)
    lo = min(int(math.floor(pos)), n - 1)
    frac = pos - lo
    tail = n - lo - 1 if frac > 0.0 else n - lo
    return lo, frac, max(tail, 1)


def _histogram_by_edges(pnl, bins: int):
    """Counts per bin over [min, max], by counting the values below each edge chunk by chunk.

    Same counts as reading the bins off the sorted array; jnp.histogram is slow on TPU.
    """
    n = pnl.shape[0]
    edges = jnp.linspace(jnp.min(pnl), jnp.max(pnl), bins + 1)
    width = min(n, 250000)
    while n % width:
        width -= 1

    def chunk(acc, x):
        return acc + jnp.sum(
            x[:, None] < edges[None, 1:-1], axis=0, dtype=jnp.int32
        ), None

    below, _ = jax.lax.scan(
        chunk, jnp.zeros((bins - 1,), jnp.int32), pnl.reshape((n // width, width))
    )
    counts = jnp.diff(
        jnp.concatenate([jnp.zeros((1,), jnp.int32), below, jnp.array([n], jnp.int32)])
    )
    return counts, edges


@jax.jit
def risk_metrics_from_tails(
    terminal_values, tails, kept_floor, initial_value, bins: int = 200
):
    """VaR, CVaR and the P&L histogram from the per-group largest losses kept by build_fast_mc_fn.

    Same keys and definitions as kernels.compute_risk_metrics, plus `tail_complete`: True when every
    group kept all of its losses above VaR 95, i.e. the quantiles are exact. If it is False, use
    risk_metrics_with_histogram on the terminal values instead.
    """
    n = terminal_values.shape[0]
    top = jnp.sort(tails)[
        ::-1
    ]  # descending losses; top[j] is the (j + 1)-th largest of all n

    def quantile(q):  # linear interpolation between order statistics
        lo, frac, _ = _quantile_position(q, n)
        return top[n - 1 - lo] * jnp.float32(1.0 - frac) + top[
            max(n - 2 - lo, 0)
        ] * jnp.float32(frac)

    def cvar(q):  # mean of the `tail` largest losses
        return jnp.mean(top[: _quantile_position(q, n)[2]])

    var_95, var_99, var_999 = quantile(0.95), quantile(0.99), quantile(0.999)
    counts, edges = _histogram_by_edges(terminal_values - initial_value, bins)
    return {
        "mean_terminal_value": jnp.mean(terminal_values),
        "std_terminal_value": jnp.std(terminal_values),
        "var_95": var_95,
        "var_99": var_99,
        "var_999": var_999,
        "cvar_95": cvar(0.95),
        "cvar_99": cvar(0.99),
        "cvar_999": cvar(0.999),
        "hist_counts": counts,
        "hist_edges": edges,
        "tail_complete": jnp.max(kept_floor) < var_95,
    }


def _to_ordered(x):
    """float32 -> uint32 with the same ordering."""
    u = jax.lax.bitcast_convert_type(x, jnp.uint32)
    return jnp.where(u >> 31 == 1, ~u, u | jnp.uint32(0x80000000))


def _from_ordered(k):
    u = jnp.where(k >> 31 == 1, k & jnp.uint32(0x7FFFFFFF), ~k)
    return jax.lax.bitcast_convert_type(u, jnp.float32)


def _select_descending(sorted_rows, ranks):
    """Values at 0-based descending positions `ranks` of the union of the rows (each sorted ascending).

    Bisection over the float32 values: 32 rounds of one binary search per row. No global sort.
    """
    width = sorted_rows.shape[1]

    def count_at_least(v):
        idx = jax.vmap(lambda row: jnp.searchsorted(row, v, side="left"))(sorted_rows)
        return jnp.sum(width - idx.astype(jnp.int32), axis=0)

    lo = jnp.broadcast_to(_to_ordered(jnp.min(sorted_rows[:, 0])), ranks.shape)
    hi = jnp.broadcast_to(_to_ordered(jnp.max(sorted_rows[:, -1])), ranks.shape)

    def step(_, bounds):
        lo, hi = bounds
        span = hi - lo
        mid = lo + span // 2 + (span & 1)  # upper midpoint, no overflow
        ok = count_at_least(_from_ordered(mid)) >= ranks + 1
        return jnp.where(ok, mid, lo), jnp.where(ok, hi, mid - 1)

    lo, _ = jax.lax.fori_loop(0, 32, step, (lo, hi))
    return _from_ordered(lo)


@partial(jax.jit, static_argnames=("num_shards", "bins"))
def risk_metrics_from_sorted_tails(
    terminal_values, tails, kept_floor, initial_value, num_shards: int, bins: int = 200
):
    """As risk_metrics_from_tails, for tails sorted per device (build_fast_mc_fn(sorted_tails=True)).

    The order statistics are selected by bisection across the per-device sorted arrays, so no
    sort spans devices.
    """
    n = terminal_values.shape[0]
    rows = tails.reshape((num_shards, -1))
    los, fracs, tail_sizes = zip(
        *(_quantile_position(q, n) for q in (0.95, 0.99, 0.999))
    )
    ranks = jnp.asarray(
        [n - 1 - lo for lo in los] + [max(n - 2 - lo, 0) for lo in los], dtype=jnp.int32
    )
    picked = _select_descending(
        rows, ranks
    )  # order statistics lo (first three) and lo + 1 (last three)
    frac = jnp.asarray(fracs, dtype=jnp.float32)
    var = picked[:3] * (1.0 - frac) + picked[3:] * frac

    def cvar(i):
        # Mean of the tail_sizes[i] largest losses: everything above the smallest tail member, plus as
        # many copies of that member as are needed (exact when several losses are equal).
        smallest = picked[3 + i] if fracs[i] > 0.0 else picked[i]
        above = tails > smallest
        n_above = jnp.sum(above, dtype=jnp.int32)
        total = (
            jnp.sum(jnp.where(above, tails, 0.0))
            + (tail_sizes[i] - n_above).astype(jnp.float32) * smallest
        )
        return total / jnp.float32(tail_sizes[i])

    counts, edges = _histogram_by_edges(terminal_values - initial_value, bins)
    return {
        "mean_terminal_value": jnp.mean(terminal_values),
        "std_terminal_value": jnp.std(terminal_values),
        "var_95": var[0],
        "var_99": var[1],
        "var_999": var[2],
        "cvar_95": cvar(0),
        "cvar_99": cvar(1),
        "cvar_999": cvar(2),
        "hist_counts": counts,
        "hist_edges": edges,
        "tail_complete": jnp.max(kept_floor) < var[0],
    }


@jax.jit
def risk_metrics_with_histogram(terminal_values, initial_value, bins: int = 200):
    """VaR, CVaR and a P&L histogram from a single sort.

    Returns the same keys and definitions as kernels.compute_risk_metrics. That function calls
    jnp.histogram, which bins every value separately; here the histogram is read off the sorted
    array with one binary search per bin edge.
    """
    losses = jnp.sort(initial_value - terminal_values)  # ascending
    n = losses.shape[0]

    def quantile(q):  # linear interpolation between order statistics
        lo, frac, _ = _quantile_position(q, n)
        return losses[lo] * jnp.float32(1.0 - frac) + losses[
            min(lo + 1, n - 1)
        ] * jnp.float32(frac)

    def cvar(q):  # mean of the `tail` largest losses
        return jnp.mean(losses[n - _quantile_position(q, n)[2] :])

    var_95, var_99, var_999 = quantile(0.95), quantile(0.99), quantile(0.999)
    pnl = -losses[::-1]  # ascending P&L
    edges = jnp.linspace(pnl[0], pnl[-1], bins + 1)
    starts = jnp.searchsorted(pnl, edges[:-1], side="left")
    counts = jnp.diff(jnp.concatenate([starts, jnp.array([n], dtype=starts.dtype)]))
    return {
        "mean_terminal_value": jnp.mean(terminal_values),
        "std_terminal_value": jnp.std(terminal_values),
        "var_95": var_95,
        "var_99": var_99,
        "var_999": var_999,
        "cvar_95": cvar(0.95),
        "cvar_99": cvar(0.99),
        "cvar_999": cvar(0.999),
        "hist_counts": counts,
        "hist_edges": edges,
    }


@jax.jit
def risk_metrics(terminal_values, initial_value):
    losses = initial_value - terminal_values
    q = jnp.quantile(losses, jnp.array([0.95, 0.99, 0.999]))

    def cvar(t):
        m = losses >= t
        return jnp.sum(jnp.where(m, losses, 0.0)) / jnp.maximum(jnp.sum(m), 1.0)

    return {
        "mean": jnp.mean(terminal_values),
        "std": jnp.std(terminal_values),
        "var_95": q[0],
        "var_99": q[1],
        "var_999": q[2],
        "cvar_95": cvar(q[0]),
        "cvar_99": cvar(q[1]),
        "cvar_999": cvar(q[2]),
    }
