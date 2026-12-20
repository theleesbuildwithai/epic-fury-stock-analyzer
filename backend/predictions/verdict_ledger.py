"""
Verdict Ledger — the accuracy loop.

Records every System Decision the engine issues and later scores it against
what the market actually did. This is how the system stops being "judgment
encoded in weights" and becomes measurable: hit rate by action, and whether
a stated 58% upside probability is actually right 58% of the time.

Two ledgers, one scoring mechanism:
  verdict_ledger    one row per ticker per day for every System Decision
  stb_pick_ledger   one row per ticker per day for every Symbols-to-Buy pick,
                    with the entry call it was shown with (Buy Now / Accumulate
                    / Wait / Avoid) and the System Decision behind that call

ZERO extra network I/O by design:
  - Recording happens inside the analyze request that produced the verdict.
  - Outcome scoring piggybacks on LATER analyze requests for the same ticker:
    their price history already contains the "future" of older verdicts.

Fail-safe everywhere: a ledger problem must never break an analyze response.
"""

import json
import os
import sqlite3
from datetime import datetime, timedelta

# Outcomes are scored at these calendar-day horizons after the verdict date.
HORIZONS = (7, 30)
# Symbols-to-Buy picks are 6-12 week holds, so they are also scored at 60 days.
STB_HORIZONS = (7, 30, 60)

# Degraded/placeholder prices must never enter the ledger.
_MIN_PRICE = 0.01

_ENTRY_CALLS = ("BUY_NOW", "ACCUMULATE", "WAIT", "AVOID")
_ACTIONS = ("BUY", "ACCUMULATE", "HOLD", "REDUCE", "AVOID")


