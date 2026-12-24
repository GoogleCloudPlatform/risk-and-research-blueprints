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

"""Unit and end-to-end drift tests for ingest.compute_yfinance_market_params."""

import math
import os
import sys

os.environ.setdefault("JAX_PLATFORMS", "cpu")

_SRC_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_SRC_DIR, "ingest"))
sys.path.insert(0, os.path.join(_SRC_DIR, "tpu_mc"))

import jax  # noqa: E402
import jax.numpy as jnp  # noqa: E402
from jax.sharding import Mesh  # noqa: E402
import numpy as np  # noqa: E402

try:
    import pandas as pd
except ImportError:
    pd = None

import ingest  # noqa: E402
import kernels_fast  # noqa: E402


def _make_synthetic_gbm_closes(
    num_days: int = 20_000,
    num_assets: int = 8,
    mu_annual: float = 0.08,
    sigma_annual: float = 0.40,
    seed: int = 123,
):
    """Generates exact GBM close prices with zero sample-mean noise via antithetic shocks."""
    rng = np.random.default_rng(seed)
    dt = 1.0 / 252.0
    mu_d = mu_annual * dt
    sig_d = sigma_annual * math.sqrt(dt)
    half = num_days // 2
    z_half = rng.standard_normal((half, num_assets))
    z = np.vstack([z_half, -z_half])
    z = (z - z.mean(axis=0, keepdims=True)) / z.std(axis=0, ddof=1, keepdims=True)
    log_rets = (mu_d - 0.5 * (sig_d**2)) + sig_d * z
    prices = 100.0 * np.exp(
        np.vstack([np.zeros((1, num_assets)), np.cumsum(log_rets, axis=0)])
    )
    cols = [f"SYM_{i:02d}" for i in range(num_assets)]
    if pd is not None:
        return pd.DataFrame(prices, columns=cols), cols
    return prices, cols


def test_yfinance_recovers_arithmetic_drift_without_double_ito_subtraction():
    mu_annual = 0.08
    sigma_annual = 0.40
    closes, cols = _make_synthetic_gbm_closes(
        num_days=20_000, num_assets=8, mu_annual=mu_annual, sigma_annual=sigma_annual
    )
    tickers, spot, mu_daily, sigma_daily, chol_l, weights = (
        ingest.compute_yfinance_market_params(
            closes, tickers=None if pd is not None else cols
        )
    )
    assert tickers == cols
    expected_mu_daily = mu_annual / 252.0
    np.testing.assert_allclose(mu_daily, expected_mu_daily, rtol=1e-4, atol=1e-7)
    np.testing.assert_allclose(sigma_daily, sigma_annual / math.sqrt(252.0), rtol=1e-2)
    assert chol_l.shape == (8, 8)
    np.testing.assert_allclose(float(np.sum(spot * weights)), 10_000_000.0, rtol=1e-5)


def test_yfinance_end_to_end_kernels_fast_expectation_matches_gbm_theory():
    mu_annual = 0.08
    sigma_annual = 0.40
    horizon = 252
    closes, cols = _make_synthetic_gbm_closes(
        num_days=20_000, num_assets=8, mu_annual=mu_annual, sigma_annual=sigma_annual
    )
    _, spot, mu_daily, sigma_daily, chol_l, weights = (
        ingest.compute_yfinance_market_params(
            closes, tickers=None if pd is not None else cols
        )
    )
    snap = {
        "spot": spot,
        "mu_daily": mu_daily,
        "sigma_daily": sigma_daily,
        "cholesky_l": chol_l,
        "weights": weights,
    }
    spot_f, drift_h, m_t, w_f = (
        jnp.asarray(a) for a in kernels_fast.prepare_inputs(snap, horizon, "normal")
    )
    mesh = Mesh(np.array(jax.devices()), ("paths",))
    num_paths = 262_144
    fn, _, _ = kernels_fast.build_fast_mc_fn(
        mesh,
        num_paths,
        16384,
        rng_impl="threefry2x32",
        sampler="normal",
        mm_bf16=False,
        antithetic=True,
    )
    vals = np.asarray(fn(jnp.int32(0), spot_f, drift_h, m_t, w_f), dtype=np.float64)
    v0 = float(
        np.sum(
            np.asarray(spot, dtype=np.float64) * np.asarray(weights, dtype=np.float64)
        )
    )
    expected_ratio = math.exp(mu_annual)
    measured_ratio = float(np.mean(vals)) / v0
    rel_err = abs(measured_ratio / expected_ratio - 1.0)
    assert (
        rel_err < 5e-3
    ), f"Expected ratio {expected_ratio:.6f}, got {measured_ratio:.6f} (rel_err={rel_err:.4%})"


def test_yfinance_single_asset_and_empty_validation():
    closes_1, cols_1 = _make_synthetic_gbm_closes(
        num_days=2_000, num_assets=1, mu_annual=0.06, sigma_annual=0.30
    )
    tickers, _, mu_daily, _, chol_l, _ = ingest.compute_yfinance_market_params(
        closes_1, tickers=None if pd is not None else cols_1
    )
    assert tickers == ["SYM_00"]
    assert chol_l.shape == (1, 1)
    np.testing.assert_allclose(mu_daily[0], 0.06 / 252.0, rtol=1e-4)

    empty = pd.DataFrame() if pd is not None else np.empty((0, 0), dtype=np.float64)
    try:
        ingest.compute_yfinance_market_params(empty)
        raise AssertionError("Expected RuntimeError for empty input")
    except RuntimeError:
        pass


def test_synthetic_and_yfinance_share_arithmetic_drift_semantics():
    _, _, mu_syn, _, _, _ = ingest.build_synthetic_market(
        num_assets=16, num_factors=4, seed=42
    )
    closes, cols = _make_synthetic_gbm_closes(
        num_days=10_000, num_assets=4, mu_annual=0.10, sigma_annual=0.40
    )
    _, _, mu_yf, sig_yf, _, _ = ingest.compute_yfinance_market_params(
        closes, tickers=None if pd is not None else cols
    )
    assert np.all(mu_syn > 0) and np.all(mu_yf > 0)
    np.testing.assert_allclose(mu_yf, 0.10 / 252.0, rtol=1e-4)
    np.testing.assert_allclose(
        (mu_yf - 0.5 * sig_yf**2) * 252.0,
        0.10 - 0.5 * (0.40**2),
        rtol=2e-2,
        atol=1e-5,
    )


if __name__ == "__main__":
    tests = [
        test_yfinance_recovers_arithmetic_drift_without_double_ito_subtraction,
        test_yfinance_end_to_end_kernels_fast_expectation_matches_gbm_theory,
        test_yfinance_single_asset_and_empty_validation,
        test_synthetic_and_yfinance_share_arithmetic_drift_semantics,
    ]
    for t in tests:
        t()
        print(f"PASS {t.__name__}")
    print(f"ALL {len(tests)} INGEST TESTS PASSED")
