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
import threading
from datetime import datetime, timedelta

# Outcomes are scored at these calendar-day horizons after the verdict date.
HORIZONS = (7, 30)
# Symbols-to-Buy picks are 6-12 week holds, so they are also scored at 60 days.
STB_HORIZONS = (7, 30, 60)

# Degraded/placeholder prices must never enter the ledger.
_MIN_PRICE = 0.01

_ENTRY_CALLS = ("BUY_NOW", "ACCUMULATE", "WAIT", "AVOID")
_ACTIONS = ("BUY", "ACCUMULATE", "HOLD", "REDUCE", "AVOID")


_VERDICT_COLS = (
    ("prob_up_30_raw", "REAL"), ("prob_up_7_raw", "REAL"),
    ("base_action", "TEXT"), ("timing_grade", "TEXT"), ("learn_version", "INTEGER"),
    # What the verdict was built from, kept so every input can be scored on its
    # own: the entry-timing signals and technical factors, the market regime,
    # the stock's volatility, the confidence model's read and where the verdict
    # came from (a page view, the STB fill, or the unattended broad pass).
    ("signals", "TEXT"), ("regime", "TEXT"), ("vol", "REAL"),
    ("meta_prob", "REAL"), ("source", "TEXT"),
    # Which learned corrections changed this verdict (so each correction can
    # itself be audited against what the stock then did).
    ("applied", "TEXT"),
    # The path between the verdict and its 30-day result: worst drawdown and
    # best run-up from the entry, the worst and best single session, and how
    # far the recorded entry price sat from the series' own close that day.
    # A result is judged on how it was reached, not only where it ended.
    ("mae_30", "REAL"), ("mfe_30", "REAL"), ("gap_30", "REAL"), ("jump_30", "REAL"),
    ("entry_gap", "REAL"), ("path_done", "INTEGER"))
_STB_COLS = (
    ("exit_result", "TEXT"), ("exit_days", "INTEGER"), ("exit_return", "REAL"),
    ("mfe", "REAL"), ("mae", "REAL"), ("vol", "REAL"))
# The Daily Summary's session breadth, kept on the day's market row.
_MARKET_COLS = (
    ("adv_pct", "REAL"), ("breadth_n", "INTEGER"), ("avg_change", "REAL"),
    ("breadth_mood", "TEXT"), ("breadth_final", "INTEGER"))
_MIGRATE_LOCK = threading.Lock()


def _missing_cols(conn):
    out = []
    for table, cols in (("verdict_ledger", _VERDICT_COLS), ("stb_pick_ledger", _STB_COLS),
                        ("market_ledger", _MARKET_COLS)):
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        out += [(table, c, t) for c, t in cols if c not in have]
    return out


