"""Stage-1 validation: do the signals predict forward returns AT ALL?

Usage: python analysis/validate_signals.py data/btcusdt_20260829_bars.csv [more.csv ...]

For each horizon (1, 5, 30 bars) regress forward mid return (bps) on each signal
z-score individually and report OLS beta, t-stat, and R². Expectations from the
literature: predictive R² in the ~0.005-0.05 range at short horizons, decaying
fast. If you see R² > 0.10 you almost certainly have a look-ahead bug.
Also prints a naive fee-aware threshold sweep for ofi_z (momentum direction).
"""
from __future__ import annotations

import sys

import numpy as np
import pandas as pd

HORIZONS = [1, 5, 30]
SIGNALS = ["ofi_z", "cvd_z", "imb"]
TAKER_RT_BPS = 10.0  # round-trip taker cost at base tier; edit to your tier


def ols(x: np.ndarray, y: np.ndarray):
    x = x - x.mean()
    y = y - y.mean()
    denom = (x ** 2).sum()
    if denom == 0:
        return 0.0, 0.0, 0.0
    beta = (x * y).sum() / denom
    resid = y - beta * x
    n = len(x)
    se = np.sqrt((resid ** 2).sum() / max(1, n - 2) / denom)
    t = beta / se if se > 0 else 0.0
    r2 = 1 - (resid ** 2).sum() / (y ** 2).sum() if (y ** 2).sum() > 0 else 0.0
    return beta, t, r2


def main(paths: list[str]) -> None:
    df = pd.concat([pd.read_csv(p) for p in paths], ignore_index=True)
    df = df.sort_values("ts").reset_index(drop=True)
    print(f"{len(df)} bars loaded\n")

    for h in HORIZONS:
        fwd = (df["mid"].shift(-h) / df["mid"] - 1) * 1e4
        print(f"--- forward {h}-bar return (bps) ---")
        for sig in SIGNALS:
            m = df[sig].notna() & fwd.notna()
            beta, t, r2 = ols(df.loc[m, sig].values, fwd[m].values)
            print(f"  {sig:8s} beta={beta:+.4f} bps/z  t={t:+7.2f}  R2={r2:.4f}")
        print()

    # crude threshold sweep: trade sign(ofi_z) when |ofi_z|>k, hold 5 bars
    fwd5 = (df["mid"].shift(-5) / df["mid"] - 1) * 1e4
    print("--- ofi_z momentum threshold sweep (hold 5 bars, taker RT %.0f bps) ---" % TAKER_RT_BPS)
    for k in [1.0, 1.5, 2.0, 2.5, 3.0]:
        m = (df["ofi_z"].abs() >= k) & fwd5.notna()
        if m.sum() < 30:
            print(f"  k={k}: n={m.sum()} (too few)")
            continue
        gross = (np.sign(df.loc[m, "ofi_z"]) * fwd5[m]).mean()
        print(f"  k={k}: n={m.sum():5d}  gross={gross:+.2f} bps/trade  net={gross - TAKER_RT_BPS:+.2f} bps")
    print("\nIf net is negative at every k with taker fees: the taker version is dead")
    print("(expected). The question then is whether maker execution can capture it.")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    main(sys.argv[1:])
