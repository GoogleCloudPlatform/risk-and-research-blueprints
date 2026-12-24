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
"""Tests for kernels_fast.py against closed-form moments (runnable on CPU).

The terminal portfolio value has a known mean and standard deviation under correlated GBM:
  E[V_T]   = sum_i w_i S_i exp(mu_i H)
  E[V_T^2] = sum_ij m_i m_j exp(C_ij H),  m_i = w_i S_i exp(mu_i H),  C = L L^T
so the kernel is checked against an independent reference, not against itself.
"""

import math
import os

os.environ.setdefault("JAX_PLATFORMS", "cpu")

import jax
import jax.numpy as jnp
from jax.sharding import Mesh
import numpy as np

from kernels import compute_risk_metrics
from kernels_fast import (
    build_fast_component_cvar_fn,
    _chunk_prices,
    build_fast_mc_fn,
    prepare_inputs,
    risk_metrics,
    risk_metrics_from_sorted_tails,
    risk_metrics_from_tails,
    risk_metrics_with_histogram,
)

H = 252
PATHS = 262144


def _market(n=256, seed=42):
    rng = np.random.default_rng(seed)
    spot = rng.uniform(50.0, 1500.0, size=n).astype(np.float32)
    mu = (rng.uniform(0.03, 0.12, size=n) / 252.0).astype(np.float32)
    load = rng.normal(0.0, 0.008 / math.sqrt(32), size=(n, 32))
    load[:, 0] = rng.uniform(0.005, 0.015, size=n)
    cov = load @ load.T + np.diag(rng.uniform(0.006, 0.018, size=n) ** 2)
    chol = np.linalg.cholesky(cov).astype(np.float32)
    snap = {
        "spot": spot,
        "mu_daily": mu,
        "sigma_daily": np.sqrt(np.diag(cov)).astype(np.float32),
        "cholesky_l": chol,
        "weights": (10_000_000.0 / (n * spot)).astype(np.float32),
    }
    m = snap["weights"].astype(np.float64) * spot * np.exp(mu.astype(np.float64) * H)
    c = np.exp((chol.astype(np.float64) @ chol.astype(np.float64).T) * H)
    mean = float(m.sum())
    std = math.sqrt(float(m @ c @ m) - mean**2)
    return snap, mean, std


def _run(snap, sampler, rng_impl, rng_dtype, mm_bf16, seed):
    mesh = Mesh(np.array(jax.devices()), ("paths",))
    spot, drift_h, m_t, w = (jnp.asarray(a) for a in prepare_inputs(snap, H, sampler))
    fn, _, _ = build_fast_mc_fn(
        mesh,
        PATHS,
        16384,
        rng_impl=rng_impl,
        sampler=sampler,
        rng_dtype=rng_dtype,
        mm_bf16=mm_bf16,
    )
    values = fn(jnp.int32(seed), spot, drift_h, m_t, w)
    return values, risk_metrics(values, jnp.dot(spot, w))


def _check_moments(name, metrics, mean, std):
    se = std / math.sqrt(PATHS)
    mean_dev = (float(metrics["mean"]) - mean) / se
    std_dev = float(metrics["std"]) / std - 1.0
    print(
        f"{name}: mean deviation {mean_dev:+.2f} standard errors, std deviation {100 * std_dev:+.3f}%"
    )
    assert (
        abs(mean_dev) < 5.0
    ), f"{name}: mean is {mean_dev:.1f} standard errors from theory"
    assert abs(std_dev) < 0.02, f"{name}: std is {100 * std_dev:.2f}% from theory"


def test_exact_sampler_matches_theory():
    snap, mean, std = _market()
    _, m = _run(snap, "normal", "threefry2x32", jnp.float32, False, seed=0)
    _check_moments("normal/threefry/fp32", m, mean, std)
    _, m = _run(snap, "normal", "rbg", jnp.float32, True, seed=0)
    _check_moments("normal/rbg/bf16-matmul", m, mean, std)
    _, m = _run(snap, "box_muller", "rbg", jnp.float32, True, seed=0)
    _check_moments("box_muller/rbg/bf16-matmul", m, mean, std)


