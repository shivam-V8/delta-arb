"""Local L2 order book for Binance USDT-M futures.

Implements the official futures sync procedure:
  1. Buffer diff events from the ws stream.
  2. Fetch REST snapshot (lastUpdateId).
  3. Drop buffered events with u < lastUpdateId.
  4. First applied event must satisfy U <= lastUpdateId <= u.
  5. Every subsequent event must have pu == previous event's u, else resync.
"""
from __future__ import annotations

from sortedcontainers import SortedDict


class OrderBook:
    def __init__(self, depth_levels: int = 20):
        self.depth_levels = depth_levels
        self.bids = SortedDict()   # price -> qty (ascending keys; best bid = last)
        self.asks = SortedDict()   # price -> qty (best ask = first)
        self.last_update_id: int | None = None
        self.synced = False

    # ---------- snapshot / diff ----------
    def apply_snapshot(self, snap: dict) -> None:
        self.bids.clear()
        self.asks.clear()
        for p, q in snap["bids"]:
            self.bids[float(p)] = float(q)
        for p, q in snap["asks"]:
            self.asks[float(p)] = float(q)
        self.last_update_id = snap["lastUpdateId"]
        self.synced = True

    def apply_diff(self, ev: dict) -> bool:
        """Apply a depthUpdate event. Returns False if out of sync (caller must resync)."""
        if not self.synced:
            return False
        u, U, pu = ev["u"], ev["U"], ev["pu"]
        if u < self.last_update_id:
            return True  # stale, ignore
        # first event after snapshot OR continuity check
        if pu != self.last_update_id and not (U <= self.last_update_id <= u):
            self.synced = False
            return False
        for p, q in ev["b"]:
            p, q = float(p), float(q)
            if q == 0.0:
                self.bids.pop(p, None)
            else:
                self.bids[p] = q
        for p, q in ev["a"]:
            p, q = float(p), float(q)
            if q == 0.0:
                self.asks.pop(p, None)
            else:
                self.asks[p] = q
        self.last_update_id = u
        return True

    # ---------- views ----------
    def best_bid(self) -> tuple[float, float] | None:
        if not self.bids:
            return None
        p = self.bids.keys()[-1]
        return p, self.bids[p]

    def best_ask(self) -> tuple[float, float] | None:
        if not self.asks:
            return None
        p = self.asks.keys()[0]
        return p, self.asks[p]

    def mid(self) -> float | None:
        bb, ba = self.best_bid(), self.best_ask()
        if bb is None or ba is None:
            return None
        return (bb[0] + ba[0]) / 2.0

    def top_levels(self, n: int) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
        """(bids, asks) each as [(price, qty), ...] best-first, up to n levels."""
        bkeys = self.bids.keys()
        akeys = self.asks.keys()
        bids = [(p, self.bids[p]) for p in list(bkeys)[-1 : -n - 1 : -1]]
        asks = [(p, self.asks[p]) for p in list(akeys)[:n]]
        return bids, asks
