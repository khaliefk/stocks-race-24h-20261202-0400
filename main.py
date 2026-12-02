"""stocks-race-24h-20261202-0400 bot: long-only trend following on 1-minute xStock bars.

Strategy summary
----------------
Per asset, a slow trend filter (EMA 20 vs EMA 90, 60-bar return, price above the
slow EMA) decides whether longs are allowed at all. Entries buy a short pullback
inside that uptrend, never the high: the 10-bar return must be negative by a
volatility-scaled amount while the 60-bar trend is up. The first entry is sliced:
60% of the target size now, the rest two bars later only if the price has not run
away. While a trend persists the position pyramids in small adds every +16 bps of
new strength, capped by the 50% weight limit. Exit trails and hard stops are
scaled per asset to each pool's volatility, so the quiet ETFs exit on far
tighter givebacks than NVDAX. Exits are staged: a third is sold
when the giveback from the peak close passes a tight volatility-scaled trail, half
of the remainder at a deeper giveback, and everything on the wide trail, a slow-EMA
break, or a volatility-scaled hard stop. If price later makes a new peak above the
level that triggered a partial exit, the sold tranche is bought back. An activity
governor tracks the filled-trade pace; if the bot falls behind the pace needed for
the race guardrail, entry thresholds relax gradually (never below 55%) so a quiet
window still produces trades, while a busy window keeps full selectivity.

Fill-aware state (the btc-race lesson)
--------------------------------------
Every order is recorded as pending under its client_id and changes no strategy
state until the next batch reports it. Position stage, tranche and exit stage move
only on a confirmed fill. A rejected buy (no_bar, max_slippage, ...) leaves the
asset flat with its signal unconsumed: the level-based entry test simply runs
again on the next bar, so the same crossing can be retried while the filters still
pass. A rejected sell leaves the position holding and the exit test re-runs. Buy
slippage caps include the SDK impact estimate for the order size against the
latest close depth.

Determinism: indicators use float64 + - * / only, seeded from bar closes; no wall
clock (bar time comes from each batch), no randomness, symbol iteration follows
hello order, candidate ties break by symbol name.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

BPS = 10_000

# --- trend / entry parameters (bps unless noted) ---
FAST_SPAN = 20
SLOW_SPAN = 90
RET_L = 60            # trend return lookback, bars
RET_IN = 25           # min 60-bar return to allow longs
HYST_IN = 4           # min EMA20/EMA90 gap
ABOVE_SLOW_MIN = 5    # min distance of close above slow EMA
PULL_L = 10           # pullback lookback, bars
PULL_BPS = 18         # min pullback depth (floor; the vol term below can raise it)
PULL_K = 1.5          # pullback depth also scales with 30-bar mean |return|
VOL_FLOOR = {"NVDAX": 1.5, "TSLAX": 1.2, "QQQX": 0.7, "SPYX": 0.5}

# --- exit parameters ---
BELOW_SLOW = 30       # slow-EMA break distance
MIN_HOLD = 15         # bars before a slow-EMA break can exit
TRAIL_K = 14          # wide trail = max(floor, TRAIL_K * vol30)
TRAIL2_FLOOR = {"NVDAX": 130, "TSLAX": 100, "QQQX": 40, "SPYX": 34}
TRAIL1_K = 9          # first partial exit trail
TRAIL1_FLOOR = {"NVDAX": 50, "TSLAX": 42, "QQQX": 26, "SPYX": 22}
TRAIL1B_K = 9         # second partial exit trail
TRAIL1B_FLOOR = {"NVDAX": 90, "TSLAX": 72, "QQQX": 40, "SPYX": 34}
EXIT1_PNL = 25        # first partial exit needs at least this profit
HS_K = 22             # hard stop = max(floor, HS_K * vol30)
HS_FLOOR = {"NVDAX": 200, "TSLAX": 160, "QQQX": 90, "SPYX": 75}

# --- sizing / execution ---
FRAC1 = 0.40          # entry target, share of equity
SLICE1_FRAC = 0.6     # first slice share of FRAC1
SLICE_GAP = 2         # bars until the second slice
SLICE2_MAXRUN = 20    # second slice only if price ran less than this
FRAC_ADD = 0.03       # pyramid add size, share of equity
MAX_ADDS = 8
ADD_BPS = 16          # add every +16 bps above the last add fill
CD_WIN = 5            # cooldown bars after a profitable exit
CD_LOSS = 22          # cooldown bars after a losing exit
BUY_SLIP_BASE = 40    # buy max_slippage = base + impact estimate, capped
BUY_SLIP_CAP = 250
SELL_SLIP = 150
END_GUARD_MS = 1410 * 60_000   # no fresh entries in the last ~30 bars of a 24h window
DD_KILL = 0.15        # flatten everything and stop at 15% equity drawdown

# --- activity governor ---
GOV_START = 300       # first seq the governor may act
GOV_PACE = 32         # target: one filled trade per this many bars
GOV_BASE = 6          # trades expected by GOV_START
GOV_STEP = 0.06       # threshold relaxation per missing trade
GOV_FLOOR = 0.55      # thresholds never relax below this share


class Ema:
    """Exponential moving average seeded by the mean of its first span of closes."""

    def __init__(self, span):
        self.span = span
        self.warm = []
        self.value = None

    def step(self, x):
        if self.value is not None:
            self.value += (2.0 / (self.span + 1)) * (x - self.value)
        else:
            self.warm.append(x)
            if len(self.warm) == self.span:
                self.value = sum(self.warm) / self.span
        return self.value


class AssetState:
    """Fill-aware per-asset strategy state. Mutated only by confirmed fills."""

    def __init__(self):
        self.mode = "flat"          # "flat" or "holding"
        self.qty = 0                # tracked from fills, reconciled with the account
        self.entry_px = 0.0         # first fill price of the open round trip (dollars)
        self.peak = 0.0             # highest close since entry (dollars)
        self.adds = 0
        self.last_add_px = 0.0
        self.entry_seq = -1
        self.cooldown_until = -1
        self.exit_stage = 0         # 0 full, 1 after first partial, 2 after second
        self.exit_peak = 0.0        # peak that triggered the partial exit (buy-back level)
        self.last_exit_pnl_bps = 0
        self.loss_streak = 0
        self.slice2_due = -1
        self.slice2_px = 0.0
        self.pending = {}           # client_id -> order kind, until its fill lands


class Bot:
    def __init__(self):
        self.symbols = []
        self.price_scale = {}
        self.ema_fast = {}
        self.ema_slow = {}
        self.closes = {}            # symbol -> [close in dollars]
        self.rets = {}              # symbol -> [1-bar returns in bps]
        self.assets = {}
        self.peak_equity = None
        self.filled_trades = 0
        self.first_close_ms = 0

    def on_hello(self, state):
        self.symbols = [s["symbol"] for s in state.hello["symbols"]]
        self.first_close_ms = state.hello["first_close_ms"]
        for s in state.hello["symbols"]:
            sym = s["symbol"]
            self.price_scale[sym] = 10 ** s["price_scale"]
            self.ema_fast[sym] = Ema(FAST_SPAN)
            self.ema_slow[sym] = Ema(SLOW_SPAN)
            self.closes[sym] = []
            self.rets[sym] = []
            self.assets[sym] = AssetState()
        self.peak_equity = state.equity

    # -- helpers ---------------------------------------------------------
    def _ret(self, sym, lookback):
        h = self.closes[sym]
        if len(h) <= lookback:
            return None
        return (h[-1] / h[-1 - lookback] - 1.0) * BPS

    def _vol30(self, sym):
        r = self.rets[sym][-30:]
        if not r:
            return 0.0
        return sum(abs(x) for x in r) / len(r)

    def _governor(self, seq):
        if seq < GOV_START:
            return 1.0
        expected = (seq - GOV_START) / GOV_PACE + GOV_BASE
        deficit = expected - self.filled_trades
        if deficit <= 0:
            return 1.0
        return max(GOV_FLOOR, 1.0 - GOV_STEP * deficit)

    def _apply_fills(self, state, batch):
        seq = batch["seq"]
        for f in batch["fills"]:
            if f["status"] == "filled" and not f["client_id"].startswith("_"):
                self.filled_trades += 1
            st = self.assets.get(f["symbol"])
            if st is None:
                continue
            kind = st.pending.pop(f["client_id"], None)
            if kind is None or f["status"] != "filled":
                # Rejected: the signal stays live; state is untouched, so the
                # level-based test retries on the next bar.
                if kind == "buy_slice2":
                    st.slice2_due = -1
                continue
            px = int(f["price"]) / self.price_scale[f["symbol"]]
            qty = int(f["qty"])
            if kind == "buy1":
                st.mode = "holding"
                st.qty = qty
                st.entry_px = px
                st.peak = px
                st.adds = 0
                st.last_add_px = px
                st.entry_seq = seq
                st.exit_stage = 0
                st.slice2_due = seq + SLICE_GAP
                st.slice2_px = px
            elif kind == "buy_slice2":
                st.qty += qty
                st.last_add_px = px
                st.slice2_due = -1
            elif kind == "buy2":
                st.qty += qty
                st.adds += 1
                st.last_add_px = px
            elif kind == "buyback":
                st.qty += qty
                st.exit_stage = 0
                st.last_add_px = px
            elif kind in ("sell1", "sell2"):
                st.qty -= qty
                st.exit_stage += 1
                st.exit_peak = st.peak
                if st.qty <= 0:
                    st.mode = "flat"
                    st.qty = 0
                    st.cooldown_until = seq + (CD_WIN if st.last_exit_pnl_bps > 0 else CD_LOSS)
            elif kind == "sell":
                st.mode = "flat"
                st.qty = 0
                st.slice2_due = -1
                if st.last_exit_pnl_bps > 0:
                    st.loss_streak = 0
                    st.cooldown_until = seq + CD_WIN
                else:
                    st.loss_streak += 1
                    st.cooldown_until = seq + CD_LOSS

    def _reconcile(self, state):
        """The account is the truth for quantities; repair any drift defensively."""
        for sym in self.symbols:
            st = self.assets[sym]
            held = state.positions.get(sym)
            acct_qty = held.qty if held else 0
            if st.mode == "holding" and acct_qty == 0 and not st.pending:
                st.mode = "flat"
                st.qty = 0
                st.slice2_due = -1
            elif st.mode == "holding":
                st.qty = acct_qty
            elif acct_qty > 0 and not st.pending:
                st.mode = "holding"
                st.qty = acct_qty
                px = state.close(sym)
                st.entry_px = px / self.price_scale[sym] if px else 0.0
                st.peak = st.entry_px
                st.entry_seq = state.seq

    # -- main callback ---------------------------------------------------
    def on_batch(self, state, batch):
        seq = batch["seq"]
        self._apply_fills(state, batch)
        self._reconcile(state)

        bars_by_symbol = {b["symbol"]: b for b in batch["bars"]}
        px = {}
        for sym in self.symbols:
            bar = bars_by_symbol.get(sym)
            if bar is None:
                continue
            c = int(bar["c"]) / self.price_scale[sym]
            px[sym] = c
            h = self.closes[sym]
            if h:
                self.rets[sym].append((c / h[-1] - 1.0) * BPS)
            h.append(c)
            self.ema_fast[sym].step(c)
            self.ema_slow[sym].step(c)
            st = self.assets[sym]
            if st.mode == "holding" and c > st.peak:
                st.peak = c

        if self.peak_equity is None or state.equity > self.peak_equity:
            self.peak_equity = state.equity
        dd = (self.peak_equity - state.equity) / self.peak_equity if self.peak_equity else 0.0

        orders = []
        ordered = set()  # at most one order per symbol per reply

        # --- exits first ---
        for sym in self.symbols:
            st = self.assets[sym]
            if st.mode != "holding" or st.pending or sym not in px:
                continue
            held = state.positions.get(sym)
            if not held or held.qty <= 0:
                continue
            qty = held.qty
            val = state.value(sym, qty)
            pnl_bps = (val - held.cost) * BPS // held.cost if held.cost else 0
            c = px[sym]
            v = self._vol30(sym)
            trail2 = max(TRAIL2_FLOOR.get(sym, 120), TRAIL_K * v)
            trail1 = max(TRAIL1_FLOOR.get(sym, 50), TRAIL1_K * v)
            trail1b = max(TRAIL1B_FLOOR.get(sym, 85), TRAIL1B_K * v)
            hardstop = max(HS_FLOOR.get(sym, 180), HS_K * v)
            es = self.ema_slow[sym].value
            giveback = (st.peak / c - 1.0) * BPS if c > 0 and st.peak > 0 else 0.0
            full = (
                pnl_bps < -hardstop
                or giveback > trail2
                or (es is not None and c < es * (1.0 - BELOW_SLOW / BPS) and seq - st.entry_seq >= MIN_HOLD)
                or dd > DD_KILL
            )
            kind = None
            amount = qty
            if full:
                kind = "sell"
            elif st.exit_stage == 0 and pnl_bps > EXIT1_PNL and giveback > trail1:
                amount = qty // 3
                if amount > 0 and state.value(sym, amount) >= int(state.hello["fees"]["min_notional_quote_units"]):
                    kind = "sell1"
            elif st.exit_stage == 1 and giveback > trail1b:
                amount = qty // 2
                if amount > 0 and state.value(sym, amount) >= int(state.hello["fees"]["min_notional_quote_units"]):
                    kind = "sell2"
            if kind is not None:
                st.last_exit_pnl_bps = pnl_bps
                cid = state.client_id()
                st.pending[cid] = kind
                orders.append({"side": "sell", "client_id": cid, "symbol": sym, "qty": amount, "max_slippage_bps": SELL_SLIP})
                ordered.add(sym)

        # --- entries, slices, adds, buy-backs ---
        gov = self._governor(seq)
        elapsed_ms = batch["t"] - self.first_close_ms
        if not state.warming_up and dd <= DD_KILL and elapsed_ms < END_GUARD_MS:
            cand = []
            for sym in self.symbols:
                st = self.assets[sym]
                if st.pending or sym in ordered or sym not in px:
                    continue
                if len(self.closes[sym]) <= max(RET_L, PULL_L):
                    continue
                ef = self.ema_fast[sym].value
                es = self.ema_slow[sym].value
                if ef is None or es is None:
                    continue
                c = px[sym]
                v = self._vol30(sym)
                r_l = self._ret(sym, RET_L)
                pull = self._ret(sym, PULL_L)
                if r_l is None or pull is None:
                    continue
                gap = (ef / es - 1.0) * BPS
                above = (c / es - 1.0) * BPS
                trend_ok = gap > HYST_IN * gov and r_l > RET_IN * gov and above > ABOVE_SLOW_MIN * gov
                score = r_l + gap
                if st.mode == "flat" and seq >= st.cooldown_until:
                    esc = 1.0 + 0.5 * min(st.loss_streak, 2)
                    pull_thresh = max(PULL_BPS * esc * gov, PULL_K * v * gov)
                    if trend_ok and r_l > RET_IN * gov * esc and pull < -pull_thresh and v > VOL_FLOOR.get(sym, 1.0) * gov:
                        cand.append((-score, sym, "buy1", FRAC1 * SLICE1_FRAC))
                elif st.mode == "holding":
                    if st.slice2_due >= 0 and seq >= st.slice2_due:
                        if c < st.slice2_px * (1.0 + SLICE2_MAXRUN / BPS):
                            cand.append((-score, sym, "buy_slice2", FRAC1 * (1.0 - SLICE1_FRAC)))
                        else:
                            st.slice2_due = -1
                    elif st.exit_stage > 0 and st.exit_peak > 0 and c > st.exit_peak:
                        cand.append((-score, sym, "buyback", FRAC_ADD * 1.5))
                    elif st.exit_stage == 0 and st.adds < MAX_ADDS and c > es and c > st.last_add_px * (1.0 + ADD_BPS / BPS):
                        cand.append((-score, sym, "buy2", FRAC_ADD))
            cand.sort()
            budget = state.cash
            min_notional = int(state.hello["fees"]["min_notional_quote_units"])
            for _neg_score, sym, kind, frac in cand:
                if sym in ordered:
                    continue
                amt = int(state.equity * frac)
                amt = min(amt, state.weight_room(sym), budget)
                if amt < min_notional:
                    continue
                impact = state.impact_bps(sym, amt) or 0
                slip = min(BUY_SLIP_CAP, BUY_SLIP_BASE + impact)
                cid = state.client_id()
                self.assets[sym].pending[cid] = kind
                orders.append({"side": "buy", "client_id": cid, "symbol": sym, "notional_quote_units": amt, "max_slippage_bps": slip})
                ordered.add(sym)
                budget -= amt

        return orders


_bot = Bot()
makefun_bars.run(_bot.on_batch, on_hello=_bot.on_hello)