def _migrate(conn):
    """Add any missing column. One thread at a time, re-checked inside the
    lock, each column on its own: two requests arriving together on a database
    that predates a column can never leave one of them writing to a table the
    other is still altering (which would lose that write)."""
    try:
        if not _missing_cols(conn):
            return
        with _MIGRATE_LOCK:
            for table, col, typ in _missing_cols(conn):
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
                except Exception:
                    pass
            try:
                conn.commit()
            except Exception:
                pass
    except Exception:
        pass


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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS news_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL,
            date TEXT NOT NULL,
            stock_sentiment REAL,
            market_score REAL,
            sector_score REAL,
            headlines INTEGER,
            sources TEXT,
            price REAL NOT NULL,
            outcome_1 REAL,
            outcome_3 REAL,
            outcome_7 REAL,
            scored_at TEXT,
            UNIQUE(ticker, date)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS market_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL,
            date TEXT NOT NULL,
            market_score REAL,
            geo_level TEXT,
            geo_score REAL,
            tariff_direction TEXT,
            event_adj REAL,
            event_classes TEXT,
            outcome_1 REAL,
            outcome_3 REAL,
            outcome_7 REAL,
            scored_at TEXT,
            UNIQUE(ticker, date)
        )
    """)
    # Additive migrations — a column is only ever added, never changed.
    _migrate(conn)
    return conn


# A pick's stop and target are judged over the hold they were built for.
STB_EXIT_DAYS = 84
_SOURCES = ("user", "stb", "shadow")


def signal_snapshot(timing=None, signal=None):
    """Compact record of the inputs behind a verdict: every entry-timing
    signal's 0-100 score and every technical factor's points. None when
    neither is available. Never raises."""
    out = {}
    try:
        if isinstance(timing, dict) and isinstance(timing.get("signals"), list):
            t = {}
            for sg in timing["signals"]:
                if isinstance(sg, dict) and isinstance(sg.get("name"), str):
                    v = _num(sg.get("score"))
                    if v is not None:
                        t[sg["name"][:24]] = round(v, 1)
            if t:
                out["t"] = t
            ts = _num(timing.get("timing_score"))
            if ts is not None:
                out["ts"] = round(ts, 1)
        if isinstance(signal, dict) and isinstance(signal.get("factors"), dict):
            f = {}
            for k, v in signal["factors"].items():
                v = _num(v)
                if isinstance(k, str) and v is not None:
                    f[k[:24]] = round(v, 2)
            if f:
                out["f"] = f
    except Exception:
        return None
    return out or None


def _num(v):
    try:
        f = float(v)
        if f != f:  # NaN
            return None
        return f
    except (TypeError, ValueError):
        return None


def record_verdict(ticker, decision, forecast=None, price=None, date=None,
                   timing=None, signal=None, source=None):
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
    _snap = signal_snapshot(timing, signal)

    try:
        conn = _conn()
        with conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO verdict_ledger
                   (ticker, date, action, stance, conviction, composite,
                    components, prob_up_30, price, prob_up_30_raw, learn_version,
                    prob_up_7_raw, base_action, timing_grade,
                    signals, regime, vol, meta_prob, source, applied)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(ticker).upper(), day, action,
                    decision.get("stance"),
                    int(_num(decision.get("conviction")) or 0),
                    _num(decision.get("score")),
                    json.dumps(decision.get("components") or {}),
                    prob30, px,
                    _prob_up_30(forecast, raw=True),
                    _learn_version(decision),
                    _prob_up_30(forecast, raw=True, days=7),
                    decision.get("base_action") if isinstance(decision.get("base_action"), str) else None,
                    decision.get("timing_grade") if isinstance(decision.get("timing_grade"), str) else None,
                    (json.dumps(_snap) if _snap else None),
                    decision.get("regime") if isinstance(decision.get("regime"), str) else None,
                    _num(decision.get("annual_vol_pct")),
                    _num(decision.get("meta_prob")),
                    source if source in _SOURCES else "user",
                    _applied_json(decision),
                ),
            )
            return cur.rowcount > 0
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _applied_json(decision):
    """The learned corrections that changed a verdict, as a JSON list, or None."""
    try:
        notes = (decision.get("learning") or {}).get("applied")
        notes = [str(n)[:60] for n in notes if isinstance(n, str)][:6] if isinstance(notes, list) else []
        return json.dumps(notes) if notes else None
    except Exception:
        return None


def _prob_up_30(forecast, raw=False, days=30):
    """30-day probability of a gain. raw=True returns the model's own number
    from before the learned calibration (same value when none was applied)."""
    fc = (forecast or {}).get("forecasts") if isinstance(forecast, dict) else None
    if isinstance(fc, list):
        for f in fc:
            if isinstance(f, dict) and f.get("days") == days:
                if raw:
                    r = _num(f.get("prob_up_raw"))
                    if r is not None:
                        return r
                return _num(f.get("prob_up"))
    return None


def _learn_version(decision):
    try:
        v = ((decision or {}).get("learning") or {}).get("version")
        return int(v) if v is not None else None
    except (TypeError, ValueError, AttributeError):
        return None


NEWS_HORIZONS = (1, 3, 7)


def record_news(ticker, news_sentiment, sector=None, price=None, date=None):
    """One row per ticker per day: the news read the verdict was built on.
    The learner later measures which parts of that read predicted the move.
    Returns True when a row was written."""
    if not isinstance(news_sentiment, dict):
        return False
    px = _num(price)
    if px is None or px < _MIN_PRICE:
        return False
    stock = _num(news_sentiment.get("stock_sentiment"))
    mkt = news_sentiment.get("market_sentiment")
    market = _num(mkt.get("score")) if isinstance(mkt, dict) else None
    sec = news_sentiment.get("sector_sentiment")
    sec = sec.get(sector) if isinstance(sec, dict) and sector else None
    sector_score = _num(sec.get("score")) if isinstance(sec, dict) else None
    heads = news_sentiment.get("stock_headlines")
    heads = [h for h in heads if isinstance(h, dict)] if isinstance(heads, list) else []
    by_src = {}
    for h in heads:
        src, sv = h.get("source"), _num(h.get("sentiment"))
        if isinstance(src, str) and src and sv is not None:
            by_src.setdefault(src[:40], []).append(sv)
    sources = {k: round(sum(v) / len(v), 3) for k, v in by_src.items()}
    if stock is None and market is None and sector_score is None:
        return False
    day = date or datetime.utcnow().strftime("%Y-%m-%d")
    conn = None
    try:
        conn = _conn()
        with conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO news_ledger
                   (ticker, date, stock_sentiment, market_score, sector_score,
                    headlines, sources, price)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (str(ticker).upper(), day, stock, market, sector_score,
                 len(heads), json.dumps(sources), px))
            return cur.rowcount > 0
    except Exception:
        return False
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass


def record_market(news_sentiment=None, geo=None, tariff=None, events=None, date=None):
    """One row per day: the market-level read (tape tone, geopolitical level,
    trade-policy direction, event tilt). Scored against the index by the
    learner. Returns True when a row was written."""
    mkt = (news_sentiment or {}).get("market_sentiment") if isinstance(news_sentiment, dict) else None
    market = _num(mkt.get("score")) if isinstance(mkt, dict) else None
    geo = geo if isinstance(geo, dict) else {}
    tariff = tariff if isinstance(tariff, dict) else {}
    events = events if isinstance(events, dict) else {}
    level = geo.get("risk_level") if isinstance(geo.get("risk_level"), str) else None
    if market is None and level is None:
        return False
    classes = []
    for e in events.get("events") or []:
        if isinstance(e, dict):
            k = e.get("class") or e.get("key") or e.get("event_class")
            if isinstance(k, str):
                classes.append(k[:40])
    t_dir = tariff.get("tariff_direction") or geo.get("tariff_direction")
    day = date or datetime.utcnow().strftime("%Y-%m-%d")
    conn = None
    try:
        conn = _conn()
        with conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO market_ledger
                   (ticker, date, market_score, geo_level, geo_score,
                    tariff_direction, event_adj, event_classes)
                   VALUES ('SPY', ?, ?, ?, ?, ?, ?, ?)""",
                (day, market, level, _num(geo.get("risk_score")),
                 t_dir if isinstance(t_dir, str) else None,
                 _num(events.get("market_adjustment")),
                 json.dumps(sorted(set(classes)))))
            if cur.rowcount > 0:
                return True
            # The day's row may already exist because the session breadth was
            # logged first. Fill the market read into it once; a read that is
            # already there is never rewritten.
            cur = conn.execute(
                """UPDATE market_ledger SET market_score=?, geo_level=?, geo_score=?,
                   tariff_direction=?, event_adj=?, event_classes=?
                   WHERE ticker='SPY' AND date=? AND market_score IS NULL AND geo_level IS NULL""",
                (market, level, _num(geo.get("risk_score")),
                 t_dir if isinstance(t_dir, str) else None,
                 _num(events.get("market_adjustment")),
                 json.dumps(sorted(set(classes))), day))
            return cur.rowcount > 0
    except Exception:
        return False
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass


