"""
Self-learning core — the system grades its own calls and re-tunes itself.

Every verdict, Symbols-to-Buy pick, news read and market read is written to a
ledger and later scored against what the price actually did. This module turns
those scored rows into bounded parameter changes, with no human in the loop:

  Analyze   component weights          which of technical / forecast / news /
                                       macro / fundamental actually predicted
            probability calibration    stated odds vs realized frequency
            bullish threshold          raise the bar when bullish reads lag
            entry-timing promotion     suspend the ACCUMULATE->BUY promotion
                                       when promoted calls lag
            ticker memory              a name the system keeps missing on is
                                       stepped one notch toward HOLD
            learned guards             conditions under which bullish reads
                                       have reliably lost become automatic caps
  News      blend of stock / market / sector tone, per-source trust,
            geopolitical alarm level, event-reaction gain
  STB       rank tilt from the pick features that predicted pick returns

Discipline (this is what keeps "learning" from being curve-fitting):
  * Outcomes are measured against the index, so a falling market is not
    mistaken for bad stock calls (nor a rising one for skill).
  * Rows from the same week overlap heavily; evidence is counted per week
    cluster (sum of sqrt(rows per week)), not per row.
  * Every estimate is shrunk toward the hand-set prior in proportion to how
    little evidence there is. No evidence = exactly the prior.
  * Weights and calibration must also win a purged walk-forward test (train
    on the past, embargo one horizon, test on the future) before adoption.
  * Parameters move a third of the way per cycle, inside hard bounds.
  * Adopted weights/calibration are re-tested on rows dated after adoption
    and rolled back automatically when they do worse than the prior.
  * Learned effects on a verdict are capital-preserving: they can re-weight
    the evidence and remove a bullish call, never force one.
  * Any failure anywhere returns the priors. LEARNING_ENABLED=0 turns the
    whole layer off.

Pure arithmetic + SQLite. Zero network: the caller hands in the index series.
"""
import json
import math
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta

ENABLED = os.environ.get("LEARNING_ENABLED", "1") != "0"

COMPONENTS = ("technical", "forecast", "news", "macro_geo", "fundamental")

PRIOR = {
    "weights": {"technical": 0.34, "forecast": 0.18, "news": 0.16,
                "macro_geo": 0.16, "fundamental": 0.16},
    "calibration": {"7": {"a": 0.0, "b": 1.0}, "30": {"a": 0.0, "b": 1.0}},
    "threshold_shift": 0.0,
    "timing_promotion": True,
    "ticker_memory": {},
    "guards": [],
    "news_blend": {"stock": 0.55, "market": 0.25, "sector": 0.20},
    "source_trust": {},
    "geo_scores": {"CRITICAL": 25.0, "ELEVATED": 40.0},
    "event_gain": 1.0,
    "stb_tilt": {},
    "meta": {},
}

# Hard bounds — enforced when a proposal is made AND again when it is applied.
W_REL_LO, W_REL_HI = 0.5, 1.6          # each weight vs its prior
CAL_A, CAL_B = (-0.6, 0.6), (0.4, 1.4)
SHIFT_MAX = 6.0
BLEND_REL = (0.5, 1.6)
TRUST = (0.6, 1.4)
GEO_BOUNDS = {"CRITICAL": (25.0, 40.0), "ELEVATED": (40.0, 48.0)}
GAIN = (0.5, 1.5)
TILT_MAX = 4.0
STEP = 0.34                            # fraction of the gap closed per cycle
HALF_LIFE_DAYS = 180.0
BUY_INTENT, SELL_INTENT = 58.0, 42.0   # prior ACCUMULATE line / HOLD floor
STB_FEATURES = ("confidence", "fundamental_score", "timing_score", "composite")

_GUARD_CANDIDATES = (
    [("%s<=%d" % (c, cut), c, cut) for c in COMPONENTS for cut in (35, 45)]
)

_lock = threading.Lock()
_cache = {"ts": 0.0, "params": None, "version": 0}
_CACHE_TTL = 120.0


# ─────────────────────────────────────────────────────────────────────────────
# Small numeric helpers (pure)
# ─────────────────────────────────────────────────────────────────────────────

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


def _logit(p):
    p = _clamp(p, 0.02, 0.98)
    return math.log(p / (1.0 - p))


def _sigmoid(x):
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


def _ranks(xs):
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        r = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = r
        i = j + 1
    return ranks


def spearman(xs, ys):
    """Rank correlation, or None when it cannot be measured."""
    pts = [(x, y) for x, y in zip(xs, ys) if x is not None and y is not None]
    if len(pts) < 6:
        return None
    rx, ry = _ranks([p[0] for p in pts]), _ranks([p[1] for p in pts])
    n = len(pts)
    mx, my = sum(rx) / n, sum(ry) / n
    sxx = sum((a - mx) ** 2 for a in rx)
    syy = sum((b - my) ** 2 for b in ry)
    if sxx <= 0 or syy <= 0:
        return None
    return sum((a - mx) * (b - my) for a, b in zip(rx, ry)) / math.sqrt(sxx * syy)


def wmean_t(vals, ws):
    """Weighted mean, t-statistic and evidence count (sum of weights)."""
    pts = [(v, w) for v, w in zip(vals, ws) if v is not None and w and w > 0]
    if not pts:
        return None, None, 0.0
    sw = sum(w for _, w in pts)
    mean = sum(v * w for v, w in pts) / sw
    if len(pts) < 3 or sw <= 1.0:
        return mean, None, sw
    var = sum(w * (v - mean) ** 2 for v, w in pts) / sw
    if var <= 0:
        return mean, None, sw
    se = math.sqrt(var / max(sw - 1.0, 1.0))
    return mean, (mean / se if se > 0 else None), sw


def shrink(value, n_eff, k):
    """Pull an estimate toward zero in proportion to missing evidence."""
    if value is None or n_eff <= 0:
        return 0.0
    return value * n_eff / (n_eff + k)


def significant(ic, n_eff, z=1.64):
    """A correlation only counts when it clears noise for the evidence
    behind it (about a one-in-twenty chance of being nothing)."""
    if ic is None or n_eff <= 3.0 or abs(ic) >= 1.0:
        return ic is not None and n_eff > 3.0
    return abs(ic) * math.sqrt((n_eff - 2.0) / (1.0 - ic * ic)) >= z


def _week(date_iso):
    try:
        d = datetime.strptime(date_iso[:10], "%Y-%m-%d")
        y, w, _ = d.isocalendar()
        return "%04d-%02d" % (y, w)
    except (TypeError, ValueError):
        return "?"


def _age_days(date_iso, today):
    try:
        return max(0.0, (datetime.strptime(today, "%Y-%m-%d")
                         - datetime.strptime(date_iso[:10], "%Y-%m-%d")).days)
    except (TypeError, ValueError):
        return 0.0


def evidence_weights(rows, today):
    """Per-row weight = recency decay / sqrt(rows sharing the row's week).
    The sum of weights is the evidence count used everywhere."""
    counts = {}
    for r in rows:
        counts[_week(r["date"])] = counts.get(_week(r["date"]), 0) + 1
    out = []
    for r in rows:
        rec = 0.5 ** (_age_days(r["date"], today) / HALF_LIFE_DAYS)
        out.append(rec / math.sqrt(counts[_week(r["date"])]))
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Benchmark (index) returns
# ─────────────────────────────────────────────────────────────────────────────

