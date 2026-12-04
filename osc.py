"""Oscillator Matrix + RSI Primed status computation (live scanner).

Formulas replicate the EXACT indicator sources, verified against Liu's
OpenMarket chart 2026-12-03 (ETH 1w flow -1.58 vs chart -1.59, bull avg
8.08-8.17 vs chart 8.09, RSI MA 30.30 vs chart 30.33):
- ~/workspace/your_files/wrun-oscillator-matrix-6.0-final.txt (Lux Algo 6.0)
- ~/workspace/your_files/wrun-fib-rsi-final.txt (RSI Primed, Heikin Ashi)

Copied from the verified demo replication /tmp/osc_compute.py (v3/v4);
the only change is flow_prev tracking in compute_oscillator. Pure stdlib.
The scanner passes bars in; this module never fetches and never touches
state files. Display-state rules (v4 demo, Liu 2026-12-03 17:05/17:08):
- 震荡波: value + 超买 >+20 / 超卖 <-20 / 正常.
- RSI 均线: MA value only, judged on the MA vs 70/30.
- 资金流: STATE ONLY, no numbers. Direction first (flow vs prev bar);
  big money ONLY from the dark shade: flow > bullAvg AND flow > 10
  (入场), flow < bearAvg AND flow < -10 (离场). Beyond the average but
  within ±10 is ordinary 流入/流出 (indicator source lines 332-333 +
  fill outputs: dark fill exists only when bullMoneyBand = flow-10 > 0
  / bearMoneyBand = flow+10 < 0).
- NO reversal, NO divergence in the status row (Liu dropped both).
"""

import math

NAN = float("nan")


def is_nan(x):
    return x is None or (isinstance(x, float) and math.isnan(x))


# ---------------------------------------------------------------- Pine basics
def sma_series(vals, n):
    """Pine ta.sma: mean of last n values; NaN if fewer than n or any NaN."""
    out = []
    for i in range(len(vals)):
        if i + 1 < n:
            out.append(NAN)
            continue
        w = vals[i - n + 1:i + 1]
        out.append(NAN if any(is_nan(x) for x in w) else sum(w) / n)
    return out


def ema_series(vals, n):
    alpha = 2.0 / (n + 1.0)
    out = []
    prev = NAN
    for v in vals:
        if is_nan(v):
            out.append(NAN)
            continue
        prev = v if is_nan(prev) else alpha * v + (1.0 - alpha) * prev
        out.append(prev)
    return out


def rma_series(vals, n):
    """Wilder's RMA (Pine ta.rma / ta.rsi smoothing)."""
    alpha = 1.0 / n
    out = []
    prev = NAN
    for v in vals:
        if is_nan(v):
            out.append(NAN)
            continue
        prev = v if is_nan(prev) else alpha * v + (1.0 - alpha) * prev
        out.append(prev)
    return out


def rsi_series(vals, n):
    """Pine ta.rsi: RMA of gains / losses, seeded like Pine (first RMA value
    is the first change; converges after ~n bars)."""
    out = []
    gains = [NAN]
    losses = [NAN]
    for i in range(1, len(vals)):
        if is_nan(vals[i]) or is_nan(vals[i - 1]):
            gains.append(NAN)
            losses.append(NAN)
        else:
            d = vals[i] - vals[i - 1]
            gains.append(max(d, 0.0))
            losses.append(max(-d, 0.0))
    g = rma_series(gains, n)
    l = rma_series(losses, n)
    for i in range(len(vals)):
        if is_nan(g[i]) or is_nan(l[i]):
            out.append(NAN)
        elif l[i] == 0.0:
            out.append(100.0)
        else:
            out.append(100.0 - 100.0 / (1.0 + g[i] / l[i]))
    return out


def highest_series(vals, n):
    out = []
    for i in range(len(vals)):
        if i + 1 < n:
            out.append(NAN)
        else:
            w = vals[i - n + 1:i + 1]
            out.append(NAN if any(is_nan(x) for x in w) else max(w))
    return out


