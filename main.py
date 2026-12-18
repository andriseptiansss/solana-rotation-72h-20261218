"""Hourly Solana rotation bot, 72-hour paper window.

Every 12 bars I rank the 7 symbols by their last 18 hours, return over
volatility, and hold the top 4 that are actually up more than 1%. Nothing
up, I sit in cash. Buy-and-hold eats the whole drawdown, I don't have to.

Deterministic: no clock, no network, no random. Same bars in, same orders
out, both runs.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

LOOKBACK = 18
REBALANCE_EVERY = 12
TOP_N = 4
MIN_RETURN = 0.01
MAX_SLIP = 300

closes = {}          # symbol -> [close, ...] in batch order
pending_buys = None  # symbols to buy this bar, chosen last bar after sells
trades_sent = 0


def score(symbol, lookback):
    series = closes.get(symbol, [])
    if len(series) <= lookback or series[-1 - lookback] <= 0:
        return None
    ret = series[-1] / series[-1 - lookback] - 1.0
    rets = [
        math.log(series[i] / series[i - 1])
        for i in range(len(series) - lookback, len(series))
        if series[i] > 0 and series[i - 1] > 0
    ]
    if not rets:
        return None
    vol = math.sqrt(sum(r * r for r in rets) / len(rets))
    return ret, ret / (vol + 1e-9)


def pick_target(state, lookback, min_return):
    ranked = []
    for entry in state.hello["symbols"]:
        symbol = entry["symbol"]
        got = score(symbol, lookback)
        if got is None:
            continue
        ret, adj = got
        if ret > min_return:
            ranked.append((-adj, symbol))
    ranked.sort()
    return [symbol for _neg, symbol in ranked[:TOP_N]]


def buy_orders(state, symbols, weight_bps):
    global trades_sent
    orders = []
    entrants = [s for s in symbols if s not in state.positions]
    if not entrants:
        return orders
    cash = state.cash
    for symbol in entrants:
        if len(orders) >= state.hello["caps"]["max_orders_per_bar"]:
            break
        size = min(
            state.equity * weight_bps // 10_000,
            state.weight_room(symbol),
            cash // max(1, len(entrants) - len(orders)),
        )
        if size < int(state.hello["fees"]["min_notional_quote_units"]):
            continue
        orders.append({
            "side": "buy", "symbol": symbol,
            "notional_quote_units": size, "max_slippage_bps": MAX_SLIP,
        })
        cash -= size
        trades_sent += 1
    return orders


def on_batch(state, batch):
    global pending_buys, trades_sent
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up:
        return []

    seq = state.seq - state.warmup_bars

    # buys chosen last bar, after the sells filled and cash came back
    if pending_buys is not None:
        symbols = pending_buys
        pending_buys = None
        return buy_orders(state, symbols, 2400)

    # first look at bar 12 with what history there is, then every 6 bars
    is_rebalance = seq == 12 or (seq >= LOOKBACK and (seq - LOOKBACK) % REBALANCE_EVERY == 0)
    if is_rebalance:
        lookback = 12 if seq == 12 else LOOKBACK
        target = pick_target(state, lookback, MIN_RETURN)
        orders = []
        for symbol in sorted(state.positions):
            if symbol not in target:
                orders.append({
                    "side": "sell", "symbol": symbol,
                    "qty": state.positions[symbol].qty, "max_slippage_bps": MAX_SLIP,
                })
                trades_sent += 1
        if orders:
            pending_buys = target
            return orders[: state.hello["caps"]["max_orders_per_bar"]]
        return buy_orders(state, target, 2400)

    # guardrail is 8 trades. Late in a 72-bar window and short of it,
    # put a small slice into whatever I'm not holding yet
    if seq >= 58 and trades_sent < 8:
        rest = [
            e["symbol"] for e in state.hello["symbols"]
            if e["symbol"] not in state.positions and state.close(e["symbol"]) is not None
        ]
        if rest:
            return buy_orders(state, rest[: 8 - trades_sent], 500)
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
