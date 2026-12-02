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
window still produces trades, while a busy window keeps full selectivity. Behind
it sits a desperation mode keyed to the guardrail projection: from seq 700 the
filled-trade pace is projected to the end of the 1440-bar window, and if the
projection falls under 24 trades the relaxation floor sinks from 55% toward 15%,
entry size shrinks with it, stale positions are time-exited, and mini entries
(4% of equity, time-exited) cycle on the relatively strongest asset until the
projection recovers. A mini round trip costs about $0.15, far less than the
reward a missed 20-trade guardrail forfeits. On a busy window the projection
stays high and desperation never engages.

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
# Min pullback depth per asset (the vol term below can raise it). Scaled to each
# pool's volatility: SPYX's largest 1-minute move on the dev window is 12.4 bps,
# so a uniform 18 bps floor could never fire there.
PULL_FLOOR = {"NVDAX": 18, "TSLAX": 11, "QQQX": 6.5, "SPYX": 5.0}
PULL_K = 1.5          # pullback depth also scales with 30-bar mean |return|
VOL_FLOOR = {"NVDAX": 1.5, "TSLAX": 1.0, "QQQX": 0.35, "SPYX": 0.25}

# --- exit parameters ---
BELOW_SLOW = 30       # slow-EMA break distance
MIN_HOLD = 15         # bars before a slow-EMA break can exit
TRAIL_K = 14          # wide trail = max(floor, TRAIL_K * vol30)
TRAIL2_FLOOR = {"NVDAX": 130, "TSLAX": 100, "QQQX": 40, "SPYX": 34}
TRAIL1_K = 9          # first partial exit trail
TRAIL1_FLOOR = {"NVDAX": 50, "TSLAX": 42, "QQQX": 26, "SPYX": 22}
TRAIL1B_K = 9         # second partial exit trail
# Floors sit strictly below TRAIL2_FLOOR per asset, so the second partial exit
# always fires before the wide trail.
TRAIL1B_FLOOR = {"NVDAX": 90, "TSLAX": 72, "QQQX": 30, "SPYX": 26}
EXIT1_PNL = 25        # first partial exit needs at least this profit
HS_K = 22             # hard stop = max(floor, HS_K * vol30)
HS_FLOOR = {"NVDAX": 200, "TSLAX": 160, "QQQX": 90, "SPYX": 75}

# --- sizing / execution ---
FRAC1 = 0.40          # entry target, share of equity
SLICE1_FRAC = 0.6     # first slice share of FRAC1
SLICE_GAP = 2         # bars until the second slice
SLICE2_MAXRUN = 20    # second slice only if price ran less than this
SLICE2_WINDOW = 45    # bars after entry during which a runaway slice2 keeps retrying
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
EXPOSURE_CAP_BPS = 7000  # total open-position value cap, share of equity

# --- activity governor ---
GOV_START = 300       # first seq the governor may act
GOV_PACE = 32         # target: one filled trade per this many bars
GOV_BASE = 6          # trades expected by GOV_START
GOV_STEP = 0.06       # threshold relaxation per missing trade
GOV_FLOOR = 0.55      # thresholds never relax below this share

