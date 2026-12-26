"""
Scorecard — what counts as a good call, what counts as a bad one, and why.

The learners (predictions.self_learning) tune settings from the ledgers. This
module answers the plainer questions for every page of the site:

    Was that call GOOD, BAD or inside the noise?
    When it was bad, which input pointed the wrong way?
    When it was good, which input earned the credit?
    Which names and which conditions keep producing the bad ones?

One rubric, written down once (RULES), applied to all four ledgers:

    Analyze        verdicts            graded at 30 days (an early read at 7)
    Symbols to Buy picks               graded on how the trade ended (stop,
                                       target) or at 30 days
    News           per-stock tone      graded at 3 days
                   tape tone           graded on the index at 3 days
    Daily Summary  session breadth     what the index did after sessions that
                                       looked like today's

Everything is measured net of the index, and against a noise band sized to the
stock's own volatility, so an ordinary wiggle is never booked as a win or a
mistake.

Pure arithmetic over rows that are passed in. No I/O. Never raises.
"""
import math
from datetime import datetime

BULL = ("BUY", "ACCUMULATE")
BEAR = ("REDUCE", "AVOID", "SELL")
COMPONENTS = ("technical", "forecast", "news", "macro_geo", "fundamental")
_WEIGHT = {"technical": 0.34, "forecast": 0.18, "news": 0.16,
           "macro_geo": 0.16, "fundamental": 0.16}
_LABEL = {"technical": "Technical read", "forecast": "Price forecast", "news": "News read",
          "macro_geo": "Macro / geopolitical read", "fundamental": "Fundamental read"}

_BAND_FLOOR = {1: 0.5, 3: 0.75, 7: 1.0, 30: 2.0, 60: 3.0}
_DEFAULT_VOL = 28.0
NEWS_CALL = 0.20          # |stock tone| below this is not a call
TAPE_CALL = 0.10          # |tape tone| below this is not a call
BREADTH_STRONG, BREADTH_WEAK = 60.0, 40.0
MIN_SESSIONS = 5          # per bucket, before a base rate is shown

RULES = {
    "benchmark": "Every result is the stock's return minus the index return over the same days.",
    "noise_band": ("A move only counts once it clears a band sized to the stock's own volatility "
                   "(about a third of its expected swing over the period). Inside the band the "
                   "call is graded neutral: neither a win nor a mistake."),
    "bullish": "Buy / Accumulate: good when the stock beat the index by more than the band, bad when it lagged by more.",
    "bearish": "Reduce / Avoid: good when the stock lagged the index by more than the band, bad when it beat it by more.",
    "hold": ("Hold: good when the stock stayed within twice the band of the index. Bad when it ran "
             "far ahead (a missed gain) or fell far behind (a missed warning)."),
    "picks": ("Symbols to Buy: a pick that reached its target is good; one that hit its stop is bad. "
              "Until a trade ends, the 30-day result is graded like a bullish call. A Wait call is "
              "good unless the stock ran far ahead without it."),
    "news": "News: a clearly positive or negative read is good when the stock then moved that way over three days.",
    "tape": "Tape: a clearly positive or negative market read is good when the index then moved that way over three days.",
    "path": ("A call is judged on how the result was reached, not only where it ended. A bullish "
             "call that finished ahead but first fell past the stop the system itself would have "
             "set is graded neutral, not good; the same holds for a bearish call that first ran up."),
    "mistake_types": ("Every bad call is typed: bad data (the recorded entry price was unreliable), "
                      "shock (one outsized session did the damage), timing (the call was right "
                      "first, then gave it back) or thesis (the read was simply wrong). A win that "
                      "came from one outsized session is a windfall. Shocks, windfalls and bad-data "
                      "rows are kept on the record but teach no lesson."),
    "ranking": ("Ranking: on every day with enough calls, stronger calls should have beaten weaker "
                "ones. The rank correlation between the call and the result is tracked by week."),
    "daily": ("Daily Summary: each session's breadth is logged, and the index's next one and three "
              "days are recorded for sessions that looked the same."),
}


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _week(date_iso):
    try:
        y, w, _ = datetime.strptime(str(date_iso)[:10], "%Y-%m-%d").isocalendar()
        return "%d-%02d" % (y, w)
    except (TypeError, ValueError):
        return "?"