class Bench:
    """Index close series → the index return over the same window as a row."""

    def __init__(self, series, today=None):
        clean = []
        for item in series or []:
            try:
                d, c = item
            except (TypeError, ValueError):
                continue
            c = _num(c)
            if isinstance(d, str) and len(d) >= 10 and c is not None and c > 0:
                clean.append((d[:10], c))
        cutoff = today or datetime.utcnow().strftime("%Y-%m-%d")
        self.series = sorted(x for x in clean if x[0] < cutoff)

    def ok(self):
        return len(self.series) >= 20

    def ret(self, date_iso, horizon):
        if not self.series or date_iso < self.series[0][0]:
            return None
        base = None
        for d, c in self.series:
            if d > date_iso:
                break
            base = c
        try:
            tgt = (datetime.strptime(date_iso[:10], "%Y-%m-%d")
                   + timedelta(days=horizon)).strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            return None
        fwd = None
        for d, c in self.series:
            if d >= tgt:
                fwd = c
                break
        if base is None or fwd is None:
            return None
        return (fwd - base) / base * 100.0


def add_excess(rows, horizons, bench):
    """Attach ex_<h> = outcome minus the index return over the same window.
    Without an index series the week-cohort mean stands in (needs 4+ rows)."""
    for h in horizons:
        key = "outcome_%d" % h
        cohort = {}
        for r in rows:
            if r.get(key) is not None:
                cohort.setdefault(_week(r["date"]), []).append(r[key])
        for r in rows:
            o = r.get(key)
            ex = None
            if o is not None:
                b = bench.ret(r["date"], h) if bench is not None and bench.ok() else None
                if b is not None:
                    ex = o - b
                else:
                    grp = cohort.get(_week(r["date"])) or []
                    if len(grp) >= 4:
                        ex = o - sum(grp) / len(grp)
            r["ex_%d" % h] = ex
    return rows


# ─────────────────────────────────────────────────────────────────────────────
# Parameter hygiene
# ─────────────────────────────────────────────────────────────────────────────

def _norm_weights(w):
    """Normalize to sum 1 while holding every weight inside its bounds."""
    out = {c: _clamp(_num(w.get(c)) if (_num(w.get(c)) or 0) > 0 else PRIOR["weights"][c],
                     PRIOR["weights"][c] * W_REL_LO, PRIOR["weights"][c] * W_REL_HI)
           for c in COMPONENTS}
    for _ in range(12):
        s = sum(out.values())
        if abs(s - 1.0) < 1e-9:
            break
        out = {c: _clamp(v / s, PRIOR["weights"][c] * W_REL_LO,
                         PRIOR["weights"][c] * W_REL_HI) for c, v in out.items()}
    s = sum(out.values())
    return {c: v / s for c, v in out.items()}


def _norm_blend(b):
    pri = PRIOR["news_blend"]
    out = {k: _clamp(_num((b or {}).get(k)) if (_num((b or {}).get(k)) or 0) > 0 else pri[k],
                     pri[k] * BLEND_REL[0], pri[k] * BLEND_REL[1]) for k in pri}
    s = sum(out.values())
    return {k: v / s for k, v in out.items()}


def sanitize(params):
    """Any dict in → a complete, bounded parameter set out. Never raises."""
    p = params if isinstance(params, dict) else {}
    out = {}
    try:
        out["weights"] = _norm_weights(p.get("weights") if isinstance(p.get("weights"), dict) else {})
    except Exception:
        out["weights"] = dict(PRIOR["weights"])
    cal = p.get("calibration") if isinstance(p.get("calibration"), dict) else {}
    out["calibration"] = {}
    for h in ("7", "30"):
        c = cal.get(h) if isinstance(cal.get(h), dict) else {}
        a, b = _num(c.get("a")), _num(c.get("b"))
        out["calibration"][h] = {
            "a": _clamp(a if a is not None else 0.0, *CAL_A),
            "b": _clamp(b if b is not None else 1.0, *CAL_B)}
    out["threshold_shift"] = _clamp(_num(p.get("threshold_shift")) or 0.0, 0.0, SHIFT_MAX)
    out["timing_promotion"] = p.get("timing_promotion") is not False
    mem = {}
    if isinstance(p.get("ticker_memory"), dict):
        for t, m in list(p["ticker_memory"].items())[:400]:
            if not (isinstance(t, str) and isinstance(m, dict)):
                continue
            bull = int(_clamp(_num(m.get("bull")) or 0, 0, 2))
            bear = int(_clamp(_num(m.get("bear")) or 0, 0, 1))
            if bull or bear:
                rec = {"bull": bull, "bear": bear, "n": int(_num(m.get("n")) or 0)}
                for k in ("bull_avg", "bear_avg"):
                    v = _num(m.get(k))
                    if v is not None:
                        rec[k] = round(v, 2)
                mem[t.upper()] = rec
    out["ticker_memory"] = mem
    guards = []
    if isinstance(p.get("guards"), list):
        valid = {g[0]: g for g in _GUARD_CANDIDATES}
        for g in p["guards"][:12]:
            if isinstance(g, dict) and g.get("id") in valid:
                _, comp, cut = valid[g["id"]]
                guards.append({"id": g["id"], "component": comp, "cut": cut,
                               "n": round(_num(g.get("n")) or 0.0, 1),
                               "avg": round(_num(g.get("avg")) or 0.0, 2),
                               "t": round(_num(g.get("t")) or 0.0, 2)})
    out["guards"] = guards
    out["news_blend"] = _norm_blend(p.get("news_blend") if isinstance(p.get("news_blend"), dict) else {})
    trust = {}
    if isinstance(p.get("source_trust"), dict):
        for s, v in list(p["source_trust"].items())[:40]:
            v = _num(v)
            if isinstance(s, str) and v is not None:
                trust[s] = round(_clamp(v, *TRUST), 4)
    out["source_trust"] = trust
    geo = p.get("geo_scores") if isinstance(p.get("geo_scores"), dict) else {}
    out["geo_scores"] = {
        k: _clamp(_num(geo.get(k)) if _num(geo.get(k)) is not None else PRIOR["geo_scores"][k],
                  *GEO_BOUNDS[k]) for k in GEO_BOUNDS}
    g = _num(p.get("event_gain"))
    out["event_gain"] = _clamp(g if g is not None else 1.0, *GAIN)
    tilt = {}
    if isinstance(p.get("stb_tilt"), dict):
        for f in STB_FEATURES:
            v = _num(p["stb_tilt"].get(f))
            if v:
                tilt[f] = round(_clamp(v, -TILT_MAX, TILT_MAX), 3)
    out["stb_tilt"] = tilt
    out["meta"] = dict(p.get("meta")) if isinstance(p.get("meta"), dict) else {}
    return out


def _canon(params):
    """Rounded, order-stable form for change detection."""
    def r(o):
        if isinstance(o, dict):
            return {k: r(o[k]) for k in sorted(o) if k != "meta"}
        if isinstance(o, list):
            return [r(x) for x in o]
        if isinstance(o, float):
            return round(o, 4)
        return o
    return json.dumps(r(params), sort_keys=True)