def test_mix_samplers_match_theory():
    snap, mean, std = _market()
    for sampler in (
        "rademacher_mix",
        "rademacher_bits_mix",
        "uniform_mix",
        "popcount8_mix",
        "popcount16_mix",
    ):
        _, m = _run(snap, sampler, "rbg", jnp.bfloat16, True, seed=0)
        _check_moments(sampler, m, mean, std)


def test_seeds_give_different_paths():
    # Reused random streams would reproduce whole chunks. Single values cannot be compared:
    # float32 values near 1e7 are whole numbers, so unrelated runs share thousands by chance.
    snap, _, _ = _market()
    v0, _ = _run(snap, "normal", "rbg", jnp.float32, True, seed=0)
    v1, _ = _run(snap, "normal", "rbg", jnp.float32, True, seed=1)
    heads0 = {tuple(c[:8]) for c in np.asarray(v0).reshape((-1, 16384))}
    heads1 = {tuple(c[:8]) for c in np.asarray(v1).reshape((-1, 16384))}
    same_position = int(np.sum(np.asarray(v0) == np.asarray(v1)))
    print(
        f"seeds 0 and 1: {len(heads0 & heads1)} shared chunks, {same_position} equal values at the same position"
    )
    assert not (heads0 & heads1), "adjacent seeds reuse a random stream"
    assert same_position < 16, "adjacent seeds produce the same paths"


def test_single_sort_metrics_match_reference():
    # risk_metrics_with_histogram against kernels.compute_risk_metrics, and both against float64.
    # compute_risk_metrics places the quantile with a float32 position and selects the tail with a
    # float32 threshold, so it can differ from float64 by a rounding of the interpolation weight (VaR)
    # and by one extra path in the tail average (expected shortfall). risk_metrics_with_histogram must
    # be the closer of the two to float64, and the two must agree within those two effects.
    snap, _, _ = _market()
    values, _ = _run(snap, "normal", "rbg", jnp.float32, True, seed=0)
    v0 = jnp.float32(10_000_000.0)
    ref = compute_risk_metrics(values, v0)
    new = risk_metrics_with_histogram(values, v0)
    exact = _reference_metrics(values, v0)
    for key in ("mean_terminal_value", "std_terminal_value"):
        rel = abs(float(new[key]) - float(ref[key])) / abs(float(ref[key]))
        assert rel < 1e-6, f"{key}: relative difference {rel}"
    for key, value in exact.items():
        err_new = abs(float(new[key]) / value - 1.0)
        err_old = abs(float(ref[key]) / value - 1.0)
        assert err_new < 2e-6, f"{key}: {err_new:.2e} from the float64 reference"
        assert (
            err_new <= err_old + 1e-7
        ), f"{key}: further from float64 than compute_risk_metrics"
        one_path = 1.0 / (
            PATHS * (1.0 - {"95": 0.95, "99": 0.99, "999": 0.999}[key.split("_")[1]])
        )
        limit = (
            2e-5 if key.startswith("var") else one_path
        )  # weight rounding; one path's share of the tail
        assert (
            abs(float(new[key]) / float(ref[key]) - 1.0) < limit
        ), f"{key}: differs from compute_risk_metrics"
    moved = int(jnp.sum(jnp.abs(new["hist_counts"] - ref["hist_counts"])))
    print(
        f"single-sort metrics: scalars equal, {moved} of {PATHS} values in a different histogram bin"
    )
    assert int(jnp.sum(new["hist_counts"])) == PATHS
    assert moved <= PATHS // 10000, "histogram differs beyond bin-edge rounding"


TAIL_PATHS = 256000  # a multiple of the tail group