def band(horizon, vol=None):
    """Noise band in percent for a horizon in calendar days."""
    try:
        h = int(horizon)
    except (TypeError, ValueError):
        h = 30
    v = _num(vol)
    if v is None or not (5.0 <= v <= 200.0):
        v = _DEFAULT_VOL
    floor = _BAND_FLOOR.get(h, 2.0)
    return round(max(floor, 0.35 * v * math.sqrt(max(h, 1) / 252.0)), 2)


def _result(row, horizons):
    """(excess, raw, horizon) at the longest scored horizon, else (None,)*3.
    Excess falls back to the raw return when no index figure exists."""
    for h in horizons:
        raw = _num(row.get("outcome_%d" % h))
        if raw is None:
            continue
        ex = _num(row.get("ex_%d" % h))
        return (ex if ex is not None else raw), raw, h
    return None, None, None


def _g(grade, kind, ex=None, raw=None, h=None, b=None, final=True):
    return {"grade": grade, "kind": kind,
            "excess": round(ex, 2) if ex is not None else None,
            "raw": round(raw, 2) if raw is not None else None,
            "horizon": h, "band": b, "final": bool(final)}


PENDING = _g("PENDING", "not yet scored", final=False)


def _directional(sign, ex, b):
    if sign * ex >= b:
        return "GOOD"
    if sign * ex <= -b:
        return "BAD"
    return "NEUTRAL"


def grade_verdict(row):
    """An Analyze verdict. Final at 30 days; an early read at 7."""
    try:
        action = str(row.get("action") or "").upper()
        ex, raw, h = _result(row, (30, 7))
        if ex is None or not action:
            return dict(PENDING)
        b = band(h, row.get("vol"))
        final = h == 30
        if action in BULL:
            g = _directional(1.0, ex, b)
            kind = {"GOOD": "beat the index", "BAD": "lagged the index"}.get(g, "inside the noise band")
        elif action in BEAR:
            g = _directional(-1.0, ex, b)
            kind = {"GOOD": "warning was right", "BAD": "stock kept outperforming"}.get(g, "inside the noise band")
        elif action == "HOLD":
            if ex >= 2 * b:
                g, kind = "BAD", "missed gain"
            elif ex <= -2 * b:
                g, kind = "BAD", "missed warning"
            else:
                g, kind = "GOOD", "nothing was missed"
        else:
            return dict(PENDING)
        out = _g(g, kind, ex, raw, h, b, final)
        if final:
            _path_adjust(out, row, action)
        return out
    except Exception:
        return dict(PENDING)


def stop_pct(vol=None):
    """The stop distance (percent) the level engine sets for a stock this
    volatile, at the baseline multiples. Used only to judge a path."""
    try:
        from analysis.exit_levels import compute_levels
        v = _num(vol)
        if v is None or not (5.0 <= v <= 200.0):
            v = _DEFAULT_VOL
        lv = compute_levels(100.0, volatility_60d_pct=v)
        sp = _num((lv or {}).get("stop_pct"))
        if sp is not None and 3.0 <= sp <= 40.0:
            return sp
    except Exception:
        pass
    return 12.0


def _path_adjust(g, row, action):
    """A good result reached through a drawdown past the stop is not a clean
    win: the position would have been stopped out on the way. Only ever makes
    a grade stricter (GOOD → NEUTRAL)."""
    mae, mfe = _num(row.get("mae_30")), _num(row.get("mfe_30"))
    if mae is None and mfe is None:
        return
    g["path"] = {"worst_drawdown": round(mae, 2) if mae is not None else None,
                 "best_runup": round(mfe, 2) if mfe is not None else None}
    if g["grade"] != "GOOD":
        return
    sp = stop_pct(row.get("vol"))
    if action in BULL and mae is not None and mae <= -sp:
        g["grade"], g["kind"] = "NEUTRAL", "ahead in the end, after a drawdown past the stop"
        g["rough_path"] = True
    elif action in BEAR and mfe is not None and mfe >= sp:
        g["grade"], g["kind"] = "NEUTRAL", "right in the end, after a run-up past the stop distance"
        g["rough_path"] = True