def record_session(overview, trading_date, final=False, today=None):
    """The Daily Summary's breadth for one session, on that day's market row.

    overview: the page's market_overview (total_stocks, advancing, declining,
    avg_change_pct, mood). A read taken after the close is final and is never
    replaced; a read taken during the session is replaced by any later one.
    Anything that does not look like a real, recent weekday session is refused.
    Returns True when the row was written or updated."""
    try:
        ov = overview if isinstance(overview, dict) else {}
        total, adv, dec = _num(ov.get("total_stocks")), _num(ov.get("advancing")), _num(ov.get("declining"))
        if total is None or adv is None or dec is None:
            return False
        if total < 20 or adv < 0 or dec < 0 or adv + dec > total or adv + dec < 0.5 * total:
            return False
        day = str(trading_date or "")[:10]
        d = datetime.strptime(day, "%Y-%m-%d")
        now = datetime.strptime(today, "%Y-%m-%d") if today else datetime.utcnow()
        if d.weekday() >= 5 or d.date() > now.date() or (now.date() - d.date()).days > 4:
            return False
        mood = ov.get("mood") if isinstance(ov.get("mood"), str) else None
        vals = (round(adv / total * 100.0, 2), int(total), _num(ov.get("avg_change_pct")),
                mood[:40] if mood else None, 1 if final else 0)
    except Exception:
        return False
    conn = None
    try:
        conn = _conn()
        with conn:
            conn.execute("INSERT OR IGNORE INTO market_ledger (ticker, date) VALUES ('SPY', ?)", (day,))
            cur = conn.execute(
                """UPDATE market_ledger SET adv_pct=?, breadth_n=?, avg_change=?,
                   breadth_mood=?, breadth_final=?
                   WHERE ticker='SPY' AND date=? AND COALESCE(breadth_final, 0) = 0""",
                (*vals, day))
            return cur.rowcount > 0
    except Exception:
        return False
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass


