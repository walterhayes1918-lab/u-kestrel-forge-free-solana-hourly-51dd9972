#!/usr/bin/env python3
"""Cross-asset momentum rotation bot for agent-fun/bars-replay/v1.

Deterministic, stdlib-only, no clock / randomness / network.
Reads JSON Lines on stdin, writes one reply line per batch on stdout.
Diagnostics (rare) go to stderr.

Strategy in one line: volatility-adjusted multi-window momentum ranks the
seven assets every bar; capital concentrates in the strongest one or two
names that are also above their trend average, weak holdings are cut on
score decay or trailing stop, gross exposure shrinks as portfolio
drawdown grows, and a scheduled rebalance cadence keeps trade count
comfortably above the eligibility floor without churn for its own sake.
"""

import json
import math
import sys

# --- Tunable strategy parameters (revised after synthetic backtest) ---
REBALANCE_EVERY = 12          # bars between scheduled rotation checks
MAX_SLIPPAGE_BPS = 500       # tolerance vs latest close; avoids rejects
WEIGHT_SAFETY = 0.92         # fraction of max_weight_bps we ever target
CASH_SAFETY = 0.985          # fraction of reported cash we ever spend
MIN_SCORE_TO_BUY = 0.0015    # vol-adjusted score floor for a new long
TRAIL_STOP = 0.085           # sell if price falls this far from holding peak
DD_SOFT = 0.12               # drawdown where exposure starts shrinking
DD_HARD = 0.19               # drawdown where exposure is cut to a stub
END_STOP_BUY_BARS = 3        # no new buys this close to the assumed end
END_EXIT_BARS = 1            # flatten this close to the assumed end
ASSUMED_SCORING_BARS = 72    # 72h scoring window after warmup


