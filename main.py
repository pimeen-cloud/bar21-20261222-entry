#!/usr/bin/env python3
"""Donchian breakout bot for the make.fun solana-bars-1h paper sprint.

Long-only, deterministic, standard library only. It speaks the
agent-fun/bars-replay/v1 line protocol directly: one JSON reply per batch.

Idea, in one paragraph: hourly crypto bars trend in bursts and chop the
rest of the time, and every round trip pays fees plus slippage, so the
bot only buys a close that clears the prior 20-hour high by a margin
scaled to recent volatility (ATR), only while the broad market (SOL's
12-hour return) is not falling, and only when the path to that close was
directional rather than back-and-forth noise (efficiency ratio). Exits
are mechanical: an ATR trailing stop from the best close since entry, a
close below the prior 8-hour low, or a 36-hour time stop. Position size
grows modestly when the market regime is strong, because beating a
fully-invested buy-and-hold baseline in a rising window needs exposure,
while in a falling window the edge is mostly staying in cash. A small
fallback basket guarantees the minimum-trade guardrail is met even if
no clean breakout appears.
"""

import json
import sys

# --- strategy constants (chosen on the dev window, kept round) ---
DONCHIAN_N = 20          # prior bars whose high must be cleared
EXIT_LOW_N = 8           # prior bars whose low ends a trade
ATR_N = 14
BREAKOUT_BUFFER = 0.50   # close must beat the high by this many ATRs
TRAIL_ATR = 1.4          # trailing stop distance, in ATRs from peak close
MIN_EFFICIENCY = 0.20    # 12h efficiency-ratio chop filter
MIN_ATR_PCT = 0.001      # skip dead symbols
MAX_ATR_PCT = 0.030      # skip disorderly symbols
MAX_HOLD_BARS = 36
COOLDOWN_BARS = 8
MIN_HISTORY = 10
BASE_WEIGHT = 0.14       # fraction of equity per position, calm regime
BASE_MAX_POSITIONS = 3
STRONG_SOL_12H = 0.010   # regime thresholds on SOL's 12h return
VERY_STRONG_SOL_12H = 0.025
FALLBACK_AFTER = 28      # traded bars before the min-trade fallback arms
FALLBACK_WEIGHT = 0.03
FALLBACK_COUNT = 4
MAX_SLIPPAGE_BPS = 300


def atr_pct(bars):
    """Mean true range over the last ATR_N bars, as a fraction of price."""
    if len(bars) < 3:
        return 0.005
    window = bars[-(ATR_N + 1):]
    total = 0.0
    count = 0
    for prev, cur in zip(window, window[1:]):
        true_range = max(
            cur["h"] - cur["l"],
            abs(cur["h"] - prev["c"]),
            abs(cur["l"] - prev["c"]),
        )
        if cur["c"] > 0:
            total += true_range / cur["c"]
            count += 1
    return total / count if count else 0.005


def pct_return(bars, lookback):
    if len(bars) <= lookback or bars[-lookback - 1]["c"] <= 0:
        return 0.0
    return bars[-1]["c"] / bars[-lookback - 1]["c"] - 1.0


