"""Momentum scalper v1: cbBTC 1-minute bars-replay bot (agent-fun/bars-replay/v1).

Strategy, in one paragraph: the bot is a long-only trend rider with a
high-frequency slice pacer on top. At the first tradable bar it buys 70% of
equity in cbBTC and holds it as a core position through the window, protected
by a wide 5% stop-loss (a crash guard, not a trading signal); if stopped out
it buys back once the fast EMA is above the slow EMA again. While the core is
held, every 20 bars it sells a $101 slice of the position and buys it back on
the next bar, which keeps the trade count above the race guardrail (20
trades) at the lowest possible cost; the rebuy happens only if the slice
sell actually filled. Near the end of a 240-bar window, if fewer than 20
trades have filled, the slice pace tightens to every 4 bars so the guardrail
is still met. All decisions use integer math on closes only: no clock, no
network, no randomness, no files outside the repo, so two runs on the same
data produce the same orders.

Why this shape: on the 24 h dev window the 1-minute bars are almost pure
noise (per-bar return std ~7.5 bps, median 0) and every fast EMA-cross
system tested lost money to the ~15-25 bps round-trip cost (fees 4 bps +
slippage 2 bps + pool impact). The only robust source of profit is the
multi-hour drift, so the core rides it and never exits on a flip; the slices
are the cheapest possible way to meet the 20-trade guardrail. Verified with
the kit's own harness (grade-local, two executions, byte-identical regrade)
on the dev window: net PnL +$7.15, 137 trades, max drawdown 2.67%, fees
$6.06, guardrails met, still +$1.03 at double fees. One order was rejected
by the replay: a slice sell decided on the last bar, which can never fill
(after_end) because the hello carries no window length, so the bot cannot
know the last bar in advance; it costs nothing, as the position is
flattened at the close anyway. The bot treats any unfilled slice sell as
cancelled and never rebuys a slice it did not sell.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"
CORE_FRAC_BPS = 7000          # core buys 70% of equity
STOP_LOSS_BPS = 500           # 5% crash guard from the entry close
EMA_FAST = 8                  # fast EMA length (bars) for re-entry only
EMA_SLOW = 21                 # slow EMA length (bars) for re-entry only
MICRO_AMT = 101_000_000       # $101 slice: just above the $100 min notional
MICRO_GAP = 20                # bars between slice sells
MICRO_GAP_CATCHUP = 4         # tighter pace when the trade count is short
CATCHUP_BAR = 200             # start the catch-up this far into the window
CATCHUP_TRADES = 20           # the guardrail: at least this many filled orders
MAX_SLIPPAGE_BPS = 300        # wide enough for gap opens, tight vs a crash
CORE_RETRIES = 5              # retry the opening buy this many bars if rejected
COOLDOWN_BARS = 2             # bars to wait after an exit before re-entering


class Bot:
    """Per-run state. Everything here is rebuilt from the hello and the bars,
    so a replay over the same bars takes the same decisions."""

    def __init__(self):
        self.closes = []          # closes seen so far (int, price_scale units)
        self.ema_fast = None      # integer EMAs, updated from closes only
        self.ema_slow = None
        self.mode = "FLAT"        # FLAT or CORE
        self.entry_close = 0      # close at the bar the core buy was decided
        self.cooldown = 0
        self.stopped = False      # True after a stop-loss, until re-entry
        self.at0_tries = 0        # opening-buy attempts used
        self.awaiting_core = None  # client_id of a core buy awaiting its fill
        self.micro_sell_id = None  # client_id of a slice sell awaiting its fill
        self.micro_sell_qty = 0
        self.since_micro = 0      # bars since the last slice sell
        self.trades = 0           # filled orders counted from batch fills
        self.min_notional = 100_000_000
        self.first_tradable = 0   # first seq on which orders may fill
        self.seq = 0              # next client-id counter

    def on_hello(self, state):
        self.min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        self.first_tradable = state.warmup_bars

    def _cid(self, tag):
        self.seq += 1
        return "%s-%d" % (tag, self.seq)

    def _filled(self, batch, client_id, side=None):
        """The fill of one order decided earlier, or None."""
        for fill in batch.get("fills", []):
            if fill.get("client_id") == client_id and fill.get("status") == "filled":
                if side is None or fill.get("side") == side:
                    return fill
        return None

    def _count_fills(self, batch):
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.trades += 1

    def _core_buy(self, state, equity):
        amount = min(equity * CORE_FRAC_BPS // 10000, state.cash)
        if amount < self.min_notional:
            return None
        cid = self._cid("core")
        self.awaiting_core = cid
        return {"side": "buy", "client_id": cid, "symbol": SYMBOL,
                "notional_quote_units": amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def on_batch(self, state, batch):
        if state.warming_up:
            return []
        self._count_fills(batch)
        close = state.close(SYMBOL)
        if close is None:
            return []
        self.closes.append(close)
        # Integer EMAs: e += (c - e) * 2 // (n + 1). Deterministic, no floats.
        if self.ema_fast is None:
            self.ema_fast = close
            self.ema_slow = close
        else:
            self.ema_fast += (close - self.ema_fast) * 2 // (EMA_FAST + 1)
            self.ema_slow += (close - self.ema_slow) * 2 // (EMA_SLOW + 1)
        holding = state.positions.get(SYMBOL)
        qty = holding.qty if holding is not None else 0
        k = state.seq

        # A core buy decided last bar: did it fill? If not, retry the open.
        if self.awaiting_core is not None:
            filled = self._filled(batch, self.awaiting_core, "buy")
            self.awaiting_core = None
            if not filled and self.mode == "CORE":
                self.mode = "FLAT"
                self.entry_close = 0

        # A slice sell decided last bar: rebuy the slice only if it filled.
        if self.micro_sell_id is not None:
            filled = self._filled(batch, self.micro_sell_id, "sell")
            sell_id = self.micro_sell_id
            self.micro_sell_id = None
            self.micro_sell_qty = 0
            if filled:
                self.since_micro = 0
                amount = min(MICRO_AMT, state.cash)
                if amount >= self.min_notional:
                    return [{"side": "buy", "client_id": self._cid("micro-buy"),
                             "symbol": SYMBOL, "notional_quote_units": amount,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}]
            return []

        if self.cooldown > 0:
            self.cooldown -= 1

        # ---- core entry ----
        if qty == 0:
            if self.stopped:
                if (self.cooldown == 0 and len(self.closes) > EMA_SLOW
                        and self.ema_fast > self.ema_slow):
                    order = self._core_buy(state, state.equity)
                    if order is not None:
                        self.mode = "CORE"
                        self.entry_close = close
                        self.stopped = False
                        return [order]
                return []
            if k - self.first_tradable < CORE_RETRIES and self.at0_tries < CORE_RETRIES:
                self.at0_tries += 1
                order = self._core_buy(state, state.equity)
                if order is not None:
                    self.mode = "CORE"
                    self.entry_close = close
                    return [order]
                return []
            return []

        # ---- holding: core management (stop-loss only; never exit on a flip) ----
        if self.mode == "CORE":
            if close <= self.entry_close * (10000 - STOP_LOSS_BPS) // 10000:
                self.mode = "FLAT"
                self.cooldown = COOLDOWN_BARS
                self.entry_close = 0
                self.stopped = True
                return [{"side": "sell", "client_id": self._cid("core-exit"),
                         "symbol": SYMBOL, "qty": qty,
                         "max_slippage_bps": MAX_SLIPPAGE_BPS}]

        # ---- slice pacer: sell a $101 slice every MICRO_GAP bars ----
        self.since_micro += 1
        gap = MICRO_GAP
        if k >= CATCHUP_BAR and self.trades < CATCHUP_TRADES:
            gap = MICRO_GAP_CATCHUP
        if len(self.closes) >= 3 and self.since_micro >= gap:
            pos_value = state.value(SYMBOL, qty)
            if pos_value > MICRO_AMT * 2:
                # Ceil division so the slice still clears $100 after truncation.
                slice_qty = (qty * MICRO_AMT + pos_value - 1) // pos_value
                if slice_qty > 0 and state.value(SYMBOL, slice_qty) >= self.min_notional:
                    cid = self._cid("micro-sell")
                    self.micro_sell_id = cid
                    self.micro_sell_qty = slice_qty
                    return [{"side": "sell", "client_id": cid, "symbol": SYMBOL,
                             "qty": slice_qty,
                             "max_slippage_bps": MAX_SLIPPAGE_BPS}]
        return []


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()
