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
            stop / target distances learned from replayed price paths
  Signals   trust in each of the 14 entry-timing signals, scored one by one
  Regime    a separate component-weight set for each market regime, kept only
            when it beats the all-weather set in that regime out of sample
  Confidence  a model of "calls like this one have been right x% of the
            time", used to scale conviction
  Evidence  years of point-in-time replayed reads (predictions.replay) sit
            beside the live ledgers, at half weight, for the inputs that can
            be replayed honestly (price-based ones only)

Discipline (this is what keeps "learning" from being curve-fitting):
  * Outcomes are measured against the index, so a falling market is not
    mistaken for bad stock calls (nor a rising one for skill).
  * Rows from the same week overlap heavily; evidence is counted per week
    cluster (sum of sqrt(rows per week)), not per row.
  * Every estimate is shrunk toward the hand-set prior in proportion to how
    little evidence there is. No evidence = exactly the prior.
  * Weights and calibration must also win a purged walk-forward test (train
    on the past, embargo one horizon, test on the future) before adoption.
  * Champion / challenger: a new weight set that passes the walk-forward
    test is not adopted yet. It runs in shadow beside the live set and is
    promoted only after it has beaten the live set on live calls made AFTER
    it was proposed.
  * When many things are tested at once (the 14 signals), the bar is set by
    false-discovery control, so more tries do not mean more false finds.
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
    "lead_guards": [],          # inputs whose bullish calls keep grading bad
    "ctx_guards": [],           # regimes / volatility buckets where they do
    "breadth_caution": None,    # latest session's breadth has preceded a weaker index
    "hold_guards": [],          # conditions under which Hold calls keep missing a warning
    "rank_caution": None,       # stronger calls have not been beating weaker ones
    "news_blend": {"stock": 0.55, "market": 0.25, "sector": 0.20},
    "source_trust": {},
    "geo_scores": {"CRITICAL": 25.0, "ELEVATED": 40.0},
    "event_gain": 1.0,
    "stb_tilt": {},
    "signal_trust": {},
    "exits": {"low": {"a": 11.0, "b": 15.0}, "mid": {"a": 10.0, "b": 15.0},
              "high": {"a": 8.0, "b": 15.0}},
    "regime_weights": {},
    "meta_model": {"active": False, "intercept": 0.0, "coef": [0.0] * 8},
    "meta": {},
}

# Hard bounds — enforced when a proposal is made AND again when it is applied.
W_REL_LO, W_REL_HI = 0.5, 1.6          # each weight vs its prior
CAL_A, CAL_B = (-0.6, 0.6), (0.1, 1.4)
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
SIGNAL_TRUST = (0.6, 1.4)
REGIMES = ("RISK_ON", "NEUTRAL", "RISK_OFF")
META_N = 8                              # len(decision_engine.META_FEATURES)
META_COEF = 1.5
REPLAY_WEIGHT = 0.5                     # a replayed read counts half a live one
REPLAY_HALF_LIFE = 365.0
CHALLENGER_MIN_DAYS = 10                # a challenger must run this long in shadow
CHALLENGER_MAX_DAYS = 90
FDR_Q = 0.10


def _signal_names():
    try:
        from analysis.stb_timing import SIGNAL_WEIGHTS
        return dict(SIGNAL_WEIGHTS)
    except Exception:
        return {}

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
        k = (_week(r["date"]), bool(r.get("replay")))
        counts[k] = counts.get(k, 0) + 1
    out = []
    for r in rows:
        # Replayed reads are counted in their own weekly clusters (so they can
        # never dilute a live row), decay more slowly and count half.
        if r.get("replay"):
            rec = REPLAY_WEIGHT * 0.5 ** (_age_days(r["date"], today) / REPLAY_HALF_LIFE)
        else:
            rec = 0.5 ** (_age_days(r["date"], today) / HALF_LIFE_DAYS)
        out.append(rec / math.sqrt(counts[(_week(r["date"]), bool(r.get("replay")))]))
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
            if r.get(key) is not None and not r.get("replay"):
                cohort.setdefault(_week(r["date"]), []).append(r[key])
        for r in rows:
            if r.get("replay"):
                r.setdefault("ex_%d" % h, None)   # measured when the row was replayed
                continue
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
    lead, seen = [], set()
    if isinstance(p.get("lead_guards"), list):
        for g in p["lead_guards"][:40]:
            c = g.get("component") if isinstance(g, dict) else None
            if c in COMPONENTS and c not in seen:
                seen.add(c)
                lead.append({"component": c, "n": int(_num(g.get("n")) or 0),
                             "good": int(_num(g.get("good")) or 0),
                             "bad": int(_num(g.get("bad")) or 0)})
    out["lead_guards"] = lead
    ctx, seen_c = [], set()
    if isinstance(p.get("ctx_guards"), list):
        for g in p["ctx_guards"][:40]:
            cid = g.get("id") if isinstance(g, dict) else None
            if isinstance(cid, str) and cid in CONTEXTS and cid not in seen_c:
                seen_c.add(cid)
                ctx.append({"id": cid, "n": int(_num(g.get("n")) or 0),
                            "good": int(_num(g.get("good")) or 0),
                            "bad": int(_num(g.get("bad")) or 0)})
    out["ctx_guards"] = ctx
    bc = p.get("breadth_caution")
    out["breadth_caution"] = None
    if isinstance(bc, dict) and bc.get("bucket") in _BREADTH_BUCKETS and isinstance(bc.get("date"), str):
        try:
            datetime.strptime(bc["date"][:10], "%Y-%m-%d")
            avg = _num(bc.get("avg"))
            if avg is not None and avg < 0:
                out["breadth_caution"] = {"bucket": bc["bucket"], "date": bc["date"][:10],
                                          "avg": round(_clamp(avg, -20.0, 0.0), 2),
                                          "n": int(_num(bc.get("n")) or 0)}
        except (TypeError, ValueError):
            pass
    hold, seen_h = [], set()
    if isinstance(p.get("hold_guards"), list):
        for g in p["hold_guards"][:40]:
            hid = g.get("id") if isinstance(g, dict) else None
            if isinstance(hid, str) and hid in HOLD_CANDIDATES and hid not in seen_h and len(hold) < 4:
                seen_h.add(hid)
                hold.append({"id": hid, "n": int(_num(g.get("n")) or 0),
                             "avg": round(_clamp(_num(g.get("avg")) or 0.0, -50.0, 0.0), 2)})
    out["hold_guards"] = hold
    rc = p.get("rank_caution")
    out["rank_caution"] = None
    if isinstance(rc, dict) and isinstance(rc.get("date"), str):
        try:
            datetime.strptime(rc["date"][:10], "%Y-%m-%d")
            ic = _num(rc.get("ic"))
            if ic is not None and ic < 0:
                out["rank_caution"] = {"date": rc["date"][:10], "ic": round(_clamp(ic, -1.0, 0.0), 4),
                                       "weeks": int(_num(rc.get("weeks")) or 0)}
        except (TypeError, ValueError):
            pass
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
    trust_s = {}
    if isinstance(p.get("signal_trust"), dict):
        names = _signal_names()
        for n, v in p["signal_trust"].items():
            v = _num(v)
            if n in names and v is not None and abs(v - 1.0) >= 0.01:
                trust_s[n] = round(_clamp(v, *SIGNAL_TRUST), 4)
    out["signal_trust"] = trust_s
    try:
        from analysis.exit_levels import sanitize as _ex_san
        out["exits"] = _ex_san(p.get("exits"))
    except Exception:
        out["exits"] = json.loads(json.dumps(PRIOR["exits"]))
    rw = {}
    if isinstance(p.get("regime_weights"), dict):
        for rg in REGIMES:
            w = p["regime_weights"].get(rg)
            if isinstance(w, dict) and all(_num(w.get(c)) is not None for c in COMPONENTS):
                try:
                    rw[rg] = _norm_weights(w)
                except Exception:
                    pass
    out["regime_weights"] = rw
    mm = p.get("meta_model") if isinstance(p.get("meta_model"), dict) else {}
    coef = mm.get("coef") if isinstance(mm.get("coef"), list) else []
    coef = [_num(c) for c in coef]
    if len(coef) == META_N and all(c is not None for c in coef):
        coef = [round(_clamp(c, -META_COEF, META_COEF), 4) for c in coef]
        icpt = round(_clamp(_num(mm.get("intercept")) or 0.0, -META_COEF, META_COEF), 4)
        active = bool(mm.get("active")) and any(abs(c) >= 0.01 for c in coef)
        out["meta_model"] = {"active": active, "intercept": icpt if active else 0.0,
                             "coef": coef if active else [0.0] * META_N}
    else:
        out["meta_model"] = {"active": False, "intercept": 0.0, "coef": [0.0] * META_N}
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
    if row.get("replay"):
        # A replayed read has no news / macro / fundamental input: those sit
        # at neutral, exactly as the engine scores a missing input.
        if vals[0] is None or vals[1] is None:
            return None
        vals = [v if v is not None else 50.0 for v in vals]
    elif any(v is None for v in vals):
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
        xs = [_num((r.get("components") or {}).get(c)) for r in rows]
        ic = spearman(xs, [r.get(key) for r in rows])
        # Evidence behind THIS component: only rows that carry it (a replayed
        # read says nothing about news, macro or fundamentals).
        n_c = sum(w for x, w in zip(xs, ws) if x is not None)
        out[c] = (ic, shrink(ic, n_c, 30.0) if significant(ic, n_c) else 0.0)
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