SHOCK_SIGMAS = 4.0        # a single session this many daily sigmas wide …
SHOCK_SHARE = 0.6         # … that makes up this share of the whole result
DATA_GAP = 10.0           # recorded entry this far (%) from the series' close
TYPE_LABEL = {"data": "Bad data", "shock": "Shock", "timing": "Timing", "thesis": "Wrong thesis",
              "windfall": "Windfall"}
NOT_LEARNABLE = ("data", "shock", "windfall")


def mistake_type(row, grade):
    """What kind of result a final GOOD / BAD grade was: "data", "shock",
    "timing", "thesis" for a bad call; "data" or "windfall" for a good one;
    None when it is an ordinary good call, ungraded, or there is no path."""
    try:
        if not isinstance(grade, dict) or not grade.get("final") or grade.get("grade") not in ("GOOD", "BAD"):
            return None
        eg = _num(row.get("entry_gap"))
        if eg is not None and abs(eg) >= DATA_GAP:
            return "data"
        action = str(row.get("action") or "").upper()
        raw = _num(row.get("outcome_30"))
        gap, jump = _num(row.get("gap_30")), _num(row.get("jump_30"))
        v = _num(row.get("vol"))
        if v is None or not (5.0 <= v <= 200.0):
            v = _DEFAULT_VOL
        sigma = v / math.sqrt(252.0)
        down = (gap is not None and raw is not None and raw < 0 and gap <= -SHOCK_SIGMAS * sigma
                and abs(gap) >= SHOCK_SHARE * abs(raw))
        up = (jump is not None and raw is not None and raw > 0 and jump >= SHOCK_SIGMAS * sigma
              and jump >= SHOCK_SHARE * raw)
        bad = grade["grade"] == "BAD"
        kind = grade.get("kind")
        # Which way the stock moved against (bad) or for (good) the call.
        if action in BULL:
            fell = bad
        elif action in BEAR:
            fell = not bad
        elif action == "HOLD":
            if not bad:
                return None
            fell = kind == "missed warning"
        else:
            return None
        if (fell and down) or (not fell and up):
            return "shock" if bad else "windfall"
        if not bad:
            return None
        if gap is None and jump is None and row.get("mae_30") is None:
            return None                      # no path measured: not typed
        b = _num(grade.get("band")) or band(30, row.get("vol"))
        mae, mfe = _num(row.get("mae_30")), _num(row.get("mfe_30"))
        if action in BULL and mfe is not None and mfe >= max(b, 0.5 * stop_pct(row.get("vol"))):
            return "timing"
        if action in BEAR and mae is not None and mae <= -max(b, 0.5 * stop_pct(row.get("vol"))):
            return "timing"
        return "thesis"
    except Exception:
        return None


def learnable(row, grade):
    """False for results that carry no lesson about the read itself."""
    return mistake_type(row, grade) not in NOT_LEARNABLE


_RANK = {"AVOID": 0, "SELL": 0, "REDUCE": 0, "HOLD": 1, "ACCUMULATE": 2, "BUY": 3}
RANK_MIN_DAY = 6          # calls on one day before that day's ranking is scored


def _spearman(xs, ys):
    def ranks(v):
        order = sorted(range(len(v)), key=lambda i: v[i])
        out, i = [0.0] * len(v), 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
                j += 1
            for k in range(i, j + 1):
                out[order[k]] = (i + j) / 2.0 + 1.0
            i = j + 1
        return out
    n = len(xs)
    if n < 3:
        return None
    rx, ry = ranks(xs), ranks(ys)
    mx, my = sum(rx) / n, sum(ry) / n
    sx = sum((a - mx) ** 2 for a in rx)
    sy = sum((b - my) ** 2 for b in ry)
    if sx <= 0 or sy <= 0:
        return None
    return sum((a - mx) * (b - my) for a, b in zip(rx, ry)) / math.sqrt(sx * sy)