def is_prior(params):
    return _canon(sanitize(params)) == _canon(sanitize(PRIOR))


# ─────────────────────────────────────────────────────────────────────────────
# Row preparation
# ─────────────────────────────────────────────────────────────────────────────

def intent_score(row):
    """Composite recomputed with the PRIOR weights — a definition of
    "the evidence read bullish" that does not move when the weights learn."""
    comps = row.get("components") if isinstance(row.get("components"), dict) else {}
    vals = [_num(comps.get(c)) for c in COMPONENTS]
    if all(v is not None for v in vals):
        return sum(v * PRIOR["weights"][c] for v, c in zip(vals, COMPONENTS))
    return _num(row.get("composite"))


def _split(rows, horizon, key):
    """Purged walk-forward split: train on the earliest 60% of dates, skip one
    full horizon, test on what is left. None when either side is too thin."""
    have = sorted({r["date"] for r in rows if r.get(key) is not None})
    if len(have) < 8:
        return None
    cut = have[max(0, int(len(have) * 0.6) - 1)]
    try:
        gate = (datetime.strptime(cut, "%Y-%m-%d") + timedelta(days=horizon)).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return None
    train = [r for r in rows if r.get(key) is not None and r["date"] <= cut]
    test = [r for r in rows if r.get(key) is not None and r["date"] > gate]
    if len(train) < 15 or len(test) < 10 or len({_week(r["date"]) for r in test}) < 2:
        return None
    return train, test


def _composite(row, weights):
    comps = row.get("components") if isinstance(row.get("components"), dict) else {}
    vals = [_num(comps.get(c)) for c in COMPONENTS]
    if any(v is None for v in vals):
        return None
    return sum(v * weights[c] for v, c in zip(vals, COMPONENTS))


# ─────────────────────────────────────────────────────────────────────────────
# Learners — each returns {"proposal", "status", "evidence"}
#   status: adopt | hold (evidence present, nothing to change) |
#           insufficient (not enough scored history) | rejected (failed the
#           out-of-sample test → decay toward the prior)
# ─────────────────────────────────────────────────────────────────────────────

def _weights_from_ic(ics):
    raw = {c: PRIOR["weights"][c] * _clamp(math.exp(2.0 * ics.get(c, 0.0)), 0.6, 1.5)
           for c in COMPONENTS}
    return _norm_weights(raw)


def _component_ics(rows, key, today):
    ws = evidence_weights(rows, today)
    n_eff = sum(ws)
    out = {}
    for c in COMPONENTS:
        ic = spearman([_num((r.get("components") or {}).get(c)) for r in rows],
                      [r.get(key) for r in rows])
        out[c] = (ic, shrink(ic, n_eff, 30.0) if significant(ic, n_eff) else 0.0)
    return out, n_eff


def learn_weights(rows, today):
    ev = {"horizons": {}}
    blended = {c: 0.0 for c in COMPONENTS}
    tot_w, passes, fails = 0.0, 0, 0
    for h, hw in ((7, 0.4), (30, 0.6)):
        key = "ex_%d" % h
        have = [r for r in rows if r.get(key) is not None
                and isinstance(r.get("components"), dict)]
        ics, n_eff = _component_ics(have, key, today) if have else ({}, 0.0)
        info = {"rows": len(have), "evidence": round(n_eff, 1),
                "ic": {c: (round(v[0], 3) if v[0] is not None else None)
                       for c, v in ics.items()},
                "validated": None}
        if n_eff >= 12.0:
            for c in COMPONENTS:
                blended[c] += hw * ics[c][1]
            tot_w += hw
            sp = _split(have, h, key)
            if sp:
                train, test = sp
                t_ics, _ = _component_ics(train, key, today)
                cand = _weights_from_ic({c: t_ics[c][1] for c in COMPONENTS})
                ic_new = spearman([_composite(r, cand) for r in test], [r[key] for r in test])
                ic_old = spearman([_composite(r, PRIOR["weights"]) for r in test],
                                  [r[key] for r in test])
                if ic_new is not None and ic_old is not None:
                    ok = ic_new >= ic_old + 0.01
                    info["validated"] = bool(ok)
                    info["oos_ic_learned"] = round(ic_new, 3)
                    info["oos_ic_prior"] = round(ic_old, 3)
                    passes += 1 if ok else 0
                    fails += 0 if ok else 1
        ev["horizons"][str(h)] = info
    if tot_w <= 0:
        return {"proposal": None, "status": "insufficient", "evidence": ev}
    proposal = _weights_from_ic({c: blended[c] / tot_w for c in COMPONENTS})
    if fails:
        return {"proposal": None, "status": "rejected", "evidence": ev}
    if not passes:
        return {"proposal": None, "status": "insufficient", "evidence": ev}
    return {"proposal": proposal, "status": "adopt", "evidence": ev}


def fit_calibration(points, k_a=0.3, k_b=0.3):
    """MAP fit of p' = sigmoid(a + b*logit(p)) with Gaussian priors centred on
    the identity (a=0, b=1). points: [(prob 0..1, outcome 0/1, weight)]."""
    pts = [(_logit(p), y, w) for p, y, w in points if p is not None and w > 0]
    a, b = 0.0, 1.0
    if not pts:
        return a, b
    for _ in range(40):
        ga, gb = a / (k_a ** 2), (b - 1.0) / (k_b ** 2)
        haa, hab, hbb = 1.0 / (k_a ** 2), 0.0, 1.0 / (k_b ** 2)
        for x, y, w in pts:
            q = _sigmoid(a + b * x)
            d = w * (q - y)
            ga += d
            gb += d * x
            s = w * q * (1.0 - q)
            haa += s
            hab += s * x
            hbb += s * x * x
        det = haa * hbb - hab * hab
        if det <= 1e-12:
            break
        da = (hbb * ga - hab * gb) / det
        db = (haa * gb - hab * ga) / det
        a, b = a - da, b - db
        if abs(da) + abs(db) < 1e-7:
            break
    return _clamp(a, *CAL_A), _clamp(b, *CAL_B)


def _brier(points, a, b):
    num = den = 0.0
    for p, y, w in points:
        q = _sigmoid(a + b * _logit(p))
        num += w * (q - y) ** 2
        den += w
    return num / den if den > 0 else None


def learn_calibration(rows, today):
    """Stated probability of a gain vs how often the gain happened."""
    out, ev = {}, {}
    status = "insufficient"
    for h in (7, 30):
        pk, ok = "p_raw_%d" % h, "outcome_%d" % h
        have = [r for r in rows if r.get(pk) is not None and r.get(ok) is not None]
        ws = evidence_weights(have, today) if have else []
        n_eff = sum(ws)
        info = {"rows": len(have), "evidence": round(n_eff, 1), "validated": None}
        ev[str(h)] = info
        if n_eff < 12.0:
            continue
        mk = lambda rs, wts: [(r[pk] / 100.0, 1.0 if r[ok] > 0 else 0.0, w)
                              for r, w in zip(rs, wts)]
        sp = _split(have, h, ok)
        if not sp:
            continue
        train, test = sp
        a_t, b_t = fit_calibration(mk(train, evidence_weights(train, today)))
        tp = mk(test, [1.0] * len(test))
        b_new, b_old = _brier(tp, a_t, b_t), _brier(tp, 0.0, 1.0)
        info["oos_brier_learned"] = round(b_new, 4)
        info["oos_brier_stated"] = round(b_old, 4)
        if b_new <= b_old - 0.002:
            info["validated"] = True
            a, b = fit_calibration(mk(have, ws))
            out[str(h)] = {"a": a, "b": b}
            status = "adopt"
        else:
            info["validated"] = False
            if status != "adopt":
                status = "rejected"
    return {"proposal": out or None, "status": status, "evidence": ev}


