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

"""Stage 1 (CPU Spot): Decoupled Market Data Ingestion & Cholesky Preparation.

Fetches historical market data (or generates a deterministic multi-factor synthetic
portfolio), computes regularized daily covariance and its Cholesky factor L, pads
dimensions to multiples of 256 for optimal TPU v7x MXU tiling, and writes a single
versioned snapshot to GCS.
"""

import io
import json
import math
import time
from datetime import datetime, timedelta, timezone

from absl import app, flags, logging
from google.cloud import storage
import numpy as np

FLAGS = flags.FLAGS

flags.DEFINE_enum(
    "source",
    "synthetic",
    ["synthetic", "yfinance"],
    "Market data source: 'synthetic' (offline, deterministic) or 'yfinance'.",
)
flags.DEFINE_integer(
    "num_assets",
    1024,
    "Number of assets to generate (for synthetic) or cap (for yfinance).",
)
flags.DEFINE_list(
    "ticker_list",
    ["GOOG", "AAPL", "MSFT", "AMZN", "NVDA", "META", "JPM", "XOM", "JNJ", "V"],
    "Tickers to fetch when --source=yfinance.",
)
flags.DEFINE_string("start_date", "2023-01-01", "Historical start date (YYYY-MM-DD).")
flags.DEFINE_integer("calendar_days", 365, "Lookback window in calendar days.")
flags.DEFINE_integer(
    "num_factors", 32, "Latent market factors for synthetic covariance."
)
flags.DEFINE_integer("seed", 42, "Random seed for synthetic portfolio generation.")
flags.DEFINE_integer(
    "mxu_pad_multiple",
    256,
    "Pad asset count to a multiple of this value for TPU7x MXUs.",
)
flags.DEFINE_string(
    "gcs_bucket", "", "Destination GCS bucket name (omit if using --local_out)."
)
flags.DEFINE_string(
    "run_id", "", "Run identifier used in GCS path snapshots/<run_id>/."
)
flags.DEFINE_string(
    "local_out", "", "Optional local path to write market_snapshot.npz."
)


def pad_to_multiple(n: int, multiple: int) -> int:
    return int(math.ceil(n / multiple) * multiple)


def build_synthetic_market(num_assets: int, num_factors: int, seed: int):
    """Generates a realistic multi-factor correlated equity portfolio."""
    rng = np.random.default_rng(seed)
    tickers = [f"ASSET_{i:05d}" for i in range(num_assets)]
    spot = rng.uniform(50.0, 1500.0, size=num_assets).astype(np.float32)

    # Annual drift 3%..12%, dailyized (252 trading days)
    mu_annual = rng.uniform(0.03, 0.12, size=num_assets)
    mu_daily = (mu_annual / 252.0).astype(np.float32)

    # Multi-factor daily covariance: Sigma = B @ B^T + diag(idio_var)
    k = min(num_factors, num_assets)
    # Market factor + sector/style factors
    factor_loadings = rng.normal(0.0, 0.008 / math.sqrt(k), size=(num_assets, k))
    factor_loadings[:, 0] = rng.uniform(
        0.005, 0.015, size=num_assets
    )  # common market beta
    idio_vol = rng.uniform(0.006, 0.018, size=num_assets)
    cov = factor_loadings @ factor_loadings.T + np.diag(idio_vol**2)

    # Regularize for numerical stability and compute Cholesky factor L (cov = L @ L^T)
    cov = 0.5 * (cov + cov.T) + np.eye(num_assets) * 1e-8
    cholesky_l = np.linalg.cholesky(cov).astype(np.float32)
    sigma_daily = np.sqrt(np.diag(cov)).astype(np.float32)

    # Equal-notional portfolio ($10M total initial value)
    total_notional = 10_000_000.0
    weights = (total_notional / (num_assets * spot)).astype(np.float32)
    return tickers, spot, mu_daily, sigma_daily, cholesky_l, weights


def compute_yfinance_market_params(closes, tickers: list[str] | None = None):
    """Computes arithmetic daily drift, shrunk covariance, Cholesky L, and weights from close prices.

    Accepts either a cleaned `pandas.DataFrame` (rows = trading days, columns = tickers) or a 2D
    NumPy array with optional `tickers`. Converts sample mean log return (which estimates
    mu - 0.5*sigma^2 under GBM) into arithmetic drift mu_daily so downstream kernels (which
    compute mu_daily - 0.5*sigma_daily^2) do not subtract the Ito correction twice.
    """
    if hasattr(closes, "columns"):
        valid_tickers = list(closes.columns)
        prices = closes.to_numpy(dtype=np.float64)
    else:
        prices = np.asarray(closes, dtype=np.float64)
        if tickers is not None:
            valid_tickers = list(tickers)
        elif prices.ndim == 2 and prices.size > 0:
            valid_tickers = [f"ASSET_{i:05d}" for i in range(prices.shape[1])]
        else:
            valid_tickers = []

    if not valid_tickers or prices.ndim != 2 or prices.shape[0] < 2:
        raise RuntimeError("No valid historical data returned by yfinance.")

    log_rets = np.log(prices[1:] / prices[:-1])
    n = len(valid_tickers)
    spot = prices[-1].astype(np.float32)

    # Empirical covariance with light shrinkage toward diagonal for PSD guarantee
    emp_cov = np.cov(log_rets, rowvar=False, ddof=1).astype(np.float64, copy=False)
    if emp_cov.ndim == 0:
        emp_cov = np.array([[float(emp_cov)]], dtype=np.float64)
    shrink = 0.05
    diag_cov = np.diag(np.diag(emp_cov))
    cov = (1.0 - shrink) * emp_cov + shrink * diag_cov + np.eye(n) * 1e-8
    cholesky_l = np.linalg.cholesky(cov).astype(np.float32)
    sigma_daily = np.sqrt(np.diag(cov)).astype(np.float32)

    # Sample mean of log returns estimates (mu - 0.5*sigma^2); add back 0.5*sigma^2 so
    # downstream kernels (which subtract 0.5*sigma_daily^2) match build_synthetic_market.
    mu_daily = (log_rets.mean(axis=0) + 0.5 * np.diag(cov)).astype(np.float32)

    total_notional = 10_000_000.0
    weights = (total_notional / (n * spot)).astype(np.float32)
    return valid_tickers, spot, mu_daily, sigma_daily, cholesky_l, weights