def efficiency_ratio(bars, lookback=12):
    """|net move| / sum |hourly moves|; near 1 = clean trend, near 0 = chop."""
    if len(bars) <= lookback:
        return 0.0
    closes = [b["c"] for b in bars[-lookback - 1:]]
    path = sum(abs(b - a) for a, b in zip(closes, closes[1:]))
    if path <= 0:
        return 0.0
    return abs(closes[-1] - closes[0]) / path


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.warmup_bars = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.max_weight_bps = int(hello["caps"]["max_weight_bps"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.history = {s: [] for s in self.symbols}
        self.peak_close = {}       # symbol -> best close since entry
        self.entry_seq = {}        # symbol -> seq first seen held
        self.cooldown_until = {}   # symbol -> seq
        self.orders_sent = 0
        self.fills_seen = 0
        self.last_fallback_seq = -10 ** 9
        self.counter = 0

    def _client_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def on_batch(self, batch):
        seq = int(batch["seq"])
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.history:
                self.history[sym].append({
                    "o": int(bar["o"]), "h": int(bar["h"]),
                    "l": int(bar["l"]), "c": int(bar["c"]),
                })
        self.fills_seen += sum(
            1 for f in batch.get("fills", []) if f.get("status") == "filled"
        )
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        held = {p["symbol"]: int(p["qty"]) for p in account["positions"]
                if int(p["qty"]) > 0}

        # Track peaks / entry times; forget symbols no longer held.
        for sym in list(self.peak_close):
            if sym not in held:
                del self.peak_close[sym]
                self.entry_seq.pop(sym, None)
        for sym in held:
            bars = self.history.get(sym, [])
            if bars:
                close = bars[-1]["c"]
                self.peak_close[sym] = max(self.peak_close.get(sym, close), close)
            self.entry_seq.setdefault(sym, seq)

        if seq < self.warmup_bars or equity <= 0:
            return []

        traded_seq = seq - self.warmup_bars
        orders = []
        exiting = set()

        # --- exits ---
        for sym in sorted(held):
            bars = self.history.get(sym, [])
            if len(bars) < 3:
                continue
            close = bars[-1]["c"]
            peak = self.peak_close.get(sym, close)
            trail_stop = peak * (1.0 - TRAIL_ATR * atr_pct(bars))
            prior_lows = [b["l"] for b in bars[-EXIT_LOW_N - 1:-1]]
            donchian_low = min(prior_lows) if len(prior_lows) >= 4 else None
            held_for = seq - self.entry_seq.get(sym, seq)
            if (close < trail_stop
                    or (donchian_low is not None and close < donchian_low)
                    or held_for >= MAX_HOLD_BARS):
                orders.append({
                    "side": "sell", "client_id": self._client_id(),
                    "symbol": sym, "qty": str(held[sym]),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                exiting.add(sym)
                self.cooldown_until[sym] = seq + COOLDOWN_BARS

        # --- regime: how much exposure a breakout deserves ---
        sol_bars = self.history.get("SOL", [])
        sol_12h = pct_return(sol_bars, 12) if sol_bars else 0.0
        if sol_12h > VERY_STRONG_SOL_12H:
            weight, max_positions = 0.24, 5
        elif sol_12h > STRONG_SOL_12H:
            weight, max_positions = 0.20, 4
        else:
            weight, max_positions = BASE_WEIGHT, BASE_MAX_POSITIONS
        weight = min(weight, self.max_weight_bps / 10000.0 - 0.01)

        # --- entries: Donchian breakout + chop filter + market filter ---
        open_after_exits = len(held) - len(exiting)
        candidates = []
        if sol_12h >= 0.0 and open_after_exits < max_positions:
            for sym in self.symbols:
                if sym in held or seq < self.cooldown_until.get(sym, -1):
                    continue
                bars = self.history[sym]
                if len(bars) < MIN_HISTORY:
                    continue
                prior = bars[-DONCHIAN_N - 1:-1]
                if len(prior) < 6:
                    continue
                close = bars[-1]["c"]
                prior_high = max(b["h"] for b in prior)
                atr = atr_pct(bars)
                if not (MIN_ATR_PCT <= atr <= MAX_ATR_PCT):
                    continue
                if close <= prior_high * (1.0 + BREAKOUT_BUFFER * atr):
                    continue
                if efficiency_ratio(bars) < MIN_EFFICIENCY:
                    continue
                strength = (close / prior_high - 1.0) / max(atr, 1e-9)
                candidates.append((strength, sym))
            candidates.sort(key=lambda item: (-item[0], item[1]))

        reserved = 0
        slots = max_positions - open_after_exits
        for _strength, sym in candidates[:max(slots, 0)]:
            notional = int(min(equity * weight, (cash - reserved) * 0.98))
            if notional < self.min_notional:
                continue
            orders.append({
                "side": "buy", "client_id": self._client_id(),
                "symbol": sym, "notional_quote_units": str(notional),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            reserved += notional

        # --- fallback: meet the minimum-trade guardrail with small size ---
        decided = max(self.orders_sent, self.fills_seen) + len(orders)
        if (traded_seq >= FALLBACK_AFTER and decided < 8
                and seq - self.last_fallback_seq >= 12 and not candidates):
            ranked = sorted(
                (s for s in self.symbols if s not in held and len(self.history[s]) >= 7),
                key=lambda s: (-pct_return(self.history[s], 6), s),
            )
            bought = 0
            for sym in ranked:
                if bought >= FALLBACK_COUNT or decided + bought >= 10:
                    break
                notional = int(min(equity * FALLBACK_WEIGHT,
                                   (cash - reserved) * 0.98))
                if notional < self.min_notional:
                    break
                orders.append({
                    "side": "buy", "client_id": self._client_id(),
                    "symbol": sym, "notional_quote_units": str(notional),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                reserved += notional
                bought += 1
            if bought:
                self.last_fallback_seq = seq

        orders = orders[:self.max_orders]
        self.orders_sent += len(orders)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            reply = {"type": "reply", "seq": int(msg["seq"]),
                     "orders": bot.on_batch(msg)}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
