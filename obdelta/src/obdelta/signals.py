"""Signal computation.

- L1 & multi-level OFI (Cont-Kukanov-Stoikov event formula, per-level, decay-weighted)
- Queue imbalance + weighted-mid microprice
- CVD from aggTrade aggressor flag (m=True => buyer is maker => aggressive SELL)
- Rolling z-scores (Welford-style EW mean/var) and realized-vol regime filter

All state is incremental: O(levels) per book update, O(1) per trade.
"""
from __future__ import annotations

import math
from collections import deque


class EWStats:
    """Exponentially-weighted mean/var for z-scoring a stream."""

    def __init__(self, window: int):
        self.alpha = 2.0 / (window + 1.0)
        self.mean = 0.0
        self.var = 0.0
        self.n = 0

    def update(self, x: float) -> None:
        self.n += 1
        if self.n == 1:
            self.mean = x
            return
        d = x - self.mean
        self.mean += self.alpha * d
        self.var = (1 - self.alpha) * (self.var + self.alpha * d * d)

    def z(self, x: float) -> float:
        if self.n < 10 or self.var <= 0:
            return 0.0
        return (x - self.mean) / math.sqrt(self.var)


class MultiLevelOFI:
    """CKS event OFI per level, decay-weighted sum, optional depth normalization.

    For each level i (0 = best), on book update compare (p, q) to previous (p', q'):
      bid side:  e += q  if p > p'   ; e += q - q'  if p == p' ; e -= q' if p < p'
      ask side:  e -= q  if p < p'   ; e -= q - q'  if p == p' ; e += q' if p > p'
    (equivalent to the indicator formulation in the paper)
    """

    def __init__(self, levels: int, level_decay: float, depth_normalize: bool, depth_window: int = 500):
        self.levels = levels
        self.w = [level_decay ** i for i in range(levels)]
        self.depth_normalize = depth_normalize
        self.prev_bids: list[tuple[float, float]] | None = None
        self.prev_asks: list[tuple[float, float]] | None = None
        self.depth_stats = EWStats(depth_window)  # avg per-level depth for normalization
        self.acc = 0.0  # accumulates within a bar

    @staticmethod
    def _side_delta(prev: tuple[float, float], cur: tuple[float, float], is_bid: bool) -> float:
        (pp, pq), (cp, cq) = prev, cur
        if is_bid:
            if cp > pp:
                return cq
            if cp < pp:
                return -pq
            return cq - pq
        else:
            if cp < pp:
                return -cq
            if cp > pp:
                return pq
            return -(cq - pq)

    def on_book(self, bids: list[tuple[float, float]], asks: list[tuple[float, float]]) -> None:
        if self.prev_bids is not None and len(bids) >= self.levels and len(asks) >= self.levels:
            e = 0.0
            depth = 0.0
            for i in range(self.levels):
                wb = self.w[i]
                if i < len(self.prev_bids):
                    e += wb * self._side_delta(self.prev_bids[i], bids[i], True)
                if i < len(self.prev_asks):
                    e += wb * self._side_delta(self.prev_asks[i], asks[i], False)
                depth += bids[i][1] + asks[i][1]
            self.depth_stats.update(depth / (2 * self.levels))
            self.acc += e
        self.prev_bids = bids[: self.levels]
        self.prev_asks = asks[: self.levels]

    def pop_bar(self) -> float:
        """Return OFI for the closing bar (depth-normalized if configured) and reset."""
        v = self.acc
        self.acc = 0.0
        if self.depth_normalize and self.depth_stats.mean > 0:
            v /= self.depth_stats.mean
        return v


class CVD:
    def __init__(self):
        self.cum = 0.0
        self.bar_delta = 0.0

    def on_trade(self, qty: float, buyer_is_maker: bool) -> None:
        d = -qty if buyer_is_maker else qty  # m=True => aggressive sell
        self.cum += d
        self.bar_delta += d

    def pop_bar(self) -> float:
        v = self.bar_delta
        self.bar_delta = 0.0
        return v


def queue_imbalance(bb_qty: float, ba_qty: float) -> float:
    s = bb_qty + ba_qty
    return 0.0 if s <= 0 else (bb_qty - ba_qty) / s


def weighted_mid(bb_p: float, bb_q: float, ba_p: float, ba_q: float) -> float:
    s = bb_q + ba_q
    if s <= 0:
        return (bb_p + ba_p) / 2.0
    return (ba_p * bb_q + bb_p * ba_q) / s


