"""Tokenized-stocks 24h race bot (agent-fun/bars-replay/v1, Python stdlib only).

Strategy: slow-trend tranche rider over the four xStocks (NVDAX, QQQX, SPYX,
TSLAX). It accumulates into sustained up-trends in tranches, adds faster when a
ride accelerates, takes partial profits on two rungs, and exits on a trailing
stop (tighter after 21:00 UTC, when the US regular session is over and the
pools thin out) or when the fast EMA falls under the slow one. After an exit
it only re-enters above the peak of the ride it just left, and only after a
20-bar cool-off since that exit, which keeps it out of post-peak chop. Entries need a minimum trend efficiency (net 60-bar move
over the 60-bar path length) so sideways noise rarely starts a ride. A small
trade-count filler near the end of the window guarantees the race's 20-trade
bar even on a quiet day, trading only its own flagged position; from bar 900
the core buys reserve the filler's stake in cash while the trade count is
still short of its target, so a fully invested core can never starve it.

Everything is causal and deterministic: indicators read closes up to the
current bar, fills are decided for the next open, no clock, no network, no
files, no randomness. EMAs are float64 seeded with the mean of their first
span of closes (the same convention the kit baselines use).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

FAST = 16
SLOW = 48
SLOPE_BARS = 30
RET_BARS = 25
ER_BARS = 60
ER_MIN = 0.25
BOOST_RET = 0.0025
TRANCHE_BPS = 950          # 9.5% of equity per tranche
BOOST_BPS = 1500            # 15% of equity per boost tranche
MIN_BUY = 25_000_000        # $25 in quote units
ADD_STEP = 0.003            # add a tranche per +0.3% above average cost
ADD_WAIT = 15               # ...or after 15 bars while still trending up
BOOST_WAIT = 5
RUNGS = (1015, 1030)        # sell a third at +1.5%, another third at +3.0% over cost (per mille)
TRAIL_BPS = 110             # 1.10% trailing stop from the ride's peak close
TRAIL_AH_BPS = 46           # 0.46% after 21:00 UTC
EXIT_BAND = 0.998           # exit when EMA16 < EMA48 * 0.998
EXIT_COOLDOWN = 20          # bars a symbol must cool off after an exit before re-entry
BUY_SLIP_BPS = 1000
SELL_SLIP_BPS = 10000
NO_BUY_SEQ = 1400           # stop opening risk in the last 40 bars
FILLER_START = 1050
FILLER_END = 1360
FILLER_TARGET = 22
FILLER_NOTIONAL = 45_000_000
FILLER_HOLD = 35


class Sym:
    __slots__ = ("closes", "ef", "es", "es_hist", "peak", "exit_peak", "lvl",
                 "last_buy_seq", "rung", "last_exit_seq")

    def __init__(self):
        self.closes = []
        self.ef = None
        self.es = None
        self.es_hist = []
        self.peak = 0
        self.exit_peak = 0
        self.lvl = 0
        self.last_buy_seq = -10 ** 9
        self.rung = 0
        self.last_exit_seq = -10 ** 9

    def add_bar(self, close):
        self.closes.append(close)
        n = len(self.closes)
        if n == FAST:
            self.ef = sum(self.closes) / FAST
        elif n > FAST:
            a = 2.0 / (FAST + 1)
            self.ef = a * close + (1.0 - a) * self.ef
        if n == SLOW:
            self.es = sum(self.closes) / SLOW
        elif n > SLOW:
            a = 2.0 / (SLOW + 1)
            self.es = a * close + (1.0 - a) * self.es
        self.es_hist.append(self.es)

    def slope(self):
        if len(self.es_hist) <= SLOPE_BARS:
            return None
        old = self.es_hist[-1 - SLOPE_BARS]
        if old is None or self.es is None:
            return None
        return self.es / old - 1.0

    def ret(self, bars):
        if len(self.closes) <= bars:
            return None
        return self.closes[-1] / self.closes[-1 - bars] - 1.0

    def efficiency(self):
        if len(self.closes) <= ER_BARS:
            return None
        path = 0
        for i in range(len(self.closes) - ER_BARS, len(self.closes)):
            path += abs(self.closes[i] - self.closes[i - 1])
        if path == 0:
            return 0.0
        return abs(self.closes[-1] - self.closes[-1 - ER_BARS]) / path


class Bot:
    def __init__(self):
        self.syms = {}
        self.order = []
        self.fills = 0
        self.filler_sym = None
        self.filler_seq = -10 ** 9
        self.filler_peak = 0

    def on_hello(self, state):
        for s in state.hello["symbols"]:
            self.syms[s["symbol"]] = Sym()
            self.order.append(s["symbol"])

    def avg_price(self, state, symbol):
        """Average cost per price unit of the held position, as a float."""
        h = state.positions.get(symbol)
        if h is None or h.qty == 0:
            return None
        s = state.symbols[symbol]
        scale = 10 ** (s["qty_scale"] + s["price_scale"] - state.hello["capital"]["quote_scale"])
        return h.cost * scale / h.qty

    def on_batch(self, state, batch):
        seq = batch["seq"]
        for f in batch["fills"]:
            if f.get("status") == "filled" and not str(f.get("client_id", "")).startswith("_flatten"):
                self.fills += 1
        present = []
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.syms:
                self.syms[sym].add_bar(int(bar["c"]))
                present.append(sym)
        if state.warming_up or seq >= NO_BUY_SEQ and not state.positions:
            return []
        tmin = (batch["t"] // 60000) % 1440
        trail_bps = TRAIL_AH_BPS if tmin >= 1260 else TRAIL_BPS
        orders = []
        sold = set()

        # Filler position exit (its own flagged position only).
        if self.filler_sym is not None and self.filler_sym in present:
            fs = self.filler_sym
            h = state.positions.get(fs)
            if h is None:
                self.filler_sym = None
            else:
                c = self.syms[fs].closes[-1]
                self.filler_peak = max(self.filler_peak, c)
                gain = state.value(fs, h.qty) * 1000 > h.cost * 1006
                stop = c * 10000 < self.filler_peak * (10000 - 80)
                if gain or stop or seq - self.filler_seq >= FILLER_HOLD:
                    orders.append({"side": "sell", "symbol": fs, "qty": h.qty,
                                   "max_slippage_bps": SELL_SLIP_BPS})
                    sold.add(fs)
                    self.filler_sym = None

        # Core exits and profit rungs.
        for sym in present:
            if sym == self.filler_sym or sym in sold:
                continue
            st = self.syms[sym]
            h = state.positions.get(sym)
            if h is None:
                continue
            c = st.closes[-1]
            if c > st.peak:
                st.peak = c
            value = state.value(sym, h.qty)
            if st.rung < len(RUNGS) and value * 1000 > h.cost * RUNGS[st.rung]:
                q = h.qty // 3
                if q > 0:
                    orders.append({"side": "sell", "symbol": sym, "qty": q,
                                   "max_slippage_bps": SELL_SLIP_BPS})
                    st.rung += 1
                    continue
            band_exit = st.ef is not None and st.es is not None and st.ef < st.es * EXIT_BAND
            trail_exit = st.peak > 0 and c * 10000 < st.peak * (10000 - trail_bps)
            if band_exit or trail_exit:
                orders.append({"side": "sell", "symbol": sym, "qty": h.qty,
                               "max_slippage_bps": SELL_SLIP_BPS})
                sold.add(sym)
                st.exit_peak = st.peak
                st.last_exit_seq = seq
                st.peak = 0
                st.lvl = 0
                st.rung = 0

        # Core buys, strongest slow-EMA slope first.
        if seq < NO_BUY_SEQ:
            cands = []
            for sym in present:
                if sym == self.filler_sym or sym in sold:
                    continue
                st = self.syms[sym]
                if st.ef is None or st.es is None:
                    continue
                slope = st.slope()
                ret30 = st.ret(RET_BARS)
                er = st.efficiency()
                if slope is None or ret30 is None or er is None or er < ER_MIN:
                    continue
                c = st.closes[-1]
                if state.weight_room(sym) <= 10_000_000:
                    continue
                trend_ok = st.ef > st.es and c > st.es
                boost = ret30 > BOOST_RET and st.ef > st.es
                held = sym in state.positions
                if not held:
                    if seq - st.last_exit_seq < EXIT_COOLDOWN:
                        continue
                    if st.exit_peak > 0 and c <= st.exit_peak:
                        continue
                    if trend_ok or boost:
                        cands.append((-slope, sym, BOOST_BPS if boost else TRANCHE_BPS))
                else:
                    avg = self.avg_price(state, sym)
                    add = False
                    if avg is not None and c >= avg * (1.0 + ADD_STEP * st.lvl):
                        add = True
                    if seq - st.last_buy_seq >= ADD_WAIT and trend_ok and avg is not None and c > avg:
                        add = True
                    if boost and seq - st.last_buy_seq >= BOOST_WAIT:
                        add = True
                    if add and (trend_ok or boost):
                        cands.append((-slope, sym, BOOST_BPS if boost else TRANCHE_BPS))
            cands.sort()
            # From bar 900, while the trade count is short of the filler
            # target, core buys may not spend the filler's stake: a fully
            # pyramided core must never leave the filler without cash.
            reserve = (FILLER_NOTIONAL + 5_000_000) if (self.fills < FILLER_TARGET and seq >= 900) else 0
            cash_left = state.cash - reserve
            if cash_left < 0:
                cash_left = 0
            core_spent = 0
            for _neg_slope, sym, bps in cands:
                st = self.syms[sym]
                amt = state.equity * bps // 10000
                room = state.weight_room(sym)
                if amt > room:
                    amt = room
                if amt > cash_left:
                    amt = cash_left
                if amt < MIN_BUY:
                    continue
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": amt,
                               "max_slippage_bps": BUY_SLIP_BPS})
                cash_left -= amt
                core_spent += amt
                st.last_buy_seq = seq
                st.lvl += 1
                if sym not in state.positions:
                    st.peak = st.closes[-1]
                    st.rung = 0

            # Trade-count filler: only its own position, only late and short.
            # It buys only with cash truly left after this reply's core buys;
            # if the core already spent the cash in earlier bars, it first
            # trims the largest core position by the shortfall (the trim
            # fills at the next open and funds the filler buy a bar later).
            if (self.filler_sym is None and FILLER_START <= seq < FILLER_END
                    and self.fills < FILLER_TARGET):
                best = None
                best_ret = None
                for sym in present:
                    if sym in state.positions or sym in sold:
                        continue
                    r = self.syms[sym].ret(RET_BARS)
                    if r is not None and (best_ret is None or r > best_ret):
                        best_ret = r
                        best = sym
                avail = state.cash - core_spent
                if best is not None and state.weight_room(best) >= FILLER_NOTIONAL:
                    if avail >= FILLER_NOTIONAL:
                        orders.append({"side": "buy", "symbol": best,
                                       "notional_quote_units": FILLER_NOTIONAL,
                                       "max_slippage_bps": BUY_SLIP_BPS})
                        self.filler_sym = best
                        self.filler_seq = seq
                        self.filler_peak = self.syms[best].closes[-1]
                    else:
                        need = FILLER_NOTIONAL - avail + 2_000_000
                        big = None
                        big_val = 0
                        for sym in present:
                            if sym == self.filler_sym or sym in sold:
                                continue
                            h = state.positions.get(sym)
                            if h is None:
                                continue
                            v = state.value(sym, h.qty)
                            if v > big_val:
                                big_val = v
                                big = sym
                        if big is not None and big_val > 0:
                            h = state.positions[big]
                            q = h.qty if big_val <= need else h.qty * need // big_val
                            if q > 0:
                                orders.append({"side": "sell", "symbol": big, "qty": q,
                                               "max_slippage_bps": SELL_SLIP_BPS})
                                sold.add(big)
        return orders


_bot = Bot()
makefun_bars.run(_bot.on_batch, on_hello=_bot.on_hello)
