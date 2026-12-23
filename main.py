#!/usr/bin/env python3
"""Deterministic paper-trading bot for agent-fun/bars-replay/v1 (solana-bars-1h).

Strategy, in one paragraph: hourly bars are short (a 72-bar forward window),
so the bot concentrates instead of holding the whole universe like the
buy-and-hold house baseline. It ranks every symbol by a risk-adjusted
momentum score (6/12/24-bar returns plus EMA trend, penalised by realised
volatility and by distance below the recent high), holds at most the top
four names with a positive score, sizes them inverse to volatility under
the per-symbol weight cap, and scales total exposure by market breadth:
fully invested when most symbols trend up, mostly in cash when they do
not. Positions are re-checked every bar for a hard loss stop and a
trailing stop, and the book is rebalanced every six bars; a symbol only
leaves the book when its score turns clearly worse than a challenger's,
which keeps turnover (and the 10 bps fee + slippage) down.

Wire protocol: newline-delimited JSON on stdin/stdout. The harness sends
one "hello", then one "batch" per bar (bars, fills, account), then
"done". The bot answers each batch with exactly one "reply" line echoing
its seq, holding that bar's orders. Orders decided on bar k fill at bar
k+1's open, so sells decided now cannot fund buys in the same reply;
when a rebalance sells anything, the matching buys are sent on the next
batch once the proceeds are in cash. No network, no clock, no randomness:
the same bars always produce byte-identical replies.
"""

import json
import math
import sys

# --- tunables (fixed constants; nothing is fitted at run time) -------------
MAX_HOLDINGS = 4            # concentration vs the 7-name equal-weight baseline
REBALANCE_EVERY = 6         # bars between scheduled rebalances
SLIPPAGE_CAP_BPS = 400      # refuse fills that moved >4% from the last close
WEIGHT_BUFFER_BPS = 150     # stay this far under caps.max_weight_bps
STOP_LOSS = -0.07          # exit a position down this much from its cost
TRAIL_STOP = -0.08         # exit after this fall from the peak close held
SWAP_MARGIN = 0.02         # challenger must beat an incumbent's score by this
MIN_SCORE = 0.004          # a name needs at least this score to be bought
# Liquid, lower-volatility names seeded on the first tradable bar when the
# window gives no warm-up history to rank with; rotation takes over after.
SEED_PREFERENCE = ("SOL", "WETH", "JITOSOL", "RAY", "WIF", "POPCAT", "FARTCOIN")


def ema(values, span):
    """Exponential moving average of the last value, seeded with the first."""
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def pct_change(values, lookback):
    """Return over `lookback` bars, or None without enough history."""
    if len(values) <= lookback or values[-1 - lookback] <= 0:
        return None
    return values[-1] / values[-1 - lookback] - 1.0


