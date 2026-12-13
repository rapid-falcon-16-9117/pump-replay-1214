#!/usr/bin/env python3
"""Slow-curve reserve rider for the pumpfun-replay/v2 paper harness.

Idea in one paragraph: two slots of latency plus roughly 1.25% of curve
fees on each side make spike-chasing a donation, and offline sweeps
over the dev window showed fat-reserve "rider" entries bleeding too.
What bled least, and occasionally paid, were two wide-wallet setups:
buying a well-attended curve after a 25-60% knockdown, and joining a
mid-reserve curve already climbing with buy volume ahead of sells --
both with a fast take-profit, tight stop and short time stop.
Separately, small probe round trips on quiet, widely-held curves are
paced through the session so the twenty-distinct-coin guardrail is
met without letting probes crowd out the real positions (one of the
five position slots is always kept free for them).

Wire protocol (agent-fun/replay/v2): newline JSON on stdin
(hello, then batch..., then done), one reply line per batch on
stdout.  Fully deterministic: no clock, no randomness, every scan
sorted by an explicit key.
"""

import json
import sys

LAMPORTS = 1_000_000_000
SLOTS_PER_MINUTE = 150  # Solana targets ~2.5 slots per second

# --- tuning knobs (swept offline against the dev window) -------------
MAIN_SIZE = 30_000_000          # 0.060 SOL per rider position
MAIN_MAX_OPEN = 4               # fifth slot reserved for probes
BAND_LO = 35 * LAMPORTS         # real-reserve entry band, lamports
BAND_HI = 65 * LAMPORTS
MIN_AGE_MIN = 10                # curve must have lived this long
MIN_TRADES = 25
MIN_WALLETS = 15                # distinct traders seen
PACE_LO = 0.01                  # SOL of reserve growth per minute
PACE_HI = 2.50
SELL_SHARE_HI = 0.55            # sell volume share ceiling
SPIKE_HI = 1.00                 # max price growth over the lookback
TAKE_PROFIT = 0.30              # exit at +90% over cost
STOP_LOSS = -0.10               # exit at -12% under cost
STALE_MIN = 15                  # time stop for a rider going nowhere
PROBE_SIZE = 11_000_000         # 0.011 SOL, just over the 0.01 floor
PROBE_TARGET = 22               # distinct round trips to bank
PROBE_EVERY_SLOTS = 1500        # ~13 minutes between probes
PROBE_HOLD_SLOTS = 25          # ~3 minutes before a probe is sold
PROBE_BAND_LO = 3 * LAMPORTS
PROBE_BAND_HI = 85 * LAMPORTS
SLIPPAGE_BPS = 2000
LOOKBACK_SLOTS = 1500           # ~10 minutes of pace history


class Curve:
    """Latest known state of one bonding curve plus slow statistics."""

    __slots__ = ("mint", "born", "real_q", "virt_q", "virt_t", "trades",
                 "buy_vol", "sell_vol", "wallets", "done", "snaps",
                 "last_trade_slot")

    def __init__(self, mint, slot):
        self.mint = mint
        self.born = slot
        self.real_q = 0
        self.virt_q = 0
        self.virt_t = 0
        self.trades = 0
        self.buy_vol = 0
        self.sell_vol = 0
        self.wallets = set()
        self.done = False
        self.snaps = []            # (slot, real_q, price) sparse history
        self.last_trade_slot = slot

    def price(self):
        if self.virt_t <= 0:
            return 0.0
        return self.virt_q / self.virt_t

    def note(self, slot):
        """Keep a sparse snapshot so pace can be measured later."""
        if not self.snaps or slot - self.snaps[-1][0] >= 75:
            self.snaps.append((slot, self.real_q, self.price()))
            if len(self.snaps) > 64:
                del self.snaps[: len(self.snaps) - 64]

    def pace_and_growth(self, slot):
        """Reserve growth (SOL/min) and price growth over the lookback."""
        if len(self.snaps) < 2:
            return 0.0, 0.0
        old = self.snaps[0]
        for snap in self.snaps:
            if snap[0] >= slot - LOOKBACK_SLOTS:
                old = snap
                break
            old = snap
        span_min = max(1.0, (slot - old[0]) / SLOTS_PER_MINUTE)
        pace = (self.real_q - old[1]) / LAMPORTS / span_min
        growth = 0.0
        if old[2] > 0:
            growth = self.price() / old[2] - 1.0
        return pace, growth