class RealizedVol:
    """Rolling realized vol of mid log-returns, reported in bps per sqrt(minute)."""

    def __init__(self, window_s: int, sample_ms: int = 1000):
        self.n = max(2, int(window_s * 1000 / sample_ms))
        self.rets: deque[float] = deque(maxlen=self.n)
        self.last_mid: float | None = None
        self.sample_ms = sample_ms

    def on_mid(self, mid: float) -> None:
        if self.last_mid is not None and self.last_mid > 0:
            self.rets.append(math.log(mid / self.last_mid))
        self.last_mid = mid

    def vol_bps_per_min(self) -> float:
        if len(self.rets) < 10:
            return 0.0
        m = sum(self.rets) / len(self.rets)
        var = sum((r - m) ** 2 for r in self.rets) / (len(self.rets) - 1)
        per_sample = math.sqrt(var)
        samples_per_min = 60000 / self.sample_ms
        return per_sample * math.sqrt(samples_per_min) * 1e4


class SignalEngine:
    """Owns all signal state for one symbol; emits a SignalBar every bar_ms."""

    def __init__(self, cfg: dict):
        s = cfg["signals"]
        self.bar_ms = s["ofi"]["bar_ms"]
        self.ofi = MultiLevelOFI(s["ofi"]["levels"], s["ofi"]["level_decay"], s["ofi"]["depth_normalize"])
        self.ofi_z = EWStats(s["ofi"]["z_window_bars"])
        self.cvd = CVD()
        self.cvd_z = EWStats(s["cvd"]["z_window_bars"])
        self.cvd_slope_win = s["cvd"]["slope_window_bars"]
        self.cvd_hist: deque[float] = deque(maxlen=max(2, self.cvd_slope_win))
        self.mid_hist: deque[float] = deque(maxlen=max(2, self.cvd_slope_win))
        self.vol = RealizedVol(s["regime"]["vol_window_s"])
        self.imb_ema: float | None = None
        hl_updates = max(1.0, s["book"]["imbalance_smooth_ms"] / 100.0)
        self.imb_alpha = 1 - 0.5 ** (1.0 / hl_updates)
        self.next_bar_ts: int | None = None

    def on_book(self, ts_ms: int, bids, asks) -> dict | None:
        self.ofi.on_book(bids, asks)
        bb, ba = bids[0], asks[0]
        imb = queue_imbalance(bb[1], ba[1])
        self.imb_ema = imb if self.imb_ema is None else self.imb_ema + self.imb_alpha * (imb - self.imb_ema)
        mid = (bb[0] + ba[0]) / 2.0
        self.vol.on_mid(mid)
        return self._maybe_close_bar(ts_ms, bb, ba)

    def on_trade(self, ts_ms: int, qty: float, buyer_is_maker: bool) -> None:
        self.cvd.on_trade(qty, buyer_is_maker)

    def _maybe_close_bar(self, ts_ms: int, bb, ba) -> dict | None:
        if self.next_bar_ts is None:
            self.next_bar_ts = (ts_ms // self.bar_ms + 1) * self.bar_ms
            return None
        if ts_ms < self.next_bar_ts:
            return None
        self.next_bar_ts = (ts_ms // self.bar_ms + 1) * self.bar_ms

        ofi = self.ofi.pop_bar()
        self.ofi_z.update(ofi)
        cvd_bar = self.cvd.pop_bar()
        self.cvd_z.update(cvd_bar)
        self.cvd_hist.append(self.cvd.cum)
        mid = (bb[0] + ba[0]) / 2.0
        self.mid_hist.append(mid)

        cvd_slope = self.cvd_hist[-1] - self.cvd_hist[0] if len(self.cvd_hist) >= 2 else 0.0
        px_move_bps = 0.0
        if len(self.mid_hist) >= 2 and self.mid_hist[0] > 0:
            px_move_bps = (self.mid_hist[-1] / self.mid_hist[0] - 1) * 1e4

        return {
            "ts": ts_ms,
            "mid": mid,
            "wmid": weighted_mid(bb[0], bb[1], ba[0], ba[1]),
            "spread_bps": (ba[0] - bb[0]) / mid * 1e4 if mid else 0.0,
            "ofi": ofi,
            "ofi_z": self.ofi_z.z(ofi),
            "imb": self.imb_ema or 0.0,
            "cvd_bar": cvd_bar,
            "cvd_z": self.cvd_z.z(cvd_bar),
            "cvd_cum": self.cvd.cum,
            "cvd_slope": cvd_slope,
            "px_move_bps_win": px_move_bps,
            "vol_bps_min": self.vol.vol_bps_per_min(),
        }
