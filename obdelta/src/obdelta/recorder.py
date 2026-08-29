"""Append every SignalBar to CSV for Stage-1 offline validation.

One file per symbol per day: data/<symbol>_<YYYYMMDD>_bars.csv
Feed this into analysis/validate_signals.py to regress forward returns on signals
BEFORE trusting any live rule thresholds.
"""
from __future__ import annotations

import csv
import os
from datetime import datetime, timezone

FIELDS = ["ts", "mid", "wmid", "spread_bps", "ofi", "ofi_z", "imb",
          "cvd_bar", "cvd_z", "cvd_cum", "cvd_slope", "px_move_bps_win", "vol_bps_min"]


class Recorder:
    def __init__(self, cfg: dict, symbol: str):
        rc = cfg["recorder"]
        self.enabled = rc["enabled"]
        self.out_dir = rc["out_dir"]
        self.flush_every = rc["flush_every_bars"]
        self.symbol = symbol
        self.rows: list[dict] = []
        self._fh = None
        self._writer = None
        self._day = None
        if self.enabled:
            os.makedirs(self.out_dir, exist_ok=True)

    def _rotate(self, ts_ms: int) -> None:
        day = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).strftime("%Y%m%d")
        if day == self._day:
            return
        if self._fh:
            self._fh.close()
        path = os.path.join(self.out_dir, f"{self.symbol}_{day}_bars.csv")
        new = not os.path.exists(path)
        self._fh = open(path, "a", newline="")
        self._writer = csv.DictWriter(self._fh, fieldnames=FIELDS)
        if new:
            self._writer.writeheader()
        self._day = day

    def on_bar(self, bar: dict) -> None:
        if not self.enabled:
            return
        self._rotate(bar["ts"])
        self.rows.append({k: bar[k] for k in FIELDS})
        if len(self.rows) >= self.flush_every:
            self.flush()

    def flush(self) -> None:
        if self._writer and self.rows:
            self._writer.writerows(self.rows)
            self._fh.flush()
            self.rows.clear()
