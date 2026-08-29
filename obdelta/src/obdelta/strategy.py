"""Strategy layer: turns SignalBars into orders.

Three built-in modes (switch in config.yaml -> strategy.mode):
  ofi_momentum   : go with strong OFI, optional CVD sign confirmation
  ofi_reversion  : fade extreme OFI when price failed to move (absorption)
  cvd_divergence : price new extreme, CVD not confirming -> fade

Add a new mode = add one method + a config block. Nothing else changes.
Exits are triple-barrier style (TP / SL / time stop) handled by the broker.
"""
from __future__ import annotations

import logging
from collections import deque

log = logging.getLogger("strategy")


class Strategy:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.mode = cfg["strategy"]["mode"]
        self.p = cfg["strategy"][self.mode]
        self.reg = cfg["signals"]["regime"]
        self.last_entry_ts = 0
        self.cooldown_ms = cfg["execution"]["cooldown_s"] * 1000
        lb = cfg["strategy"].get("cvd_divergence", {}).get("lookback_bars", 30)
        self.mid_hist: deque[float] = deque(maxlen=lb)
        self.cvd_hist: deque[float] = deque(maxlen=lb)

    # returns +1 (long), -1 (short), 0 (nothing)
    def decide(self, bar: dict, position: int) -> int:
        self.mid_hist.append(bar["mid"])
        self.cvd_hist.append(bar["cvd_cum"])

        # regime gate
        v = bar["vol_bps_min"]
        if v < self.reg["vol_min_bps"] or v > self.reg["vol_max_bps"]:
            return 0
        if position != 0:
            return 0
        if bar["ts"] - self.last_entry_ts < self.cooldown_ms:
            return 0

        side = getattr(self, f"_{self.mode}")(bar)
        if side != 0:
            self.last_entry_ts = bar["ts"]
            log.info("SIGNAL %s side=%+d ofi_z=%.2f cvd_z=%.2f vol=%.1f",
                     self.mode, side, bar["ofi_z"], bar["cvd_z"], v)
        return side

    # ---------------- modes ----------------
    def _ofi_momentum(self, bar: dict) -> int:
        p = self.p
        if abs(bar["ofi_z"]) < p["entry_ofi_z"]:
            return 0
        side = 1 if bar["ofi_z"] > 0 else -1
        if p["min_signal_agree"]:
            if bar["cvd_z"] * side < p["confirm_cvd_z"]:
                return 0
        return side

    def _ofi_reversion(self, bar: dict) -> int:
        p = self.p
        if abs(bar["ofi_z"]) < p["entry_ofi_z"]:
            return 0
        # absorption: heavy flow but price barely moved over the window -> fade the flow
        if abs(bar["px_move_bps_win"]) > p["max_price_move_bps"]:
            return 0
        return -1 if bar["ofi_z"] > 0 else 1

    def _cvd_divergence(self, bar: dict) -> int:
        p = self.p
        if len(self.mid_hist) < self.mid_hist.maxlen:
            return 0
        mid0, mid_now = self.mid_hist[0], self.mid_hist[-1]
        move_bps = (mid_now / mid0 - 1) * 1e4
        # price pushed to a new extreme within window but CVD z fails to confirm
        if move_bps > p["min_price_new_extreme_bps"] and mid_now >= max(self.mid_hist):
            if bar["cvd_z"] < -p["min_cvd_shortfall_z"] or bar["cvd_slope"] <= 0:
                return -1  # exhaustion on the high -> short
        if move_bps < -p["min_price_new_extreme_bps"] and mid_now <= min(self.mid_hist):
            if bar["cvd_z"] > p["min_cvd_shortfall_z"] or bar["cvd_slope"] >= 0:
                return 1
        return 0