def _ctx_words(cid):
    kind, _, val = str(cid).partition(":")
    if kind == "regime":
        return {"RISK_ON": "a calm, rising market", "NEUTRAL": "a mixed market",
                "RISK_OFF": "a stressed market"}.get(val, val)
    return {"low": "quiet (low-volatility) stocks", "mid": "average-volatility stocks",
            "high": "volatile stocks"}.get(val, val)


_BREADTH_BUCKETS = ("broad advance", "mixed", "broad decline")
LEAD_MIN_INDEPENDENT = 12      # separate stock-weeks before an input can be judged
LEAD_ADOPT, LEAD_RETIRE = 40.0, 50.0   # upper bound of the good rate, percent
SESSION_MIN = 20


LESSON_WINDOW_DAYS = 270       # a mistake older than this no longer counts
LEAD_SIZE_MEAN, LEAD_SIZE_T, LEAD_SIZE_T_KEEP = -2.0, -2.8, -1.5
CONTEXTS = tuple(["regime:%s" % r for r in REGIMES] + ["vol:%s" % b for b in ("low", "mid", "high")])
CTX_KEEP_P = 0.25              # a live context lesson is kept on weaker evidence
CTX_FDR_Q = 0.05               # false-discovery rate allowed across the six contexts


# Replay as a starting belief: an input or a context that failed over three
# replayed years needs half the live evidence to become a lesson — but never
# none. Replay alone changes nothing.
PRIOR_MIN_INDEPENDENT = 6
CTX_PRIOR_P = 0.05             # a replay-flagged context: its own test, without the six-way correction
REPLAY_PRIOR_WEEKS, REPLAY_PRIOR_T, REPLAY_PRIOR_MEAN = 26, -3.0, -1.0
REPLAY_PRIOR_LATE_WEEKS = 8

# Hold calls that keep missing a warning. Tested conditions: a weak input, a
# stressed market, a volatile stock.
HOLD_CANDIDATES = tuple([g[0] for g in _GUARD_CANDIDATES] + ["regime:RISK_OFF", "vol:high"])
HOLD_MIN_CLUSTERS = 14
HOLD_MEAN, HOLD_T, HOLD_T_KEEP, HOLD_FDR_Q = -3.0, -3.5, -1.5, 0.05

RANK_WINDOW_DAYS = 150
RANK_MIN_WEEKS, RANK_T, RANK_T_KEEP, RANK_IC = 8, -3.2, -1.0, -0.05


def hold_condition(hid, components, regime, vol):
    """True when a verdict's inputs meet the hold-lesson condition `hid`."""
    try:
        if hid == "regime:RISK_OFF":
            return regime == "RISK_OFF"
        if hid == "vol:high":
            return vol_bucket(vol) == "high"
        comp, _, cut = str(hid).partition("<=")
        v = _num((components or {}).get(comp))
        return comp in COMPONENTS and v is not None and v <= float(cut)
    except (TypeError, ValueError):
        return False


def vol_bucket(vol):
    """low / mid / high, on the same edges the stop and target engine uses."""
    v = _num(vol)
    if v is None or v <= 0:
        return None
    return "low" if v < 22.0 else ("mid" if v < 35.0 else "high")


def row_contexts(row):
    """The contexts a verdict was made in, as CONTEXTS ids."""
    out = []
    if row.get("regime") in REGIMES:
        out.append("regime:%s" % row["regime"])
    b = vol_bucket(row.get("vol"))
    if b:
        out.append("vol:%s" % b)
    return out


_STEP_DOWN_NOTES = ("guard ", "lesson ", "context ")


def stepped_down(row):
    """True when a learned correction stepped this verdict down from a bullish
    call (the ledger records which corrections changed each verdict)."""
    notes = row.get("applied") if isinstance(row.get("applied"), list) else []
    return any(isinstance(n, str) and (n.startswith(_STEP_DOWN_NOTES) or n == "repeat-miss memory")
               for n in notes)


def _bullish_graded(rows, today):
    """Every bullish call the system made — and every one it WOULD have made
    had a learned correction not stepped it down — graded as a bullish call.

    A call a lesson has already stepped down to Hold therefore keeps being
    graded as the bullish call it would have been, so a lesson goes on
    collecting evidence about itself and can retire. Selecting only on the
    action shown would censor exactly the calls a lesson changed, and the
    lesson would never see proof that it is no longer needed. Calls removed by
    a safety rule (earnings gate, entry-timing cap) were never bullish calls
    and are not counted."""
    from predictions import scorecard as sc
    out = []
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("date"):
            continue
        if _age_days(str(r["date"])[:10], today) > LESSON_WINDOW_DAYS:
            continue
        if str(r.get("action") or "").upper() not in sc.BULL and not stepped_down(r):
            continue
        as_buy = dict(r, action="BUY")
        g = sc.grade_verdict(as_buy)
        # A result made by one outsized session, or resting on an unreliable
        # entry price, says nothing about the read: it teaches no lesson.
        if g.get("final") and g["grade"] in ("GOOD", "BAD", "NEUTRAL") and sc.learnable(as_buy, g):
            out.append((r, g))
    out.sort(key=lambda x: str(x[0].get("date")))
    return out


def _week_stats(items):
    """Mean result and t-statistic over calendar weeks (one figure per week:
    replayed stocks move together, so a week is one observation)."""
    weeks = {}
    for r, g in items:
        if g.get("excess") is not None:
            weeks.setdefault(_week(r.get("date")), []).append(g["excess"])
    means = [sum(v) / len(v) for _k, v in sorted(weeks.items())]
    n = len(means)
    if n < 3:
        return n, None, None, means
    m = sum(means) / n
    var = sum((x - m) ** 2 for x in means) / (n - 1)
    return n, m, (m / math.sqrt(var / n) if var > 0 else None), means


def replay_priors(replay_rows, today):
    """What three replayed years say before the live record can: the inputs
    and contexts whose bullish reads lost to the index, week after week, and
    still did in the most recent year. Returns {"leads", "contexts",
    "evidence"}. These lower the live evidence needed for a lesson; they are
    never a lesson by themselves. Never raises."""
    out = {"leads": [], "contexts": [], "evidence": {}}
    try:
        from predictions import scorecard as sc
        by, late_cut = {}, None
        try:
            late_cut = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=365)).strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            pass
        for r in replay_rows or []:
            if not isinstance(r, dict) or str(r.get("action") or "").upper() not in sc.BULL:
                continue
            as_buy = dict(r, action="BUY")
            g = sc.grade_verdict(as_buy)
            if not g.get("final") or g["grade"] not in ("GOOD", "BAD", "NEUTRAL"):
                continue
            a = sc.attribute(as_buy, g)
            keys = (["lead:%s" % a["component"]] if a else []) + row_contexts(r)
            for k in keys:
                by.setdefault(k, []).append((r, g))
        pvals, cand = {}, {}
        for k, items in by.items():
            n, m, t, _means = _week_stats(items)
            good = sum(1 for _r, g in items if g["grade"] == "GOOD")
            bad = sum(1 for _r, g in items if g["grade"] == "BAD")
            late = [x for x in items if late_cut and str(x[0].get("date")) >= late_cut]
            ln, lm, _lt, _ = _week_stats(late)
            out["evidence"][k] = {"weeks": n, "avg_excess": round(m, 2) if m is not None else None,
                                  "t": round(t, 2) if t is not None else None, "good": good, "bad": bad}
            if n < REPLAY_PRIOR_WEEKS or t is None:
                continue
            pvals[k] = _norm_cdf(t)
            if (m <= REPLAY_PRIOR_MEAN and t <= REPLAY_PRIOR_T and bad > good
                    and ln >= REPLAY_PRIOR_LATE_WEEKS and lm is not None and lm < 0):
                cand[k] = True
        keep = fdr_pass(pvals, q=0.05)
        for k in sorted(cand):
            if k in keep:
                (out["leads"] if k.startswith("lead:") else out["contexts"]).append(
                    k[5:] if k.startswith("lead:") else k)
    except Exception:
        return {"leads": [], "contexts": [], "evidence": {}}
    return out