def _intent_rows(rows, side):
    out = []
    for r in rows:
        s = r.get("intent")
        if s is None:
            continue
        if (side == "bull" and s >= BUY_INTENT) or (side == "bear" and s < SELL_INTENT):
            out.append(r)
    return out


def _best_horizon(rows, today, min_eff=8.0):
    """(mean excess, t, evidence, horizon) on 30d when there is enough of it,
    else 7d, else None."""
    for h in (30, 7):
        key = "ex_%d" % h
        have = [r for r in rows if r.get(key) is not None]
        if not have:
            continue
        mean, t, n_eff = wmean_t([r[key] for r in have], evidence_weights(have, today))
        if n_eff >= min_eff and t is not None:
            return mean, t, n_eff, h
    return None


def learn_threshold(rows, today, current):
    """Raise the bullish bar when bullish reads lag the index; relax it when
    they stop lagging. Between the two lines the current setting stands."""
    res = _best_horizon(_intent_rows(rows, "bull"), today)
    if res is None:
        return {"proposal": None, "status": "insufficient", "evidence": {}}
    mean, t, n_eff, h = res
    ev = {"avg_excess_pct": round(mean, 2), "t": round(t, 2),
          "evidence": round(n_eff, 1), "horizon": h}
    if t <= -2.0:
        target = _clamp(round(1.5 * (-t - 1.0)), 0.0, SHIFT_MAX)
        return {"proposal": max(target, 1.0), "status": "adopt", "evidence": ev}
    if t > -1.0:
        return {"proposal": 0.0, "status": "adopt", "evidence": ev}
    return {"proposal": current, "status": "hold", "evidence": ev}


def learn_timing_promotion(rows, today, current, meta):
    """Suspend the ACCUMULATE→BUY promotion when promoted calls lag."""
    promoted = [r for r in rows if r.get("base_action") == "ACCUMULATE"
                and r.get("action") == "BUY"]
    res = _best_horizon(promoted, today)
    ev = {"promoted_rows": len(promoted)}
    since = meta.get("promotion_off_since")
    if current is False and since and _age_days(since, today) >= 45:
        ev["note"] = "suspension expired — promotion back on trial"
        return {"proposal": True, "status": "adopt", "evidence": ev}
    if res is None:
        return {"proposal": current, "status": "insufficient", "evidence": ev}
    mean, t, n_eff, h = res
    ev.update({"avg_excess_pct": round(mean, 2), "t": round(t, 2),
               "evidence": round(n_eff, 1), "horizon": h})
    if t <= -2.0:
        return {"proposal": False, "status": "adopt", "evidence": ev}
    if t > -1.0:
        return {"proposal": True, "status": "adopt", "evidence": ev}
    return {"proposal": current, "status": "hold", "evidence": ev}


def learn_ticker_memory(rows, today):
    """A name the system keeps getting wrong, in the same direction, across
    separate weeks. Recomputed from scratch every cycle, so a name clears
    itself as soon as the record stops supporting the entry."""
    by = {}
    for r in rows:
        by.setdefault(r["ticker"], []).append(r)
    mem = {}
    for t, rs in by.items():
        entry = {}
        for side, sign in (("bull", 1.0), ("bear", -1.0)):
            side_rows = _intent_rows(rs, side)
            vals = []
            for r in side_rows:
                ex = r.get("ex_30") if r.get("ex_30") is not None else r.get("ex_7")
                if ex is not None:
                    vals.append((r, sign * ex))
            if len(vals) < 3:
                continue
            weeks = {_week(r["date"]) for r, _ in vals}
            if len(weeks) < 2:
                continue
            ws = evidence_weights([r for r, _ in vals], today)
            sw = sum(ws)
            avg = sum(v * w for (_, v), w in zip(vals, ws)) / (sw + 2.0)
            if side == "bull":
                level = 2 if (len(vals) >= 6 and len(weeks) >= 3 and avg <= -6.0) else \
                        1 if avg <= -3.0 else 0
            else:
                level = 1 if avg <= -3.0 else 0
            if level:
                entry[side] = level
                entry["n"] = max(entry.get("n", 0), len(vals))
                # Signed so that negative always means "the call was wrong".
                entry[side + "_avg"] = round(avg, 2)
        if entry:
            mem[t] = {"bull": entry.get("bull", 0), "bear": entry.get("bear", 0),
                      "n": entry.get("n", 0),
                      "bull_avg": entry.get("bull_avg"), "bear_avg": entry.get("bear_avg")}
    return {"proposal": mem, "status": "adopt", "evidence": {"tickers": len(mem)}}