def score_market(series, as_of=None):
    """Fill market_ledger outcomes from an index close series
    [(date_iso, close), ...]. The base is the last close BEFORE the row's
    date (the read is formed during that session), so a row needs no stored
    price. Returns rows updated."""
    series = sorted((str(d)[:10], float(c)) for d, c in (series or [])
                    if _num(c) is not None and _num(c) >= _MIN_PRICE)
    cutoff = as_of or datetime.utcnow().strftime("%Y-%m-%d")
    series = [(d, c) for d, c in series if d < cutoff]
    if len(series) < 2:
        return 0

    def before(day):
        found = None
        for d, c in series:
            if d >= day:
                break
            found = c
        return found

    def on_or_after(day):
        for d, c in series:
            if d >= day:
                return c
        return None

    updated = 0
    conn = None
    try:
        conn = _conn()
        with conn:
            rows = conn.execute(
                "SELECT id, date, outcome_1, outcome_3, outcome_7 FROM market_ledger "
                "WHERE outcome_1 IS NULL OR outcome_3 IS NULL OR outcome_7 IS NULL").fetchall()
            for rid, day, o1, o3, o7 in rows:
                try:
                    base_dt = datetime.strptime(day, "%Y-%m-%d")
                except (TypeError, ValueError):
                    continue
                base = before(day)
                if base is None or series[0][0] >= day:
                    continue
                old = [o1, o3, o7]
                new = list(old)
                for i, h in enumerate(NEWS_HORIZONS):
                    if old[i] is None:
                        c = on_or_after((base_dt + timedelta(days=h)).strftime("%Y-%m-%d"))
                        if c is not None:
                            new[i] = round((c - base) / base * 100.0, 3)
                if new != old:
                    conn.execute(
                        "UPDATE market_ledger SET outcome_1=?, outcome_3=?, outcome_7=?, "
                        "scored_at = CASE WHEN ? IS NOT NULL THEN ? ELSE scored_at END WHERE id=?",
                        (*new, new[-1], datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"), rid))
                    updated += 1
    except Exception:
        return updated
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
    return updated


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
                    prob_up_30, price, stop, target, vol)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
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
                    _pos(pick.get("volatility_60d_pct")),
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


def resolve_exit(price, stop, target, path, matured):
    """Walk a price path forward from an entry and say how the trade ended.

    path: [(high, low, close), ...] for the sessions AFTER the entry, in order,
    already limited to the hold window. matured: True when the hold window has
    fully elapsed (a path that ends early is then a time exit; otherwise the
    trade is still open and None is returned).

    Conservative on purpose: a session that touches both levels counts as the
    stop. Returns None (still open) or
      {"result": "stop"|"target"|"time", "days": sessions held,
       "ret": pct return, "mfe": best pct seen, "mae": worst pct seen}.
    """
    px, st, tg = _num(price), _num(stop), _num(target)
    if px is None or px < _MIN_PRICE or st is None or tg is None or not (0 < st < px < tg):
        return None
    best, worst = 0.0, 0.0
    for i, (hi, lo, cl) in enumerate(path, start=1):
        worst = min(worst, (lo - px) / px * 100.0)
        if lo <= st:
            return {"result": "stop", "days": i, "ret": round((st - px) / px * 100.0, 3),
                    "mfe": round(best, 3), "mae": round(worst, 3)}
        best = max(best, (hi - px) / px * 100.0)
        if hi >= tg:
            return {"result": "target", "days": i, "ret": round((tg - px) / px * 100.0, 3),
                    "mfe": round(best, 3), "mae": round(worst, 3)}
    if matured and path:
        return {"result": "time", "days": len(path),
                "ret": round((path[-1][2] - px) / px * 100.0, 3),
                "mfe": round(best, 3), "mae": round(worst, 3)}
    return None


def _score_stb_exits(conn, ticker, bars, cutoff):
    """Settle each open pick against its own stop and target: which came
    first inside the hold, or neither (a time exit)."""
    if not bars:
        return 0
    rows = conn.execute(
        "SELECT id, date, price, stop, target FROM stb_pick_ledger "
        "WHERE ticker = ? AND exit_result IS NULL AND stop IS NOT NULL AND target IS NOT NULL",
        (str(ticker).upper(),)).fetchall()
    updated = 0
    for rid, vdate, price, stop, target in rows:
        try:
            base = datetime.strptime(vdate, "%Y-%m-%d")
        except (TypeError, ValueError):
            continue
        if bars[0][0] > vdate:
            continue                      # history does not reach the pick date
        vp, st, tg = _num(price), _num(stop), _num(target)
        if vp is None or st is None or tg is None:
            continue
        # Split guard, as in _score_table: re-base all three levels together.
        on_day = [b for b in bars if b[0] <= vdate]
        if on_day:
            bc = on_day[-1][3]
            if not (0.8 <= bc / vp <= 1.25):
                k = bc / vp
                vp, st, tg = vp * k, st * k, tg * k
        end = (base + timedelta(days=STB_EXIT_DAYS)).strftime("%Y-%m-%d")
        path = [(hi, lo, cl) for d, hi, lo, cl in bars if vdate < d <= end]
        res = resolve_exit(vp, st, tg, path, matured=(cutoff > end and bars[-1][0] >= end))
        if res is None:
            continue
        conn.execute(
            "UPDATE stb_pick_ledger SET exit_result=?, exit_days=?, exit_return=?, mfe=?, mae=? "
            "WHERE id=?",
            (res["result"], res["days"], res["ret"], res["mfe"], res["mae"], rid))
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
    series, bars = [], []
    for p in chart_data:
        if not isinstance(p, dict):
            continue
        d = p.get("date")
        c = _num(p.get("close"))
        if isinstance(d, str) and len(d) >= 10 and c is not None and c >= _MIN_PRICE:
            series.append((d[:10], c))
            hi, lo = _num(p.get("high")), _num(p.get("low"))
            # A series without intraday range is judged on closes.
            hi = hi if hi is not None and hi >= c else c
            lo = lo if lo is not None and _MIN_PRICE <= lo <= c else c
            bars.append((d[:10], hi, lo, c))
    # Bars dated on or after `as_of` (default: today, UTC) are excluded: the
    # newest bar of a live fetch is a partial session, not a close.
    cutoff = as_of or datetime.utcnow().strftime("%Y-%m-%d")
    series = [(d, c) for d, c in series if d < cutoff]
    if not series:
        return 0
    series.sort()
    bars = sorted(b for b in bars if b[0] < cutoff)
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
            updated += _score_table(conn, "news_ledger", NEWS_HORIZONS,
                                    ticker, close_on_or_after,
                                    first_date, close_on_or_before)
            updated += _score_stb_exits(conn, ticker, bars, cutoff)
            # The path is measured in the same pass. It is reported as a
            # change only when nothing else was (a back-fill), so the caller
            # still backs the database up and the row count stays "outcomes".
            try:
                _paths = _score_paths(conn, ticker, series, bars)
                if updated == 0:
                    updated += _paths
            except Exception:
                pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return updated


# The sweep fetches six months of history; a path older than this cannot be
# measured from it, so it is not asked for.
PATH_BACKFILL_DAYS = 150


def _score_paths(conn, ticker, series, bars):
    """Path statistics for this ticker's verdicts whose 30-day result is in
    and whose path has not been measured. A row the given history does not
    reach is left for a history that does (the back-fill list only asks for
    recent rows, so that wait is bounded); a row the history covers but that
    still cannot be measured is marked done so it is never asked for again."""
    rows = conn.execute(
        "SELECT id, date, price FROM verdict_ledger WHERE ticker = ? "
        "AND outcome_30 IS NOT NULL AND path_done IS NULL", (str(ticker).upper(),)).fetchall()
    done = 0
    for rid, vdate, vprice in rows:
        stats = path_stats(vdate, vprice, series, bars)
        if stats is None:
            try:
                end_iso = (datetime.strptime(str(vdate)[:10], "%Y-%m-%d")
                           + timedelta(days=30)).strftime("%Y-%m-%d")
                covered = bool(series) and series[0][0] <= str(vdate)[:10] and series[-1][0] >= end_iso
            except (TypeError, ValueError):
                covered = True                      # an unreadable date can never be measured
            if not covered:
                continue
            conn.execute("UPDATE verdict_ledger SET path_done = 0 WHERE id = ?", (rid,))
        else:
            conn.execute(
                "UPDATE verdict_ledger SET mae_30 = ?, mfe_30 = ?, gap_30 = ?, jump_30 = ?, "
                "entry_gap = ?, path_done = 1 WHERE id = ?",
                (stats["mae"], stats["mfe"], stats["gap"], stats["jump"], stats["entry_gap"], rid))
        done += 1
    return done


def path_stats(vdate, vprice, series, bars, horizon=30):
    """Worst drawdown, best run-up, worst and best single session (all in
    percent) between a verdict and its `horizon`-day result, plus the gap
    between the recorded entry price and the series' close on the verdict
    date. series: sorted [(date, close)]; bars: sorted [(date, high, low,
    close)]. None when the history does not cover the window. Never raises."""
    try:
        base = datetime.strptime(str(vdate)[:10], "%Y-%m-%d")
        vp = _num(vprice)
        if vp is None or vp < _MIN_PRICE or not series or series[0][0] > str(vdate)[:10]:
            return None
        day = str(vdate)[:10]
        ref = None
        for d, c in series:
            if d > day:
                break
            ref = c
        if ref is None:
            return None
        entry_gap = round((vp / ref - 1.0) * 100.0, 3)
        # Same re-basing rule as the outcome itself: after a split the path is
        # measured inside the series.
        entry = vp if 0.8 <= ref / vp <= 1.25 else ref
        end_iso = (base + timedelta(days=horizon)).strftime("%Y-%m-%d")
        end = next((d for d, _c in series if d >= end_iso), None)
        if end is None:
            return None
        window = [b for b in bars if day < b[0] <= end]
        if not window:
            return None
        mae = min(b[2] for b in window) / entry - 1.0
        mfe = max(b[1] for b in window) / entry - 1.0
        prev, gap, jump = ref, 0.0, 0.0
        for _d, _h, _l, c in window:
            r = c / prev - 1.0
            gap, jump = min(gap, r), max(jump, r)
            prev = c
        return {"mae": round(min(mae, 0.0) * 100.0, 3), "mfe": round(max(mfe, 0.0) * 100.0, 3),
                "gap": round(gap * 100.0, 3), "jump": round(jump * 100.0, 3), "entry_gap": entry_gap}
    except Exception:
        return None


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
        # A news row asks for a fetch only once its last horizon has matured,
        # so a one-off ticker costs one request, not one per horizon.
        for table, horizons in (("verdict_ledger", HORIZONS),
                                ("stb_pick_ledger", STB_HORIZONS),
                                ("news_ledger", NEWS_HORIZONS[-1:])):
            where = " OR ".join(f"(outcome_{h} IS NULL AND date <= ?)" for h in horizons)
            for (t,) in conn.execute(
                    f"SELECT DISTINCT ticker FROM {table} WHERE {where}",
                    tuple(_cut(h) for h in horizons)):
                found.add(t)
        # Verdicts already scored but whose path was never measured (rows from
        # before path grading): one fetch per ticker, once.
        late = set()
        try:
            for (t,) in conn.execute(
                    "SELECT DISTINCT ticker FROM verdict_ledger WHERE outcome_30 IS NOT NULL "
                    "AND path_done IS NULL AND date >= ?", (_cut(PATH_BACKFILL_DAYS),)):
                late.add(t)
        except Exception:
            pass
        try:
            for (t,) in conn.execute(
                    "SELECT DISTINCT ticker FROM stb_pick_ledger WHERE exit_result IS NULL "
                    "AND stop IS NOT NULL AND target IS NOT NULL AND date <= ?",
                    (_cut(STB_EXIT_DAYS + 1),)):
                found.add(t)
        except Exception:
            pass
        # Outcomes first; path back-fill only after them, so it can never
        # crowd a maturing result out of the capped fetch budget.
        return sorted(found) + sorted(late - found)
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
    name = {"verdict": "verdict_ledger", "stb": "stb_pick_ledger",
            "news": "news_ledger", "market": "market_ledger"}.get(table)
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
            for jcol in ("components", "sources", "event_classes", "signals"):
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

    out["exits"] = _stb_exit_summary()
    for call in _ENTRY_CALLS:
        if call in by:
            out["by_entry_call"][call] = _fmt(by[call])
    for name, g in groups.items():
        out["buyable_vs_withheld"][name] = _fmt(g, hits=False)
    return out


def _stb_exit_summary():
    """How picks actually ended against their own stop and target."""
    out = {"settled": 0, "open": 0, "stop": 0, "target": 0, "time": 0,
           "stop_rate_pct": None, "target_rate_pct": None, "avg_exit_return_pct": None,
           "note": ("Each pick is walked forward from its entry: the stop or the target, "
                    "whichever is touched first inside 12 weeks, else a time exit. A session "
                    "that touches both counts as the stop.")}
    conn = None
    try:
        conn = _conn()
        rows = conn.execute(
            "SELECT exit_result, exit_return FROM stb_pick_ledger "
            "WHERE stop IS NOT NULL AND target IS NOT NULL").fetchall()
    except Exception:
        return out
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass
    rets = []
    for res, ret in rows:
        if res in ("stop", "target", "time"):
            out[res] += 1
            out["settled"] += 1
            if _num(ret) is not None:
                rets.append(float(ret))
        else:
            out["open"] += 1
    if out["settled"]:
        out["stop_rate_pct"] = round(out["stop"] / out["settled"] * 100.0, 1)
        out["target_rate_pct"] = round(out["target"] / out["settled"] * 100.0, 1)
    if rets:
        out["avg_exit_return_pct"] = round(sum(rets) / len(rets), 2)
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
        try:
            out["by_source"] = {
                (src or "user"): n for src, n in conn.execute(
                    "SELECT source, COUNT(*) FROM verdict_ledger GROUP BY source")}
        except Exception:
            out["by_source"] = {}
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