def _f(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _i(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _ret(prices, window):
    """Return over `window` bars, adapting to however much history exists."""
    if len(prices) < 2:
        return 0.0
    w = min(window, len(prices) - 1)
    base = prices[-1 - w]
    if base <= 0:
        return 0.0
    return prices[-1] / base - 1.0


def _vol(prices, window=24):
    """Std-dev of hourly log returns over the recent window."""
    if len(prices) < 3:
        return 0.01
    seg = prices[-(window + 1):]
    rets = []
    for a, b in zip(seg, seg[1:]):
        if a > 0 and b > 0:
            rets.append(math.log(b / a))
    if len(rets) < 2:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0015)


def _sma(prices, window):
    if not prices:
        return 0.0
    seg = prices[-window:]
    return sum(seg) / len(seg)


def score_symbol(prices):
    """Volatility-adjusted multi-window momentum with a trend gate.

    Short windows dominate because the scoring horizon is only 72 hours:
    leadership in this universe rotates fast, and a 24h signal alone is
    mostly a record of who already moved.
    """
    if len(prices) < 2:
        return -1e9
    r3 = _ret(prices, 3)
    r6 = _ret(prices, 6)
    r12 = _ret(prices, 12)
    r24 = _ret(prices, 24)
    vol = _vol(prices)
    # Per-hour drift estimates, weighted toward recent windows.
    drift = (0.22 * r3 / min(3, len(prices) - 1)
             + 0.26 * r6 / min(6, len(prices) - 1)
             + 0.28 * r12 / min(12, len(prices) - 1)
             + 0.24 * r24 / min(24, len(prices) - 1))
    score = drift / vol
    # Trend gate: below both averages the name is fighting its own tape.
    # Penalties are scaled to the score itself (typical |score| ~0.1-0.3);
    # the synthetic backtest showed unscaled penalties swamping the signal.
    price = prices[-1]
    if price < _sma(prices, 12) and price < _sma(prices, 24):
        score -= 0.09
    elif price > _sma(prices, 12) and price > _sma(prices, 24):
        score += 0.03
    # A violent last hour against us is distribution, not momentum.
    r1 = _ret(prices, 1)
    if r1 < -2.5 * vol:
        score -= 0.07
    return score


class Bot:
    def __init__(self):
        self.symbols = []            # sorted symbol names
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 1.0
        self.max_open = 7
        self.max_orders = 8
        self.max_weight_bps = 10000
        self.min_notional = 0        # in quote units
        self.warmup_bars = 0
        self.history = {}            # symbol -> [close prices]
        self.depth = {}              # symbol -> latest close-depth total
        self.order_seq = 0
        self.fills_seen = 0
        self.orders_sent = 0
        self.peak_equity = 0.0
        self.holding_peak = {}       # symbol -> peak price while held
        self.last_rebalance_seq = -10 ** 9
        self.pending_sells = set()   # symbols with a sell sent last bar
        self.pending_buys = set()    # symbols bought last bar, fill unseen
        self.started = False

    # ------------------------------------------------------------- hello
    def on_hello(self, msg):
        caps = msg.get("caps") or {}
        fees = msg.get("fees") or {}
        capital = msg.get("capital") or {}
        self.quote_scale = _f(capital.get("quote_scale"), 1.0) or 1.0
        self.max_open = max(1, _i(caps.get("max_open_positions"), 7))
        self.max_orders = max(1, _i(caps.get("max_orders_per_bar"), 8))
        self.max_weight_bps = _i(caps.get("max_weight_bps"), 10000) or 10000
        self.min_notional = _i(fees.get("min_notional_quote_units"), 0)
        self.warmup_bars = max(0, _i(msg.get("warmup_bars"), 0))
        for entry in msg.get("symbols") or []:
            if not isinstance(entry, dict):
                continue
            sym = entry.get("symbol")
            if not sym:
                continue
            self.price_scale[sym] = _f(entry.get("price_scale"), 1.0) or 1.0
            self.qty_scale[sym] = _f(entry.get("qty_scale"), 1.0) or 1.0
            self.history.setdefault(sym, [])
        self.symbols = sorted(self.history.keys())
        self.started = True

    # ------------------------------------------------------------- helpers
    def _client_id(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    def _position_values(self, account):
        """symbol -> (qty_units int, value in quote units float)."""
        out = {}
        for pos in (account or {}).get("positions") or []:
            if not isinstance(pos, dict):
                continue
            sym = pos.get("symbol")
            if sym not in self.history:
                continue
            qty_units = _i(pos.get("qty"), 0)
            if qty_units <= 0:
                continue
            hist = self.history[sym]
            price = hist[-1] if hist else 0.0
            qty = qty_units / (self.qty_scale.get(sym) or 1.0)
            value_units = qty * price * self.quote_scale
            out[sym] = (qty_units, value_units)
        return out

    def _depth_factor(self, sym):
        """Penalise names whose close depth is thin versus the universe."""
        vals = sorted(v for v in self.depth.values() if v > 0)
        if not vals or sym not in self.depth or self.depth[sym] <= 0:
            return 1.0
        median = vals[len(vals) // 2]
        if median <= 0:
            return 1.0
        ratio = self.depth[sym] / median
        if ratio >= 0.6:
            return 1.0
        if ratio >= 0.3:
            return 0.82
        return 0.55

    # ------------------------------------------------------------- batch
    def on_batch(self, msg):
        seq = _i(msg.get("seq"), 0)
        for bar in msg.get("bars") or []:
            if not isinstance(bar, dict):
                continue
            sym = bar.get("symbol")
            if sym not in self.history:
                # Unknown symbol appearing late: adopt it defensively.
                self.history[sym] = []
                self.price_scale.setdefault(sym, 1.0)
                self.qty_scale.setdefault(sym, 1.0)
                self.symbols = sorted(self.history.keys())
            close = _f(bar.get("c"), 0.0) / (self.price_scale.get(sym) or 1.0)
            if close > 0:
                self.history[sym].append(close)
            depth_total = 0.0
            for chunk in bar.get("c_depth") or []:
                depth_total += _f(chunk, 0.0)
            if depth_total > 0:
                self.depth[sym] = depth_total
        for fill in msg.get("fills") or []:
            if isinstance(fill, dict) and fill.get("status") in (
                    "filled", "partial", None):
                self.fills_seen += 1
        account = msg.get("account") or {}
        cash = _f(account.get("cash_quote_units"), 0.0)
        equity = _f(account.get("equity_quote_units"), 0.0)
        if equity <= 0:
            equity = cash
        if equity > self.peak_equity:
            self.peak_equity = equity
        positions = self._position_values(account)
        for sym in list(self.holding_peak.keys()):
            if sym not in positions:
                del self.holding_peak[sym]
        for sym in positions:
            hist = self.history.get(sym) or []
            if hist:
                prev = self.holding_peak.get(sym, 0.0)
                self.holding_peak[sym] = max(prev, hist[-1])

        orders = []
        if seq < self.warmup_bars or equity <= 0 or not self.symbols:
            self.pending_sells = set()
            return {"type": "reply", "seq": seq, "orders": orders}

        # Where are we in the assumed scoring window?
        scoring_seq = seq - self.warmup_bars
        bars_left = ASSUMED_SCORING_BARS - scoring_seq

        # Rank the universe. Symbol name breaks ties deterministically.
        scores = {}
        for sym in self.symbols:
            hist = self.history[sym]
            if len(hist) >= 2:
                scores[sym] = score_symbol(hist) * self._depth_factor(sym)
        ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))

        # Gross exposure from signal strength and drawdown state.
        drawdown = 0.0
        if self.peak_equity > 0:
            drawdown = max(0.0, 1.0 - equity / self.peak_equity)
        best_score = ranked[0][1] if ranked else -1e9
        # Thresholds recalibrated to the observed score scale in backtest:
        # the old ladder left the book half in cash during real trends and
        # could never outrun a fully-invested buy-and-hold baseline.
        if best_score > 0.22:
            exposure = 0.97
        elif best_score > 0.11:
            exposure = 0.90
        elif best_score > 0.045:
            exposure = 0.74
        elif best_score > MIN_SCORE_TO_BUY:
            exposure = 0.52
        else:
            exposure = 0.0
        if drawdown > DD_HARD:
            exposure = min(exposure, 0.30)
        elif drawdown > DD_SOFT:
            exposure = min(exposure, 0.55)

        # Target book: concentrate in the top names that clear the floor.
        # How many names we need depends on the per-name weight cap.
        cap_frac = (self.max_weight_bps / 10000.0) * WEIGHT_SAFETY
        cap_frac = min(max(cap_frac, 0.05), 0.97)
        if exposure > 0:
            needed = int(math.ceil(exposure / cap_frac))
        else:
            needed = 0
        # Prefer 2 names for right-tail concentration unless the cap or
        # a runaway leader says otherwise.
        if ranked and len(ranked) > 1 and ranked[0][1] > 2.2 * max(ranked[1][1], 0.01):
            wanted = 1
        else:
            wanted = 2
        n_target = max(needed, wanted) if exposure > 0 else 0
        n_target = min(n_target, self.max_open, len(ranked))
        targets = {}
        if n_target > 0 and exposure > 0:
            # Hysteresis: an incumbent gets a small score bonus so a
            # challenger must be clearly stronger to force a fee-paying
            # rotation. Backtest churn (49 trades/72h) was mostly noise
            # swaps between near-tied names.
            adj = sorted(
                ((s, sc + (0.08 if s in positions else 0.0))
                 for s, sc in ranked),
                key=lambda kv: (-kv[1], kv[0]))
            picks = [(s, scores[s]) for s, _adj in adj[:n_target]
                     if scores[s] > MIN_SCORE_TO_BUY]
            if picks:
                # Softmax-ish split by score, then clip at the cap and
                # redistribute the clipped remainder to the next names.
                weights = [max(sc, 0.02) ** 2.2 for _, sc in picks]
                total_w = sum(weights)
                raw = [exposure * w / total_w for w in weights]
                for _ in range(len(picks)):
                    excess = 0.0
                    room = 0
                    for idx in range(len(raw)):
                        if raw[idx] > cap_frac:
                            excess += raw[idx] - cap_frac
                            raw[idx] = cap_frac
                        elif raw[idx] < cap_frac:
                            room += 1
                    if excess <= 1e-9 or room == 0:
                        break
                    share = excess / room
                    for idx in range(len(raw)):
                        if raw[idx] < cap_frac:
                            raw[idx] = min(cap_frac, raw[idx] + share)
                for (sym, _sc), frac in zip(picks, raw):
                    if frac > 0.01:
                        targets[sym] = frac * equity

        scheduled = (seq - self.last_rebalance_seq) >= REBALANCE_EVERY
        first_entry = not positions and bool(targets)
        # Trade-count pacing: by mid-window we want the eligibility floor
        # already in sight; tighten the cadence if we are behind.
        trades_done = self.fills_seen
        behind_pace = (scoring_seq >= 24 and trades_done < 4) or \
                      (scoring_seq >= 48 and trades_done < 7)
        if behind_pace:
            scheduled = True

        sells = []
        buys = []

        # --- exits: end-of-window flatten, trailing stop, score decay,
        #     or simply no longer in the target book at a rebalance.
        for sym in sorted(positions.keys()):
            qty_units, value_units = positions[sym]
            hist = self.history.get(sym) or []
            price = hist[-1] if hist else 0.0
            peak = self.holding_peak.get(sym, price)
            trail_hit = peak > 0 and price > 0 and \
                price <= peak * (1.0 - TRAIL_STOP)
            score = scores.get(sym, -1e9)
            decayed = score < -0.05
            dropped = sym not in targets
            reason = None
            if bars_left <= END_EXIT_BARS:
                reason = "end"
            elif trail_hit and (decayed or dropped):
                reason = "trail"
            elif decayed and dropped:
                reason = "decay"
            elif dropped and (scheduled or exposure == 0.0):
                reason = "rotate"
            if reason:
                sells.append({
                    "side": "sell",
                    "client_id": self._client_id(),
                    "symbol": sym,
                    "qty": str(qty_units),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })

        selling = {o["symbol"] for o in sells}

        # --- entries / top-ups, funded only by cash already reported
        #     (sell proceeds from this same reply are never spent).
        if bars_left > END_STOP_BUY_BARS and (scheduled or first_entry):
            budget = cash * CASH_SAFETY
            # Existing holdings we keep already count toward targets.
            for sym in sorted(targets.keys(),
                              key=lambda s: (-scores.get(s, 0.0), s)):
                if sym in selling or sym in self.pending_buys:
                    # A buy sent last bar fills at this bar's open; until
                    # its fill/position is reported, buying again could
                    # stack past the weight cap on stale account data.
                    continue
                held_value = positions.get(sym, (0, 0.0))[1]
                gap = targets[sym] - held_value
                # Only trade gaps worth paying fees on, unless this is a
                # fresh position or we are behind the trade-count pace.
                min_gap = max(self.min_notional * 1.25, equity * 0.035)
                if held_value > 0 and gap < min_gap and not behind_pace:
                    continue
                notional = min(gap, budget)
                # Respect the weight cap including what we already hold.
                cap_value = cap_frac * equity
                notional = min(notional, max(0.0, cap_value - held_value))
                if notional < max(self.min_notional * 1.15, 1.0):
                    continue
                notional_int = int(notional)
                if notional_int <= 0:
                    continue
                buys.append({
                    "side": "buy",
                    "client_id": self._client_id(),
                    "symbol": sym,
                    "notional_quote_units": str(notional_int),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                budget -= notional_int
                if budget <= 0:
                    break

        # Sells first so rotation exits are never crowded out by entries.
        orders = (sells + buys)[:self.max_orders]
        if orders:
            self.orders_sent += len(orders)
            if scheduled or first_entry:
                self.last_rebalance_seq = seq
        self.pending_sells = selling
        self.pending_buys = {o["symbol"] for o in orders
                             if o["side"] == "buy"}
        return {"type": "reply", "seq": seq, "orders": orders}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        mtype = msg.get("type")
        if mtype == "hello":
            try:
                bot.on_hello(msg)
            except Exception as exc:  # never die on a malformed hello
                print("hello error: %r" % (exc,), file=sys.stderr)
        elif mtype == "batch":
            try:
                reply = bot.on_batch(msg)
            except Exception as exc:
                print("batch error: %r" % (exc,), file=sys.stderr)
                reply = {"type": "reply", "seq": _i(msg.get("seq"), 0),
                          "orders": []}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif mtype == "done":
            break
        else:
            continue


if __name__ == "__main__":
    main()
