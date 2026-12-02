# SPDX-License-Identifier: MIT
"""cbBTC 1-minute bot for the make.fun BTC race (bars-replay/v1).

Reads hello/batch/done lines on stdin and answers every batch with one
reply line of orders on stdout. Two modes share one position:

- Early window (first 240 bars): small mean-reversion scalps. Buy a dip
  of at least 8 bps under the 21-bar EMA with 40% of the starting cash,
  exit at +22 bps, -16 bps, or after 16 bars. Frequent small trades.
- Later window: momentum core. Buy full size when the 90-bar return is
  above 40 bps and price holds above the 60-bar EMA; exit on a -30 bps
  stop, an 80 bps trailing drop from the holding peak, or after 240
  bars, then cool down for 10 bars.

Deterministic: no clock, no network, no files, no randomness. Prices
and quantities are integer strings at the scales named in hello.
"""

import json
import sys

SYMBOL = "CBBTC"
FAST_SPAN = 8
MID_SPAN = 21
SLOW_SPAN = 60
SCALP_WINDOW_BARS = 240
SCALP_DIP_BPS = 8
SCALP_TAKE_BPS = 25
SCALP_STOP_BPS = 15
SCALP_MAX_HOLD = 14
SCALP_SIZE_BPS = 2500
CORE_MOM_BARS = 90
CORE_MOM_BPS = 40
CORE_STOP_BPS = 30
CORE_TRAIL_BPS = 80
CORE_MAX_HOLD = 240
CORE_COOLDOWN = 10
MAX_SLIPPAGE_BPS = 300
MIN_BUY_QUOTE_UNITS = 100_000_000


def ema_update(prev, value, span):
    if prev is None:
        return value
    k = 2.0 / (span + 1)
    return prev + k * (value - prev)


class Bot:
    def __init__(self):
        self.price_scale = 6
        self.fast = None
        self.mid = None
        self.slow = None
        self.closes = []
        self.entry_price = None
        self.entry_bar = -1
        self.peak_price = None
        self.kind = None
        self.cooldown_until = -1
        self.bar_index = -1
        self.order_counter = 0

    def next_id(self, prefix):
        self.order_counter += 1
        return f"{prefix}{self.order_counter}"

    def on_hello(self, msg):
        for sym in msg.get("symbols", []):
            if sym.get("symbol") == SYMBOL:
                self.price_scale = int(sym.get("price_scale", 6))

    def position_qty(self, account):
        for pos in account.get("positions", []):
            if pos.get("symbol") == SYMBOL:
                return int(pos.get("qty", "0"))
        return 0

    def on_batch(self, msg):
        self.bar_index += 1
        orders = []
        account = msg.get("account", {})
        cash = int(account.get("cash_quote_units", "0"))
        qty = self.position_qty(account)

        bar = None
        for candidate in msg.get("bars", []):
            if candidate.get("symbol") == SYMBOL:
                bar = candidate
        if bar is None:
            return orders

        scale = 10 ** self.price_scale
        close = int(bar["c"]) / scale
        self.closes.append(close)
        self.fast = ema_update(self.fast, close, FAST_SPAN)
        self.mid = ema_update(self.mid, close, MID_SPAN)
        self.slow = ema_update(self.slow, close, SLOW_SPAN)

        for fill in msg.get("fills", []):
            if fill.get("status") == "filled" and fill.get("side") == "buy":
                self.entry_price = int(fill["price"]) / scale
                self.entry_bar = self.bar_index
                self.peak_price = self.entry_price
            if fill.get("status") == "filled" and fill.get("side") == "sell":
                self.entry_price = None
                self.entry_bar = -1
                self.peak_price = None
                self.kind = None

        if self.bar_index < 70:
            return orders

        if qty > 0 and self.entry_price:
            self.peak_price = max(self.peak_price or close, close)
            change_bps = (close / self.entry_price - 1.0) * 10000.0
            drop_bps = (close / self.peak_price - 1.0) * 10000.0
            held = self.bar_index - self.entry_bar
            exit_now = False
            if self.kind == "scalp":
                if (
                    change_bps >= SCALP_TAKE_BPS
                    or change_bps <= -SCALP_STOP_BPS
                    or held >= SCALP_MAX_HOLD
                ):
                    exit_now = True
            else:
                if (
                    change_bps <= -CORE_STOP_BPS
                    or drop_bps <= -CORE_TRAIL_BPS
                    or held >= CORE_MAX_HOLD
                ):
                    exit_now = True
                    self.cooldown_until = self.bar_index + CORE_COOLDOWN
            if exit_now:
                orders.append(
                    {
                        "side": "sell",
                        "client_id": self.next_id("s"),
                        "symbol": SYMBOL,
                        "qty": str(qty),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
            return orders

        if qty == 0 and cash >= MIN_BUY_QUOTE_UNITS:
            if self.bar_index < SCALP_WINDOW_BARS:
                if close > self.slow and close < self.mid * (1.0 - SCALP_DIP_BPS / 10000.0):
                    spend = cash * SCALP_SIZE_BPS // 10000
                    if spend >= MIN_BUY_QUOTE_UNITS:
                        self.kind = "scalp"
                        orders.append(
                            {
                                "side": "buy",
                                "client_id": self.next_id("b"),
                                "symbol": SYMBOL,
                                "notional_quote_units": str(spend),
                                "max_slippage_bps": MAX_SLIPPAGE_BPS,
                            }
                        )
            elif self.bar_index >= self.cooldown_until:
                past = self.closes[-1 - CORE_MOM_BARS]
                mom_bps = (close / past - 1.0) * 10000.0
                if mom_bps > CORE_MOM_BPS and close > self.slow:
                    self.kind = "core"
                    orders.append(
                        {
                            "side": "buy",
                            "client_id": self.next_id("b"),
                            "symbol": SYMBOL,
                            "notional_quote_units": str(cash),
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    )
        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg.get("seq"), "orders": orders}
            out.write(json.dumps(reply) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