def ranking(rows, horizon=30, since=None):
    """Did stronger calls beat weaker ones? For every day with at least
    RANK_MIN_DAY scored calls of at least two different strengths, the rank
    correlation between the call (Reduce < Hold < Accumulate < Buy) and the
    result net of the index. Days are averaged within a week (results over 30
    days overlap), and the weekly figures give the mean and its t-statistic.
    One call per stock per day. Never raises."""
    out = {"days": 0, "weeks": 0, "ic": None, "t": None, "tiers": {}, "horizon": horizon}
    try:
        by_day, seen, tiers = {}, set(), {}
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            day, act = str(r.get("date") or "")[:10], str(r.get("action") or "").upper()
            if len(day) != 10 or act not in _RANK or (since and day < since):
                continue
            # Within one day the index return is the same for every stock, so
            # the ranking is identical on raw and on index-relative results.
            ex = _num(r.get("ex_%d" % horizon))
            if ex is None:
                ex = _num(r.get("outcome_%d" % horizon))
            if ex is None or (r.get("ticker"), day) in seen:
                continue
            seen.add((r.get("ticker"), day))
            by_day.setdefault(day, []).append((_RANK[act], ex))
            tiers.setdefault(act, []).append(ex)
        weekly = {}
        for day, items in by_day.items():
            if len(items) < RANK_MIN_DAY or len({a for a, _ in items}) < 2:
                continue
            ic = _spearman([a for a, _ in items], [e for _, e in items])
            if ic is None:
                continue
            out["days"] += 1
            weekly.setdefault(_week(day), []).append(ic)
        vals = [sum(v) / len(v) for v in weekly.values()]
        out["weeks"] = len(vals)
        if vals:
            m = sum(vals) / len(vals)
            out["ic"] = round(m, 4)
            if len(vals) >= 3:
                var = sum((v - m) ** 2 for v in vals) / (len(vals) - 1)
                if var > 0:
                    out["t"] = round(m / math.sqrt(var / len(vals)), 2)
        out["tiers"] = {a: {"calls": len(v), "avg_excess": round(sum(v) / len(v), 2)}
                        for a, v in sorted(tiers.items(), key=lambda kv: -_RANK[kv[0]])}
    except Exception:
        pass
    return out


def grade_pick(row):
    """A Symbols-to-Buy pick."""
    try:
        call = str(row.get("entry_call") or "").upper()
        res = row.get("exit_result")
        if call in ("BUY_NOW", "ACCUMULATE") and res in ("stop", "target"):
            ret = _num(row.get("exit_return"))
            return _g("GOOD" if res == "target" else "BAD",
                      "reached its target" if res == "target" else "hit its stop",
                      ret, ret, _num(row.get("exit_days")), None, True)
        ex, raw, h = _result(row, (60, 30, 7))
        if ex is None or not call:
            return dict(PENDING)
        b = band(h, row.get("vol"))
        final = h >= 30
        if call in ("BUY_NOW", "ACCUMULATE"):
            g = _directional(1.0, ex, b)
            kind = {"GOOD": "beat the index", "BAD": "lagged the index"}.get(g, "inside the noise band")
        elif call == "WAIT":
            g, kind = ("BAD", "ran without us") if ex >= 2 * b else ("GOOD", "waiting cost nothing")
        elif call == "AVOID":
            g = _directional(-1.0, ex, b)
            kind = {"GOOD": "avoiding was right", "BAD": "stock kept outperforming"}.get(g, "inside the noise band")
        else:
            return dict(PENDING)
        return _g(g, kind, ex, raw, h, b, final)
    except Exception:
        return dict(PENDING)


def grade_news(row):
    """A per-stock news read. Only a clear read backed by headlines is a call."""
    try:
        s = _num(row.get("stock_sentiment"))
        heads = _num(row.get("headlines")) or 0
        if s is None or abs(s) < NEWS_CALL or heads < 1:
            return _g("NO_CALL", "no clear read", final=False)
        ex, raw, h = _result(row, (3, 7))
        if ex is None:
            return dict(PENDING)
        b = band(h, row.get("vol"))
        g = _directional(1.0 if s > 0 else -1.0, ex, b)
        kind = {"GOOD": "stock moved with the news", "BAD": "stock moved against the news"}.get(
            g, "inside the noise band")
        return _g(g, kind, ex, raw, h, b, True)
    except Exception:
        return dict(PENDING)


