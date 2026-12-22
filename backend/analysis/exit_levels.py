"""
Exit levels — where a Symbols-to-Buy pick's stop and target sit, and why.

One function, used by every place that prices a stop or a target, so the
levels cannot drift apart between code paths.

Both levels are set in units of the stock's own daily volatility:

    stop    = a x daily volatility      "the thesis is broken", placed where
                                        ordinary noise over a 6-12 week hold
                                        rarely reaches
    target  = b x daily volatility      a move the stock can actually make
                                        inside the hold

The multipliers a and b depend on how volatile the name is. The hand-set
baseline below comes from a five-year study of forward 60-session paths on
large caps: quiet stocks need MORE multiples of their volatility (their
drawdowns are gap-driven and fatter than their day-to-day vol implies);
volatile stocks need fewer, and are capped in percent terms.

The self-learning layer (predictions.self_learning, "exits" learner) re-tunes
the three anchor pairs from replayed price paths, inside the bounds below,
and only when the learned pair beats the baseline out of sample.

Pure arithmetic. No I/O. Never raises.
"""
import math

# Volatility anchors: annualised 60-day volatility in percent.
BUCKETS = ("low", "mid", "high")
ANCHOR_VOL = {"low": 17.0, "mid": 28.0, "high": 45.0}
BUCKET_EDGES = (22.0, 35.0)        # low < 22 <= mid < 35 <= high

# Baseline multipliers (stop a, target b) at each anchor.
PRIOR = {
    "low": {"a": 11.0, "b": 15.0},
    "mid": {"a": 10.0, "b": 15.0},
    "high": {"a": 8.0, "b": 15.0},
}

# Bounds the learner may move inside.
A_BOUNDS = (6.0, 13.0)
B_BOUNDS = (8.0, 20.0)

# Hard limits on the levels themselves, in fractions of price.
STOP_MIN, STOP_MAX = 0.06, 0.20
TARGET_MIN, TARGET_MAX = 0.10, 0.60
MIN_RR = 1.25                      # target is never closer than 1.25x the stop

_FALLBACK_VOL = 30.0               # used only when no volatility is known


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def bucket_of(annual_vol_pct):
    v = _num(annual_vol_pct)
    if v is None or v <= 0:
        return "mid"
    return "low" if v < BUCKET_EDGES[0] else ("mid" if v < BUCKET_EDGES[1] else "high")


def sanitize(params):
    """Any object in -> a complete, bounded {bucket: {a, b}} out."""
    p = params if isinstance(params, dict) else {}
    out = {}
    for k in BUCKETS:
        src = p.get(k) if isinstance(p.get(k), dict) else {}
        a, b = _num(src.get("a")), _num(src.get("b"))
        out[k] = {
            "a": _clamp(a if a is not None else PRIOR[k]["a"], *A_BOUNDS),
            "b": _clamp(b if b is not None else PRIOR[k]["b"], *B_BOUNDS),
        }
    return out


def multipliers(annual_vol_pct, params=None):
    """(a, b) for a volatility, interpolated between the three anchors so the
    levels move smoothly instead of jumping at a bucket edge."""
    p = sanitize(params)
    v = _num(annual_vol_pct)
    if v is None or v <= 0:
        v = _FALLBACK_VOL
    pts = [(ANCHOR_VOL[k], p[k]["a"], p[k]["b"]) for k in BUCKETS]
    if v <= pts[0][0]:
        return pts[0][1], pts[0][2]
    if v >= pts[-1][0]:
        return pts[-1][1], pts[-1][2]
    for (v0, a0, b0), (v1, a1, b1) in zip(pts, pts[1:]):
        if v0 <= v <= v1:
            f = (v - v0) / (v1 - v0)
            return a0 + (a1 - a0) * f, b0 + (b1 - b0) * f
    return pts[1][1], pts[1][2]


