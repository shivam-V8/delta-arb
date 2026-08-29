"""Paper broker.

Fill model (be honest with yourself about this):
  taker      : entry fills at best ask (long) / best bid (short) + taker fee.
               Still optimistic — no book-walk slippage beyond L1, no latency.
  maker_join : entry fills at best bid (long) / best ask (short) + maker fee
               ONLY when trade prints at/through your price. This ignores queue
               position entirely and is therefore an UPPER BOUND on maker P&L.
               Real maker validation needs hftbacktest + live micro-orders.

Exits: TP / SL / time-stop, evaluated on every book tick vs the touch.
"""
from __future__ import annotations

import logging
import time

log = logging.getLogger("paper")


class Position:
    def __init__(self, side: int, qty: float, entry_px: float, ts: int, tp: float, sl: float, expiry_ts: int):
        self.side = side
        self.qty = qty
        self.entry_px = entry_px
        self.ts = ts
        self.tp = tp
        self.sl = sl
        self.expiry_ts = expiry_ts


class PaperBroker:
    def __init__(self, cfg: dict):
        ex = cfg["execution"]
        self.size_usd = ex["size_usd"]
        self.tp_bps = ex["take_profit_bps"]
        self.sl_bps = ex["stop_loss_bps"]
        self.time_stop_ms = ex["time_stop_s"] * 1000
        self.order_type = ex["order_type"]
        self.fee_bps = ex["fees_bps"]["taker"] if ex["order_type"] == "taker" else ex["fees_bps"]["maker"]
        self.pos: Position | None = None
        self.realized = 0.0
        self.n_trades = 0
        self.n_wins = 0

    @property
    def position(self) -> int:
        return 0 if self.pos is None else self.pos.side

    def enter(self, side: int, ts: int, bb_px: float, ba_px: float) -> None:
        if self.pos is not None:
            return
        px = ba_px if side > 0 else bb_px  # taker cross; maker_join uses same px as upper bound
        if self.order_type == "maker_join":
            px = bb_px if side > 0 else ba_px
        qty = self.size_usd / px
        tp = px * (1 + side * self.tp_bps / 1e4)
        sl = px * (1 - side * self.sl_bps / 1e4)
        self.pos = Position(side, qty, px, ts, tp, sl, ts + self.time_stop_ms)
        log.info("ENTER %s %s qty=%.6f @ %.2f tp=%.2f sl=%.2f",
                 "LONG" if side > 0 else "SHORT", self.order_type, qty, px, tp, sl)

    def on_tick(self, ts: int, bb_px: float, ba_px: float) -> None:
        p = self.pos
        if p is None:
            return
        # exit prices are the touch you'd cross into
        exit_px = bb_px if p.side > 0 else ba_px
        reason = None
        if p.side > 0:
            if exit_px >= p.tp:
                reason = "TP"
            elif exit_px <= p.sl:
                reason = "SL"
        else:
            if exit_px <= p.tp:
                reason = "TP"
            elif exit_px >= p.sl:
                reason = "SL"
        if reason is None and ts >= p.expiry_ts:
            reason = "TIME"
        if reason:
            self._close(exit_px, reason)

    def _close(self, px: float, reason: str) -> None:
        p = self.pos
        gross = p.side * (px - p.entry_px) * p.qty
        fees = (p.entry_px + px) * p.qty * self.fee_bps / 1e4
        pnl = gross - fees
        self.realized += pnl
        self.n_trades += 1
        if pnl > 0:
            self.n_wins += 1
        log.info("EXIT  %s @ %.2f pnl=%.4f (gross=%.4f fees=%.4f) | total=%.4f trades=%d win%%=%.0f",
                 reason, px, pnl, gross, fees, self.realized, self.n_trades,
                 100 * self.n_wins / max(1, self.n_trades))
        self.pos = None