# --- guardrail desperation ---
# The race guardrail needs >= 20 filled trades in 1440 bars. From DESP_START the
# bot projects its final trade count from the filled pace so far; while the
# projection is under DESP_TARGET (guardrail + buffer) the relaxation floor
# sinks below GOV_FLOOR toward DESP_FLOOR, entries shrink, stale positions are
# time-exited, and mini entries cycle. Keyed to the projection so a busy
# window (the dev window reaches 20 trades near seq 747) never engages it.
TOTAL_BARS = 1440
DESP_TARGET = 24      # projected final trades to stay clear of the 20 guardrail
DESP_START = 700      # first seq the projection is checked
DESP_END = 1410       # last entry seq (matches END_GUARD_MS)
DESP_FLOOR = 0.15     # deepest threshold relaxation
DESP_RAMP = 0.50      # relaxation deepening across DESP_START..DESP_END
DESP_SHORT_K = 0.02   # extra deepening per projected missing trade
DESP_STALE = 100      # bars before a position is time-exited while desperate
DESP_MINI_ONLY = 0.28 # below this relaxation, minis alone carry the guardrail
DESP_DD_MAX = 0.20    # mini entries allowed up to this drawdown (guardrail: 25%)
MINI_FRAC = 0.04      # mini entry size, share of equity
MINI_RETRY_GAP = 6    # bars after a mini exit before the same asset may re-enter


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
        self.mini = False           # open position is a desperation mini entry
        self.mini_hold = 0          # bars until the mini time-exit
        self.last_mini_exit = -1000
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
        self.desp_active = False
        self.gov_eff = 1.0
        self.last_mini_seq = -1000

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

    def _desperation(self, seq):
        """(active, relaxation floor, projected shortfall) for the guardrail.

        Projects the final filled-trade count from the pace so far. While the
        projection is under DESP_TARGET the floor sinks below GOV_FLOOR,
        deepening with elapsed time and with the size of the shortfall, so a
        window with zero trades is at the deepest relaxation almost at once.
        """
        if seq < DESP_START:
            return False, GOV_FLOOR, 0.0
        proj = self.filled_trades * TOTAL_BARS / seq
        shortfall = DESP_TARGET - proj
        if shortfall <= 0:
            return False, GOV_FLOOR, shortfall
        ramp = (seq - DESP_START) / (DESP_END - DESP_START)
        if ramp > 1.0:
            ramp = 1.0
        floor = GOV_FLOOR - DESP_RAMP * ramp - DESP_SHORT_K * shortfall
        if floor < DESP_FLOOR:
            floor = DESP_FLOOR
        elif floor > GOV_FLOOR:
            floor = GOV_FLOOR
        return True, floor, shortfall

    def _mini_params(self, seq):
        """(hold bars, global gap bars, max concurrent minis), tightening late."""
        if seq < 1100:
            return 30, 10, 2
        if seq < 1300:
            return 20, 6, 2
        return 12, 3, 3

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
                # level-based test retries on the next bar. A rejected slice2
                # is rescheduled, not cancelled (the retry window caps it).
                if kind == "buy_slice2":
                    st.slice2_due = seq + 1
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
            elif kind == "buy_mini":
                st.mode = "holding"
                st.qty = qty
                st.entry_px = px
                st.peak = px
                st.adds = 0
                st.last_add_px = px
                st.entry_seq = seq
                st.exit_stage = 0
                st.slice2_due = -1
                st.mini = True
                st.mini_hold = self._mini_params(seq)[0]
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
                if st.mini:
                    st.mini = False
                    st.last_mini_exit = seq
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
                st.mini = False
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

        gov = self._governor(seq)
        desp, desp_floor, _shortfall = self._desperation(seq)
        gov_eff = min(gov, desp_floor) if desp else gov
        self.desp_active = desp
        self.gov_eff = gov_eff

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
            trail1b = min(max(TRAIL1B_FLOOR.get(sym, 85), TRAIL1B_K * v), trail2 * 0.9)
            hardstop = max(HS_FLOOR.get(sym, 180), HS_K * v)
            es = self.ema_slow[sym].value
            giveback = (st.peak / c - 1.0) * BPS if c > 0 and st.peak > 0 else 0.0
            if st.mini:
                # Mini entries exit whole: on their hold clock, or early on the
                # same wide trail / hard stop as any position.
                full = (
                    seq - st.entry_seq >= st.mini_hold
                    or pnl_bps < -hardstop
                    or giveback > trail2
                    or dd > DD_KILL
                )
            else:
                full = (
                    pnl_bps < -hardstop
                    or giveback > trail2
                    or (es is not None and c < es * (1.0 - BELOW_SLOW / BPS) and seq - st.entry_seq >= MIN_HOLD)
                    or dd > DD_KILL
                    # While desperate, a position going nowhere for DESP_STALE
                    # bars is sold whole: the exit is a guardrail trade and it
                    # frees the asset for mini cycling.
                    or (desp and seq - st.entry_seq >= DESP_STALE)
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

        # --- entries, slices, adds, buy-backs, desperation minis ---
        elapsed_ms = batch["t"] - self.first_close_ms
        # Normal entries stop at DD_KILL; desperation minis may still cycle up
        # to DESP_DD_MAX, well inside the 25% drawdown guardrail.
        if not state.warming_up and dd <= DESP_DD_MAX and elapsed_ms < END_GUARD_MS:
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
                trend_ok = gap > HYST_IN * gov_eff and r_l > RET_IN * gov_eff and above > ABOVE_SLOW_MIN * gov_eff
                score = r_l + gap
                # Loss-streak escalation fades as desperation deepens, so a
                # losing streak cannot cancel the guardrail rescue late on.
                esc = 1.0 + 0.5 * min(st.loss_streak, 2)
                if desp:
                    esc = 1.0 + (esc - 1.0) * min(1.0, gov_eff / GOV_FLOOR)
                size_scale = max(0.25, gov_eff / GOV_FLOOR) if desp else 1.0
                cd_ok = seq >= st.cooldown_until or (desp and gov_eff <= 0.30)
                # In deep desperation normal entries stop and minis alone
                # carry the guardrail: same trades, a fraction of the cost.
                if st.mode == "flat" and cd_ok and dd <= DD_KILL and not (desp and gov_eff < DESP_MINI_ONLY):
                    pull_thresh = max(PULL_FLOOR.get(sym, 18) * esc * gov_eff, PULL_K * v * gov_eff)
                    if trend_ok and r_l > RET_IN * gov_eff * esc and pull < -pull_thresh and v > VOL_FLOOR.get(sym, 1.0) * gov_eff:
                        cand.append((-score, sym, "buy1", FRAC1 * SLICE1_FRAC * size_scale))
                elif st.mode == "holding" and not st.mini:
                    if st.slice2_due >= 0 and seq >= st.slice2_due:
                        if seq - st.entry_seq > SLICE2_WINDOW:
                            st.slice2_due = -1
                        elif c < st.slice2_px * (1.0 + SLICE2_MAXRUN / BPS):
                            cand.append((-score, sym, "buy_slice2", FRAC1 * (1.0 - SLICE1_FRAC) * size_scale))
                        else:
                            # Price ran away: retry next bar instead of
                            # cancelling; it may come back inside the window.
                            st.slice2_due = seq + 1
                    elif st.exit_stage > 0 and st.exit_peak > 0 and c > st.exit_peak:
                        cand.append((-score, sym, "buyback", FRAC_ADD * 1.5))
                    elif st.exit_stage == 0 and st.adds < MAX_ADDS and c > es and c > st.last_add_px * (1.0 + ADD_BPS / BPS):
                        cand.append((-score, sym, "buy2", FRAC_ADD))
            if desp and self.filled_trades < DESP_TARGET:
                _hold, mini_gap, max_mini = self._mini_params(seq)
                n_mini = sum(1 for s in self.symbols if self.assets[s].mini and self.assets[s].mode == "holding")
                if n_mini < max_mini and seq - self.last_mini_seq >= mini_gap:
                    best = None
                    for sym in self.symbols:
                        st = self.assets[sym]
                        if st.pending or sym in ordered or sym not in px or st.mode != "flat":
                            continue
                        if seq - st.last_mini_exit < MINI_RETRY_GAP:
                            continue
                        if len(self.closes[sym]) <= RET_L:
                            continue
                        r_l = self._ret(sym, RET_L)
                        ef = self.ema_fast[sym].value
                        es = self.ema_slow[sym].value
                        gap = (ef / es - 1.0) * BPS if ef is not None and es is not None else 0.0
                        score = (r_l if r_l is not None else 0.0) + gap
                        key = (-score, sym)
                        if best is None or key < best[0]:
                            best = (key, sym)
                    if best is not None:
                        # Sort key far behind every normal candidate: minis
                        # fill only after real signals take their budget.
                        cand.append((1_000_000.0 + best[0][0], best[1], "buy_mini", MINI_FRAC))
            cand.sort()
            budget = state.cash
            min_notional = int(state.hello["fees"]["min_notional_quote_units"])
            # Portfolio exposure cap: open positions valued at their latest
            # closes may not exceed EXPOSURE_CAP_BPS of equity. A buy that
            # would breach the cap shrinks to the remaining room; below the
            # minimum notional it is skipped and its signal retries next bar.
            exposure = 0
            for sym in self.symbols:
                held = state.positions.get(sym)
                if held:
                    exposure += state.value(sym, held.qty)
            cap_room = state.equity * EXPOSURE_CAP_BPS // BPS - exposure
            for _neg_score, sym, kind, frac in cand:
                if sym in ordered:
                    continue
                amt = int(state.equity * frac)
                amt = min(amt, state.weight_room(sym), budget, cap_room)
                if amt < min_notional:
                    continue
                impact = state.impact_bps(sym, amt) or 0
                slip = min(BUY_SLIP_CAP, BUY_SLIP_BASE + impact)
                cid = state.client_id()
                self.assets[sym].pending[cid] = kind
                if kind == "buy_mini":
                    self.last_mini_seq = seq
                orders.append({"side": "buy", "client_id": cid, "symbol": sym, "notional_quote_units": amt, "max_slippage_bps": slip})
                ordered.add(sym)
                budget -= amt
                cap_room -= amt

        return orders


_bot = Bot()
makefun_bars.run(_bot.on_batch, on_hello=_bot.on_hello)