def _cluster_stats(items):
    """items: [(row, grade)]. Counts over decided calls, and the mean result
    and its t-statistic over independent clusters (one per stock per week)."""
    good = sum(1 for _, g in items if g["grade"] == "GOOD")
    bad = sum(1 for _, g in items if g["grade"] == "BAD")
    clusters = {}
    for r, g in items:
        if g.get("excess") is not None:
            clusters.setdefault((r.get("ticker"), _week(r.get("date"))), []).append(g["excess"])
    means = [sum(v) / len(v) for v in clusters.values()]
    n = len(means)
    mean = sum(means) / n if n else None
    t = None
    if n >= 3:
        var = sum((m - mean) ** 2 for m in means) / (n - 1)
        if var > 0:
            t = mean / math.sqrt(var / n)
    dec_clusters = {(r.get("ticker"), _week(r.get("date"))) for r, g in items if g["grade"] in ("GOOD", "BAD")}
    return {"good": good, "bad": bad, "decided": good + bad,
            "independent": min(good + bad, len(dec_clusters)), "clusters": n,
            "mean": mean, "t": t}


def _prior_set(prior):
    """A replay prior as a set of ids; anything malformed is no prior."""
    try:
        return {p for p in prior if isinstance(p, str)} if isinstance(prior, (list, tuple, set, frozenset)) else set()
    except TypeError:
        return set()