def annual_vol_estimate(volatility_60d_pct=None, momentum_12m_pct=None):
    """(annualised vol %, source). Measured 60-day volatility when the pick
    carries a plausible one; otherwise the old momentum proxy; otherwise a
    neutral default. The source is reported so a proxy is never shown as a
    measurement."""
    v = _num(volatility_60d_pct)
    if v is not None and 5.0 <= v <= 200.0:
        return v, "measured"
    m = _num(momentum_12m_pct)
    if m is not None:
        return _clamp(abs(m) * 0.6 + 15.0, 20.0, 60.0), "estimated"
    return _FALLBACK_VOL, "default"


def compute_levels(price, volatility_60d_pct=None, momentum_12m_pct=None, params=None):
    """Stop and target for a long entry at `price`.

    Returns None when the price is unusable, else a dict:
      stop_dist, target_dist           dollars from entry
      stop_pct, target_pct             percent from entry
      reward_risk                      target_dist / stop_dist
      annual_vol_pct, vol_source       the volatility the levels were built on
      daily_vol_pct, bucket
      stop_mult, target_mult           multiples of daily volatility actually
                                       used, after the percent limits
      capped                           True when a percent limit bound a level
      basis                            one plain sentence for the page
    """
    try:
        px = _num(price)
        if px is None or px <= 0:
            return None
        vol, source = annual_vol_estimate(volatility_60d_pct, momentum_12m_pct)
        daily = vol / math.sqrt(252.0) / 100.0
        a, b = multipliers(vol, params)
        raw_stop, raw_tgt = a * daily, b * daily
        stop = _clamp(raw_stop, STOP_MIN, STOP_MAX)
        tgt = _clamp(raw_tgt, TARGET_MIN, TARGET_MAX)
        tgt = _clamp(max(tgt, stop * MIN_RR), TARGET_MIN, TARGET_MAX)
        capped = abs(stop - raw_stop) > 1e-9 or abs(tgt - raw_tgt) > 1e-9
        stop_dist = round(px * stop, 2)
        tgt_dist = round(px * tgt, 2)
        if stop_dist <= 0 or tgt_dist <= 0 or stop_dist >= px:
            return None
        basis = ("Stop %.1f%% below entry, target %.1f%% above: %.1fx and %.1fx the "
                 "stock's daily volatility (%.2f%%)." % (
                     stop * 100, tgt * 100, stop / daily, tgt / daily, daily * 100))
        if source != "measured":
            basis += " Volatility is %s, not measured." % source
        if stop >= STOP_MAX - 1e-9 and raw_stop > STOP_MAX:
            basis += " Stop capped at %.0f%%: this name swings more than that in normal trading." % (
                STOP_MAX * 100)
        return {
            "stop_dist": stop_dist,
            "target_dist": tgt_dist,
            "stop_pct": round(stop * 100, 1),
            "target_pct": round(tgt * 100, 1),
            "reward_risk": round(tgt_dist / stop_dist, 2),
            "annual_vol_pct": round(vol, 1),
            "vol_source": source,
            "daily_vol_pct": round(daily * 100, 2),
            "bucket": bucket_of(vol),
            "stop_mult": round(stop / daily, 1),
            "target_mult": round(tgt / daily, 1),
            "capped": bool(capped),
            "basis": basis,
        }
    except Exception:
        return None


def levels_valid(entry, stop, target):
    """True when a stored (entry, stop, target) triple is inside the hard
    limits this module enforces. Used by the serving guards."""
    e, s, t = _num(entry), _num(stop), _num(target)
    if e is None or s is None or t is None or e <= 0:
        return False
    if not (0 < s < e < t):
        return False
    sp, tp = (e - s) / e, (t - e) / e
    # Half a percent of slack for cent rounding on low-priced names.
    if not (STOP_MIN - 0.005 <= sp <= STOP_MAX + 0.005):
        return False
    if not (TARGET_MIN - 0.005 <= tp <= TARGET_MAX + 0.005):
        return False
    return tp / sp >= MIN_RR - 0.05