def lowest_series(vals, n):
    out = []
    for i in range(len(vals)):
        if i + 1 < n:
            out.append(NAN)
        else:
            w = vals[i - n + 1:i + 1]
            out.append(NAN if any(is_nan(x) for x in w) else min(w))
    return out


def linreg_series(vals, n):
    """Pine ta.linreg(source, n, 0): regression value at the current bar."""
    out = []
    xs = list(range(n))
    sx = sum(xs)
    sxx = sum(x * x for x in xs)
    denom = n * sxx - sx * sx
    for i in range(len(vals)):
        if i + 1 < n:
            out.append(NAN)
            continue
        w = vals[i - n + 1:i + 1]
        if any(is_nan(x) for x in w):
            out.append(NAN)
            continue
        sy = sum(w)
        sxy = sum(x * y for x, y in zip(xs, w))
        slope = (n * sxy - sx * sy) / denom
        intercept = (sy - slope * sx) / n
        out.append(intercept + slope * (n - 1))
    return out


def mfi_series(highs, lows, closes, vols, n):
    """Pine ta.mfi: typical price = (h+l+c)/3; flows use tp*vol."""
    tps = [(h + l + c) / 3.0 for h, l, c in zip(highs, lows, closes)]
    up = [0.0]
    dn = [0.0]
    for i in range(1, len(tps)):
        if tps[i] > tps[i - 1]:
            up.append(tps[i] * vols[i])
            dn.append(0.0)
        elif tps[i] < tps[i - 1]:
            up.append(0.0)
            dn.append(tps[i] * vols[i])
        else:
            up.append(0.0)
            dn.append(0.0)
    out = []
    for i in range(len(tps)):
        if i + 1 < n:
            out.append(NAN)
            continue
        pu = sum(up[i - n + 1:i + 1])
        pd = sum(dn[i - n + 1:i + 1])
        out.append(100.0 if pd == 0.0 else 100.0 - 100.0 / (1.0 + pu / pd))
    return out


class PineCross:
    """ta.cross state: returns 1 / -1 / 0, updates only when called."""

    def __init__(self):
        self.pa = NAN
        self.pb = NAN

    def update(self, a, b):
        r = 0
        if not is_nan(self.pa) and not is_nan(self.pb):
            if self.pa <= self.pb and a > b:
                r = 1
            elif self.pa >= self.pb and a < b:
                r = -1
        self.pa, self.pb = a, b
        return r


# ---------------------------------------------------------------- Cheby filter
def _cosh(x):
    return (math.exp(x) + math.exp(-x)) / 2.0


def _sinh(x):
    return (math.exp(x) - math.exp(-x)) / 2.0


def _acosh(x):
    return math.log(x + math.sqrt(x * x - 1.0))


def _asinh(x):
    return math.log(x + math.sqrt(x * x + 1.0))


class ChebyState:
    def __init__(self):
        self.value = NAN

    def update(self, src, length, ripple):
        a = _cosh(_acosh(1.0 / (1.0 - ripple)) / length)
        b = _sinh(_asinh(1.0 / ripple) / length)
        g = (a - b) / (a + b)
        prev = 0.0 if is_nan(self.value) else self.value
        if is_nan(src):
            self.value = NAN
            return NAN
        self.value = (1.0 - g) * src + g * prev
        return self.value


class RsiPipeline:
    """ChartPrime RSI Primed pipeline: Cheby-smoothed RSI, len=24, smoothing=3."""

    def __init__(self):
        self.src_f = ChebyState()
        self.up_f = ChebyState()
        self.dn_f = ChebyState()
        self.prev_f = NAN

    def update(self, src, length=24.0, smoothing=3.0):
        filtered = self.src_f.update(src, smoothing, 0.5)
        delta = NAN if is_nan(filtered) or is_nan(self.prev_f) else filtered - self.prev_f
        self.prev_f = filtered
        up = NAN if is_nan(delta) else max(delta, 0.0)
        dn = NAN if is_nan(delta) else -min(delta, 0.0)
        up_f = self.up_f.update(up, length, 0.5)
        dn_f = self.dn_f.update(dn, length, 0.5)
        if is_nan(up_f) or is_nan(dn_f):
            return NAN
        if dn_f == 0.0:
            return 100.0
        return 100.0 - (100.0 / (1.0 + up_f / dn_f))