def learn_guards(rows, today, current):
    """Conditions under which bullish reads have reliably lost to the index.
    A dozen candidates are tested at once, so the bar is set for that many
    tries (t <= -2.7), and the later half of the history must agree."""
    bull = [r for r in _intent_rows(rows, "bull") if r.get("ex_30") is not None]
    active = {g["id"] for g in current}
    out, tested = [], 0
    dates = sorted({r["date"] for r in bull})
    mid = dates[len(dates) // 2] if dates else None
    for gid, comp, cut in _GUARD_CANDIDATES:
        sub = [r for r in bull if _num((r.get("components") or {}).get(comp)) is not None
               and _num(r["components"][comp]) <= cut]
        rest = [r for r in bull if r not in sub]
        if len(sub) < 12:
            continue
        tested += 1
        mean, t, n_eff = wmean_t([r["ex_30"] for r in sub], evidence_weights(sub, today))
        if t is None or n_eff < 15.0:
            continue
        rest_mean = (sum(r["ex_30"] for r in rest) / len(rest)) if rest else 0.0
        late = [r["ex_30"] for r in sub if mid and r["date"] > mid]
        late_ok = len(late) >= 5 and sum(late) / len(late) < 0
        bar = -1.5 if gid in active else -2.7     # hysteresis for a live guard
        if mean <= -2.0 and t <= bar and mean < rest_mean and late_ok:
            out.append({"id": gid, "component": comp, "cut": cut,
                        "n": round(n_eff, 1), "avg": round(mean, 2), "t": round(t, 2)})
    status = "adopt" if (tested or current) else "insufficient"
    return {"proposal": out, "status": status,
            "evidence": {"candidates_tested": tested, "bullish_rows": len(bull)}}


def learn_news(news_rows, market_rows, today):
    """Which part of the news read predicted the move: the stock's own
    headlines, the sector tone or the market tape; and which sources."""
    ev = {}
    ics = {}
    for feat, name in (("stock_sentiment", "stock"), ("sector_score", "sector")):
        acc, wsum = 0.0, 0.0
        for h, hw in ((3, 0.5), (7, 0.5)):
            key = "ex_%d" % h
            have = [r for r in news_rows if r.get(key) is not None and r.get(feat) is not None]
            n_eff = sum(evidence_weights(have, today)) if have else 0.0
            ic = spearman([r[feat] for r in have], [r[key] for r in have]) if have else None
            ev["%s_%dd" % (name, h)] = {"rows": len(have), "evidence": round(n_eff, 1),
                                        "ic": round(ic, 3) if ic is not None else None}
            if ic is not None and n_eff >= 15.0:
                acc += hw * (shrink(ic, n_eff, 40.0) if significant(ic, n_eff) else 0.0)
                wsum += hw
        if wsum:
            ics[name] = acc / wsum
    have = [r for r in market_rows if r.get("outcome_3") is not None
            and r.get("market_score") is not None]
    n_eff = sum(evidence_weights(have, today)) if have else 0.0
    ic = spearman([r["market_score"] for r in have], [r["outcome_3"] for r in have]) if have else None
    ev["market_3d"] = {"rows": len(have), "evidence": round(n_eff, 1),
                       "ic": round(ic, 3) if ic is not None else None}
    if ic is not None and n_eff >= 15.0:
        ics["market"] = shrink(ic, n_eff, 40.0) if significant(ic, n_eff) else 0.0
    blend = None
    if any(abs(v) > 1e-9 for v in ics.values()):
        pri = PRIOR["news_blend"]
        blend = _norm_blend({k: pri[k] * _clamp(math.exp(3.0 * ics.get(k, 0.0)), *BLEND_REL)
                             for k in pri})
    # Per-source trust.
    per = {}
    for r in news_rows:
        if r.get("ex_3") is None or not isinstance(r.get("sources"), dict):
            continue
        for s, v in r["sources"].items():
            v = _num(v)
            if v is not None:
                per.setdefault(s, []).append((r, v))
    trust = {}
    for s, items in per.items():
        if len(items) < 25:
            continue
        rs = [r for r, _ in items]
        n_eff = sum(evidence_weights(rs, today))
        ic = spearman([v for _, v in items], [r["ex_3"] for r in rs])
        if ic is None or n_eff < 10.0 or not significant(ic, n_eff):
            continue
        trust[s] = round(_clamp(1.0 + 2.5 * shrink(ic, n_eff, 40.0), *TRUST), 4)
        ev.setdefault("sources", {})[s] = {"rows": len(items), "ic": round(ic, 3)}
    status = "adopt" if (blend or trust) else "insufficient"
    return {"proposal": {"news_blend": blend, "source_trust": trust},
            "status": status, "evidence": ev}


def learn_market(market_rows, today):
    """Is the geopolitical alarm actually followed by a weaker index? And do
    event tilts point the way the index then moved?"""
    ev, geo = {}, {}
    for level, (lo, hi) in GEO_BOUNDS.items():
        have = [r for r in market_rows if r.get("geo_level") == level
                and r.get("outcome_7") is not None]
        mean, _t, n_eff = wmean_t([r["outcome_7"] for r in have],
                                  evidence_weights(have, today)) if have else (None, None, 0.0)
        ev[level] = {"days": len(have), "evidence": round(n_eff, 1),
                     "avg_index_7d_pct": round(mean, 2) if mean is not None else None}
        if mean is None or n_eff < 8.0:
            continue
        # Alarm on, index did not fall → the alarm is carrying too much weight.
        geo[level] = (lo + (hi - lo) * n_eff / (n_eff + 10.0)) if mean >= -0.25 else lo
    gain = None
    have = [r for r in market_rows if r.get("outcome_3") is not None and r.get("event_adj")]
    if len(have) >= 15:
        n_eff = sum(evidence_weights(have, today))
        ic = spearman([r["event_adj"] for r in have], [r["outcome_3"] for r in have])
        ev["event"] = {"days": len(have), "ic": round(ic, 3) if ic is not None else None}
        if ic is not None and significant(ic, n_eff):
            gain = _clamp(1.0 + 2.0 * shrink(ic, n_eff, 30.0), *GAIN)
    status = "adopt" if (geo or gain is not None) else "insufficient"
    return {"proposal": {"geo_scores": geo or None, "event_gain": gain},
            "status": status, "evidence": ev}


def learn_stb(stb_rows, today):
    """Which pick features went with the picks that beat the index."""
    ev, tilt = {"features": {}, "entry_calls": {}}, {}
    for f in STB_FEATURES:
        acc, wsum = 0.0, 0.0
        for h, hw in ((7, 0.2), (30, 0.4), (60, 0.4)):
            key = "ex_%d" % h
            have = [r for r in stb_rows if r.get(key) is not None and _num(r.get(f)) is not None]
            if not have:
                continue
            n_eff = sum(evidence_weights(have, today))
            ic = spearman([_num(r[f]) for r in have], [r[key] for r in have])
            ev["features"].setdefault(f, {})[str(h)] = {
                "rows": len(have), "evidence": round(n_eff, 1),
                "ic": round(ic, 3) if ic is not None else None}
            if ic is not None and n_eff >= 12.0:
                acc += hw * (shrink(ic, n_eff, 40.0) if significant(ic, n_eff) else 0.0)
                wsum += hw
        if wsum:
            v = _clamp(20.0 * acc / wsum, -TILT_MAX, TILT_MAX)
            if abs(v) >= 0.05:
                tilt[f] = round(v, 3)
    for call in ("BUY_NOW", "ACCUMULATE", "WAIT", "AVOID"):
        rs = [r for r in stb_rows if r.get("entry_call") == call]
        row = {"picks": len(rs)}
        for h in (7, 30, 60):
            vals = [r["ex_%d" % h] for r in rs if r.get("ex_%d" % h) is not None]
            if vals:
                row["avg_excess_%dd_pct" % h] = round(sum(vals) / len(vals), 2)
                row["scored_%dd" % h] = len(vals)
        ev["entry_calls"][call] = row
    any_ev = any(v for v in ev["features"].values())
    return {"proposal": tilt, "status": "adopt" if any_ev and tilt else
            ("hold" if any_ev else "insufficient"), "evidence": ev}


# ─────────────────────────────────────────────────────────────────────────────
# Rollback — adopted weights / calibration re-tested on rows after adoption
# ─────────────────────────────────────────────────────────────────────────────

def check_rollback(active, rows, today):
    """Returns the list of learners ("weights", "calibration") whose adopted
    values did worse than the prior on rows dated after their adoption."""
    out = []
    meta = active.get("meta") or {}
    since = meta.get("weights_since")
    if since and _canon({"w": active["weights"]}) != _canon({"w": PRIOR["weights"]}):
        for h in (30, 7):
            key = "ex_%d" % h
            post = [r for r in rows if r["date"] > since and r.get(key) is not None]
            if len(post) < 12 or sum(evidence_weights(post, today)) < 6.0:
                continue
            ic_a = spearman([_composite(r, active["weights"]) for r in post], [r[key] for r in post])
            ic_p = spearman([_composite(r, PRIOR["weights"]) for r in post], [r[key] for r in post])
            if ic_a is not None and ic_p is not None and ic_a < ic_p - 0.02:
                out.append("weights")
            break
    since = meta.get("calibration_since")
    if since:
        for h in ("30", "7"):
            c = active["calibration"][h]
            if abs(c["a"]) < 1e-6 and abs(c["b"] - 1.0) < 1e-6:
                continue
            pk, ok = "p_raw_%s" % h, "outcome_%s" % h
            post = [r for r in rows if r["date"] > since and r.get(pk) is not None
                    and r.get(ok) is not None]
            if len(post) < 12 or sum(evidence_weights(post, today)) < 6.0:
                continue
            pts = [(r[pk] / 100.0, 1.0 if r[ok] > 0 else 0.0, 1.0) for r in post]
            if _brier(pts, c["a"], c["b"]) > _brier(pts, 0.0, 1.0) + 0.002:
                out.append("calibration")
                break
    return out


# ─────────────────────────────────────────────────────────────────────────────
# One learning cycle (pure: rows in → new parameters + what changed)
# ─────────────────────────────────────────────────────────────────────────────

def _step(cur, target):
    new = cur + STEP * (target - cur)
    return target if abs(target - new) < 1e-3 else new


def run_learners(active, verdict_rows, stb_rows, news_rows, market_rows,
                 bench=None, today=None):
    """Returns (new_params, changes[], report{}). Never raises on bad rows."""
    today = today or datetime.utcnow().strftime("%Y-%m-%d")
    cur = sanitize(active)
    new = json.loads(json.dumps(cur))
    meta = new["meta"]
    changes, report = [], {}

    vr = [dict(r) for r in verdict_rows if isinstance(r, dict) and r.get("date") and r.get("ticker")]
    for r in vr:
        r["ticker"] = str(r["ticker"]).upper()
        r["intent"] = intent_score(r)
        p30 = _num(r.get("prob_up_30_raw"))
        r["p_raw_30"] = p30 if p30 is not None else _num(r.get("prob_up_30"))
        r["p_raw_7"] = _num(r.get("prob_up_7_raw"))
    add_excess(vr, (7, 30), bench)
    sr = add_excess([dict(r) for r in stb_rows if isinstance(r, dict) and r.get("date")],
                    (7, 30, 60), bench)
    nr = add_excess([dict(r) for r in news_rows if isinstance(r, dict) and r.get("date")],
                    (1, 3, 7), bench)
    mr = [dict(r) for r in market_rows if isinstance(r, dict) and r.get("date")]

    def cooling(name):
        until = meta.get(name + "_cooldown_until")
        return bool(until and until > today)

    # Rollback first: a learner that just failed live does not re-adopt today.
    for name in check_rollback(cur, vr, today):
        if name == "weights":
            new["weights"] = dict(PRIOR["weights"])
        else:
            new["calibration"] = json.loads(json.dumps(PRIOR["calibration"]))
        meta[name + "_cooldown_until"] = (
            datetime.strptime(today, "%Y-%m-%d") + timedelta(days=30)).strftime("%Y-%m-%d")
        meta.pop(name + "_since", None)
        changes.append("%s rolled back to the baseline: did worse than the baseline on "
                       "calls made after adoption. Re-learning paused 30 days." % name.capitalize())

    # 1. Component weights
    res = learn_weights(vr, today)
    report["weights"] = {"status": res["status"], "evidence": res["evidence"]}
    if cooling("weights"):
        report["weights"]["status"] = "cooldown"
    elif res["status"] == "adopt":
        before = dict(new["weights"])
        new["weights"] = _norm_weights({c: _step(before[c], res["proposal"][c]) for c in COMPONENTS})
        if _canon({"w": new["weights"]}) != _canon({"w": before}):
            meta.setdefault("weights_since", today)
            moved = sorted(COMPONENTS, key=lambda c: -abs(new["weights"][c] - before[c]))[:2]
            changes.append("Component weights re-tuned: " + ", ".join(
                "%s %.0f%%→%.0f%%" % (c, before[c] * 100, new["weights"][c] * 100) for c in moved))
    elif res["status"] == "rejected" and not is_prior({"weights": new["weights"]}):
        before = dict(new["weights"])
        new["weights"] = _norm_weights({c: _step(before[c], PRIOR["weights"][c]) for c in COMPONENTS})
        changes.append("Component weights eased back toward the baseline: the learned mix "
                       "failed its out-of-sample test.")

    # 2. Probability calibration
    res = learn_calibration(vr, today)
    report["calibration"] = {"status": res["status"], "evidence": res["evidence"]}
    if cooling("calibration"):
        report["calibration"]["status"] = "cooldown"
    else:
        for h in ("7", "30"):
            c = new["calibration"][h]
            tgt = (res["proposal"] or {}).get(h)
            validated = (res["evidence"].get(h) or {}).get("validated")
            if tgt:
                a, b = _step(c["a"], tgt["a"]), _step(c["b"], tgt["b"])
            elif validated is False:
                a, b = _step(c["a"], 0.0), _step(c["b"], 1.0)
            else:
                continue
            if abs(a - c["a"]) > 1e-4 or abs(b - c["b"]) > 1e-4:
                new["calibration"][h] = {"a": _clamp(a, *CAL_A), "b": _clamp(b, *CAL_B)}
                meta.setdefault("calibration_since", today)
                p55 = _sigmoid(a + b * _logit(0.55)) * 100
                changes.append("%s-day probability calibration updated: a stated 55%% now reads %.0f%%."
                               % (h, p55))

    # 3. Bullish threshold
    res = learn_threshold(vr, today, new["threshold_shift"])
    report["threshold"] = {"status": res["status"], "evidence": res["evidence"]}
    if res["status"] == "adopt":
        before = new["threshold_shift"]
        tgt = float(res["proposal"])
        nxt = before + _clamp(tgt - before, -1.0, 1.0)      # one point per cycle
        if abs(nxt - before) > 1e-6:
            new["threshold_shift"] = _clamp(nxt, 0.0, SHIFT_MAX)
            changes.append("Bullish threshold %s by %.0f point (now +%.0f): bullish reads %s the index."
                           % ("raised" if nxt > before else "lowered", abs(nxt - before),
                              new["threshold_shift"], "lagged" if nxt > before else "no longer lag"))

    # 4. Entry-timing promotion
    res = learn_timing_promotion(vr, today, new["timing_promotion"], meta)
    report["timing_promotion"] = {"status": res["status"], "evidence": res["evidence"]}
    if res["status"] == "adopt" and bool(res["proposal"]) != new["timing_promotion"]:
        new["timing_promotion"] = bool(res["proposal"])
        if new["timing_promotion"]:
            meta.pop("promotion_off_since", None)
            changes.append("Entry-timing promotion to BUY re-enabled.")
        else:
            meta["promotion_off_since"] = today
            changes.append("Entry-timing promotion to BUY suspended: promoted calls lagged the index.")

    # 5. Ticker memory
    res = learn_ticker_memory(vr, today)
    report["ticker_memory"] = {"status": res["status"], "evidence": res["evidence"]}
    before = new["ticker_memory"]
    after = sanitize({"ticker_memory": res["proposal"]})["ticker_memory"]
    added = sorted(set(after) - set(before))
    cleared = sorted(set(before) - set(after))
    new["ticker_memory"] = after
    if added:
        changes.append("Repeat-miss memory added: " + ", ".join(added[:8]))
    if cleared:
        changes.append("Repeat-miss memory cleared: " + ", ".join(cleared[:8]))

    # 6. Learned guards
    res = learn_guards(vr, today, new["guards"])
    report["guards"] = {"status": res["status"], "evidence": res["evidence"]}
    if res["status"] == "adopt":
        before_ids = {g["id"] for g in new["guards"]}
        new["guards"] = sanitize({"guards": res["proposal"]})["guards"]
        after_ids = {g["id"] for g in new["guards"]}
        for gid in sorted(after_ids - before_ids):
            changes.append("New guard: bullish reads with %s are stepped down one notch." % gid)
        for gid in sorted(before_ids - after_ids):
            changes.append("Guard retired: %s no longer loses reliably." % gid)

    # 7. News
    res = learn_news(nr, mr, today)
    report["news"] = {"status": res["status"], "evidence": res["evidence"]}
    if res["status"] == "adopt":
        blend = res["proposal"].get("news_blend")
        if blend:
            before = dict(new["news_blend"])
            new["news_blend"] = _norm_blend({k: _step(before[k], blend[k]) for k in before})
            if _canon(new["news_blend"]) != _canon(before):
                changes.append("News blend re-tuned: stock %.0f%% / market %.0f%% / sector %.0f%%." % (
                    new["news_blend"]["stock"] * 100, new["news_blend"]["market"] * 100,
                    new["news_blend"]["sector"] * 100))
        trust = res["proposal"].get("source_trust") or {}
        merged = {}
        for s in set(trust) | set(new["source_trust"]):
            v = _step(new["source_trust"].get(s, 1.0), trust.get(s, 1.0))
            if abs(v - 1.0) >= 0.01:
                merged[s] = round(_clamp(v, *TRUST), 4)
        if _canon(merged) != _canon(new["source_trust"]):
            new["source_trust"] = merged
            changes.append("News source trust updated: " + ", ".join(
                "%s ×%.2f" % (s, v) for s, v in sorted(merged.items())[:5]) if merged
                else "News source trust reset to neutral.")

    # 8. Market / geopolitics / events
    res = learn_market(mr, today)
    report["market"] = {"status": res["status"], "evidence": res["evidence"]}
    if res["status"] == "adopt":
        for level, tgt in (res["proposal"].get("geo_scores") or {}).items():
            before = new["geo_scores"][level]
            nxt = _clamp(_step(before, tgt), *GEO_BOUNDS[level])
            if abs(nxt - before) >= 0.05:
                new["geo_scores"][level] = nxt
                changes.append("Geopolitical %s reading re-weighted: macro score %.0f→%.0f."
                               % (level, before, nxt))
        gain = res["proposal"].get("event_gain")
        if gain is not None:
            before = new["event_gain"]
            nxt = _clamp(_step(before, gain), *GAIN)
            if abs(nxt - before) >= 0.01:
                new["event_gain"] = nxt
                changes.append("Event-reaction gain %.2f→%.2f." % (before, nxt))

    # 9. Symbols to Buy
    res = learn_stb(sr, today)
    report["stb"] = {"status": res["status"], "evidence": res["evidence"]}
    if res["status"] in ("adopt", "hold"):
        merged = {}
        for f in STB_FEATURES:
            v = _step(new["stb_tilt"].get(f, 0.0), (res["proposal"] or {}).get(f, 0.0))
            if abs(v) >= 0.05:
                merged[f] = round(_clamp(v, -TILT_MAX, TILT_MAX), 3)
        if _canon(merged) != _canon(new["stb_tilt"]):
            new["stb_tilt"] = merged
            changes.append("Pick ranking tilt updated: " + (", ".join(
                "%s %+.1f" % (f, v) for f, v in merged.items()) or "neutral"))

    new = sanitize(new)
    report["rows"] = {
        "verdicts": len(vr),
        "verdicts_scored_7d": sum(1 for r in vr if r.get("outcome_7") is not None),
        "verdicts_scored_30d": sum(1 for r in vr if r.get("outcome_30") is not None),
        "stb_picks": len(sr),
        "stb_scored_7d": sum(1 for r in sr if r.get("outcome_7") is not None),
        "news_reads": len(nr),
        "news_scored_3d": sum(1 for r in nr if r.get("outcome_3") is not None),
        "market_days": len(mr),
        "benchmark": bool(bench is not None and bench.ok()),
    }
    return new, changes, report


# ─────────────────────────────────────────────────────────────────────────────
# Persistence
# ─────────────────────────────────────────────────────────────────────────────

def _conn():
    conn = sqlite3.connect(os.environ.get("DB_PATH", "predictions.db"), timeout=30)
    conn.execute("""CREATE TABLE IF NOT EXISTS learning_state (
        version INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        params TEXT NOT NULL,
        changes TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS learning_meta (
        key TEXT PRIMARY KEY, value TEXT)""")
    return conn


def _load_active():
    """(params, version). The priors at version 0 when nothing is stored."""
    conn = None
    try:
        conn = _conn()
        row = conn.execute(
            "SELECT version, params FROM learning_state ORDER BY version DESC LIMIT 1").fetchone()
        if row:
            return sanitize(json.loads(row[1])), int(row[0])
    except Exception:
        pass
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
    return sanitize(PRIOR), 0


def active_params(fresh=False):
    """The parameter set every engine reads. Cached; never raises; the priors
    whenever learning is off or the store cannot be read."""
    if not ENABLED:
        p = sanitize(PRIOR)
        p["version"] = 0
        return p
    now = time.time()
    if not fresh and _cache["params"] is not None and now - _cache["ts"] < _CACHE_TTL:
        return _cache["params"]
    try:
        params, version = _load_active()
    except Exception:
        params, version = sanitize(PRIOR), 0
    params["version"] = version
    _cache.update(ts=now, params=params, version=version)
    return params


def _read_ledgers():
    from predictions import verdict_ledger as vl
    conn = None
    out = {"verdict": [], "stb": [], "news": [], "market": []}
    try:
        conn = vl._conn()
        for name, table in (("verdict", "verdict_ledger"), ("stb", "stb_pick_ledger"),
                            ("news", "news_ledger"), ("market", "market_ledger")):
            cur = conn.execute("SELECT * FROM %s" % table)
            cols = [d[0] for d in cur.description]
            for row in cur.fetchall():
                rec = dict(zip(cols, row))
                for jcol in ("components", "sources"):
                    if jcol in rec:
                        try:
                            rec[jcol] = json.loads(rec[jcol] or "{}")
                        except (TypeError, ValueError):
                            rec[jcol] = {}
                out[name].append(rec)
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
    return out


def run_cycle(benchmark_series=None, today=None):
    """Score the market ledger, run every learner, store a new version when
    anything changed. Returns a summary dict. Never raises."""
    summary = {"ok": False, "ran_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")}
    if not ENABLED:
        summary["note"] = "learning disabled (LEARNING_ENABLED=0)"
        return summary
    if not _lock.acquire(blocking=False):
        summary["note"] = "cycle already running"
        return summary
    conn = None
    try:
        today = today or datetime.utcnow().strftime("%Y-%m-%d")
        bench = Bench(benchmark_series, today) if benchmark_series else None
        if bench is not None and bench.ok():
            try:
                from predictions.verdict_ledger import score_market
                summary["market_rows_scored"] = score_market(bench.series, as_of=today)
            except Exception:
                pass
        rows = _read_ledgers()
        active, version = _load_active()
        new, changes, report = run_learners(
            active, rows["verdict"], rows["stb"], rows["news"], rows["market"],
            bench=bench, today=today)
        conn = _conn()
        with conn:
            if _canon(new) != _canon(active):
                cur = conn.execute(
                    "INSERT INTO learning_state (created_at, params, changes) VALUES (?, ?, ?)",
                    (summary["ran_at"], json.dumps(new), json.dumps(changes)))
                version = int(cur.lastrowid)
                conn.execute("DELETE FROM learning_state WHERE version <= ?", (version - 300,))
            elif new.get("meta") != active.get("meta") and version:
                conn.execute("UPDATE learning_state SET params = ? WHERE version = ?",
                             (json.dumps(new), version))
            conn.execute("INSERT OR REPLACE INTO learning_meta (key, value) VALUES ('last_cycle', ?)",
                         (json.dumps({"ran_at": summary["ran_at"], "report": report,
                                      "changes": changes, "version": version}),))
        _cache["ts"] = 0.0
        summary.update(ok=True, version=version, changes=changes,
                       changed=bool(changes), rows=report.get("rows"))
    except Exception as e:
        summary["error"] = str(e)[:300]
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
        _lock.release()
    return summary