def grade_tape(row):
    """The market-level news read, against the index itself."""
    try:
        s = _num(row.get("market_score"))
        if s is None or abs(s) < TAPE_CALL:
            return _g("NO_CALL", "no clear read", final=False)
        raw = _num(row.get("outcome_3"))
        if raw is None:
            return dict(PENDING)
        b = _BAND_FLOOR[3]
        g = _directional(1.0 if s > 0 else -1.0, raw, b)
        kind = {"GOOD": "index moved with the read", "BAD": "index moved against the read"}.get(
            g, "inside the noise band")
        return _g(g, kind, raw, raw, 3, b, True)
    except Exception:
        return dict(PENDING)


def attribute(row, grade):
    """Which input carried a graded verdict. For a bad call: the input that
    argued hardest for the side that lost. For a good call: the input that
    argued hardest for the side that won. Returns {"component", "label",
    "score"} or None when no single input stands out."""
    try:
        comps = row.get("components") if isinstance(row.get("components"), dict) else {}
        action = str(row.get("action") or "").upper()
        kind = grade.get("kind")
        if action in BULL:
            side = 1.0
        elif action in BEAR:
            side = -1.0
        elif kind == "missed gain":
            side = -1.0          # the inputs that read bearish held the call back
        elif kind == "missed warning":
            side = 1.0           # the inputs that read bullish hid the risk
        else:
            return None
        best, best_v = None, 0.0
        for c in COMPONENTS:
            v = _num(comps.get(c))
            if v is None:
                continue
            push = side * (v - 50.0) * _WEIGHT[c]
            if push > best_v + 1e-9:
                best, best_v = c, push
        if best is None or best_v < 0.5:
            return None
        return {"component": best, "label": _LABEL[best], "score": round(_num(comps[best]), 1)}
    except Exception:
        return None


def wilson(good, n, z=1.64):
    """90% interval for a rate; (None, None) when there is nothing to rate."""
    try:
        n = float(n)
        if n <= 0:
            return None, None
        p = max(0.0, min(1.0, float(good) / n))
        den = 1 + z * z / n
        mid = (p + z * z / (2 * n)) / den
        half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
        return round(max(0.0, mid - half) * 100, 1), round(min(1.0, mid + half) * 100, 1)
    except Exception:
        return None, None


def tally(graded, final_only=True):
    """graded: [(row, grade)]. Counts, the good rate among decided calls, and
    an interval sized by independent evidence (one per stock per week — the
    same stock re-read every day in one week is not seven separate tests)."""
    good = bad = neutral = pending = 0
    clusters = set()
    for row, g in graded:
        if g["grade"] in ("PENDING", "NO_CALL") or (final_only and not g.get("final")):
            pending += 1 if g["grade"] != "NO_CALL" else 0
            continue
        if g["grade"] == "GOOD":
            good += 1
        elif g["grade"] == "BAD":
            bad += 1
        else:
            neutral += 1
            continue
        clusters.add((row.get("ticker"), _week(row.get("date"))))
    decided = good + bad
    rate = round(good / decided * 100, 1) if decided else None
    n_eff = min(decided, len(clusters))
    lo, hi = wilson(round(rate / 100.0 * n_eff) if rate is not None else 0, n_eff)
    return {"graded": decided + neutral, "good": good, "bad": bad, "neutral": neutral,
            "pending": pending, "good_rate": rate, "independent": n_eff,
            "range": [lo, hi] if lo is not None else None}


def _group(graded, keyfn):
    out = {}
    for row, g in graded:
        k = keyfn(row)
        if k is None:
            continue
        out.setdefault(str(k), []).append((row, g))
    return {k: tally(v) for k, v in sorted(out.items())}


def _brief(row, g, cause=None):
    return {"ticker": row.get("ticker"), "date": row.get("date"),
            "call": row.get("action") or row.get("entry_call"),
            "result": g.get("kind"), "excess": g.get("excess"), "horizon": g.get("horizon"),
            "cause": (cause or {}).get("label") if cause else None}


def _recent(graded, grade, limit, with_cause=False):
    rows = [(r, g) for r, g in graded if g["grade"] == grade and g.get("final")]
    rows.sort(key=lambda x: (str(x[0].get("date")), -abs(x[1].get("excess") or 0)), reverse=True)
    return [_brief(r, g, attribute(r, g) if with_cause else None) for r, g in rows[:limit]]