class CycleEstimator:
    def __init__(self):
        self.index = 0
        self.previous = NAN
        self.previous_delta = NAN
        self.last_peak = -1
        self.last_trough = -1
        self.period = 24.0

    def update(self, src):
        if not is_nan(src) and not is_nan(self.previous):
            delta = src - self.previous
            if not is_nan(self.previous_delta):
                if self.previous_delta > 0.0 and delta <= 0.0:
                    pivot = self.index - 1
                    if self.last_peak >= 0:
                        self.period = max(1.0, min(2048.0, float(pivot - self.last_peak)))
                    self.last_peak = pivot
                if self.previous_delta < 0.0 and delta >= 0.0:
                    pivot = self.index - 1
                    if self.last_trough >= 0:
                        self.period = max(1.0, min(2048.0, float(pivot - self.last_trough)))
                    self.last_trough = pivot
            self.previous_delta = delta
        self.previous = src
        self.index += 1
        return round(self.period)


# ---------------------------------------------------------------- Oscillator
def compute_oscillator(bars):
    """Lux Oscillator Matrix 6.0 core. Returns per-bar dicts (latest in [-1])
    plus most-recent divergence / reversal events."""
    n = len(bars)
    o = [b["open"] for b in bars]
    h = [b["high"] for b in bars]
    l = [b["low"] for b in bars]
    c = [b["close"] for b in bars]
    v = [b["vol"] for b in bars]
    half = [(a + b) / 2.0 for a, b in zip(h, l)]
    hi = highest_series(h, 7)
    lo = lowest_series(l, 7)
    av = sma_series(half, 7)
    norm = []
    for i in range(n):
        if is_nan(hi[i]) or is_nan(lo[i]) or is_nan(av[i]):
            norm.append(NAN)
            continue
        den = hi[i] - lo[i]
        if den == 0.0:
            norm.append(NAN)
        else:
            norm.append((c[i] - (hi[i] + lo[i] + av[i]) / 3.0) / den * 100.0)
    lr = linreg_series(norm, 7)
    sig = ema_series(lr, 3)
    signal = sma_series(sig, 2)
    mfi = mfi_series(half, half, half, v, 35)
    flow = sma_series([NAN if is_nan(x) else x - 50.0 for x in mfi], 6)
    vol_mean = sma_series(v, 7)
    vol_rsi = [NAN if is_nan(x) else x - 50.0 for x in rsi_series(vol_mean, 7)]

    # money-flow bull/bear running lists (mean of last <=36 values)
    bull_vals = [NAN]
    bear_vals = [NAN]
    flow_hist = []  # flowValue history for ago(35)
    div_down = PineCross()
    div_up = PineCross()
    div_idx, div_src, div_price = -1, NAN, NAN
    prev_wave, prev_sig = NAN, NAN
    prev_o, prev_c = NAN, NAN
    divergences = []   # (bar_index, type)
    reversals = []     # (bar_index, kind)
    last = {}
    prev_flow = NAN
    for i in range(n):
        s = sig[i]
        sg = signal[i]
        fv = flow[i]
        flow_hist.append(fv)
        # bull/bear lists update (before reversal check)
        if not is_nan(fv):
            if fv > 0.0:
                if len(bear_vals) > 1:
                    bear_vals.pop()
                # List cap is moneyFlowLength+1 = 36 (mf_l 35): pop when
                # size > 35, so max size after insert is 36. An earlier
                # port used > 36 (max 37), one element too many — the
                # extra oldest value shifted bull_avg/bear_avg away from
                # the chart's (30m: bull 7.81 vs chart 6.13). Fixed
                # 2026-12-04; same fix on both lists.
                if len(bull_vals) > 35:
                    bull_vals.pop()
                prior = flow_hist[-36] if len(flow_hist) > 35 else NAN
                bull_mean = _mean(bull_vals)
                if not is_nan(bull_mean) and fv > bull_mean:
                    bull_vals.insert(0, fv)
                else:
                    bull_vals.insert(0, prior if (not is_nan(prior) and prior > 0.0) else fv)
            elif fv < 0.0:
                if len(bull_vals) > 1:
                    bull_vals.pop()
                if len(bear_vals) > 35:
                    bear_vals.pop()
                prior = flow_hist[-36] if len(flow_hist) > 35 else NAN
                # NOTE (2026-12-04): the bear-list insertion compares
                # against the BULL mean, not the bear mean — this is
                # Lux's original logic (wrun line 597, Pine original),
                # NOT a typo. An earlier port wrongly used the bear
                # mean here, which made the dashboard's bear_avg drift
                # from the chart's (ETH 15m: -17.26 vs -15.99) and
                # miss bear big-money notes the chart shows. Liu
                # trades from the chart, so the port must match it.
                bull_mean = _mean(bull_vals)
                if not is_nan(bull_mean) and fv < bull_mean:
                    bear_vals.insert(0, fv)
                else:
                    bear_vals.insert(0, prior if (not is_nan(prior) and prior < 0.0) else fv)
        bull_avg = _mean(bull_vals)
        bear_avg = _mean(bear_vals)
        vm = vol_mean[i]
        vr = vol_rsi[i]
        # reversal
        if not is_nan(vm) and not is_nan(s) and not is_nan(fv):
            major_vol = v[i] > vm * 1.4
            minor_vol = v[i] > vm * 0.4 and not major_vol
            if major_vol and s < -4.0 and not is_nan(bear_avg) and fv < bear_avg:
                reversals.append((i, "major_bull"))
            if major_vol and s > 4.0 and not is_nan(bull_avg) and fv > bull_avg:
                reversals.append((i, "major_bear"))
            if (minor_vol and s > 20.0 and not is_nan(sg) and s > sg
                    and not is_nan(vr) and vr > 20.0):
                reversals.append((i, "minor_bear"))
            if (minor_vol and s < -20.0 and not is_nan(sg) and s < sg
                    and not is_nan(vr) and vr < -20.0):
                reversals.append((i, "minor_bull"))
        # divergence (stateful, cross objects update only inside the branch)
        if not is_nan(s) and not is_nan(sg):
            if s > 20.0:
                crossed = div_down.update(s, sg)
                if crossed == -1 and not is_nan(prev_wave) and not is_nan(prev_sig):
                    mx = max(s, sg, prev_wave, prev_sig)
                    mxid = 1 if (mx == prev_wave or mx == prev_sig) else 0
                    body = max(prev_o, prev_c) if mxid == 1 else max(o[i], c[i])
                    prior_sig = prev_wave if mxid == 1 else s
                    if not is_nan(body) and not is_nan(mx):
                        if is_nan(div_src):
                            div_idx, div_src, div_price = i - mxid, body, mx
                        elif body > div_src and not (prior_sig > div_price):
                            divergences.append((i - mxid, "bear"))
                            div_idx, div_src, div_price = -1, NAN, NAN
                        else:
                            div_idx, div_src, div_price = i - mxid, body, mx
            elif s < -20.0:
                crossed = div_up.update(s, sg)
                if crossed == 1 and not is_nan(prev_wave) and not is_nan(prev_sig):
                    mn = min(s, sg, prev_wave, prev_sig)
                    mnid = 1 if (mn == prev_wave or mn == prev_sig) else 0
                    body = min(prev_o, prev_c) if mnid == 1 else min(o[i], c[i])
                    prior_sig = prev_wave if mnid == 1 else s
                    if not is_nan(body) and not is_nan(mn):
                        if is_nan(div_src):
                            div_idx, div_src, div_price = i - mnid, body, mn
                        elif body < div_src and not (prior_sig < div_price):
                            divergences.append((i - mnid, "bull"))
                            div_idx, div_src, div_price = -1, NAN, NAN
                        else:
                            div_idx, div_src, div_price = i - mnid, body, mn
        prev_wave, prev_sig = s, sg
        prev_o, prev_c = o[i], c[i]
        last = {"sig": s, "signal": sg, "flow": fv,
                "flow_prev": prev_flow,
                "bull_avg": bull_avg, "bear_avg": bear_avg}
        prev_flow = fv
    return {"latest": last, "divergences": divergences, "reversals": reversals}


