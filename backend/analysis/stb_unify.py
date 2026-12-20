"""One verdict per ticker, on every page.

The Analyze page's day record (decision + reconciled entry timing) is the
single source of truth. This module makes a Symbols-to-Buy pick say exactly
what that record says, so the two pages cannot disagree:

  * the pick's `timing` becomes the record's entry call (already capped by
    the System Decision), and `system_verdict` carries the decision itself;
  * a pick with no record yet, or whose live price has moved away from the
    price the record was graded on, shows a WITHHELD entry call (never a buy)
    until the record is (re)computed;
  * names the decision engine is against (REDUCE / AVOID) leave the list
    while enough picks remain.

Pure functions: no network, no I/O, inputs never mutated, never raises.
"""

from analysis.stb_timing import reconcile_with_verdict

# Live price vs the price the record was graded on. Beyond this the entry
# call is a statement about a different price and is withheld until re-graded.
PRICE_DRIFT_LIMIT = 0.03
PICKS_FLOOR = 15

_LABEL = {"BUY_NOW": "Buy Now", "ACCUMULATE": "Accumulate", "WAIT": "Wait",
          "AVOID": "Avoid", "UNRATED": "Unrated"}
_STALE_NOTE = ("Price has moved since this name was last graded — the entry "
               "call is withheld until the decision engine re-grades it")


def _f(v):
    try:
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    except (TypeError, ValueError):
        return None


def record_price(record):
    """The price a day record was graded on, or None."""
    if not isinstance(record, dict):
        return None
    p = _f((record.get("latest") or {}).get("price")) if isinstance(record.get("latest"), dict) else None
    if p is None or p <= 0:
        p = _f((record.get("info") or {}).get("current_price")) if isinstance(record.get("info"), dict) else None
    return p if p is not None and p > 0 else None


def _prob_up_30(record):
    fc = (record.get("forecast") or {}).get("forecasts") if isinstance(record.get("forecast"), dict) else None
    if isinstance(fc, list):
        for f in fc:
            if isinstance(f, dict) and f.get("days") == 30:
                return _f(f.get("prob_up"))
    return None


def record_state(pick, record, drift_limit=PRICE_DRIFT_LIMIT):
    """'ready' | 'pending' (no record) | 'stale' (price moved off the record)."""
    if not isinstance(record, dict) or not isinstance(record.get("decision"), dict):
        return "pending"
    rp = record_price(record)
    live = _f((pick or {}).get("entry_price"))
    if rp is None or live is None or live <= 0:
        return "ready"
    if abs(live - rp) / rp > drift_limit:
        return "stale"
    t = record.get("timing")
    plan = t.get("entry_plan") if isinstance(t, dict) else None
    stop = _f(plan.get("structural_stop")) if isinstance(plan, dict) else None
    if stop is not None and live <= stop:
        return "stale"
    return "ready"


def _verdict_view(record):
    d = record.get("decision") or {}
    ok = bool(d.get("ok"))
    return {
        "ok": ok,
        "status": "READY",
        "action": d.get("action") if ok else "UNRATED",
        "stance": d.get("stance"),
        "conviction": d.get("conviction"),
        "score": d.get("score"),
        "instruction": d.get("instruction"),
        "vetoed": bool(d.get("vetoed")),
        "earnings_blackout": bool(d.get("earnings_blackout")),
        "top_risk": (d.get("risks") or [None])[0],
        "prob_up_30": _prob_up_30(record),
        "graded_price": record_price(record),
    }


def _entry_reason(timing):
    if not isinstance(timing, dict):
        return None
    if not timing.get("ok"):
        return None
    g = timing.get("grade")
    note = str(timing.get("verdict_note") or "").strip()
    if g == "BUY_NOW":
        return "Entry confirmed — system verdict BUY and entry timing clean"
    if note:
        return f"Entry call {_LABEL.get(g, g)}: {note}"
    caps = timing.get("grade_caps") or []
    if caps:
        return f"Entry call {_LABEL.get(g, g)}: {caps[0]}"
    return f"Entry call {_LABEL.get(g, g)}"


def unify_pick(pick, record, drift_limit=PRICE_DRIFT_LIMIT):
    """Return a copy of `pick` whose entry call and verdict are the record's."""
    out = dict(pick or {})
    try:
        state = record_state(pick, record, drift_limit)
        if state == "ready":
            verdict = _verdict_view(record)
            rt = record.get("timing")
            if isinstance(rt, dict):
                timing = reconcile_with_verdict(rt, record.get("decision"))
            else:
                timing = reconcile_with_verdict(out.get("timing"), record.get("decision"))
        else:
            verdict = {"ok": False, "status": "PENDING" if state == "pending" else "REGRADING",
                       "action": None}
            timing = reconcile_with_verdict(out.get("timing"), None)
            if state == "stale" and isinstance(timing, dict):
                timing = dict(timing)
                timing["verdict_note"] = _STALE_NOTE
                if timing.get("ok"):
                    timing["summary"] = _STALE_NOTE + "."
        out["timing"] = timing
        out["system_verdict"] = verdict
        out["verdict_state"] = state
        reasons = [r for r in (out.get("reasons") or [])
                   if not str(r).startswith(("Entry timing", "Entry call", "Entry confirmed"))]
        line = _entry_reason(timing)
        if line:
            g = timing.get("grade") if isinstance(timing, dict) else None
            reasons = (reasons + [line]) if g == "BUY_NOW" else ([line] + reasons)
        out["reasons"] = reasons[:5]
    except Exception:
        # Fail closed: a pick we could not unify is never shown as a buy.
        out["timing"] = reconcile_with_verdict(out.get("timing"), None)
        out["system_verdict"] = {"ok": False, "status": "PENDING", "action": None}
        out["verdict_state"] = "pending"
    return out


def unify_picks(picks, records, floor=PICKS_FLOOR, drift_limit=PRICE_DRIFT_LIMIT):
    """Unify a ranked pick list with the day records.

    records: {TICKER: day record or None}. Returns (picks, meta) where meta has
    ready / pending / stale ticker lists and the tickers gated off the list.
    Order is preserved; REDUCE/AVOID-verdict names are removed from the bottom
    up while more than `floor` picks remain.
    """
    recs = records if isinstance(records, dict) else {}
    out = []
    for p in (picks or []):
        t = str((p or {}).get("ticker") or "").upper()
        out.append(unify_pick(p, recs.get(t), drift_limit))

    gated = []
    for i in range(len(out) - 1, -1, -1):
        if len(out) <= floor:
            break
        v = out[i].get("system_verdict") or {}
        if v.get("ok") and v.get("action") in ("REDUCE", "AVOID"):
            gated.append(out[i].get("ticker"))
            del out[i]

    meta = {"ready": [], "pending": [], "stale": [], "gated": gated, "total": len(out)}
    for p in out:
        meta.setdefault(p.get("verdict_state") or "pending", []).append(p.get("ticker"))
    return out, meta


__all__ = ["unify_pick", "unify_picks", "record_state", "record_price",
           "PRICE_DRIFT_LIMIT", "PICKS_FLOOR"]