def _tail_run(snap, sampler, antithetic, seed=0, fold_weights=False):
    mesh = Mesh(np.array(jax.devices()), ("paths",))
    spot, drift_h, m_t, w = (jnp.asarray(a) for a in prepare_inputs(snap, H, sampler))
    v0 = jnp.sum(spot * w)
    kw = dict(
        rng_impl="rbg",
        sampler=sampler,
        antithetic=antithetic,
        fold_weights=fold_weights,
    )
    plain, _, _ = build_fast_mc_fn(mesh, TAIL_PATHS, 16000, **kw)
    tailed, _, _ = build_fast_mc_fn(mesh, TAIL_PATHS, 16000, tail_group=2000, **kw)
    values = plain(jnp.int32(seed), spot, drift_h, m_t, w)
    out = tailed(jnp.int32(seed), spot, drift_h, m_t, w, v0)
    comp = build_fast_component_cvar_fn(mesh, TAIL_PATHS, 16000, tail_group=2000, **kw)
    return (
        values,
        out,
        v0,
        lambda thr: comp(jnp.int32(seed), spot, drift_h, m_t, w, v0, thr),
    )


def _check_histogram(new, ref, name):
    # Bin edges are computed in two separately compiled programs and can differ by one float32
    # rounding step, which moves the few values that sit exactly on an edge.
    a, b = np.asarray(new["hist_counts"]), np.asarray(ref["hist_counts"])
    assert (
        int(a.sum()) == int(b.sum()) == TAIL_PATHS
    ), f"{name}: histogram totals differ"
    moved = int(np.abs(a - b).sum())
    assert (
        moved <= TAIL_PATHS // 10000
    ), f"{name}: {moved} values in a different histogram bin"


def test_tail_metrics_match_full_sort():
    # Keeping each group's largest losses must give the same numbers as sorting every value.
    snap, _, _ = _market()
    for sampler, antithetic in (("normal", False), ("popcount8_mix", True)):
        values, out, v0, _ = _tail_run(snap, sampler, antithetic)
        assert np.array_equal(
            np.asarray(values), np.asarray(out[0])
        ), "tail mode changed the paths"
        ref = risk_metrics_with_histogram(values, v0)
        new = risk_metrics_from_tails(*out, v0)
        assert bool(new["tail_complete"]), "a group dropped a loss above VaR 95"
        for key in (
            "mean_terminal_value",
            "std_terminal_value",
            "var_95",
            "var_99",
            "var_999",
        ):
            assert float(new[key]) == float(
                ref[key]
            ), f"{sampler}: {key} {float(new[key])} != {float(ref[key])}"
        for key in (
            "cvar_95",
            "cvar_99",
            "cvar_999",
        ):  # sums over the same values in a different order
            rel = abs(float(new[key]) / float(ref[key]) - 1.0)
            assert rel < 1e-6, f"{sampler}: {key} relative difference {rel}"
        _check_histogram(new, ref, sampler)
        print(
            f"tail metrics ({sampler}, antithetic={antithetic}): identical to the full sort"
        )


def test_sorted_tails_match_full_sort():
    # Per-device sorted tails with selection across devices: same numbers as sorting every value.
    snap, _, _ = _market()
    mesh = Mesh(np.array(jax.devices()), ("paths",))
    for sampler, antithetic in (("box_muller", False), ("popcount8_mix", True)):
        spot, drift_h, m_t, w = (
            jnp.asarray(a) for a in prepare_inputs(snap, H, sampler)
        )
        v0 = jnp.sum(spot * w)
        fn, _, _ = build_fast_mc_fn(
            mesh,
            TAIL_PATHS,
            16000,
            rng_impl="rbg",
            sampler=sampler,
            antithetic=antithetic,
            tail_group=2000,
            sorted_tails=True,
        )
        out = fn(jnp.int32(0), spot, drift_h, m_t, w, v0)
        new = risk_metrics_from_sorted_tails(*out, v0, num_shards=mesh.size)
        ref = risk_metrics_with_histogram(out[0], v0)
        assert bool(new["tail_complete"])
        for key in ("var_95", "var_99", "var_999"):
            assert float(new[key]) == float(
                ref[key]
            ), f"{sampler}: {key} {float(new[key])} != {float(ref[key])}"
        for key in ("cvar_95", "cvar_99", "cvar_999"):
            assert (
                abs(float(new[key]) / float(ref[key]) - 1.0) < 1e-6
            ), f"{sampler}: {key}"
        _check_histogram(new, ref, sampler)
        print(
            f"sorted tails ({sampler}, antithetic={antithetic}, {mesh.size} devices): identical to the full sort"
        )