def _mean(vals):
    xs = [x for x in vals if not is_nan(x)]
    return sum(xs) / len(xs) if xs else NAN


# ---------------------------------------------------------------- RSI Primed
def compute_rsi_primed(bars):
    """ChartPrime RSI Primed, style Heikin Ashi (Liu's setting)."""
    p_open = RsiPipeline()
    p_high = RsiPipeline()
    p_low = RsiPipeline()
    p_close = RsiPipeline()
    ma_filter = ChebyState()
    cyc = CycleEstimator()
    seen = {}
    order = []
    counts = {}
    prev_ha_o, prev_ha_c = NAN, NAN
    last = {}
    for b in bars:
        so = p_open.update(b["open"])
        sh = p_high.update(b["high"])
        sl = p_low.update(b["low"])
        sc = p_close.update(b["close"])
        if any(is_nan(x) for x in (so, sh, sl, sc)):
            raw_hc = raw_ho = raw_hh = raw_hl = NAN
        else:
            raw_hc = (so + sh + sl + sc) / 4.0
            raw_ho = ((so + sc) / 2.0 if is_nan(prev_ha_o)
                      else (prev_ha_o + (0.0 if is_nan(prev_ha_c) else prev_ha_c)) / 2.0)
            raw_hh = max(sh, raw_ho, raw_hc)
            raw_hl = min(sl, raw_ho, raw_hc)
        prev_ha_o, prev_ha_c = raw_ho, raw_hc
        if is_nan(raw_hc):
            ohlc4 = NAN
        else:
            ohlc4 = (raw_hc + raw_ho + raw_hh + raw_hl) / 4.0
        cyc_no = cyc.update(ohlc4)
        cyc_no = max(1, min(2048, cyc_no))
        if cyc_no not in seen:
            seen[cyc_no] = True
            order.append(cyc_no)
            counts[cyc_no] = 0
        counts[cyc_no] += 1
        max_cycle = order[0]
        max_count = counts[max_cycle]
        for cand in order[1:]:
            if counts[cand] > max_count:
                max_count = counts[cand]
                max_cycle = cand
        aema = ma_filter.update(ohlc4, float(max_cycle) * 1.0, 0.05)
        last = {"rsi": raw_hc, "rsi_ma": aema, "ma_len": max_cycle,
                "ha_open": raw_ho, "ha_high": raw_hh, "ha_low": raw_hl}
    return last




