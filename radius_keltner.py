"""Radius Trend + Polynomial Regression Keltner Channel snapshot.

Port of the overlay part of wrun-radius-keltner-osc-final.txt
(indicators 2: Radius Trend v5 + Polynomial Regression Keltner
Channel [ChartPrime]). The v4 demo (2026-12-04, Liu approved
'算是可以') verified this computation against the chart on BTC 5m.

- 白线 (white line) = Keltner basis: polynomial_regression(length=100)
  on hlc3. The wrun function is a linear least-squares fit over
  x=0..99 (x=0 is the most recent bar) returning slope + intercept.
- 月湾 (moon bay) = Radius band: trailing-band state machine
  (step=0.15, multi=2.0). sband = SMA(3) of band; band1 = SMA(3) of
  (band + distance*0.5) in uptrend / (band - distance*0.5) in
  downtrend. distance = SMA(100) of |high-low| * 2.0.
  g1/g2/g3 are sband + (band1-sband)*0.25/0.5/0.75 (the four fill
  layers); the dashboard computes them client-side from sband/band1.

Stdlib only. Input: bars ascending [{ts, open, high, low, close,
vol}] (the same bars the Fib uses; no extra network). Output: the
last 120 bars of basis/sband/band1/closes/trend, rounded to 2
decimals (None where a value is not yet available), or None when
there are fewer than 102 bars (the state machine only initialises
at bar index 101).

Liu's display decisions (2026-12-04): the white line is drawn SOLID
(the chart's basis_visible switching — solid when rising, only every
3rd bar when falling — renders too faint to see); the moon bay uses
the chart's 4-layer gradient (opacities 0.28/0.20/0.12/0.04,
teal #54b6d4 in uptrend / red #cf2b2b in downtrend).
"""

import math
from collections import deque

REGRESSION_LEN = 100
RADIUS_STEP = 0.15
RADIUS_MULTI = 2.0
SNAPSHOT_BARS = 120
MIN_BARS = 102  # state machine initialises at bar index 101


def _poly_regression_at(hlc3, i, n=REGRESSION_LEN):
    """Linear least-squares fit over the n hlc3 values ending at index
    i, x=0 at the most recent bar (i), x increasing into the past.
    Returns slope + intercept (the fitted value at x=1), exactly as
    the wrun polynomial_regression function."""
    if i + 1 < n:
        return None
    sx = 0.0
    sy = 0.0
    sxy = 0.0
    sx2 = 0.0
    for j in range(n):
        x = float(j)
        y = hlc3[i - j]
        sx += x
        sy += y
        sxy += x * y
        sx2 += x * x
    nf = float(n)
    den = nf * sx2 - sx * sx
    if den == 0.0:
        return None
    slope = (nf * sxy - sx * sy) / den
    intercept = (sy - slope * sx) / nf
    return slope + intercept


def _change(prev, cur):
    """Pine ta.change equivalent: NaN on the first call, 1.0 when the
    value changed, 0.0 when it did not."""
    if prev is None:
        return float("nan")
    return 1.0 if cur != prev else 0.0


def _round2(v):
    if v is None:
        return None
    if isinstance(v, float) and math.isnan(v):
        return None
    return round(v, 2)


def compute_radius_keltner(bars, window=SNAPSHOT_BARS):
    """Compute the 白线+月湾 snapshot series for one timeframe.

    bars: ascending OHLC list of dicts with high/low/close keys.
    Returns {"basis", "sband", "band1", "closes", "trend"} (each a
    list of `window` entries, oldest first) or None if len(bars) <
    MIN_BARS. trend entries are 1 (up) / 0 (down) / None.
    """
    n = len(bars)
    if n < MIN_BARS:
        return None

    hlc3 = [(b["high"] + b["low"] + b["close"]) / 3.0 for b in bars]

    # ---- Keltner basis (only the last `window` bars are needed) ----
    basis = [None] * n
    for i in range(max(0, n - window), n):
        basis[i] = _poly_regression_at(hlc3, i)

    # ---- Radius Trend state machine (single pass, running sums) ----
    # distance = SMA(100) of |high-low|; distance1 = same SMA * 0.2
    rng_q = deque(maxlen=100)
    rng_sum = 0.0
    # SMA(3) of band / (band + distance*0.5) / (band - distance*0.5)
    # (plain deques: eviction is done manually so the running sums stay
    # exact — a maxlen deque would evict silently and corrupt the sum).
    band_q = deque()
    band_sum = 0.0
    up_q = deque()
    up_sum = 0.0
    lo_q = deque()
    lo_sum = 0.0

    band = 0.0
    trend = float("nan")
    prev_trend = float("nan")
    multi1 = 0.0
    multi2 = 0.0
    ch_prev = None  # the three Change objects all track the same trend

    sband = [None] * n
    band1 = [None] * n
    trend_arr = [None] * n

    for i in range(n):
        b = bars[i]
        h = b["high"]
        l = b["low"]
        c = b["close"]
        rng = abs(h - l)
        if len(rng_q) == 100:
            rng_sum -= rng_q[0]
        rng_q.append(rng)
        rng_sum += rng
        d = rng_sum / len(rng_q)
        distance = d * RADIUS_MULTI
        distance1 = d * 0.2

        if i == 101:
            trend = 1.0
            band = l * 0.8
        if not math.isnan(band):
            if c < band:
                trend = 0.0
            if c > band:
                trend = 1.0
        ch = _change(ch_prev, trend)
        ch_prev = trend
        if prev_trend == 0.0 and not math.isnan(ch) and ch != 0.0:
            band = l - distance
        if prev_trend == 1.0 and not math.isnan(ch) and ch != 0.0:
            band = h + distance
        if i % 3 == 0 and trend == 1.0:
            multi1 = 0.0
            multi2 += RADIUS_STEP
            band += distance1 * multi2
        if i % 3 == 0 and trend == 0.0:
            multi1 += RADIUS_STEP
            multi2 = 0.0
            band -= distance1 * multi1

        # SMA(3) updates (None until 3 values, like the demo's sma()).
        band_q.append(band)
        band_sum += band
        if len(band_q) > 3:
            band_sum -= band_q.popleft()
        sb = band_sum / len(band_q) if len(band_q) == 3 else None
        up_v = band + distance * 0.5
        up_q.append(up_v)
        up_sum += up_v
        if len(up_q) > 3:
            up_sum -= up_q.popleft()
        up = up_sum / len(up_q) if len(up_q) == 3 else None
        lo_v = band - distance * 0.5
        lo_q.append(lo_v)
        lo_sum += lo_v
        if len(lo_q) > 3:
            lo_sum -= lo_q.popleft()
        lo = lo_sum / len(lo_q) if len(lo_q) == 3 else None

        sband[i] = sb
        band1[i] = up if trend == 1.0 else lo
        trend_arr[i] = trend
        prev_trend = trend

    sel = slice(n - window, n)

    def _trend_out(t):
        if t is None:
            return None
        if isinstance(t, float) and math.isnan(t):
            return None
        return 1 if t == 1.0 else 0

    return {
        "basis": [_round2(v) for v in basis[sel]],
        "sband": [_round2(v) for v in sband[sel]],
        "band1": [_round2(v) for v in band1[sel]],
        "closes": [_round2(b["close"]) for b in bars[sel]],
        "trend": [_trend_out(t) for t in trend_arr[sel]],
    }