_STATUS_TEXT = {
    "adopt": "Learning",
    "hold": "Evidence in — no change warranted",
    "insufficient": "Collecting evidence",
    "rejected": "Learned version failed its out-of-sample test — baseline kept",
    "cooldown": "Rolled back — re-learning paused",
}


def state_report():
    """Everything the UI / health endpoint needs. Never raises."""
    out = {"ok": True, "enabled": ENABLED}
    try:
        params = active_params(fresh=True)
        out["version"] = params.get("version", 0)
        out["at_baseline"] = is_prior(params)
        out["params"] = {k: v for k, v in params.items() if k not in ("meta", "version")}
        out["baseline"] = {"weights": PRIOR["weights"], "news_blend": PRIOR["news_blend"],
                           "geo_scores": PRIOR["geo_scores"]}
        conn = _conn()
        try:
            row = conn.execute("SELECT value FROM learning_meta WHERE key='last_cycle'").fetchone()
            last = json.loads(row[0]) if row else {}
            hist = conn.execute(
                "SELECT version, created_at, changes FROM learning_state "
                "ORDER BY version DESC LIMIT 25").fetchall()
        finally:
            conn.close()
        out["last_cycle_at"] = last.get("ran_at")
        rep = last.get("report") or {}
        out["rows"] = rep.get("rows")
        out["learners"] = {
            name: {"status": (rep.get(name) or {}).get("status", "insufficient"),
                   "status_text": _STATUS_TEXT.get((rep.get(name) or {}).get("status", "insufficient")),
                   "evidence": (rep.get(name) or {}).get("evidence")}
            for name in ("weights", "calibration", "threshold", "timing_promotion",
                         "ticker_memory", "guards", "news", "market", "stb")}
        out["history"] = [{"version": v, "at": at, "changes": json.loads(ch or "[]")}
                          for v, at, ch in hist]
    except Exception as e:
        out["ok"] = False
        out["error"] = str(e)[:200]
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Application helpers (called by the engines; all fail-safe)
# ─────────────────────────────────────────────────────────────────────────────