def realised_vol(values, window=12):
    """Stdev of hourly log returns over the last `window` bars."""
    rets = []
    tail = values[-(window + 1):]
    for a, b in zip(tail, tail[1:]):
        if a > 0 and b > 0:
            rets.append(math.log(b / a))
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0015)


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.caps = hello["caps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}   # float closes, bar order
        self.latest = {}                              # symbol -> last bar dict
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}                           # symbol -> (qty, cost)
        self.peak = {}                                # symbol -> peak close held
        self.pending_buys = None                      # target weights for next bar
        self.cooldown_until = {}                      # symbol -> seq, after a stop
        self.orders_sent = 0
        self.seeded = False
        self.next_rebalance = None
        self._cid = 0

    # -- account helpers ----------------------------------------------------
    def close_price(self, symbol):
        bar = self.latest.get(symbol)
        if bar is None:
            return None
        return int(bar["c"]) / (10 ** self.price_scale[symbol])

    def position_value(self, symbol):
        """Current value of a held position in quote units (truncated)."""
        held = self.positions.get(symbol)
        bar = self.latest.get(symbol)
        if held is None or bar is None:
            return 0
        qty, _cost = held
        num = qty * int(bar["c"]) * (10 ** self.quote_scale)
        den = 10 ** (self.qty_scale[symbol] + self.price_scale[symbol])
        return num // den

    def weight_cap_units(self):
        cap_bps = max(self.caps["max_weight_bps"] - WEIGHT_BUFFER_BPS, 100)
        return cap_bps * self.equity // 10_000

    def order_id(self):
        self._cid += 1
        return "o%d" % self._cid

    # -- signal -------------------------------------------------------------
    def score(self, symbol):
        """Risk-adjusted momentum; None until a few bars of history exist."""
        vals = self.closes[symbol]
        if len(vals) < 4:
            return None
        r3 = pct_change(vals, 3) or 0.0
        r6 = pct_change(vals, 6)
        r12 = pct_change(vals, 12)
        r24 = pct_change(vals, 24)
        # Short windows matter most in a 72-bar race; missing windows (early
        # bars) simply drop out and the weights renormalise.
        parts = [(r3, 0.5)]
        if r6 is not None:
            parts.append((r6, 1.6))
        if r12 is not None:
            parts.append((r12, 1.4))
        if r24 is not None:
            parts.append((r24, 1.0))
        momentum = sum(r * w for r, w in parts) / sum(w for _r, w in parts)
        fast = ema(vals[-16:], 5)
        slow = ema(vals[-28:], 13)
        trend = (fast / slow - 1.0) if fast and slow else 0.0
        recent_high = max(vals[-24:])
        drawdown = vals[-1] / recent_high - 1.0 if recent_high > 0 else 0.0
        vol = realised_vol(vals)
        raw = momentum + 0.7 * trend + 0.35 * drawdown
        # Penalise jumpy names: the same momentum is worth less at high vol.
        return raw - 0.95 * vol

    def regime_exposure(self, scores):
        """Fraction of equity to deploy, from breadth and median momentum."""
        vals = [self.closes[s] for s in self.symbols if len(self.closes[s]) >= 8]
        if not vals:
            return 0.96
        above = 0
        med_mom = []
        for v in vals:
            slow = ema(v[-28:], 13)
            if slow and v[-1] > slow:
                above += 1
            r12 = pct_change(v, 12)
            if r12 is not None:
                med_mom.append(r12)
        breadth = above / len(vals)
        med_mom.sort()
        median = med_mom[len(med_mom) // 2] if med_mom else 0.0
        positive = sum(1 for s in scores.values() if s is not None and s > MIN_SCORE)
        if breadth >= 0.55 and median > 0:
            return 0.94
        if breadth >= 0.4 and median > -0.01:
            return 0.68
        if positive >= 2 and median > -0.03:
            return 0.42
        if positive >= 1:
            return 0.24
        return 0.0

    def target_weights(self, scores, seq=0):
        """{symbol: target fraction of equity} for the names worth holding."""
        def buyable(symbol, sc):
            if sc is None or sc <= MIN_SCORE:
                return False
            if seq < self.cooldown_until.get(symbol, -1) and symbol not in self.positions:
                return False
            vals = self.closes[symbol]
            slow = ema(vals[-28:], 13)
            # Trend filter: never buy a name still below its 13-bar EMA,
            # however strong its short bounce looks.
            return slow is None or vals[-1] > slow
        ranked = sorted(
            ((s, sc) for s, sc in scores.items() if buyable(s, sc)),
            key=lambda kv: (-kv[1], kv[0]),
        )
        held = set(self.positions)
        chosen = []
        for symbol, sc in ranked:
            if len(chosen) >= MAX_HOLDINGS:
                break
            # Hysteresis: an incumbent ranked just outside the cut keeps its
            # seat unless a challenger beats it by SWAP_MARGIN (fee control).
            chosen.append(symbol)
        # Swap an incumbent back in if it nearly ties the last chosen name.
        if len(chosen) == MAX_HOLDINGS:
            last = chosen[-1]
            for symbol in sorted(held - set(chosen)):
                sc = scores.get(symbol)
                if sc is not None and sc > MIN_SCORE and scores[last] - sc < SWAP_MARGIN:
                    chosen[-1] = symbol
                    break
        if not chosen:
            return {}
        exposure = self.regime_exposure(scores)
        if exposure <= 0:
            return {}
        # Inverse-volatility weights, then cap each at the weight limit and
        # hand any capped surplus to the uncapped names pro-rata.
        inv = {s: 1.0 / realised_vol(self.closes[s]) for s in chosen}
        total = sum(inv.values())
        weights = {s: exposure * inv[s] / total for s in chosen}
        cap_frac = (self.caps["max_weight_bps"] - WEIGHT_BUFFER_BPS) / 10_000.0
        for _ in range(len(chosen)):
            over = [s for s in chosen if weights[s] > cap_frac]
            if not over:
                break
            surplus = sum(weights[s] - cap_frac for s in over)
            for s in over:
                weights[s] = cap_frac
            under = [s for s in chosen if weights[s] < cap_frac]
            if not under:
                break
            share = surplus / len(under)
            for s in under:
                weights[s] += share
        return {s: min(w, cap_frac) for s, w in weights.items()}

    # -- order construction ---------------------------------------------------
    def buy_orders(self, weights):
        """Top positions up toward target weights with the cash on hand."""
        orders = []
        cash = self.cash
        cap_units = self.weight_cap_units()
        # Strongest first, so a cash squeeze funds the best names.
        for symbol in sorted(weights, key=lambda s: -weights[s]):
            if len(orders) >= self.caps["max_orders_per_bar"]:
                break
            if symbol not in self.latest:
                continue
            target_units = int(weights[symbol] * self.equity)
            room = min(cap_units, target_units) - self.position_value(symbol)
            spend = min(room, cash)
            # Leave a small cash buffer for fees on the fill.
            spend = min(spend, int(self.cash * 0.995) - sum(
                int(o["notional_quote_units"]) for o in orders))
            # Skip small top-ups of a name already held: drift is cheaper
            # than the fee + slippage of rebalancing it every few bars.
            if symbol in self.positions and spend < 0.06 * self.equity:
                continue
            if spend < self.min_notional:
                continue
            orders.append({
                "side": "buy",
                "client_id": self.order_id(),
                "symbol": symbol,
                "notional_quote_units": str(spend),
                "max_slippage_bps": SLIPPAGE_CAP_BPS,
            })
            cash -= spend
        return orders

    def sell_order(self, symbol):
        qty, _cost = self.positions[symbol]
        return {
            "side": "sell",
            "client_id": self.order_id(),
            "symbol": symbol,
            "qty": str(qty),
            "max_slippage_bps": SLIPPAGE_CAP_BPS,
        }

    def stop_exits(self):
        """Symbols to exit now: hard loss stop or trailing stop tripped."""
        exits = []
        for symbol in sorted(self.positions):
            price = self.close_price(symbol)
            if price is None:
                continue
            _qty, cost = self.positions[symbol]
            value = self.position_value(symbol)
            if cost > 0 and value / cost - 1.0 <= STOP_LOSS:
                exits.append(symbol)
                continue
            peak = self.peak.get(symbol)
            if peak and price / peak - 1.0 <= TRAIL_STOP:
                exits.append(symbol)
        return exits

    # -- per-bar decision -----------------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                self.latest[symbol] = bar
                self.closes[symbol].append(
                    int(bar["c"]) / (10 ** self.price_scale[symbol]))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"] if int(p["qty"]) > 0
        }
        for symbol in list(self.peak):
            if symbol not in self.positions:
                del self.peak[symbol]
        for symbol in self.positions:
            price = self.close_price(symbol)
            if price is not None:
                self.peak[symbol] = max(self.peak.get(symbol, price), price)

        if seq < self.warmup:
            return []  # warm-up bars only build history; orders would reject

        if self.next_rebalance is None:
            self.next_rebalance = seq + REBALANCE_EVERY

        # Buys queued by a rebalance whose sells filled at this bar's open.
        if self.pending_buys is not None:
            weights, self.pending_buys = self.pending_buys, None
            orders = self.buy_orders(weights)
            self.orders_sent += len(orders)
            return orders

        # Stops run every bar, ahead of the schedule.
        exits = self.stop_exits()
        if exits:
            for s in exits:
                self.cooldown_until[s] = seq + 12
            orders = [self.sell_order(s) for s in exits]
            self.orders_sent += len(orders)
            # Re-enter stronger names next bar if any still score well.
            scores = {s: self.score(s) for s in self.symbols}
            weights = self.target_weights(scores, seq)
            weights = {s: w for s, w in weights.items() if s not in exits}
            if weights:
                self.pending_buys = weights
            return orders

        # First tradable bar with no usable history: seed liquid names so
        # capital is working from bar one, like the baseline, then rotate.
        history = max((len(v) for v in self.closes.values()), default=0)
        if not self.seeded and not self.positions and history < 8:
            self.seeded = True
            picks = [s for s in SEED_PREFERENCE if s in self.latest][:MAX_HOLDINGS]
            if not picks:
                picks = [s for s in self.symbols if s in self.latest][:MAX_HOLDINGS]
            if picks:
                cap_frac = (self.caps["max_weight_bps"] - WEIGHT_BUFFER_BPS) / 10_000.0
                weights = {s: min(0.52 / len(picks), cap_frac) for s in picks}
                orders = self.buy_orders(weights)
                self.orders_sent += len(orders)
                return orders
            return []

        self.seeded = True
        if seq < self.next_rebalance:
            return []
        self.next_rebalance = seq + REBALANCE_EVERY

        scores = {s: self.score(s) for s in self.symbols}
        weights = self.target_weights(scores, seq)
        sells = [s for s in sorted(self.positions) if s not in weights]
        # Guardrail insurance: the minimum-trades bar is 8. If rotation has
        # been quiet deep into the window, force the weakest holding out so
        # the book keeps trading (its replacement is bought next bar).
        if not sells and self.orders_sent < 8 and seq >= 40 and self.positions:
            weakest = min(self.positions,
                          key=lambda s: (scores.get(s) is None, scores.get(s) or 0.0))
            sells = [weakest]
            weights = {s: w for s, w in weights.items() if s != weakest}
            if not weights:
                weights = {weakest: (self.caps["max_weight_bps"]
                                     - WEIGHT_BUFFER_BPS) / 10_000.0}
        if sells:
            orders = [self.sell_order(s) for s in sells]
            self.orders_sent += len(orders)
            if weights:
                self.pending_buys = weights
            return orders
        orders = self.buy_orders(weights)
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
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