def _causes(graded, grade):
    counts = {}
    for row, g in graded:
        if g["grade"] != grade or not g.get("final"):
            continue
        if grade == "GOOD" and str(row.get("action") or "").upper() == "HOLD":
            continue             # a quiet Hold has no input to credit
        a = attribute(row, g)
        key = a["label"] if a else "No single input (the blend, a cap or a guard)"
        counts[key] = counts.get(key, 0) + 1
    return [{"input": k, "calls": n} for k, n in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]


def _repeat(graded):
    """Names with bad calls in two or more separate weeks."""
    by = {}
    for row, g in graded:
        if not g.get("final") or g["grade"] not in ("GOOD", "BAD"):
            continue
        e = by.setdefault(row.get("ticker"), {"good": 0, "bad": 0, "weeks": set()})
        e["good" if g["grade"] == "GOOD" else "bad"] += 1
        if g["grade"] == "BAD":
            e["weeks"].add(_week(row.get("date")))
    out = [{"ticker": t, "bad": e["bad"], "good": e["good"], "weeks": len(e["weeks"])}
           for t, e in by.items() if t and len(e["weeks"]) >= 2 and e["bad"] > e["good"]]
    out.sort(key=lambda x: (-x["bad"], str(x["ticker"])))
    return out[:10]


def _vol_bucket(vol):
    v = _num(vol)
    if v is None or v <= 0:
        return None
    return "quiet stock" if v < 22.0 else ("average-volatility stock" if v < 35.0 else "volatile stock")


def _conviction_band(c):
    v = _num(c)
    if v is None:
        return None
    return "low conviction (<40)" if v < 40 else ("medium conviction (40-59)" if v < 60 else "high conviction (60+)")


_REGIME_WORDS = {"RISK_ON": "calm, rising market", "NEUTRAL": "mixed market", "RISK_OFF": "stressed market"}


def _contexts(row, grade):
    """Every condition a call was made under, in plain words."""
    out = []
    if row.get("regime") in _REGIME_WORDS:
        out.append(("Market", _REGIME_WORDS[row["regime"]]))
    vb = _vol_bucket(row.get("vol"))
    if vb:
        out.append(("Volatility", vb))
    tg = row.get("timing_grade")
    if isinstance(tg, str) and tg:
        out.append(("Entry timing", tg.replace("_", " ").title()))
    cb = _conviction_band(row.get("conviction"))
    if cb:
        out.append(("Conviction", cb))
    a = attribute(row, grade)
    if a:
        out.append(("Led by", a["label"]))
    return out


def concentration(graded, min_calls=5):
    """Where the bad calls cluster. For every condition a decided call was
    made under: how many calls, how many were bad, and the lift — that
    condition's bad rate divided by the bad rate of all decided calls. A lift
    of 1.5 means mistakes were half again as common there."""
    dec = [(r, g) for r, g in graded if g.get("final") and g["grade"] in ("GOOD", "BAD")]
    if not dec:
        return []
    base = sum(1 for _, g in dec if g["grade"] == "BAD") / float(len(dec))
    acc = {}
    for r, g in dec:
        for kind, label in _contexts(r, g):
            e = acc.setdefault((kind, label), {"calls": 0, "bad": 0, "clusters": set()})
            e["calls"] += 1
            e["bad"] += 1 if g["grade"] == "BAD" else 0
            e["clusters"].add((r.get("ticker"), _week(r.get("date"))))
    out = []
    for (kind, label), e in acc.items():
        if e["calls"] < min_calls:
            continue
        rate = e["bad"] / float(e["calls"])
        out.append({"condition": kind, "value": label, "calls": e["calls"], "bad": e["bad"],
                    "independent": min(e["calls"], len(e["clusters"])),
                    "bad_rate": round(rate * 100, 1),
                    "lift": round(rate / base, 2) if base > 0 else None})
    out.sort(key=lambda x: (-(x["lift"] or 0), -x["calls"], x["condition"], x["value"]))
    return out[:12]


_CORRECTION_KINDS = (("guard ", "Learned guard"), ("lesson ", "Lesson: leading input"),
                     ("context ", "Lesson: market or volatility"),
                     ("hold-lesson ", "Lesson: hold warning"),
                     ("ranking caution", "Ranking caution"),
                     ("repeat-miss memory", "Repeat-miss memory"))