def _conn():
    db_path = os.environ.get("DB_PATH", "predictions.db")
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS verdict_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL,
            date TEXT NOT NULL,
            action TEXT NOT NULL,
            stance TEXT,
            conviction INTEGER,
            composite REAL,
            components TEXT,
            prob_up_30 REAL,
            price REAL NOT NULL,
            outcome_7 REAL,
            outcome_30 REAL,
            scored_at TEXT,
            UNIQUE(ticker, date)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS stb_pick_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL,
            date TEXT NOT NULL,
            rank INTEGER,
            confidence REAL,
            fundamental_score REAL,
            entry_call TEXT NOT NULL,
            engine_grade TEXT,
            timing_score REAL,
            system_action TEXT NOT NULL,
            composite REAL,
            prob_up_30 REAL,
            price REAL NOT NULL,
            stop REAL,
            target REAL,
            outcome_7 REAL,
            outcome_30 REAL,
            outcome_60 REAL,
            scored_at TEXT,
            UNIQUE(ticker, date)
        )
    """)
    return conn


def _num(v):
    try:
        f = float(v)
        if f != f:  # NaN
            return None
        return f
    except (TypeError, ValueError):
        return None


def record_verdict(ticker, decision, forecast=None, price=None, date=None):
    """Insert today's verdict for a ticker. One row per ticker per day —
    the FIRST verdict of the day stands (deterministic, no revisionism).

    Returns True if a row was written, False if skipped (no valid verdict,
    no valid price, or already recorded today).
    """
    if not isinstance(decision, dict) or not decision.get("ok"):
        return False
    action = decision.get("action")
    if not isinstance(action, str) or action == "UNRATED":
        return False
    px = _num(price)
    if px is None or px < _MIN_PRICE:
        return False

    day = date or datetime.utcnow().strftime("%Y-%m-%d")
    prob30 = _prob_up_30(forecast)

    try:
        conn = _conn()
        with conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO verdict_ledger
                   (ticker, date, action, stance, conviction, composite,
                    components, prob_up_30, price)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(ticker).upper(), day, action,
                    decision.get("stance"),
                    int(_num(decision.get("conviction")) or 0),
                    _num(decision.get("score")),
                    json.dumps(decision.get("components") or {}),
                    prob30, px,
                ),
            )
            return cur.rowcount > 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _prob_up_30(forecast):
    fc = (forecast or {}).get("forecasts") if isinstance(forecast, dict) else None
    if isinstance(fc, list):
        for f in fc:
            if isinstance(f, dict) and f.get("days") == 30:
                return _num(f.get("prob_up"))
    return None


def record_stb_pick(ticker, pick, timing, decision, forecast=None, price=None, date=None):
    """Insert today's Symbols-to-Buy pick. One row per ticker per day — the
    FIRST entry call of the day stands, exactly like the verdict ledger.

    `timing` is the entry read as shown (already reconciled with the verdict),
    `decision` the System Decision it was reconciled with. A pick is only
    recorded once BOTH exist and are graded: a row means "this is what the page
    told you about this name", so a pending or withheld read is not a row.

    Returns True if a row was written, False if skipped.
    """
    if not isinstance(decision, dict) or not decision.get("ok"):
        return False
    action = decision.get("action")
    if action not in _ACTIONS:
        return False
    if not isinstance(timing, dict) or not timing.get("ok"):
        return False
    call = timing.get("grade")
    if call not in _ENTRY_CALLS:
        return False
    px = _num(price)
    if px is None or px < _MIN_PRICE:
        return False
    pick = pick if isinstance(pick, dict) else {}

    def _pos(v):
        f = _num(v)
        return f if f is not None and f > 0 else None

    rank = _num(pick.get("rank"))
    day = date or datetime.utcnow().strftime("%Y-%m-%d")
    try:
        conn = _conn()
        with conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO stb_pick_ledger
                   (ticker, date, rank, confidence, fundamental_score, entry_call,
                    engine_grade, timing_score, system_action, composite,
                    prob_up_30, price, stop, target)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(ticker).upper(), day,
                    int(rank) if rank is not None else None,
                    _num(pick.get("confidence")),
                    _num(pick.get("fundamental_score")),
                    call,
                    (timing.get("engine_grade") if timing.get("engine_grade") in _ENTRY_CALLS
                     else call),
                    _num(timing.get("timing_score")),
                    action,
                    _num(decision.get("score")),
                    _prob_up_30(forecast),
                    px,
                    _pos(pick.get("stop_loss")),
                    _pos(pick.get("target_price")),
                ),
            )
            return cur.rowcount > 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _score_table(conn, table, horizons, ticker, close_on_or_after,
                 first_date=None, close_on_or_before=None):
    """Fill matured, still-empty outcome columns of one ledger table."""
    cols = [f"outcome_{h}" for h in horizons]
    pending = " OR ".join(f"{c} IS NULL" for c in cols)
    rows = conn.execute(
        f"SELECT id, date, price, {', '.join(cols)} FROM {table} "
        f"WHERE ticker = ? AND ({pending})",
        (str(ticker).upper(),),
    ).fetchall()
    updated = 0
    for row in rows:
        rid, vdate, vprice = row[0], row[1], row[2]
        old = list(row[3:])
        try:
            base = datetime.strptime(vdate, "%Y-%m-%d")
        except (TypeError, ValueError):
            continue
        vp = _num(vprice)
        if vp is None or vp < _MIN_PRICE:
            continue
        # The series must reach back to the verdict date. Without this a short
        # history scored an old verdict from its FIRST bar, i.e. the wrong date.
        if first_date is not None and first_date > vdate:
            continue
        # Split / adjustment guard: when the series' own close on the verdict
        # date is far from the recorded price, the history has been re-based
        # since (a split). Measure the return inside the series instead of
        # comparing a pre-split price with post-split bars.
        if close_on_or_before is not None:
            bc = close_on_or_before(vdate)
            if bc is not None and not (0.8 <= bc / vp <= 1.25):
                vp = bc
        new = list(old)
        for i, h in enumerate(horizons):
            if old[i] is None:
                c = close_on_or_after((base + timedelta(days=h)).strftime("%Y-%m-%d"))
                if c is not None:
                    new[i] = round((c - vp) / vp * 100.0, 3)
        if new != old:
            sets = ", ".join(f"{c} = ?" for c in cols)
            # scored_at marks the row complete: stamped once the LAST horizon lands.
            conn.execute(
                f"UPDATE {table} SET {sets}, "
                f"scored_at = CASE WHEN ? IS NOT NULL THEN ? ELSE scored_at END "
                f"WHERE id = ?",
                (*new, new[-1], datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"), rid),
            )
            updated += 1
    return updated


def score_pending(ticker, chart_data, as_of=None):
    """Backfill outcomes for this ticker's matured, unscored rows in BOTH
    ledgers using the price history the caller already fetched (list of
    {date, close}).

    For each horizon H, the outcome is the pct return to the first close on
    or after verdict_date + H calendar days. Returns number of rows updated.
    """
    if not isinstance(chart_data, list) or not chart_data:
        return 0
    series = []
    for p in chart_data:
        if not isinstance(p, dict):
            continue
        d = p.get("date")
        c = _num(p.get("close"))
        if isinstance(d, str) and len(d) >= 10 and c is not None and c >= _MIN_PRICE:
            series.append((d[:10], c))
    # Bars dated on or after `as_of` (default: today, UTC) are excluded: the
    # newest bar of a live fetch is a partial session, not a close.
    cutoff = as_of or datetime.utcnow().strftime("%Y-%m-%d")
    series = [(d, c) for d, c in series if d < cutoff]
    if not series:
        return 0
    series.sort()
    first_date = series[0][0]

    def close_on_or_after(day_iso):
        for d, c in series:
            if d >= day_iso:
                return c
        return None

    def close_on_or_before(day_iso):
        found = None
        for d, c in series:
            if d > day_iso:
                break
            found = c
        return found

    updated = 0
    try:
        conn = _conn()
        with conn:
            updated += _score_table(conn, "verdict_ledger", HORIZONS,
                                    ticker, close_on_or_after,
                                    first_date, close_on_or_before)
            updated += _score_table(conn, "stb_pick_ledger", STB_HORIZONS,
                                    ticker, close_on_or_after,
                                    first_date, close_on_or_before)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return updated


def pending_matured_tickers(as_of=None):
    """Distinct tickers holding rows (in either ledger) whose scoring horizon
    has already passed but whose outcome is still NULL. These will never
    self-score unless the ticker is re-analyzed — the active sweep uses this
    list.
    """
    day = as_of or datetime.utcnow().strftime("%Y-%m-%d")
    try:
        base = datetime.strptime(day, "%Y-%m-%d")
    except (TypeError, ValueError):
        return []

    def _cut(h):
        return (base - timedelta(days=h)).strftime("%Y-%m-%d")

    conn = None
    try:
        conn = _conn()
        found = set()
        for table, horizons in (("verdict_ledger", HORIZONS),
                                ("stb_pick_ledger", STB_HORIZONS)):
            where = " OR ".join(f"(outcome_{h} IS NULL AND date <= ?)" for h in horizons)
            for (t,) in conn.execute(
                    f"SELECT DISTINCT ticker FROM {table} WHERE {where}",
                    tuple(_cut(h) for h in horizons)):
                found.add(t)
        return sorted(found)
    except Exception:
        return []
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass


def ledger_rows(table="verdict", limit=1000):
    """Row-level read of a ledger, newest first. Never raises.

    table: "verdict" or "stb". Returns a list of plain dicts.
    """
    name = {"verdict": "verdict_ledger", "stb": "stb_pick_ledger"}.get(table)
    if not name:
        return []
    try:
        lim = max(1, min(5000, int(limit)))
    except (TypeError, ValueError):
        lim = 1000
    conn = None
    try:
        conn = _conn()
        cur = conn.execute(
            f"SELECT * FROM {name} ORDER BY date DESC, ticker ASC LIMIT ?", (lim,))
        cols = [d[0] for d in cur.description]
        out = []
        for row in cur.fetchall():
            rec = dict(zip(cols, row))
            rec.pop("id", None)
            if "components" in rec:
                try:
                    rec["components"] = json.loads(rec["components"] or "{}")
                except (TypeError, ValueError):
                    rec["components"] = {}
            out.append(rec)
        return out
    except Exception:
        return []
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass


def stb_accuracy_summary():
    """Measured results of Symbols-to-Buy picks, split by the entry call shown.

    by_entry_call: n, average return at 7/30/60 days and hit rate — a buyable
      call (BUY_NOW / ACCUMULATE) hits when the return is positive, an AVOID
      call when it is negative; WAIT is a no-entry call and has no hit.
    buyable_vs_withheld: the same picks grouped into "the page said buy" and
      "the page said do not enter" — the spread is what the entry call is worth.
    Counts are always reported so a small sample reads as small.
    """
    out = {"ok": True, "total_picks": 0, "distinct_tickers": 0,
           "by_entry_call": {}, "buyable_vs_withheld": {},
           "note": ("One row per pick per day, recorded with the entry call the page "
                    "showed. Returns are measured from the price at that moment to "
                    "the first close on or after 7, 30 and 60 calendar days.")}
    try:
        conn = _conn()
        rows = conn.execute(
            "SELECT entry_call, outcome_7, outcome_30, outcome_60 FROM stb_pick_ledger"
        ).fetchall()
        out["distinct_tickers"] = conn.execute(
            "SELECT COUNT(DISTINCT ticker) FROM stb_pick_ledger").fetchone()[0]
    except Exception as e:
        return {"ok": False, "error": f"stb ledger read failed: {e}"}
    finally:
        try:
            conn.close()
        except Exception:
            pass

    out["total_picks"] = len(rows)

    def _blank():
        return {"n": 0, **{f"sum{h}": 0.0 for h in STB_HORIZONS},
                **{f"n{h}": 0 for h in STB_HORIZONS},
                **{f"hit{h}": 0 for h in STB_HORIZONS},
                **{f"elig{h}": 0 for h in STB_HORIZONS}}

    by, groups = {}, {"buyable": _blank(), "withheld": _blank()}
    for call, o7, o30, o60 in rows:
        a = by.setdefault(call, _blank())
        g = groups["buyable" if call in ("BUY_NOW", "ACCUMULATE") else "withheld"]
        a["n"] += 1
        g["n"] += 1
        for h, o in zip(STB_HORIZONS, (o7, o30, o60)):
            if o is None:
                continue
            for acc in (a, g):
                acc[f"sum{h}"] += o
                acc[f"n{h}"] += 1
            if call in ("BUY_NOW", "ACCUMULATE"):
                a[f"elig{h}"] += 1
                if o > 0:
                    a[f"hit{h}"] += 1
            elif call == "AVOID":
                a[f"elig{h}"] += 1
                if o < 0:
                    a[f"hit{h}"] += 1

    def _fmt(a, hits=True):
        rec = {"picks": a["n"]}
        for h in STB_HORIZONS:
            rec[f"scored_{h}d"] = a[f"n{h}"]
            rec[f"avg_return_{h}d_pct"] = (round(a[f"sum{h}"] / a[f"n{h}"], 2)
                                           if a[f"n{h}"] else None)
            if hits:
                rec[f"hit_rate_{h}d_pct"] = (round(a[f"hit{h}"] / a[f"elig{h}"] * 100.0, 1)
                                             if a[f"elig{h}"] else None)
        return rec

    for call in _ENTRY_CALLS:
        if call in by:
            out["by_entry_call"][call] = _fmt(by[call])
    for name, g in groups.items():
        out["buyable_vs_withheld"][name] = _fmt(g, hits=False)
    return out


def accuracy_summary():
    """Aggregate the scored ledger into measured accuracy.

    - by_action: n, avg 7d/30d return, hit rate (bullish verdicts hit when
      the 30d return is positive, bearish when negative; HOLD has no "hit").
    - calibration: stated 30d upside probability bands vs realized up-rate.
    Honest by construction: returns counts so small samples read as small.
    """
    out = {
        "ok": True,
        "total_verdicts": 0,
        "scored_7d": 0,
        "scored_30d": 0,
        "overall": {},
        "by_action": {},
        "calibration": [],
        "note": ("Hit rate = outcome agreed with the verdict's direction at that "
                 "horizon (bullish verdicts need a positive return, bearish need "
                 "negative; HOLD has no hit). Small samples mean wide error bars — "
                 "counts are shown for a reason."),
    }
    try:
        conn = _conn()
        rows = conn.execute(
            """SELECT action, prob_up_30, outcome_7, outcome_30
               FROM verdict_ledger"""
        ).fetchall()
    except Exception as e:
        return {"ok": False, "error": f"ledger read failed: {e}"}
    finally:
        try:
            conn.close()
        except Exception:
            pass

    out["total_verdicts"] = len(rows)
    by = {}
    bands = [
        {"band": "<=45%", "lo": None, "hi": 45.0, "n": 0, "up": 0},
        {"band": "45-55%", "lo": 45.0, "hi": 55.0, "n": 0, "up": 0},
        {"band": ">=55%", "lo": 55.0, "hi": None, "n": 0, "up": 0},
    ]
    for action, prob30, o7, o30 in rows:
        a = by.setdefault(action, {"n": 0, "scored": 0, "sum7": 0.0, "n7": 0,
                                   "sum30": 0.0, "hits": 0, "hit_eligible": 0,
                                   "hits7": 0, "hit_eligible7": 0})
        a["n"] += 1
        if o7 is not None:
            a["sum7"] += o7
            a["n7"] += 1
            out["scored_7d"] += 1
            if action in ("BUY", "ACCUMULATE"):
                a["hit_eligible7"] += 1
                if o7 > 0:
                    a["hits7"] += 1
            elif action in ("REDUCE", "AVOID"):
                a["hit_eligible7"] += 1
                if o7 < 0:
                    a["hits7"] += 1
        if o30 is None:
            continue
        a["scored"] += 1
        a["sum30"] += o30
        out["scored_30d"] += 1
        if action in ("BUY", "ACCUMULATE"):
            a["hit_eligible"] += 1
            if o30 > 0:
                a["hits"] += 1
        elif action in ("REDUCE", "AVOID"):
            a["hit_eligible"] += 1
            if o30 < 0:
                a["hits"] += 1
        p = _num(prob30)
        if p is not None:
            for b in bands:
                if (b["lo"] is None or p > b["lo"]) and (b["hi"] is None or p <= b["hi"]):
                    b["n"] += 1
                    if o30 > 0:
                        b["up"] += 1
                    break

    tot_hits7 = tot_elig7 = tot_hits30 = tot_elig30 = 0
    for action, a in by.items():
        tot_hits7 += a["hits7"]
        tot_elig7 += a["hit_eligible7"]
        tot_hits30 += a["hits"]
        tot_elig30 += a["hit_eligible"]
        out["by_action"][action] = {
            "verdicts": a["n"],
            "scored_30d": a["scored"],
            "avg_return_7d_pct": round(a["sum7"] / a["n7"], 2) if a["n7"] else None,
            "avg_return_30d_pct": round(a["sum30"] / a["scored"], 2) if a["scored"] else None,
            "hit_rate_7d_pct": (round(a["hits7"] / a["hit_eligible7"] * 100.0, 1)
                                if a["hit_eligible7"] else None),
            "hit_sample_7d": a["hit_eligible7"],
            "hit_rate_pct": (round(a["hits"] / a["hit_eligible"] * 100.0, 1)
                             if a["hit_eligible"] else None),
            "hit_sample": a["hit_eligible"],
        }
    out["overall"] = {
        "hit_rate_7d_pct": (round(tot_hits7 / tot_elig7 * 100.0, 1)
                            if tot_elig7 else None),
        "hits_7d": tot_hits7,
        "misses_7d": tot_elig7 - tot_hits7,
        "hit_rate_30d_pct": (round(tot_hits30 / tot_elig30 * 100.0, 1)
                             if tot_elig30 else None),
        "hits_30d": tot_hits30,
        "misses_30d": tot_elig30 - tot_hits30,
    }
    out["calibration"] = [
        {"stated_prob_up_30d": b["band"], "n": b["n"],
         "realized_up_rate_pct": round(b["up"] / b["n"] * 100.0, 1) if b["n"] else None}
        for b in bands
    ]
    return out