def _cal_for_days(cal, days):
    """Calibration (a, b) for a forecast horizon: 7-day map scaled in below a
    week, interpolated to the 30-day map, 30-day map beyond."""
    c7, c30 = cal["7"], cal["30"]
    if days <= 7:
        s = max(0.0, days / 7.0)
        return c7["a"] * s, 1.0 + (c7["b"] - 1.0) * s
    if days >= 30:
        return c30["a"], c30["b"]
    f = (days - 7.0) / 23.0
    return c7["a"] + (c30["a"] - c7["a"]) * f, c7["b"] + (c30["b"] - c7["b"]) * f


def calibrate_forecast(forecast, params=None):
    """Apply the learned probability calibration to a forecast in place.
    The model's own number is kept as prob_up_raw. Identity = no change."""
    try:
        if not isinstance(forecast, dict) or not isinstance(forecast.get("forecasts"), list):
            return forecast
        p = sanitize(params if params is not None else active_params())
        cal = p["calibration"]
        identity = all(abs(cal[h]["a"]) < 1e-6 and abs(cal[h]["b"] - 1.0) < 1e-6 for h in cal)
        for f in forecast["forecasts"]:
            if not isinstance(f, dict):
                continue
            raw = _num(f.get("prob_up_raw"))
            if raw is None:
                raw = _num(f.get("prob_up"))
            days = _num(f.get("days"))
            if raw is None or days is None or not (0.0 <= raw <= 100.0):
                continue
            f["prob_up_raw"] = raw
            if identity:
                continue
            a, b = _cal_for_days(cal, days)
            q = round(_sigmoid(a + b * _logit(raw / 100.0)) * 100.0, 1)
            f["prob_up"] = q
            if "prob_down" in f:
                f["prob_down"] = round(100.0 - q, 1)
        if not identity:
            adj = forecast.get("adjustments")
            if isinstance(adj, dict):
                adj["learned_calibration"] = True
    except Exception:
        pass
    return forecast


