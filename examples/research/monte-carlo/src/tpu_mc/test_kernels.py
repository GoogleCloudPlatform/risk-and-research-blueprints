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
"""Unit & numerical accuracy tests for JAX TPU v7x Monte Carlo kernels (runnable on CPU)."""

import os

os.environ.setdefault("JAX_PLATFORMS", "cpu")
os.environ.setdefault("XLA_FLAGS", "--xla_force_host_platform_device_count=4")

import jax
import jax.numpy as jnp
from jax.sharding import Mesh
import numpy as np

from kernels import (
    build_aad_component_cvar_fn,
    build_sharded_mc_fn,
    compute_risk_metrics,
)


def _make_test_portfolio(n_assets=256, seed=7):
    rng = np.random.default_rng(seed)
    spot = rng.uniform(80.0, 200.0, size=n_assets).astype(np.float32)
    mu_daily = np.full(n_assets, 0.08 / 252.0, dtype=np.float32)
    b = rng.normal(0.0, 0.005, size=(n_assets, 8))
    cov = b @ b.T + np.eye(n_assets) * (0.012**2)
    chol_l = np.linalg.cholesky(cov).astype(np.float32)
    sigma_daily = np.sqrt(np.diag(cov)).astype(np.float32)
    drift_step = (mu_daily - 0.5 * sigma_daily**2).astype(np.float32)
    weights = (10_000_000.0 / (n_assets * spot)).astype(np.float32)
    return spot, drift_step, chol_l.T, weights


def test_bf16_vs_fp32_parity_and_sharding():
    spot, drift_step, chol_lt, weights = _make_test_portfolio(256)
    mesh = Mesh(np.array(jax.devices()), ("paths",))
    initial_val = jnp.dot(spot, weights)

    fn_fp32, _, _ = build_sharded_mc_fn(mesh, 16384, 64, 4096, 8, "fp32")
    fn_bf16, _, _ = build_sharded_mc_fn(mesh, 16384, 64, 4096, 8, "bf16")

    vals_fp32 = fn_fp32(
        jnp.int32(0),
        jnp.asarray(spot),
        jnp.asarray(drift_step),
        jnp.asarray(chol_lt),
        jnp.asarray(weights),
    )
    vals_bf16 = fn_bf16(
        jnp.int32(0),
        jnp.asarray(spot),
        jnp.asarray(drift_step),
        jnp.asarray(chol_lt),
        jnp.asarray(weights),
    )

    m32 = compute_risk_metrics(vals_fp32, initial_val)
    m16 = compute_risk_metrics(vals_bf16, initial_val)

    mean_rel_err = abs(
        float(m16["mean_terminal_value"]) - float(m32["mean_terminal_value"])
    ) / float(m32["mean_terminal_value"])
    var_rel_err = abs(float(m16["var_99"]) - float(m32["var_99"])) / max(
        abs(float(m32["var_99"])), 1.0
    )
    print(
        f"FP32 mean={float(m32['mean_terminal_value']):,.2f} VaR99={float(m32['var_99']):,.2f}"
    )
    print(
        f"BF16 mean={float(m16['mean_terminal_value']):,.2f} VaR99={float(m16['var_99']):,.2f}"
    )
    print(f"Relative diff: mean={mean_rel_err:.5f}, VaR99={var_rel_err:.5f}")
    assert mean_rel_err < 0.005, f"Mean error too large: {mean_rel_err}"
    assert var_rel_err < 0.05, f"VaR99 error too large: {var_rel_err}"


def test_aad_euler_identity():
    spot, drift_step, chol_lt, weights = _make_test_portfolio(256)
    aad_fn = build_aad_component_cvar_fn(
        horizon_days=64, aad_paths=4096, step_block=8, matmul_precision="fp32"
    )
    cvar99, _, comp_cvar = aad_fn(
        0,
        jnp.asarray(spot),
        jnp.asarray(drift_step),
        jnp.asarray(chol_lt),
        jnp.asarray(weights),
    )
    euler_sum = float(jnp.sum(comp_cvar))
    cvar_val = float(cvar99)
    rel_err = abs(euler_sum - cvar_val) / max(abs(cvar_val), 1.0)
    print(
        f"AAD CVaR99={cvar_val:,.2f}, Euler sum={euler_sum:,.2f}, rel_err={rel_err:.6f}"
    )
    assert rel_err < 1e-4, f"Euler allocation identity failed: {rel_err}"


def test_daily_options_keep_the_distribution():
    from kernels_fast import mix_matrix

    spot, drift_step, chol_lt, weights = _make_test_portfolio(256)
    mesh = Mesh(np.array(jax.devices()), ("paths",))
    args = (jnp.asarray(spot), jnp.asarray(drift_step))
    w = jnp.asarray(weights)
    paths, kw = (
        32768,
        dict(
            mesh=mesh,
            horizon_days=64,
            chunk_paths=4096,
            step_block=8,
            matmul_precision="fp32",
        ),
    )

    base, _, _ = build_sharded_mc_fn(num_paths=paths, **kw)
    v_base = np.asarray(
        base(jnp.int32(0), *args, jnp.asarray(chol_lt), w), dtype=np.float64
    )
    # Same draws, added before the matrix product, and a float32-sum portfolio value.
    opt, _, _ = build_sharded_mc_fn(
        num_paths=paths, sum_first=True, fp32_value=True, **kw
    )
    v_opt = np.asarray(
        opt(jnp.int32(0), *args, jnp.asarray(chol_lt), w), dtype=np.float64
    )
    worst = float(np.max(np.abs(v_opt / v_base - 1.0)))
    print(f"daily sum_first + fp32_value: largest per-path difference {worst:.2e}")
    assert worst < 1e-4, "sum_first changed the paths beyond rounding"

    # Other generator / sampler: different draws, same distribution.
    for name, extra, lt in (
        ("rbg", dict(rng_impl="rbg"), chol_lt),
        (
            "popcount8_mix",
            dict(
                rng_impl="rbg", sampler="popcount8_mix", sum_first=True, fp32_value=True
            ),
            mix_matrix(chol_lt, "popcount8_mix").astype(np.float32),
        ),
    ):
        fn, _, _ = build_sharded_mc_fn(num_paths=paths, **extra, **kw)
        v = np.asarray(fn(jnp.int32(0), *args, jnp.asarray(lt), w), dtype=np.float64)
        se = v_base.std() / np.sqrt(paths)
        mean_dev = (v.mean() - v_base.mean()) / (se * np.sqrt(2.0))
        std_dev = v.std() / v_base.std() - 1.0
        print(
            f"daily {name}: mean {mean_dev:+.2f} standard errors from the default, std {100 * std_dev:+.2f}%"
        )
        assert (
            abs(mean_dev) < 5.0 and abs(std_dev) < 0.03
        ), f"daily {name} changed the distribution"


if __name__ == "__main__":
    print(f"Running tests on {jax.device_count()} simulated devices...")
    test_daily_options_keep_the_distribution()
    test_bf16_vs_fp32_parity_and_sharding()
    test_aad_euler_identity()
    print("ALL TESTS PASSED!")