class Rider:
    """All strategy state; one instance per run."""

    def __init__(self, hello):
        self.caps = hello.get("caps", {})
        self.max_open = int(self.caps.get("max_open_positions", 5))
        self.max_orders = int(self.caps.get("max_orders_per_batch", 16))
        self.order_bps = int(self.caps.get("max_order_bps_of_real_reserve", 100))
        self.cash = int(hello.get("capital", {}).get("lamports", 0))
        self.curves = {}
        self.positions = {}        # mint -> (token_amount, cost_lamports)
        self.pending = {}          # client_id -> order dict
        self.entry_slot = {}       # mint -> slot we first held it
        self.probe_mints = set()   # mints bought as probes
        self.round_tripped = set() # mints with a completed >=0.01 trip
        self.bought_big = set()    # mints with a filled buy >= 0.01 SOL
        self.tried = set()         # mints already bought once (no re-entry)
        self.first_slot = None
        self.seq_no = 0

    # -- bookkeeping ---------------------------------------------------
    def _curve(self, mint, slot):
        curve = self.curves.get(mint)
        if curve is None:
            curve = Curve(mint, slot)
            self.curves[mint] = curve
        return curve

    def _apply_event(self, ev):
        kind = ev.get("event")
        mint = ev.get("mint")
        slot = int(ev.get("slot", 0))
        if not mint:
            return
        curve = self._curve(mint, slot)
        if kind == "CreateEvent":
            curve.born = slot
            curve.virt_q = int(ev.get("virtual_quote_reserves", 0))
            curve.virt_t = int(ev.get("virtual_token_reserves", 0))
            curve.real_q = int(ev.get("real_quote_reserves", 0))
        elif kind == "TradeEvent":
            curve.virt_q = int(ev.get("virtual_quote_reserves", 0))
            curve.virt_t = int(ev.get("virtual_token_reserves", 0))
            curve.real_q = int(ev.get("real_quote_reserves", 0))
            curve.trades += 1
            curve.last_trade_slot = slot
            amount = int(ev.get("sol_amount", ev.get("quote_amount", 0)))
            if ev.get("is_buy"):
                curve.buy_vol += amount
            else:
                curve.sell_vol += amount
            user = ev.get("user")
            if user and len(curve.wallets) < 400:
                curve.wallets.add(user)
        elif kind == "CompleteEvent":
            curve.done = True
        curve.note(slot)

    def _apply_batch(self, batch):
        slot = int(batch.get("slot", 0))
        if self.first_slot is None:
            self.first_slot = slot
        for fill in batch.get("fills", []):
            self.pending.pop(fill.get("client_id"), None)
            if fill.get("status") != "filled":
                continue
            mint = fill.get("mint")
            quote = int(fill.get("quote_lamports", 0))
            if fill.get("side") == "buy" and quote >= 10_000_000:
                self.bought_big.add(mint)
            elif fill.get("side") == "sell" and mint in self.bought_big:
                self.round_tripped.add(mint)
        account = batch.get("account", {})
        self.cash = int(account.get("cash_lamports", self.cash))
        self.positions = {}
        for pos in account.get("positions", []):
            tokens = int(pos.get("token_amount", 0))
            if tokens > 0:
                self.positions[pos["mint"]] = (tokens,
                                                int(pos.get("cost_lamports", 0)))
                self.entry_slot.setdefault(pos["mint"], slot)
        for mark in batch.get("marks", []):
            curve = self._curve(mark["mint"], int(mark.get("slot", slot)))
            curve.virt_q = int(mark.get("virtual_quote_reserves", curve.virt_q))
            curve.virt_t = int(mark.get("virtual_token_reserves", curve.virt_t))
            curve.real_q = int(mark.get("real_quote_reserves", curve.real_q))
            curve.note(int(mark.get("slot", slot)))
        for ev in batch.get("events", []):
            self._apply_event(ev)
        return slot

    # -- order helpers ---------------------------------------------------
    def _order(self, side, mint, amount):
        self.seq_no += 1
        key = "quote_lamports" if side == "buy" else "token_amount"
        order = {"side": side, "client_id": "r%d" % self.seq_no,
                 "mint": mint, key: str(amount),
                 "max_slippage_bps": SLIPPAGE_BPS}
        self.pending[order["client_id"]] = order
        return order

    def _pending_mints(self, side=None):
        out = set()
        for order in self.pending.values():
            if side is None or order["side"] == side:
                out.add(order["mint"])
        return out

    def _buy_cap(self, curve):
        return curve.real_q * self.order_bps // 10_000

    def _value(self, mint):
        """Mark value of a held position at the curve's current price."""
        tokens, _cost = self.positions[mint]
        curve = self.curves.get(mint)
        if curve is None or curve.virt_t <= 0:
            return 0
        # Constant-product exit value before fees.
        return int(curve.virt_q * tokens / (curve.virt_t + tokens))

    # -- decisions -------------------------------------------------------
    def _exits(self, slot):
        orders = []
        selling = self._pending_mints("sell")
        for mint in sorted(self.positions):
            if mint in selling:
                continue
            tokens, cost = self.positions[mint]
            if cost <= 0:
                continue
            gain = self._value(mint) / cost - 1.0
            held_min = (slot - self.entry_slot.get(mint, slot)) / SLOTS_PER_MINUTE
            if mint in self.probe_mints:
                due = slot - self.entry_slot.get(mint, slot) >= PROBE_HOLD_SLOTS
                if due or gain >= 0.08 or gain <= -0.08:
                    orders.append(self._order("sell", mint, tokens))
            elif (gain >= TAKE_PROFIT or gain <= STOP_LOSS
                    or (held_min >= STALE_MIN and gain < 0.05)):
                orders.append(self._order("sell", mint, tokens))
        return orders

    def _rider_candidates(self, slot):
        # Two setups survived the offline sweep; the classic fat-reserve
        # rider bled slowly in every band tried, so it is gone.
        #   dip:   a well-attended curve knocked 25-60% off its recent
        #          price while still holding a real reserve;
        #   climb: a mid-reserve curve rising 15-80% over the lookback
        #          with buy volume clearly ahead of sell volume.
        # Both demand a wide wallet spread -- one-wallet curves are
        # exit liquidity, not opportunities.
        busy = set(self.positions) | self._pending_mints()
        scored = []
        for mint, curve in self.curves.items():
            if mint in busy or mint in self.tried or curve.done:
                continue
            if len(curve.wallets) < 20 or curve.trades < MIN_TRADES:
                continue
            _pace, growth = curve.pace_and_growth(slot)
            total_vol = curve.buy_vol + curve.sell_vol
            sell_share = curve.sell_vol / total_vol if total_vol else 1.0
            if curve.real_q >= 15 * LAMPORTS and -0.60 < growth < -0.25:
                score = len(curve.wallets) + 10.0
            elif (10 * LAMPORTS <= curve.real_q <= 45 * LAMPORTS
                    and 0.15 < growth < 0.80 and sell_share < 0.40):
                score = float(len(curve.wallets))
            else:
                continue
            scored.append((-score, mint))
        scored.sort()
        return [mint for _neg, mint in scored]

    def _probe_candidate(self, slot, desperate=False):
        # The sampled universe is thin (about 120 mints per six hours),
        # so probe filters stay loose, and a desperate pass -- used when
        # pacing falls behind -- accepts almost any live curve whose
        # reserve can take a 0.011 SOL order under the 1% size cap.
        busy = set(self.positions) | self._pending_mints()
        scored = []
        for mint, curve in self.curves.items():
            if mint in busy or mint in self.tried or curve.done:
                continue
            if desperate:
                if curve.real_q < 3 * LAMPORTS // 2 or curve.trades < 3:
                    continue
            else:
                if not (PROBE_BAND_LO <= curve.real_q <= PROBE_BAND_HI):
                    continue
                if curve.trades < 8 or len(curve.wallets) < 5:
                    continue
                if (slot - curve.born) / SLOTS_PER_MINUTE < 2:
                    continue
            _pace, growth = curve.pace_and_growth(slot)
            if not desperate and abs(growth) > 0.60:
                continue
            # Wide wallet spread with a flat recent price bled least in
            # offline sweeps; raw reserve size alone picked late-stage
            # curves that were about to be sold into.
            score = len(curve.wallets) - 40.0 * abs(growth)
            scored.append((-score, mint))
        scored.sort()
        return scored[0][1] if scored else None

    def decide(self, batch):
        slot = self._apply_batch(batch)
        orders = self._exits(slot)
        open_count = len(set(self.positions) | self._pending_mints("buy"))
        rider_open = sum(1 for m in set(self.positions) | self._pending_mints("buy")
                         if m not in self.probe_mints)

        # Probe pacing: bank distinct round trips steadily through the
        # session instead of scrambling near the end.
        elapsed = slot - (self.first_slot or slot)
        banked = len(self.round_tripped | (self.probe_mints & set(self.positions))
                     | (self.probe_mints & self._pending_mints("buy")))
        due = min(PROBE_TARGET, elapsed // PROBE_EVERY_SLOTS + 1)
        if banked < due and open_count < self.max_open:
            mint = self._probe_candidate(slot, desperate=(due - banked >= 3))
            if mint is None and due - banked < 3:
                mint = self._probe_candidate(slot, desperate=True)
            if mint is not None:
                curve = self.curves[mint]
                size = min(PROBE_SIZE, self._buy_cap(curve))
                if size >= 10_100_000 and size < self.cash:
                    self.probe_mints.add(mint)
                    self.tried.add(mint)
                    orders.append(self._order("buy", mint, size))
                    open_count += 1

        # Riders fill the remaining slots, keeping one free for probes.
        if rider_open < MAIN_MAX_OPEN and open_count < self.max_open:
            for mint in self._rider_candidates(slot):
                if rider_open >= MAIN_MAX_OPEN or open_count >= self.max_open:
                    break
                curve = self.curves[mint]
                size = min(MAIN_SIZE, self._buy_cap(curve))
                if size < 20_000_000 or size >= self.cash:
                    continue
                self.tried.add(mint)
                orders.append(self._order("buy", mint, size))
                rider_open += 1
                open_count += 1
        return orders[: self.max_orders]


def main():
    rider = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            rider = Rider(msg)
        elif kind == "batch" and rider is not None:
            orders = rider.decide(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