def _late_bad(items, need=4):
    """The later half of the record still shows the problem."""
    dec = [g["grade"] for _, g in items if g["grade"] in ("GOOD", "BAD")]
    late = dec[len(dec) // 2:]
    late_ex = [g["excess"] for _, g in items[len(items) // 2:] if g.get("excess") is not None]
    rate_ok = len(late) >= need and late.count("BAD") > late.count("GOOD")
    size_ok = len(late_ex) >= need and sum(late_ex) / len(late_ex) < 0
    return rate_ok, size_ok


def learn_lead_guards(rows, today, current, prior=()):
    """Lessons from the scorecard. Every graded bullish read names the input
    that argued hardest for it. Bullish calls led by one input are stepped one
    notch toward Hold when the calls it led have either

      - graded bad more often than good, beyond what chance allows, or
      - lost to the index by a wide margin on average (a few large misses
        count for more than many small wins),

    on separate stock-weeks, and still in the later half of the record.

    Recomputed from scratch each cycle from the last nine months. Calls the
    lesson itself stepped down are still graded as the bullish calls they
    would have been, so a lesson keeps testing itself and clears as soon as
    the record stops supporting it."""
    from predictions import scorecard as sc
    active = {g["component"] for g in current or [] if isinstance(g, dict)}
    prior = _prior_set(prior)
    by = {}
    for r, g in _bullish_graded(rows, today):
        a = sc.attribute(dict(r, action="BUY"), g)
        if a:
            by.setdefault(a["component"], []).append((r, g))
    out, ev = [], {}
    for comp, items in by.items():
        st = _cluster_stats(items)
        hi = None
        if st["decided"]:
            _lo, hi = sc.wilson(round(st["good"] / float(st["decided"]) * st["independent"]), st["independent"])
        rate_late, size_late = _late_bad(items, need=3 if (comp in prior or comp in active) else 4)
        ev[comp] = {"good": st["good"], "bad": st["bad"], "independent": st["independent"],
                    "clusters": st["clusters"], "upper_good_rate": hi,
                    "avg_excess": round(st["mean"], 2) if st["mean"] is not None else None,
                    "t": round(st["t"], 2) if st["t"] is not None else None}
        why = None
        # An input replay already flagged can be judged on half as many live
        # stock-weeks. The bar itself is not lowered: the live record must
        # show the problem just as clearly, only sooner.
        # A lesson already live keeps the smaller sample too, so one cycle
        # without the replay store (right after a restart) cannot drop it.
        eased = comp in active
        need = PRIOR_MIN_INDEPENDENT if (comp in prior or comp in active) else LEAD_MIN_INDEPENDENT
        if comp in prior:
            ev[comp]["replay_prior"] = True
        if st["independent"] >= need and hi is not None:
            if hi < (LEAD_RETIRE if eased else LEAD_ADOPT) and rate_late:
                why = "rate"
        if why is None and st["clusters"] >= need and st["t"] is not None:
            t_bar = LEAD_SIZE_T_KEEP if eased else LEAD_SIZE_T
            if st["mean"] <= LEAD_SIZE_MEAN and st["t"] <= t_bar and size_late:
                why = "size"
        if why:
            ev[comp]["why"] = why
            out.append({"component": comp, "n": max(st["independent"], st["clusters"]),
                        "good": st["good"], "bad": st["bad"]})
    tested = any(max(v["independent"], v.get("clusters") or 0)
                 >= (PRIOR_MIN_INDEPENDENT if (c in prior or c in active) else LEAD_MIN_INDEPENDENT)
                 for c, v in ev.items())
    return {"proposal": out, "status": "adopt" if (tested or active) else "insufficient",
            "evidence": ev}


def learn_context_guards(rows, today, current, prior=()):
    """Where the mistakes concentrate. Bullish reads are split by the market
    regime and by the stock's volatility bucket they were made in. A context
    becomes a lesson when its bullish calls graded bad more often than good,
    did worse than bullish calls made everywhere else, and still do in the
    later half of the record. Six contexts are tested at once, so the bar is
    set for that many tries (false-discovery control); a live lesson is kept
    on weaker evidence so it does not flicker."""
    active = {g["id"] for g in current or [] if isinstance(g, dict)}
    prior = _prior_set(prior)
    graded = _bullish_graded(rows, today)
    by = {}
    for r, g in graded:
        for cid in row_contexts(r):
            by.setdefault(cid, []).append((r, g))
    ev, pvals, cand = {}, {}, {}
    for cid in CONTEXTS:
        items = by.get(cid) or []
        st = _cluster_stats(items)
        rest = _cluster_stats([x for x in graded if cid not in row_contexts(x[0])])
        ev[cid] = {"good": st["good"], "bad": st["bad"], "independent": st["independent"]}
        n = st["independent"]
        if cid in prior:
            ev[cid]["replay_prior"] = True
        if n < (PRIOR_MIN_INDEPENDENT if (cid in prior or cid in active) else LEAD_MIN_INDEPENDENT) or not st["decided"]:
            continue
        bad_rate = st["bad"] / float(st["decided"])
        rest_rate = rest["bad"] / float(rest["decided"]) if rest["decided"] else 0.5
        # One-sided test that the bad rate exceeds one half, on independent n.
        z = (bad_rate * n - 0.5 * n - 0.5) / math.sqrt(0.25 * n)
        p = 1.0 - _norm_cdf(z)
        ev[cid].update(bad_rate=round(bad_rate * 100, 1), rest_bad_rate=round(rest_rate * 100, 1), p=round(p, 4))
        rate_late, _ = _late_bad(items, need=3 if (cid in prior or cid in active) else 4)
        # Every tested context enters the multiple-testing correction, whether
        # or not it looks bad: correcting only the ones that already look bad
        # would let luck through.
        pvals[cid] = p
        if bad_rate > 0.5 and bad_rate > rest_rate and rate_late:
            cand[cid] = {"id": cid, "n": n, "good": st["good"], "bad": st["bad"]}
    keep = (fdr_pass(pvals, q=CTX_FDR_Q) | {c for c in cand if c in active and pvals[c] <= CTX_KEEP_P}
            | {c for c in cand if c in prior and pvals[c] <= CTX_PRIOR_P})
    out = [cand[c] for c in CONTEXTS if c in keep and c in cand]
    tested = any(v.get("p") is not None for v in ev.values())
    return {"proposal": out, "status": "adopt" if (tested or active) else "insufficient",
            "evidence": ev}


def _hold_graded(rows, today):
    """Every Hold the evidence itself produced — and every one a hold lesson
    has since stepped to Reduce — graded as a Hold, so the lesson keeps
    testing itself. Holds that were bullish reads cut back by a guard are not
    counted: those are judged as the bullish calls they were."""
    from predictions import scorecard as sc
    out = []
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("date"):
            continue
        if _age_days(str(r["date"])[:10], today) > LESSON_WINDOW_DAYS:
            continue
        notes = r.get("applied") if isinstance(r.get("applied"), list) else []
        was_held = any(isinstance(n, str) and n.startswith("hold-lesson ") for n in notes)
        act, base = str(r.get("action") or "").upper(), str(r.get("base_action") or "").upper()
        if not was_held and not (act == "HOLD" and base in ("", "HOLD") and not stepped_down(r)):
            continue
        as_hold = dict(r, action="HOLD")
        g = sc.grade_verdict(as_hold)
        if g.get("final") and g["grade"] in ("GOOD", "BAD") and sc.learnable(as_hold, g):
            out.append((r, g))
    out.sort(key=lambda x: str(x[0].get("date")))
    return out


def learn_hold_guards(rows, today, current):
    """Hold calls that keep missing a warning. Among Holds, a condition (a
    weak input, a stressed market, a volatile stock) becomes a lesson when the
    stocks held under it went on to lose to the index by a wide margin on
    average, on separate stock-weeks, more often missing a warning than a
    gain, worse than Holds made elsewhere, and still in the later half of the
    record. Twelve conditions are tried at once, so the bar is set for that
    many tries. Missed gains are counted and reported but never acted on."""
    active = {g["id"] for g in current or [] if isinstance(g, dict)}
    graded = _hold_graded(rows, today)
    ev, pvals, cand = {"holds": len(graded)}, {}, {}
    for hid in HOLD_CANDIDATES:
        sub = [x for x in graded if hold_condition(hid, x[0].get("components"), x[0].get("regime"), x[0].get("vol"))]
        st = _cluster_stats(sub)
        if st["clusters"] < HOLD_MIN_CLUSTERS or st["t"] is None:
            continue
        sub_ids = {id(x[0]) for x in sub}
        rest = _cluster_stats([x for x in graded if id(x[0]) not in sub_ids])
        warn = sum(1 for _r, g in sub if g.get("kind") == "missed warning")
        gain = sum(1 for _r, g in sub if g.get("kind") == "missed gain")
        late = [g["excess"] for _r, g in sub[len(sub) // 2:] if g.get("excess") is not None]
        ev[hid] = {"clusters": st["clusters"], "avg_excess": round(st["mean"], 2), "t": round(st["t"], 2),
                   "missed_warning": warn, "missed_gain": gain}
        pvals[hid] = _norm_cdf(st["t"])
        if (st["mean"] <= HOLD_MEAN and (st["t"] <= HOLD_T or hid in active) and warn > gain and warn >= 4
                and (rest["mean"] is None or st["mean"] < rest["mean"])
                and len(late) >= 4 and sum(late) / len(late) < 0):
            cand[hid] = {"id": hid, "n": st["clusters"], "avg": round(st["mean"], 2)}
    keep = fdr_pass(pvals, q=HOLD_FDR_Q) | {h for h in cand if h in active and ev[h]["t"] <= HOLD_T_KEEP}
    out = sorted((cand[h] for h in cand if h in keep), key=lambda g: g["avg"])[:4]
    return {"proposal": out, "status": "adopt" if (pvals or active) else "insufficient", "evidence": ev}


def learn_rank(rows, today, current):
    """Is the system's own ordering working? When, week after week, stronger
    calls have done worse than weaker ones, the top call is not earning its
    place: Buy is stepped to Accumulate until the ordering recovers."""
    from predictions import scorecard as sc
    try:
        since = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=RANK_WINDOW_DAYS)).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        since = None
    rk = sc.ranking(rows, 30, since=since)
    ev = {"days": rk["days"], "weeks": rk["weeks"], "ic": rk["ic"], "t": rk["t"]}
    if rk["weeks"] < RANK_MIN_WEEKS or rk["t"] is None or rk["ic"] is None:
        return {"proposal": None, "status": "adopt" if current else "insufficient", "evidence": ev}
    bar = RANK_T_KEEP if current else RANK_T
    on = rk["ic"] <= (0.0 if current else RANK_IC) and rk["t"] <= bar
    if not on:
        return {"proposal": None, "status": "adopt", "evidence": ev}
    # The date is refreshed every few days only, so an unchanged caution does
    # not create a new parameter version each cycle.
    date = today
    if isinstance(current, dict) and isinstance(current.get("date"), str) and 0 <= _age_days(current["date"], today) < 3:
        date = current["date"][:10]
    return {"proposal": {"date": date, "ic": rk["ic"], "weeks": rk["weeks"]},
            "status": "adopt", "evidence": ev}


def learn_session(market_rows, bench, today):
    """Daily Summary breadth → market stance. When the most recent closed
    session's breadth (broad advance / mixed / broad decline) has, on this
    system's own log, been followed by a reliably weaker index over the next
    three days, the market stance carries a caution until the next session."""
    from predictions import scorecard as sc
    rows = [r for r in market_rows or [] if isinstance(r, dict) and r.get("date")
            and _num(r.get("adv_pct")) is not None and r.get("breadth_final")]
    rows.sort(key=lambda r: str(r["date"]))
    scored = []
    for r in rows:
        fwd = None
        try:
            fwd = bench.ret(str(r["date"])[:10], 3) if bench is not None and bench.ok() else None
        except Exception:
            fwd = None
        if fwd is not None:
            scored.append((r, sc.breadth_bucket(r["adv_pct"]), fwd))
    ev = {"sessions": len(rows), "scored": len(scored)}
    if len(scored) < SESSION_MIN or not rows:
        return {"proposal": None, "status": "insufficient", "evidence": ev}
    last = rows[-1]
    bucket = sc.breadth_bucket(last["adv_pct"])
    ev["latest"] = {"date": str(last["date"])[:10], "bucket": bucket}
    proposal = None
    if _age_days(str(last["date"])[:10], today) <= 4:
        same = [(r, f) for r, b, f in scored if b == bucket]
        if len(same) >= SESSION_MIN:
            mean, t, n_eff = wmean_t([f for _, f in same], evidence_weights([r for r, _ in same], today))
            ev["bucket"] = {"sessions": len(same), "avg_3d": round(mean, 2) if mean is not None else None,
                            "t": round(t, 2) if t is not None else None}
            if mean is not None and t is not None and n_eff >= 12.0 and mean <= -0.3 and t <= -2.0:
                proposal = {"bucket": bucket, "date": str(last["date"])[:10],
                            "avg": round(mean, 2), "n": len(same)}
    return {"proposal": proposal, "status": "adopt", "evidence": ev}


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
# Signal trust — each entry-timing signal scored on its own
# ─────────────────────────────────────────────────────────────────────────────

def _norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _ic_pvalue(ic, n_eff):
    """Two-sided p-value of a rank correlation given its evidence count."""
    if ic is None or n_eff <= 3.0:
        return 1.0
    if abs(ic) >= 1.0:
        return 0.0
    t = abs(ic) * math.sqrt((n_eff - 2.0) / (1.0 - ic * ic))
    return max(0.0, min(1.0, 2.0 * (1.0 - _norm_cdf(t))))


def fdr_pass(pvalues, q=FDR_Q):
    """Benjamini-Hochberg: which of many simultaneous tests survive at a false
    discovery rate of q. pvalues: {name: p}. Returns the set of names kept."""
    items = sorted((p, n) for n, p in pvalues.items() if p is not None)
    m = len(items)
    keep_upto = -1
    for i, (p, _n) in enumerate(items, start=1):
        if p <= q * i / m:
            keep_upto = i
    return {n for _p, n in items[:keep_upto]} if keep_upto > 0 else set()


def _sig_score(row, name):
    sg = row.get("signals")
    t = sg.get("t") if isinstance(sg, dict) else None
    return _num(t.get(name)) if isinstance(t, dict) else None


def _timing_composite(row, weights, trust):
    """The entry-timing score recomputed from a row's stored signal scores
    under a trust set (same weighted average the timing engine takes)."""
    sg = row.get("signals")
    t = sg.get("t") if isinstance(sg, dict) else None
    if not isinstance(t, dict):
        return None
    num = den = 0.0
    for n, w in weights.items():
        v = _num(t.get(n))
        if v is None:
            continue
        w = w * _clamp(trust.get(n, 1.0), *SIGNAL_TRUST)
        num += w * v
        den += w
    return num / den if den > 0 else None


def _trust_from_rows(rows, key, today, names):
    """{signal: (ic, evidence, p)} for one horizon."""
    ws = evidence_weights(rows, today)
    out = {}
    for n in names:
        xs = [_sig_score(r, n) for r in rows]
        n_s = sum(w for x, w in zip(xs, ws) if x is not None)
        ic = spearman(xs, [r.get(key) for r in rows])
        out[n] = (ic, n_s, _ic_pvalue(ic, n_s))
    return out


def _trust_proposal(stats):
    """Signals that survive false-discovery control → trust multipliers."""
    keep = fdr_pass({n: p for n, (ic, _e, p) in stats.items() if ic is not None})
    out = {}
    for n in keep:
        ic, n_s, _p = stats[n]
        out[n] = _clamp(math.exp(8.0 * shrink(ic, n_s, 40.0)), *SIGNAL_TRUST)
    return out


def learn_signal_trust(rows, today):
    """Which of the 14 entry-timing signals actually went with the stocks that
    then beat the index. A signal that predicted gains weight; one that
    pointed the wrong way loses it (never below 0.6x, never inverted)."""
    names = _signal_names()
    key = "ex_30"
    have = [r for r in rows if r.get(key) is not None and isinstance(r.get("signals"), dict)
            and isinstance(r["signals"].get("t"), dict)]
    ev = {"rows": len(have), "signals": {}, "validated": None}
    if not names or not have:
        return {"proposal": None, "status": "insufficient", "evidence": ev}
    n_eff = sum(evidence_weights(have, today))
    ev["evidence"] = round(n_eff, 1)
    stats = _trust_from_rows(have, key, today, names)
    for n, (ic, n_s, p) in stats.items():
        ev["signals"][n] = {"ic": round(ic, 3) if ic is not None else None,
                            "evidence": round(n_s, 1), "p": round(p, 4)}
    if n_eff < 25.0:
        return {"proposal": None, "status": "insufficient", "evidence": ev}
    proposal = _trust_proposal(stats)
    ev["kept"] = sorted(proposal)
    sp = _split(have, 30, key)
    if not sp:
        return {"proposal": None, "status": "insufficient", "evidence": ev}
    train, test = sp
    cand = _trust_proposal(_trust_from_rows(train, key, today, names))
    ys = [r[key] for r in test]
    ic_new = spearman([_timing_composite(r, names, cand) for r in test], ys)
    ic_old = spearman([_timing_composite(r, names, {}) for r in test], ys)
    if ic_new is None or ic_old is None:
        return {"proposal": None, "status": "insufficient", "evidence": ev}
    ev["oos_ic_learned"], ev["oos_ic_baseline"] = round(ic_new, 3), round(ic_old, 3)
    ok = bool(cand) and ic_new >= ic_old + 0.005
    ev["validated"] = ok
    if not ok:
        return {"proposal": {}, "status": "rejected", "evidence": ev}
    return {"proposal": proposal, "status": "adopt" if proposal else "hold", "evidence": ev}


# ─────────────────────────────────────────────────────────────────────────────
# Exits — stop / target distances learned from replayed price paths
# ─────────────────────────────────────────────────────────────────────────────

EXIT_MAX_STOP_RATE = 0.25      # a stop that noise hits more than 1 in 4 is too tight
EXIT_MIN_TARGET_RATE = 0.08    # a target reached less than 1 in 12 is decoration


def _cell_stats(acc):
    n, sm, sq, stops, tgts, days = acc
    if n <= 1:
        return None
    mean = sm / n
    var = max(0.0, sq / n - mean * mean)
    sd = math.sqrt(var)
    return {"n": int(n), "mean_pct": round(mean * 100.0, 2),
            "sharpe": round(mean / sd, 4) if sd > 0 else 0.0,
            "stop_rate": round(stops / n, 4), "target_rate": round(tgts / n, 4),
            "days": round(days / n, 1)}


def _sum_cells(grid, halves, bucket):
    out = {}
    for h in halves:
        for key, acc in ((grid.get(h) or {}).get(bucket) or {}).items():
            cur = out.setdefault(key, [0, 0.0, 0.0, 0, 0, 0])
            for j in range(6):
                cur[j] += acc[j]
    return out


def learn_exits(grid, current=None):
    """Pick, per volatility bucket, the stop and target multiples that gave the
    best risk-adjusted result on replayed entries — among pairs whose stop is
    not hit by ordinary noise and whose target is actually reached — and keep
    it only if it also beats the baseline on the most recent, held-out year."""
    try:
        from analysis.exit_levels import BUCKETS, PRIOR as EX_PRIOR
    except Exception:
        return {"proposal": None, "status": "insufficient", "evidence": {}}
    halves = sorted(grid) if isinstance(grid, dict) else []
    ev = {"periods": len(halves), "buckets": {}}
    if len(halves) < 4:
        return {"proposal": None, "status": "insufficient", "evidence": ev}
    train_h, test_h = halves[:-2], halves[-2:]
    proposal, any_ev, any_adopt = {}, False, False
    for bk in BUCKETS:
        tr, te = _sum_cells(grid, train_h, bk), _sum_cells(grid, test_h, bk)
        base_key = "%g|%g" % (EX_PRIOR[bk]["a"], EX_PRIOR[bk]["b"])
        info = {"train_entries": int((tr.get(base_key) or [0])[0]),
                "test_entries": int((te.get(base_key) or [0])[0]), "validated": None}
        ev["buckets"][bk] = info
        b_tr, b_te = _cell_stats(tr.get(base_key) or [0] * 6), _cell_stats(te.get(base_key) or [0] * 6)
        if b_tr is None or b_te is None or b_tr["n"] < 150 or b_te["n"] < 80:
            continue
        any_ev = True
        info["baseline"] = {"a": EX_PRIOR[bk]["a"], "b": EX_PRIOR[bk]["b"],
                            "train": b_tr, "test": b_te}
        best = None
        for key, acc in tr.items():
            st = _cell_stats(acc)
            if st is None or st["n"] < 150:
                continue
            if st["stop_rate"] > EXIT_MAX_STOP_RATE or st["target_rate"] < EXIT_MIN_TARGET_RATE:
                continue
            # Ties (several multiples clamp to the same real levels) go to the
            # pair nearest the baseline, so a change is only ever a real one.
            a_k, b_k = (float(x) for x in key.split("|"))
            rank = (st["sharpe"], -abs(a_k - EX_PRIOR[bk]["a"]) - abs(b_k - EX_PRIOR[bk]["b"]))
            if best is None or rank > best[2]:
                best = (key, st, rank)
        if best is None:
            proposal[bk] = dict(EX_PRIOR[bk])
            continue
        key, st_tr = best[0], best[1]
        st_te = _cell_stats(te.get(key) or [0] * 6)
        a, b = (float(x) for x in key.split("|"))
        info["candidate"] = {"a": a, "b": b, "train": st_tr, "test": st_te}
        ok = (key != base_key and st_te is not None and st_te["n"] >= 80
              and st_te["sharpe"] >= b_te["sharpe"] + 0.01
              and st_te["mean_pct"] >= b_te["mean_pct"] - 0.2
              and st_te["stop_rate"] <= EXIT_MAX_STOP_RATE + 0.05)
        # Capital checks on the held-out year. A wider stop is only accepted
        # when the loss it is expected to cost (how often it is hit times how
        # far away it sits) does not rise, and the target is still reached
        # about as often as before — a target nobody reaches is decoration.
        if st_te is not None:
            cost_new = st_te["stop_rate"] * a
            cost_old = b_te["stop_rate"] * EX_PRIOR[bk]["a"]
            tgt_floor = min(EXIT_MIN_TARGET_RATE, b_te["target_rate"]) - 0.01
            info["risk"] = {"stop_cost": round(cost_new, 3), "baseline_stop_cost": round(cost_old, 3),
                            "target_rate": st_te["target_rate"], "target_floor": round(tgt_floor, 4)}
            if a > EX_PRIOR[bk]["a"] and cost_new > cost_old + 1e-9:
                ok = False
            if st_te["target_rate"] < tgt_floor:
                ok = False
        info["validated"] = bool(ok) if key != base_key else None
        if ok:
            proposal[bk] = {"a": a, "b": b}
            any_adopt = True
        else:
            proposal[bk] = dict(EX_PRIOR[bk])      # ease back to the baseline
    if not any_ev:
        return {"proposal": None, "status": "insufficient", "evidence": ev}
    return {"proposal": proposal, "status": "adopt" if any_adopt else "hold", "evidence": ev}


# ─────────────────────────────────────────────────────────────────────────────
# Confidence model — "calls like this one have been right x% of the time"
# ─────────────────────────────────────────────────────────────────────────────

def _meta_xy(rows, today):
    from analysis.decision_engine import meta_features
    X, y, w = [], [], []
    ws = evidence_weights(rows, today)
    for r, wt in zip(rows, ws):
        ex = r.get("ex_30")
        if ex is None or wt <= 0:
            continue
        ts = _num(r.get("timing_score"))
        if ts is None and isinstance(r.get("signals"), dict):
            ts = _num(r["signals"].get("ts"))
        X.append(meta_features(r.get("components"), ts, r.get("vol")))
        y.append(1.0 if ex > 0 else 0.0)
        w.append(wt)
    return X, y, w


def fit_meta(X, y, w, prior_sd=0.35):
    """Weighted logistic regression with a Gaussian prior pulling every
    coefficient to zero (so thin evidence yields 'no opinion'). Newton steps.
    Returns (intercept, coef list) or None."""
    try:
        import numpy as np
        Xa = np.asarray(X, dtype=float)
        ya = np.asarray(y, dtype=float)
        wa = np.asarray(w, dtype=float)
        if Xa.ndim != 2 or Xa.shape[0] < 30 or Xa.shape[1] != META_N:
            return None
        wa = wa / wa.sum() * min(float(wa.sum()), float(len(wa)))   # evidence scale
        A = np.hstack([np.ones((Xa.shape[0], 1)), Xa])
        beta = np.zeros(A.shape[1])
        base = float((wa * ya).sum() / wa.sum())
        beta[0] = _logit(base)
        prec = np.full(A.shape[1], 1.0 / prior_sd ** 2)
        prec[0] = 1e-4                                   # the base rate is free
        mu = np.zeros(A.shape[1])
        mu[0] = beta[0]
        for _ in range(30):
            z = np.clip(A @ beta, -30, 30)
            p = 1.0 / (1.0 + np.exp(-z))
            g = A.T @ (wa * (p - ya)) + prec * (beta - mu)
            H = (A * (wa * p * (1 - p))[:, None]).T @ A + np.diag(prec)
            step = np.linalg.solve(H, g)
            beta = beta - step
            if float(np.abs(step).sum()) < 1e-7:
                break
        if not np.all(np.isfinite(beta)):
            return None
        return float(beta[0]), [float(b) for b in beta[1:]]
    except Exception:
        return None


def _meta_brier(X, y, w, intercept, coef):
    num = den = 0.0
    for xs, yy, ww in zip(X, y, w):
        q = _sigmoid(_clamp(intercept + sum(c * x for c, x in zip(coef, xs)), -30, 30))
        num += ww * (q - yy) ** 2
        den += ww
    return num / den if den > 0 else None


def learn_meta(rows, today):
    """A probability that a stock with this evidence beats the index over the
    next month. Kept only when it forecasts better than the plain base rate on
    held-out, later rows."""
    have = [r for r in rows if r.get("ex_30") is not None]
    ev = {"rows": len(have), "validated": None}
    if not have:
        return {"proposal": None, "status": "insufficient", "evidence": ev}
    n_eff = sum(evidence_weights(have, today))
    ev["evidence"] = round(n_eff, 1)
    sp = _split(have, 30, "ex_30")
    if n_eff < 40.0 or not sp:
        return {"proposal": None, "status": "insufficient", "evidence": ev}
    train, test = sp
    Xt, yt, wt = _meta_xy(train, today)
    fit = fit_meta(Xt, yt, wt)
    if fit is None:
        return {"proposal": None, "status": "insufficient", "evidence": ev}
    Xs, ys, _ws = _meta_xy(test, today)
    flat = [1.0] * len(ys)
    base = sum(a * b for a, b in zip(yt, wt)) / sum(wt)
    b_new = _meta_brier(Xs, ys, flat, fit[0], fit[1])
    b_old = _meta_brier(Xs, ys, flat, _logit(base), [0.0] * META_N)
    if b_new is None or b_old is None:
        return {"proposal": None, "status": "insufficient", "evidence": ev}
    ev["oos_brier_model"], ev["oos_brier_base_rate"] = round(b_new, 4), round(b_old, 4)
    ev["base_rate_pct"] = round(base * 100.0, 1)
    ok = b_new <= b_old - 0.0005
    ev["validated"] = bool(ok)
    if not ok:
        return {"proposal": {"active": False, "intercept": 0.0, "coef": [0.0] * META_N},
                "status": "rejected", "evidence": ev}
    Xa, ya, wa = _meta_xy(have, today)
    full = fit_meta(Xa, ya, wa)
    if full is None:
        return {"proposal": None, "status": "insufficient", "evidence": ev}
    try:
        from analysis.decision_engine import META_FEATURES
        ev["coef"] = {n: round(c, 3) for n, c in zip(META_FEATURES, full[1])}
    except Exception:
        pass
    return {"proposal": {"active": True, "intercept": full[0], "coef": list(full[1])},
            "status": "adopt", "evidence": ev}


# ─────────────────────────────────────────────────────────────────────────────
# Regime weights — a component mix per market regime
# ─────────────────────────────────────────────────────────────────────────────

def learn_regime_weights(rows, today, global_weights):
    """For each market regime with enough of its own evidence, the component
    mix that predicted best INSIDE that regime — kept only if it out-ranks the
    all-weather mix on later rows from the same regime."""
    ev, out = {}, {}
    any_ev = False
    for rg in REGIMES:
        key = "ex_30"
        have = [r for r in rows if r.get("regime") == rg and r.get(key) is not None
                and isinstance(r.get("components"), dict)]
        info = {"rows": len(have), "validated": None}
        ev[rg] = info
        if not have:
            continue
        ics, n_eff = _component_ics(have, key, today)
        info["evidence"] = round(n_eff, 1)
        info["ic"] = {c: (round(v[0], 3) if v[0] is not None else None) for c, v in ics.items()}
        if n_eff < 20.0:
            continue
        sp = _split(have, 30, key)
        if not sp:
            continue
        any_ev = True
        train, test = sp
        t_ics, _ = _component_ics(train, key, today)
        cand = _weights_from_ic({c: t_ics[c][1] for c in COMPONENTS})
        ys = [r[key] for r in test]
        ic_new = spearman([_composite(r, cand) for r in test], ys)
        ic_old = spearman([_composite(r, global_weights) for r in test], ys)
        if ic_new is None or ic_old is None:
            continue
        info["oos_ic_regime"], info["oos_ic_all_weather"] = round(ic_new, 3), round(ic_old, 3)
        ok = ic_new >= ic_old + 0.01
        info["validated"] = bool(ok)
        if ok:
            out[rg] = _weights_from_ic({c: ics[c][1] for c in COMPONENTS})
    return {"proposal": out, "status": ("adopt" if out else "hold") if any_ev else "insufficient",
            "evidence": ev}


# ─────────────────────────────────────────────────────────────────────────────
# Champion / challenger — a proposed weight set proves itself in shadow first
# ─────────────────────────────────────────────────────────────────────────────

def judge_challenger(ch, champion, rows, today):
    """Compare a shadow challenger weight set with the live (champion) set on
    rows dated AFTER the challenger was proposed.

    Returns (verdict, evidence): verdict is "promote", "drop" or "wait"."""
    since = ch.get("since") if isinstance(ch, dict) else None
    w = ch.get("weights") if isinstance(ch, dict) else None
    if not since or not isinstance(w, dict):
        return "drop", {}
    age = _age_days(since, today)
    ev = {"since": since, "age_days": int(age)}
    best = None
    for h in (30, 7):
        key = "ex_%d" % h
        post = [r for r in rows if r["date"] > since and r.get(key) is not None
                and not r.get("replay")]
        if len(post) < 12:
            continue
        n_eff = sum(evidence_weights(post, today))
        if n_eff < 6.0:
            continue
        ys = [r[key] for r in post]
        ic_c = spearman([_composite(r, w) for r in post], ys)
        ic_l = spearman([_composite(r, champion) for r in post], ys)
        if ic_c is None or ic_l is None:
            continue
        best = (h, ic_c, ic_l, n_eff, len(post))
        break
    if best is None:
        return ("drop" if age > CHALLENGER_MAX_DAYS else "wait"), ev
    h, ic_c, ic_l, n_eff, n = best
    ev.update({"horizon": h, "rows": n, "evidence": round(n_eff, 1),
               "ic_challenger": round(ic_c, 3), "ic_champion": round(ic_l, 3)})
    if age < CHALLENGER_MIN_DAYS:
        return "wait", ev
    if ic_c > ic_l:
        return "promote", ev
    if ic_c == ic_l and age <= CHALLENGER_MAX_DAYS:
        return "wait", ev                     # a tie proves nothing yet
    return "drop", ev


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

def _challenger_gate(new, meta, res, rows, today, changes, report):
    """Champion / challenger bookkeeping for the component weights. Returns
    True when ordinary weight learning may proceed this cycle (a challenger
    has proven itself recently), False while one is still proving or was just
    dropped. Mutates meta, changes and report."""
    ch = meta.get("challenger") if isinstance(meta.get("challenger"), dict) else None
    rep = {"status": "insufficient", "evidence": {}}
    report["challenger"] = rep
    until = meta.get("challenger_cooldown_until")
    if ch and ch.get("promoted"):
        if _age_days(ch["promoted"], today) <= 45:
            rep.update(status="adopt", evidence={"promoted": ch["promoted"], "since": ch.get("since")})
            return True
        meta.pop("challenger", None)          # the licence lapsed: prove again
        ch = None
    if res["status"] == "rejected":
        if ch:
            meta.pop("challenger", None)
        rep["status"] = "rejected"
        return True                           # lets the ease-back-to-baseline run
    if ch:
        verdict, ev = judge_challenger(ch, new["weights"], rows, today)
        rep["evidence"] = ev
        if verdict == "promote":
            ch["promoted"] = today
            meta["challenger"] = ch
            rep["status"] = "adopt"
            changes.append(
                "Challenger weights promoted: on calls made after they were proposed they ranked "
                "stocks better than the live weights (%.3f vs %.3f)." % (
                    ev.get("ic_challenger", 0.0), ev.get("ic_champion", 0.0)))
            return True
        if verdict == "drop":
            meta.pop("challenger", None)
            meta["challenger_cooldown_until"] = (
                datetime.strptime(today, "%Y-%m-%d") + timedelta(days=14)).strftime("%Y-%m-%d")
            rep["status"] = "rejected"
            changes.append("Challenger weights dropped: they did not beat the live weights on "
                           "later calls. The live weights stand.")
            return False
        rep["status"] = "proving"
        report["weights"]["status"] = "proving"
        return False
    if res["status"] != "adopt" or not res.get("proposal"):
        return False if res["status"] == "adopt" else True
    if until and until > today:
        rep["status"] = "cooldown"
        report["weights"]["status"] = "cooldown"
        return False
    if max(abs(res["proposal"][c] - new["weights"][c]) for c in COMPONENTS) < 0.01:
        return True                           # nothing material to prove
    meta["challenger"] = {"weights": {c: round(res["proposal"][c], 4) for c in COMPONENTS},
                          "since": today}
    rep.update(status="proving", evidence={"since": today, "age_days": 0})
    report["weights"]["status"] = "proving"
    changes.append("New component weights proposed and placed in shadow: they are adopted only "
                   "if they match or beat the live weights on calls made from today on.")
    return False


def _step(cur, target):
    new = cur + STEP * (target - cur)
    return target if abs(target - new) < 1e-3 else new


def run_learners(active, verdict_rows, stb_rows, news_rows, market_rows,
                 bench=None, today=None, replay_rows=None, exit_grid=None,
                 prove_forward=False):
    """Returns (new_params, changes[], report{}). Never raises on bad rows.

    replay_rows: point-in-time replayed reads (predictions.replay.load_rows).
    exit_grid:   replayed stop/target outcomes (predictions.replay.exit_grid).
    prove_forward: a new weight set must first win in shadow on later calls
                 (champion / challenger) before any of it is adopted."""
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
    for r in vr:
        r.pop("replay", None)                 # a ledger row is never a replay
        if not isinstance(r.get("signals"), dict):
            r["signals"] = None
    # Replayed reads: price-based evidence only, never mixed into the learners
    # that judge the live verdict rules (threshold, guards, memory, promotion).
    rr = []
    for r in replay_rows or []:
        if not (isinstance(r, dict) and r.get("date") and r.get("ticker")
                and isinstance(r.get("components"), dict)):
            continue
        q = dict(r)
        q["replay"] = True
        q["ticker"] = str(q["ticker"]).upper()
        q["intent"] = None
        q["p_raw_30"] = _num(q.get("prob_up_30_raw"))
        q["p_raw_7"] = _num(q.get("prob_up_7_raw"))
        for h in (7, 30):
            q["ex_%d" % h] = _num(q.get("ex_%d" % h))
        rr.append(q)
    va = vr + rr

    def cooling(name):
        until = meta.get(name + "_cooldown_until")
        return bool(until and until > today)

    # Rollback first: a learner that just failed live does not re-adopt today.
    for name in check_rollback(cur, vr, today):
        if name == "weights":
            new["weights"] = dict(PRIOR["weights"])
            # Whatever licensed those weights is void, and the per-regime
            # sets built on the same evidence go with them.
            new["regime_weights"] = {}
            meta.pop("challenger", None)
        else:
            new["calibration"] = json.loads(json.dumps(PRIOR["calibration"]))
        meta[name + "_cooldown_until"] = (
            datetime.strptime(today, "%Y-%m-%d") + timedelta(days=30)).strftime("%Y-%m-%d")
        meta.pop(name + "_since", None)
        changes.append("%s rolled back to the baseline: did worse than the baseline on "
                       "calls made after adoption. Re-learning paused 30 days." % name.capitalize())

    # 1. Component weights
    res = learn_weights(va, today)
    report["weights"] = {"status": res["status"], "evidence": res["evidence"]}
    licensed = True
    if prove_forward and not cooling("weights"):
        # Judged on LIVE calls only: a replayed read holds news, macro and
        # fundamentals at neutral, so it cannot tell two weight sets apart.
        licensed = _challenger_gate(new, meta, res, vr, today, changes, report)
    if cooling("weights"):
        report["weights"]["status"] = "cooldown"
    elif not licensed:
        pass                                   # proving in shadow, or just dropped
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
    res = learn_calibration(va, today)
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

    # Replay as a starting belief for the lessons below.
    _rp_prior = {"leads": [], "contexts": [], "evidence": {}}
    try:
        if replay_rows:
            _rp_prior = replay_priors(replay_rows, today)
    except Exception:
        pass
    report["replay_prior"] = {
        "status": "adopt" if (_rp_prior["leads"] or _rp_prior["contexts"]) else (
            "hold" if _rp_prior["evidence"] else "insufficient"),
        "evidence": {"leads": _rp_prior["leads"], "contexts": _rp_prior["contexts"],
                     "tested": _rp_prior["evidence"]}}

    # 6b. Lessons from the graded record: an input that keeps leading bad
    #     bullish calls.
    try:
        res = learn_lead_guards(vr, today, new.get("lead_guards") or [], prior=_rp_prior["leads"])
        report["lessons"] = {"status": res["status"], "evidence": res["evidence"]}
        if res["status"] == "adopt":
            before_c = {g["component"] for g in new.get("lead_guards") or []}
            new["lead_guards"] = sanitize({"lead_guards": res["proposal"]})["lead_guards"]
            after_c = {g["component"] for g in new["lead_guards"]}
            for c in sorted(after_c - before_c):
                changes.append("New lesson: bullish calls led by the %s read have graded bad more "
                               "often than good; they are stepped down one notch." % c)
            for c in sorted(before_c - after_c):
                changes.append("Lesson retired: calls led by the %s read no longer grade bad." % c)
    except Exception:
        report["lessons"] = {"status": "insufficient", "evidence": {}}

    # 6b'. Where the mistakes concentrate: a regime or a volatility bucket.
    try:
        res = learn_context_guards(vr, today, new.get("ctx_guards") or [], prior=_rp_prior["contexts"])
        report["contexts"] = {"status": res["status"], "evidence": res["evidence"]}
        if res["status"] == "adopt":
            before_x = {g["id"] for g in new.get("ctx_guards") or []}
            new["ctx_guards"] = sanitize({"ctx_guards": res["proposal"]})["ctx_guards"]
            after_x = {g["id"] for g in new["ctx_guards"]}
            for c in sorted(after_x - before_x):
                changes.append("New lesson: bullish calls made in %s have graded bad more often than "
                               "good; they are stepped down one notch." % _ctx_words(c))
            for c in sorted(before_x - after_x):
                changes.append("Lesson retired: bullish calls made in %s no longer grade bad." % _ctx_words(c))
    except Exception:
        report["contexts"] = {"status": "insufficient", "evidence": {}}

    # 6d. Hold calls that keep missing a warning.
    try:
        res = learn_hold_guards(vr, today, new.get("hold_guards") or [])
        report["holds"] = {"status": res["status"], "evidence": res["evidence"]}
        if res["status"] == "adopt":
            before_h = {g["id"] for g in new.get("hold_guards") or []}
            new["hold_guards"] = sanitize({"hold_guards": res["proposal"]})["hold_guards"]
            after_h = {g["id"] for g in new["hold_guards"]}
            for c in sorted(after_h - before_h):
                changes.append("New lesson: Hold calls with %s have gone on to lose to the index by a "
                               "wide margin; they are stepped to Reduce." % c)
            for c in sorted(before_h - after_h):
                changes.append("Lesson retired: Hold calls with %s no longer miss a warning." % c)
    except Exception:
        report["holds"] = {"status": "insufficient", "evidence": {}}

    # 6e. The ordering test: have stronger calls been beating weaker ones?
    try:
        res = learn_rank(vr, today, new.get("rank_caution"))
        report["ranking"] = {"status": res["status"], "evidence": res["evidence"]}
        if res["status"] == "adopt":
            before_r = new.get("rank_caution")
            new["rank_caution"] = sanitize({"rank_caution": res["proposal"]})["rank_caution"]
            if new["rank_caution"] and not before_r:
                changes.append("Ranking caution on: over %d weeks stronger calls have done worse than "
                               "weaker ones (rank correlation %+.2f); Buy is stepped to Accumulate." % (
                                   new["rank_caution"]["weeks"], new["rank_caution"]["ic"]))
            elif before_r and not new["rank_caution"]:
                changes.append("Ranking caution off: stronger calls are no longer doing worse than weaker ones.")
    except Exception:
        report["ranking"] = {"status": "insufficient", "evidence": {}}

    # 6c. Daily Summary breadth → market stance caution.
    try:
        res = learn_session(mr, bench, today)
        report["session"] = {"status": res["status"], "evidence": res["evidence"]}
        if res["status"] == "adopt":
            before_b = new.get("breadth_caution")
            new["breadth_caution"] = sanitize({"breadth_caution": res["proposal"]})["breadth_caution"]
            after_b = new["breadth_caution"]
            if after_b and (not before_b or before_b.get("bucket") != after_b["bucket"]):
                changes.append("Market caution on: sessions with a %s have been followed by a weaker "
                               "index (%+.1f%% over three days, %d sessions)." % (
                                   after_b["bucket"], after_b["avg"], after_b["n"]))
            elif before_b and not after_b:
                changes.append("Market caution off: the latest session's breadth carries no warning.")
    except Exception:
        report["session"] = {"status": "insufficient", "evidence": {}}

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

    # 10. Signal trust — each entry-timing signal on its own record
    res = learn_signal_trust(va, today)
    report["signal_trust"] = {"status": res["status"], "evidence": res["evidence"]}
    if res["status"] in ("adopt", "hold", "rejected"):
        tgt = res["proposal"] or {}
        merged = {}
        for n in set(tgt) | set(new["signal_trust"]):
            v = _step(new["signal_trust"].get(n, 1.0), tgt.get(n, 1.0))
            if abs(v - 1.0) >= 0.01:
                merged[n] = round(_clamp(v, *SIGNAL_TRUST), 4)
        if _canon(merged) != _canon(new["signal_trust"]):
            new["signal_trust"] = merged
            changes.append("Entry-signal trust updated: " + (", ".join(
                "%s ×%.2f" % (n, v) for n, v in sorted(
                    merged.items(), key=lambda kv: -abs(kv[1] - 1.0))[:5])
                or "back to the hand-set weights"))

    # 11. Exits — stop / target distances
    res = learn_exits(exit_grid, new["exits"])
    report["exits"] = {"status": res["status"], "evidence": res["evidence"]}
    if res["status"] in ("adopt", "hold") and res["proposal"]:
        for bk, tgt in res["proposal"].items():
            before = dict(new["exits"][bk])
            a, b = _step(before["a"], tgt["a"]), _step(before["b"], tgt["b"])
            if abs(a - before["a"]) >= 0.05 or abs(b - before["b"]) >= 0.05:
                new["exits"][bk] = {"a": a, "b": b}
                changes.append(
                    "Stop / target for %s-volatility picks re-tuned: stop %.1f→%.1f× and target "
                    "%.1f→%.1f× daily volatility." % (bk, before["a"], a, before["b"], b))

    # 12. Confidence model
    res = learn_meta(va, today)
    report["meta"] = {"status": res["status"], "evidence": res["evidence"]}
    if res["status"] in ("adopt", "rejected") and res["proposal"]:
        cur_m, tgt = new["meta_model"], res["proposal"]
        coef = [_step(c, t) for c, t in zip(cur_m["coef"], tgt["coef"])]
        active = any(abs(c) >= 0.01 for c in coef)
        nxt = {"active": active,
               "intercept": (tgt["intercept"] if tgt.get("active") else cur_m["intercept"]) if active else 0.0,
               "coef": coef if active else [0.0] * META_N}
        if _canon(sanitize({"meta_model": nxt})["meta_model"]) != _canon(cur_m):
            was = cur_m["active"]
            new["meta_model"] = nxt
            changes.append(
                "Confidence model %s." % (
                    "updated" if (was and active) else
                    "switched on: conviction now reflects how often similar calls were right"
                    if active else "switched off: it stopped beating the plain base rate"))

    # 13. Regime weights
    res = learn_regime_weights(va, today, new["weights"])
    report["regime_weights"] = {"status": res["status"], "evidence": res["evidence"]}
    if res["status"] in ("adopt", "hold"):
        before = new["regime_weights"]
        after = {}
        for rg, tgt in (res["proposal"] or {}).items():
            start = before.get(rg) or new["weights"]
            after[rg] = _norm_weights({c: _step(start[c], tgt[c]) for c in COMPONENTS})
        for rg in sorted(set(after) - set(before)):
            changes.append("%s market: its own component weights adopted." % rg.replace("_", "-").title())
        for rg in sorted(set(before) - set(after)):
            changes.append("%s market: back on the all-weather weights." % rg.replace("_", "-").title())
        new["regime_weights"] = after

    new = sanitize(new)
    report["rows"] = {
        "replayed_reads": len(rr),
        "verdicts_with_signals": sum(1 for r in vr if r.get("signals")),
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
                for jcol in ("components", "sources", "signals"):
                    if jcol in rec:
                        try:
                            rec[jcol] = json.loads(rec[jcol] or "{}")
                        except (TypeError, ValueError):
                            rec[jcol] = {}
                if "applied" in rec:
                    try:
                        v = json.loads(rec["applied"] or "[]")
                        rec["applied"] = v if isinstance(v, list) else []
                    except (TypeError, ValueError):
                        rec["applied"] = []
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
        replay_rows, grid = [], None
        try:
            from predictions import replay as _rp
            since = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=1100)).strftime("%Y-%m-%d")
            replay_rows = _rp.load_rows(since=since)
            grid = _rp.exit_grid()
        except Exception:
            replay_rows, grid = [], None
        new, changes, report = run_learners(
            active, rows["verdict"], rows["stb"], rows["news"], rows["market"],
            bench=bench, today=today, replay_rows=replay_rows, exit_grid=grid,
            prove_forward=True)
        conn = _conn()
        with conn:
            if _canon(new) != _canon(active):
                cur = conn.execute(
                    "INSERT INTO learning_state (created_at, params, changes) VALUES (?, ?, ?)",
                    (summary["ran_at"], json.dumps(new), json.dumps(changes)))
                version = int(cur.lastrowid)
                conn.execute("DELETE FROM learning_state WHERE version <= ?", (version - 300,))
            elif new.get("meta") != active.get("meta"):
                if version:
                    conn.execute("UPDATE learning_state SET params = ? WHERE version = ?",
                                 (json.dumps(new), version))
                else:
                    # Bookkeeping only (e.g. a challenger now in shadow) while
                    # every parameter is still the baseline: it must be stored
                    # or the challenger would be forgotten each cycle.
                    cur = conn.execute(
                        "INSERT INTO learning_state (created_at, params, changes) VALUES (?, ?, ?)",
                        (summary["ran_at"], json.dumps(new), json.dumps(changes)))
                    version = int(cur.lastrowid)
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
    "proving": "Proposed set running in shadow — adopted only if it wins on later calls",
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
                         "ticker_memory", "guards", "lessons", "contexts", "holds", "ranking", "replay_prior",
                         "session", "news", "market", "stb",
                         "signal_trust", "exits", "meta", "regime_weights", "challenger")}
        ch = (params.get("meta") or {}).get("challenger")
        out["challenger"] = ({"since": ch.get("since"), "promoted": ch.get("promoted"),
                              "weights": ch.get("weights")} if isinstance(ch, dict) else None)
        out["baseline"]["exits"] = PRIOR["exits"]
        try:
            from predictions import replay as _rp
            out["replay"] = _rp.status()
        except Exception:
            out["replay"] = None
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