# ---------------------------------------------------------------- UTC weeks
# OKX native 1W bars align to Beijing time (Sunday 16:00 UTC open); Liu's
# chart 1W aligns to UTC (Monday 00:00 UTC open) — zero overlapping
# timestamps, so native 1W bars give wrong oscillator values (bull avg
# 3.21 vs chart 8.09). Build UTC weeklies from 1h bars instead.
WEEK_MS = 7 * 24 * 60 * 60 * 1000
MONDAY_OFF_MS = 4 * 24 * 60 * 60 * 1000  # 1970-01-01 Thu + 4d = Mon 00:00 UTC


def aggregate_utc_weeks(hourly_bars):
    """Ascending 1h bars -> ascending UTC-week bars (Monday 00:00 UTC).
    Same rule as the v3 backfill (fetch_older_weeks2.py): the leading
    partial week (history starts mid-week) is dropped when it has fewer
    than 100 hourly bars and is not the only group; the trailing partial
    group is the current forming week and is kept."""
    groups = {}
    order = []
    for b in hourly_bars:
        key = ((b["ts"] - MONDAY_OFF_MS) // WEEK_MS) * WEEK_MS + MONDAY_OFF_MS
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(b)
    out = []
    for idx, key in enumerate(order):
        g = groups[key]
        if idx == 0 and len(g) < 100 and len(order) > 1:
            continue
        out.append({"ts": key, "open": g[0]["open"],
                    "high": max(x["high"] for x in g),
                    "low": min(x["low"] for x in g),
                    "close": g[-1]["close"],
                    "vol": sum(x["vol"] for x in g)})
    return out


# ---------------------------------------------------------------- display states (v4 demo)
def state_sig(v):
    """Hyper wave value + state + trading condition (indicator ±20 lines)."""
    if is_nan(v):
        return ("—", "#80868b")
    if v > 20:
        return ("超买（做空条件）", "#d93025")
    if v < -20:
        return ("超卖（做多条件）", "#188038")
    return ("正常", "#80868b")


def state_rsi_ma(v):
    """RSI MA only (RSI close value dropped); judged on the MA vs 70/30."""
    if is_nan(v):
        return ("—", "#80868b")
    if v > 70:
        return ("超买（做空条件）", "#d93025")
    if v < 30:
        return ("超卖（做多条件）", "#188038")
    return ("正常", "#80868b")


def state_flow(flow, prev_flow, bull_avg, bear_avg):
    """Money-flow STATE ONLY (Liu 2026-12-03 17:08: just whether big money
    is present now, and the general direction — no numbers shown).
    Direction first (flow vs previous bar's flow); big money ONLY from
    the dark shade: beyond the average AND |flow| > 10 (indicator
    lines 332-333 + fill outputs). Returns (text, color, is_badge).
    Liu 2026-12-04 08:38: when direction and big money disagree (flow
    falling but bull big money still present, or rising but bear big money
    still present), keep the direction but note the big money is still
    there, e.g. 资金流出（多头大资金还在）."""
    if is_nan(flow) or is_nan(prev_flow):
        return ("—", "#80868b", False)
    bull_big = (not is_nan(bull_avg) and flow > bull_avg and flow > 10.0)
    bear_big = (not is_nan(bear_avg) and flow < bear_avg and flow < -10.0)
    if flow > prev_flow:
        if bull_big:
            return ("大资金入场", "#188038", True)
        if bear_big:
            return ("资金流入（空头大资金还在）", "#188038", False)
        return ("资金流入", "#188038", False)
    if flow < prev_flow:
        if bear_big:
            return ("大资金离场", "#d93025", True)
        if bull_big:
            return ("资金流出（多头大资金还在）", "#d93025", False)
        return ("资金流出", "#d93025", False)
    return ("资金持平", "#80868b", False)


def compute_osc_status(bars):
    """Full status row for one timeframe from its bars (ascending OHLCV
    dicts). Returns None when the bars are too short to compute (caller
    leaves osc_status absent). Values are rounded to 2 decimals for the
    snapshot; the dashboard renders them as-is. No reversal, no
    divergence — Liu dropped both (2026-12-03 16:53 / 17:08)."""
    if not bars or len(bars) < 60:
        return None
    osc = compute_oscillator(bars)
    rsi = compute_rsi_primed(bars)
    latest = osc["latest"]
    sig = latest["sig"]
    ma = rsi["rsi_ma"]
    if is_nan(sig) or is_nan(ma):
        return None
    s_txt, s_col = state_sig(sig)
    m_txt, m_col = state_rsi_ma(ma)
    f_txt, f_col, f_badge = state_flow(latest["flow"], latest["flow_prev"],
                                       latest["bull_avg"], latest["bear_avg"])
    return {
        "sig": round(sig, 2),
        "sig_state": s_txt,
        "sig_color": s_col,
        "rsi_ma": round(ma, 2),
        "rsi_state": m_txt,
        "rsi_color": m_col,
        "flow_state": f_txt,
        "flow_color": f_col,
        "flow_badge": f_badge,
        "ma_len": rsi["ma_len"],
        "bars": len(bars),
        # debug: raw money-flow values for diagnosing big-money notes
        "flow": round(latest["flow"], 2) if not is_nan(latest["flow"]) else None,
        "flow_prev": round(latest["flow_prev"], 2) if not is_nan(latest["flow_prev"]) else None,
        "bull_avg": round(latest["bull_avg"], 2) if not is_nan(latest["bull_avg"]) else None,
        "bear_avg": round(latest["bear_avg"], 2) if not is_nan(latest["bear_avg"]) else None,
    }