def source_trust(source):
    """Multiplier on a headline's weight from its source's track record."""
    try:
        v = active_params()["source_trust"].get(source)
        return float(v) if v else 1.0
    except Exception:
        return 1.0


def stb_edges(picks, params=None):
    """{ticker: learned rank edge in confidence points}. Empty when no tilt
    has been learned. z-scores are taken within the list being ranked."""
    try:
        tilt = sanitize(params if params is not None else active_params())["stb_tilt"]
        if not tilt or not picks:
            return {}
        def feat(p, f):
            if f == "timing_score":
                return _num((p.get("timing") or {}).get("timing_score"))
            if f == "composite":
                return _num((p.get("system_verdict") or {}).get("score"))
            return _num(p.get(f))
        edges = {}
        for f, pts in tilt.items():
            vals = [feat(p, f) for p in picks]
            have = [v for v in vals if v is not None]
            if len(have) < 5:
                continue
            mean = sum(have) / len(have)
            sd = math.sqrt(sum((v - mean) ** 2 for v in have) / len(have))
            if sd <= 0:
                continue
            for p, v in zip(picks, vals):
                if v is None:
                    continue
                t = str(p.get("ticker") or "").upper()
                edges[t] = edges.get(t, 0.0) + pts * _clamp((v - mean) / sd, -2.0, 2.0)
        return {t: round(_clamp(e, -2 * TILT_MAX, 2 * TILT_MAX), 2) for t, e in edges.items()}
    except Exception:
        return {}