def _reference_metrics(values, v0):
    """VaR and expected shortfall in float64 with NumPy."""
    losses = np.float64(v0) - np.asarray(values, dtype=np.float64)
    out = {}
    for name, q in (("95", 0.95), ("99", 0.99), ("999", 0.999)):
        var = np.quantile(losses, q)
        out["var_" + name] = var
        out["cvar_" + name] = losses[losses >= var].mean()
    return out


def test_metrics_match_float64_reference():
    # All three metric paths against an independent float64 computation on the same values.
    # Expected shortfall must average exactly the same paths as the reference (no extra path at the
    # threshold), so the tolerance is float32 rounding, not one path's weight in the tail.
    snap, _, _ = _market()
    mesh = Mesh(np.array(jax.devices()), ("paths",))
    spot, drift_h, m_t, w = (jnp.asarray(a) for a in prepare_inputs(snap, H, "normal"))
    v0 = jnp.sum(spot * w)
    kw = dict(rng_impl="rbg", sampler="normal", tail_group=2000)
    plain, _, _ = build_fast_mc_fn(mesh, TAIL_PATHS, 16000, **kw)
    srt, _, _ = build_fast_mc_fn(mesh, TAIL_PATHS, 16000, sorted_tails=True, **kw)
    out = plain(jnp.int32(0), spot, drift_h, m_t, w, v0)
    out_sorted = srt(jnp.int32(0), spot, drift_h, m_t, w, v0)
    ref = _reference_metrics(out[0], v0)
    worst = 0.0
    for name, m in (
        ("single sort", risk_metrics_with_histogram(out[0], v0)),
        ("tails", risk_metrics_from_tails(*out, v0)),
        (
            "sorted tails",
            risk_metrics_from_sorted_tails(*out_sorted, v0, num_shards=mesh.size),
        ),
    ):
        for key, value in ref.items():
            rel = abs(float(m[key]) / value - 1.0)
            worst = max(worst, rel)
            assert (
                rel < 2e-6
            ), f"{name}: {key} differs from the float64 reference by {rel:.2e}"
    print(
        f"metrics vs float64 reference: largest relative difference {worst:.1e} over 3 implementations"
    )


def test_fp32_kernel_matches_float64_paths():
    # The same random numbers, valued by the kernel in float32 and by NumPy in float64.
    snap, _, _ = _market()
    spot, drift_h, m_t, w = prepare_inputs(snap, H, "normal")
    n = spot.shape[0]
    key = jax.random.key(3, impl="threefry2x32")
    z = np.asarray(
        jax.random.normal(key, (4096, n), dtype=jnp.float32), dtype=np.float64
    )
    spot64 = np.asarray(snap["spot"], np.float64)
    w64 = np.asarray(snap["weights"], np.float64)
    drift64 = (
        np.asarray(snap["mu_daily"], np.float64)
        - 0.5 * np.asarray(snap["sigma_daily"], np.float64) ** 2
    ) * H
    m64 = np.asarray(snap["cholesky_l"], np.float64).T * math.sqrt(H)
    ref = (np.exp(drift64[None, :] + z @ m64) * (spot64 * w64)[None, :]).sum(axis=1)
    for mm_bf16, limit in ((False, 5e-6), (True, 1e-2)):
        mm = jnp.bfloat16 if mm_bf16 else jnp.float32
        prec = jax.lax.Precision.DEFAULT if mm_bf16 else jax.lax.Precision.HIGHEST
        halves = _chunk_prices(
            key,
            4096,
            n,
            "normal",
            jnp.bfloat16,
            False,
            jnp.asarray(m_t).astype(mm),
            mm,
            prec,
            jnp.asarray(drift_h),
            jnp.asarray(spot * w),
        )
        rel = np.asarray(jnp.sum(halves[0], axis=1), dtype=np.float64) / ref - 1.0
        print(
            f"kernel vs float64, {'bfloat16' if mm_bf16 else 'float32'} matrix product: per-path difference "
            f"rms {np.sqrt(np.mean(rel ** 2)):.1e}, max {np.max(np.abs(rel)):.1e}, mean {np.mean(rel):+.1e}"
        )
        assert np.max(np.abs(rel)) < limit
        assert abs(np.mean(rel)) < limit / 20