def corrections_audit(rows):
    """Were the system's own corrections right? Every verdict records which
    learned correction changed it. Each such call is graded as the bullish
    call it would have been: if the stock then lagged the index, stepping it
    down was right; if it beat the index, the correction cost a gain."""
    acc = {}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        notes = r.get("applied") if isinstance(r.get("applied"), list) else []
        kinds = {label for n in notes if isinstance(n, str)
                 for prefix, label in _CORRECTION_KINDS
                 if (n == prefix if prefix == "repeat-miss memory" else n.startswith(prefix))}
        if not kinds:
            continue
        g = grade_verdict(dict(r, action="BUY"))
        for k in kinds:
            e = acc.setdefault(k, {"fired": 0, "scored": 0, "right": 0, "cost_a_gain": 0, "neutral": 0, "sum": 0.0})
            e["fired"] += 1
            if not g.get("final") or g["grade"] not in ("GOOD", "BAD", "NEUTRAL"):
                continue
            e["scored"] += 1
            e["right" if g["grade"] == "BAD" else "cost_a_gain" if g["grade"] == "GOOD" else "neutral"] += 1
            e["sum"] += g.get("excess") or 0.0
    out = []
    for k, e in sorted(acc.items()):
        out.append({"correction": k, "fired": e["fired"], "scored": e["scored"], "right": e["right"],
                    "cost_a_gain": e["cost_a_gain"], "neutral": e["neutral"],
                    "avg_excess_after": round(e["sum"] / e["scored"], 2) if e["scored"] else None})
    return out


def _largest(graded, limit=5):
    rows = [(r, g) for r, g in graded if g["grade"] == "BAD" and g.get("final") and g.get("excess") is not None]
    rows.sort(key=lambda x: -abs(x[1]["excess"]))
    return [_brief(r, g, attribute(r, g)) for r, g in rows[:limit]]


def mistake_types(graded):
    """Counts of each kind of bad call, and of windfall wins."""
    out = {k: 0 for k in ("thesis", "timing", "shock", "data", "windfall", "untyped")}
    for r, g in graded or []:
        if not g.get("final") or g.get("grade") not in ("GOOD", "BAD"):
            continue
        t = mistake_type(r, g)
        if t:
            out[t] += 1
        elif g["grade"] == "BAD":
            out["untyped"] += 1
    return out


def hold_misses(graded):
    """Hold calls: how many missed a gain, how many missed a warning."""
    holds = [(r, g) for r, g in graded or []
             if str(r.get("action") or "").upper() == "HOLD" and g.get("final") and g["grade"] in ("GOOD", "BAD")]
    gain = [g["excess"] for _r, g in holds if g.get("kind") == "missed gain" and g.get("excess") is not None]
    warn = [g["excess"] for _r, g in holds if g.get("kind") == "missed warning" and g.get("excess") is not None]
    return {"holds": len(holds), "missed_gain": len(gain), "missed_warning": len(warn),
            "avg_missed_gain": round(sum(gain) / len(gain), 2) if gain else None,
            "avg_missed_warning": round(sum(warn) / len(warn), 2) if warn else None}


def breadth_bucket(adv_pct):
    v = _num(adv_pct)
    if v is None:
        return None
    return "broad advance" if v >= BREADTH_STRONG else ("broad decline" if v <= BREADTH_WEAK else "mixed")