def build_yfinance_market(tickers: list[str], start_date: str, calendar_days: int):
    """Fetches historical close prices from Yahoo Finance and computes empirical covariance."""
    import pandas as pd
    import yfinance as yf

    end_date = (
        datetime.strptime(start_date, "%Y-%m-%d") + timedelta(days=calendar_days)
    ).strftime("%Y-%m-%d")

    logging.info(
        "Downloading %d tickers from yfinance (%s to %s)",
        len(tickers),
        start_date,
        end_date,
    )
    df = yf.download(
        tickers, start=start_date, end=end_date, progress=False, auto_adjust=True
    )
    if isinstance(df.columns, pd.MultiIndex):
        closes = df["Close"]
    else:
        closes = df[["Close"]].rename(columns={"Close": tickers[0]})

    # Drop tickers with >20% missing values, forward/backfill minor holidays
    closes = (
        closes.dropna(axis=1, thresh=int(0.8 * len(closes))).ffill().bfill().dropna()
    )
    return compute_yfinance_market_params(closes)


def pad_market_arrays(
    spot: np.ndarray,
    mu_daily: np.ndarray,
    sigma_daily: np.ndarray,
    cholesky_l: np.ndarray,
    weights: np.ndarray,
    multiple: int,
):
    n = spot.shape[0]
    n_pad = pad_to_multiple(n, multiple)
    if n_pad == n:
        return spot, mu_daily, sigma_daily, cholesky_l, weights, n_pad

    pad = n_pad - n
    spot_p = np.pad(spot, (0, pad), constant_values=1.0)
    mu_p = np.pad(mu_daily, (0, pad), constant_values=0.0)
    sigma_p = np.pad(sigma_daily, (0, pad), constant_values=0.0)
    weights_p = np.pad(weights, (0, pad), constant_values=0.0)
    chol_p = np.zeros((n_pad, n_pad), dtype=np.float32)
    chol_p[:n, :n] = cholesky_l
    return spot_p, mu_p, sigma_p, chol_p, weights_p, n_pad


def main(argv):
    del argv
    t0 = time.perf_counter()
    run_id = FLAGS.run_id or datetime.now(timezone.utc).strftime("run-%Y%m%d-%H%M%S")

    if FLAGS.source == "synthetic":
        tickers, spot, mu_daily, sigma_daily, cholesky_l, weights = (
            build_synthetic_market(FLAGS.num_assets, FLAGS.num_factors, FLAGS.seed)
        )
    else:
        tickers_in = FLAGS.ticker_list[: FLAGS.num_assets]
        tickers, spot, mu_daily, sigma_daily, cholesky_l, weights = (
            build_yfinance_market(tickers_in, FLAGS.start_date, FLAGS.calendar_days)
        )

    num_assets = len(tickers)
    spot_p, mu_p, sigma_p, chol_p, weights_p, n_pad = pad_market_arrays(
        spot, mu_daily, sigma_daily, cholesky_l, weights, FLAGS.mxu_pad_multiple
    )

    buf = io.BytesIO()
    np.savez(
        buf,
        spot=spot_p,
        mu_daily=mu_p,
        sigma_daily=sigma_p,
        cholesky_l=chol_p,
        weights=weights_p,
        num_assets=np.int32(num_assets),
        num_assets_padded=np.int32(n_pad),
        tickers=np.array(tickers, dtype=object),
    )
    payload = buf.getvalue()

    metadata = {
        "run_id": run_id,
        "source": FLAGS.source,
        "num_assets": num_assets,
        "num_assets_padded": n_pad,
        "snapshot_bytes": len(payload),
        "initial_portfolio_value": float(np.sum(spot_p * weights_p)),
        "elapsed_sec": round(time.perf_counter() - t0, 3),
        "created_utc": datetime.now(timezone.utc).isoformat(),
    }

    if FLAGS.local_out:
        with open(FLAGS.local_out, "wb") as f:
            f.write(payload)
        logging.info(
            "Wrote local snapshot to %s (%d bytes)", FLAGS.local_out, len(payload)
        )

    if FLAGS.gcs_bucket:
        client = storage.Client()
        bucket = client.bucket(FLAGS.gcs_bucket)
        snap_blob = bucket.blob(f"snapshots/{run_id}/market_snapshot.npz")
        snap_blob.upload_from_string(payload, content_type="application/octet-stream")
        meta_blob = bucket.blob(f"snapshots/{run_id}/metadata.json")
        meta_blob.upload_from_string(
            json.dumps(metadata, indent=2), content_type="application/json"
        )
        logging.info(
            "Uploaded gs://%s/snapshots/%s/market_snapshot.npz (%.2f MB)",
            FLAGS.gcs_bucket,
            run_id,
            len(payload) / (1024 * 1024),
        )

    print(json.dumps(metadata, indent=2))


if __name__ == "__main__":
    app.run(main)