def test_tail_incomplete_is_reported():
    # With too few values kept per group the result must be flagged, not silently wrong.
    snap, _, _ = _market()
    mesh = Mesh(np.array(jax.devices()), ("paths",))
    spot, drift_h, m_t, w = (jnp.asarray(a) for a in prepare_inputs(snap, H, "normal"))
    v0 = jnp.sum(spot * w)
    fn, _, _ = build_fast_mc_fn(
        mesh, TAIL_PATHS, 16000, rng_impl="rbg", tail_group=2000, tail_frac=0.02
    )
    m = risk_metrics_from_tails(*fn(jnp.int32(0), spot, drift_h, m_t, w, v0), v0)
    assert not bool(m["tail_complete"])
    print("tail metrics: truncated tail is reported")


def test_antithetic_pairs_and_moments():
    snap, mean, std = _market()
    values, _, _, _ = _tail_run(snap, "normal", True)
    v = np.asarray(values, dtype=np.float64).reshape((-1, 16000))
    # Each chunk holds the draws z in its first half and -z in its second half.
    plain_corr = np.corrcoef(v[:, :8000].ravel(), v[:, 8000:].ravel())[0, 1]
    assert (
        plain_corr < -0.5
    ), f"halves are not antithetic (correlation {plain_corr:.3f})"
    se = std / math.sqrt(TAIL_PATHS)
    assert abs(v.mean() - mean) < 5.0 * se
    assert abs(v.std() / std - 1.0) < 0.02
    print(
        f"antithetic: pair correlation {plain_corr:.3f}, mean {(v.mean() - mean) / se:+.2f} iid standard errors, "
        f"std {100 * (v.std() / std - 1):+.3f}%"
    )


def test_folded_weights_keep_the_paths():
    # spot * weight inside the exponent is the same arithmetic up to rounding.
    snap, _, _ = _market()
    plain, _, _, _ = _tail_run(snap, "normal", True)
    folded, _, _, _ = _tail_run(snap, "normal", True, fold_weights=True)
    worst = float(
        np.max(
            np.abs(
                np.asarray(folded, dtype=np.float64)
                / np.asarray(plain, dtype=np.float64)
                - 1.0
            )
        )
    )
    print(f"folded weights: largest per-path difference {worst:.2e}")
    assert worst < 1e-5


def test_component_cvar_adds_up():
    # Component CVaR is a per-asset split of CVaR: the parts must add up to the whole.
    snap, _, _ = _market()
    for sampler, antithetic in (("normal", False), ("popcount8_mix", True)):
        values, out, v0, comp_fn = _tail_run(snap, sampler, antithetic)
        m = risk_metrics_from_tails(*out, v0)
        count, comp = comp_fn(m["var_99"])
        losses = np.asarray(v0 - values, dtype=np.float64)
        assert int(count) == int(np.sum(losses >= float(m["var_99"])))
        total = float(np.sum(np.asarray(comp, dtype=np.float64))) / int(count)
        rel = abs(total - float(m["cvar_99"])) / float(m["cvar_99"])
        print(
            f"component CVaR ({sampler}): {int(count)} tail paths, sum of components / CVaR 99 = {1 + (total / float(m['cvar_99']) - 1):.7f}"
        )
        assert (
            rel < 1e-4
        ), f"components add up to {total}, CVaR 99 is {float(m['cvar_99'])}"


if __name__ == "__main__":
    test_metrics_match_float64_reference()
    test_fp32_kernel_matches_float64_paths()
    test_tail_metrics_match_full_sort()
    test_sorted_tails_match_full_sort()
    test_tail_incomplete_is_reported()
    test_antithetic_pairs_and_moments()
    test_folded_weights_keep_the_paths()
    test_component_cvar_adds_up()
    test_single_sort_metrics_match_reference()
    test_exact_sampler_matches_theory()
    test_mix_samplers_match_theory()
    test_seeds_give_different_paths()
    print("ALL TESTS PASSED")