def session_record(market_rows, bench):
    """Daily Summary: what the index did after sessions grouped by breadth.
    Forward returns start at that session's close, so the session's own move
    is never counted as its result."""
    out = {"sessions": 0, "latest": None, "buckets": {}, "min_sessions": MIN_SESSIONS}
    try:
        rows = [r for r in market_rows or []
                if isinstance(r, dict) and _num(r.get("adv_pct")) is not None and r.get("date")]
        rows.sort(key=lambda r: str(r["date"]))
        out["sessions"] = len(rows)
        acc = {}
        for r in rows:
            b = breadth_bucket(r["adv_pct"])
            e = acc.setdefault(b, {"sessions": 0, 1: [], 3: []})
            e["sessions"] += 1
            for h in (1, 3):
                fwd = None
                try:
                    if bench is not None and bench.ok():
                        fwd = bench.ret(str(r["date"])[:10], h)
                except Exception:
                    fwd = None
                if fwd is not None:
                    e[h].append(fwd)
        for b, e in acc.items():
            rec = {"sessions": e["sessions"]}
            for h in (1, 3):
                vals = e[h]
                if len(vals) >= MIN_SESSIONS:
                    rec["next_%dd" % h] = {
                        "scored": len(vals),
                        "up_rate": round(sum(1 for v in vals if v > 0) / len(vals) * 100, 1),
                        "avg_pct": round(sum(vals) / len(vals), 2)}
                else:
                    rec["next_%dd" % h] = {"scored": len(vals), "up_rate": None, "avg_pct": None}
            out["buckets"][b] = rec
        if rows:
            last = rows[-1]
            out["latest"] = {"date": last["date"], "adv_pct": round(_num(last["adv_pct"]), 1),
                             "bucket": breadth_bucket(last["adv_pct"]),
                             "final": bool(last.get("breadth_final"))}
    except Exception:
        pass
    return out


def _page(graded, key=None, with_cause=False, limit=8):
    out = {"record": tally(graded), "early": tally(
        [(r, g) for r, g in graded if not g.get("final") and g["grade"] in ("GOOD", "BAD", "NEUTRAL")],
        final_only=False)}
    if key:
        out["by_call"] = _group(graded, key)
    out["mistakes"] = _recent(graded, "BAD", limit, with_cause)
    out["wins"] = _recent(graded, "GOOD", limit, with_cause)
    return out


def build(verdict_rows=None, stb_rows=None, news_rows=None, market_rows=None,
          bench=None, ticker=None):
    """The whole scorecard. Rows must already carry ex_<h> where an index
    figure exists (self_learning.add_excess). `ticker` narrows the stock-level
    sections to one name. Never raises; a section that fails comes back empty."""
    out = {"ok": True, "rules": RULES, "ticker": None}
    t = str(ticker).upper().strip() if ticker else None
    out["ticker"] = t

    def only(rows):
        rows = [r for r in rows or [] if isinstance(r, dict)]
        return [r for r in rows if str(r.get("ticker") or "").upper() == t] if t else rows

    try:
        vg = [(r, grade_verdict(r)) for r in only(verdict_rows)]
        page = _page(vg, lambda r: str(r.get("action") or "").upper() or None, with_cause=True)
        page["by_regime"] = _group(vg, lambda r: r.get("regime"))
        page["what_misled"] = _causes(vg, "BAD")
        page["what_worked"] = _causes(vg, "GOOD")
        page["repeat_misses"] = _repeat(vg)
        page["where_mistakes_concentrate"] = concentration(vg)
        page["largest_misses"] = _largest(vg)
        page["corrections_audit"] = corrections_audit(only(verdict_rows))
        page["mistake_types"] = mistake_types(vg)
        page["hold_misses"] = hold_misses(vg)
        page["ranking"] = ranking(only(verdict_rows))
        page["rough_paths"] = sum(1 for _r, g in vg if g.get("rough_path"))
        out["analyze"] = page
    except Exception:
        out["analyze"] = {"record": tally([])}
    try:
        sg = [(r, grade_pick(r)) for r in only(stb_rows)]
        page = _page(sg, lambda r: str(r.get("entry_call") or "").upper() or None)
        page["repeat_misses"] = _repeat(sg)
        out["stb"] = page
    except Exception:
        out["stb"] = {"record": tally([])}
    try:
        ng = [(r, grade_news(r)) for r in only(news_rows)]
        tg = [(r, grade_tape(r)) for r in (market_rows or []) if isinstance(r, dict)]
        out["news"] = {"stock": _page(ng, lambda r: "positive" if (_num(r.get("stock_sentiment")) or 0) > 0
                                      else "negative"),
                       "tape": {"record": tally(tg)}}
    except Exception:
        out["news"] = {"stock": {"record": tally([])}, "tape": {"record": tally([])}}
    try:
        out["daily"] = session_record(market_rows, bench)
    except Exception:
        out["daily"] = {"sessions": 0, "latest": None, "buckets": {}, "min_sessions": MIN_SESSIONS}
    return out
