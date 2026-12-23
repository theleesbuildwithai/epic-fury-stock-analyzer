"""
Historical replay — the evidence engine behind the self-learning layer.

The live ledgers grow by a handful of rows a day. Replay gives the learner
years of evidence now, by running the SAME scanners the Analyze page runs on
past dates, using only the price history that existed on each date, and then
scoring what happened next.

What is replayed (point-in-time honest):
  technical composite, every technical factor, the forecast model and its
  probabilities, the entry-timing engine and all 14 of its signals, the stock's
  volatility, the market regime.
What is NOT replayed, by design:
  news, geopolitics, events and reported fundamentals. Their past values are
  not available as they stood on the day, and backfilling them from today's
  data would leak the future. Those inputs keep learning forward-only, from
  the live ledgers. A replay row therefore carries no news / macro /
  fundamental component and is never used to learn about them.

Replay also walks every bullish-trend entry forward through a grid of stop
and target distances, so stops and targets are learned from thousands of real
price paths instead of a rule of thumb.

Replay rows live in their OWN SQLite file. They are derived data: nothing in
the track record depends on them, they are never counted in the published
accuracy, and they can be rebuilt from price history at any time.

Pure arithmetic + SQLite. The caller hands in the price bars; this module
never touches the network.
"""
import json
import math
import os
import sqlite3
import threading
from datetime import datetime, timedelta

WINDOW = 252            # bars each replayed read is computed from (the page's 1y)
STEP = 5                # one replayed read per week per stock
HOLD_SESSIONS = 60      # the pick hold the exit grid is judged over (12 weeks)
HORIZONS = (7, 30, 60)  # calendar days, as in the live ledgers

# Stop / target multiples of daily volatility tried on every entry.
GRID_A = (6.0, 7.0, 8.0, 9.0, 10.0, 11.0, 12.0, 13.0)
GRID_B = (8.0, 10.0, 12.0, 15.0, 18.0, 20.0)

# Large, liquid names with long histories. Replay needs breadth, not novelty.
UNIVERSE = (
    "AAPL MSFT NVDA AMZN GOOGL META TSLA AVGO ORCL CRM ADBE NFLX AMD INTC CSCO QCOM TXN IBM "
    "JPM BAC WFC C GS MS BLK AXP V MA PYPL SCHW CME ICE BRK-B "
    "UNH JNJ LLY ABBV MRK PFE ABT TMO DHR AMGN GILD REGN BMY CVS "
    "XOM CVX COP SLB EOG NEE SO DUK LIN SHW APD "
    "WMT COST HD LOW TGT MCD SBUX NKE PG KO PEP PM MDLZ CL "
    "BA CAT GE HON UNP UPS FDX LMT RTX DE MMM EMR CTAS "
    "DIS CMCSA VZ T TMUS UBER ABNB BKNG SHOP PLTR SNOW OKTA NOW PANW "
    "F GM PSA AMT PLD VNQ SPY QQQ IWM"
).split()

_lock = threading.Lock()


def db_path():
    p = os.environ.get("REPLAY_DB_PATH")
    if p:
        return p
    base = os.environ.get("DB_PATH", "predictions.db")
    return os.path.join(os.path.dirname(os.path.abspath(base)), "replay.db")


def _conn():
    conn = sqlite3.connect(db_path(), timeout=30)
    conn.execute("""CREATE TABLE IF NOT EXISTS replay_rows (
        ticker TEXT NOT NULL, date TEXT NOT NULL, price REAL NOT NULL,
        technical REAL, forecast REAL, timing_score REAL, timing_grade TEXT,
        base_action TEXT, p7 REAL, p30 REAL, vol REAL, regime TEXT, signals TEXT,
        o7 REAL, o30 REAL, o60 REAL, ex7 REAL, ex30 REAL, ex60 REAL,
        PRIMARY KEY (ticker, date))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS replay_exits (
        ticker TEXT PRIMARY KEY, built_at TEXT NOT NULL, grid TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS replay_meta (
        key TEXT PRIMARY KEY, value TEXT)""")
    return conn


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


# ─────────────────────────────────────────────────────────────────────────────
# Pure pieces
# ─────────────────────────────────────────────────────────────────────────────

def clean_bars(bars):
    """Validated, date-sorted [(date, open, high, low, close, volume)]. Any bar
    with a non-positive or missing price is dropped; an inconsistent high/low
    is widened to contain the open and close."""
    out = {}
    for b in bars or []:
        if not isinstance(b, dict):
            continue
        d = b.get("date")
        c = _num(b.get("close"))
        if not (isinstance(d, str) and len(d) >= 10) or c is None or c <= 0:
            continue
        o = _num(b.get("open"))
        o = o if o is not None and o > 0 else c
        h, lo = _num(b.get("high")), _num(b.get("low"))
        h = max(x for x in (h, o, c) if x is not None and x > 0)
        lo = min(x for x in (lo, o, c) if x is not None and x > 0)
        v = _num(b.get("volume"))
        out[d[:10]] = (d[:10], o, h, lo, c, v if v is not None and v >= 0 else 0.0)
    return [out[k] for k in sorted(out)]


def series_ok(bars):
    """A history fit to replay: long enough, and free of single-session moves
    beyond 60% (an unadjusted split or a corrupt bar would teach nonsense)."""
    if len(bars) < WINDOW + STEP + 10:
        return False
    for prev, cur in zip(bars, bars[1:]):
        r = cur[4] / prev[4]
        if r > 1.6 or r < 0.4:
            return False
    return True


def _half(date_iso):
    return "%sH%d" % (date_iso[:4], 1 if int(date_iso[5:7]) <= 6 else 2)


def walk_exit(entry, stop_pct, target_pct, path):
    """One long trade against a stop and a target over `path`
    [(open, high, low, close), ...]. Gaps fill at the open; a session that
    touches both levels counts as the stop. Returns (return fraction, sessions
    held, "stop" | "target" | "time")."""
    stop, tgt = entry * (1.0 - stop_pct), entry * (1.0 + target_pct)
    for i, (o, h, lo, c) in enumerate(path, start=1):
        if o <= stop:
            return o / entry - 1.0, i, "stop"
        if lo <= stop:
            return -stop_pct, i, "stop"
        if o >= tgt:
            return o / entry - 1.0, i, "target"
        if h >= tgt:
            return target_pct, i, "target"
    return path[-1][3] / entry - 1.0, len(path), "time"


def exit_cells(entry, daily_vol, path):
    """Every (a, b) cell of the grid for one entry: {(a, b): (ret, days, why)}.
    The percent limits are the ones the level engine enforces, so what is
    learned is what will be served."""
    from analysis.exit_levels import STOP_MIN, STOP_MAX, TARGET_MIN, TARGET_MAX, MIN_RR
    out = {}
    for a in GRID_A:
        sp = max(STOP_MIN, min(STOP_MAX, a * daily_vol))
        for b in GRID_B:
            tp = max(TARGET_MIN, min(TARGET_MAX, b * daily_vol))
            tp = max(TARGET_MIN, min(TARGET_MAX, max(tp, sp * MIN_RR)))
            out[(a, b)] = walk_exit(entry, sp, tp, path)
    return out


def replay_ticker(ticker, bars, bench=None, step=STEP):
    """Replay one stock. bars: raw history dicts (date/open/high/low/close/
    volume, oldest first). bench: the index history in the same form.

    Returns {"rows": [...], "grid": {...}, "error": None | str}. Never raises.
    """
    try:
        from analysis.technical import (calculate_rsi, calculate_macd, determine_trend,
                                        calculate_volume_analysis, calculate_price_forecast)
        from analysis.report import generate_signal
        from analysis.stb_timing import compute_timing
        from analysis.decision_engine import make_decision, regime_tag, annual_vol
        from analysis.exit_levels import bucket_of
        from predictions.verdict_ledger import signal_snapshot

        b = clean_bars(bars)
        if not series_ok(b):
            return {"rows": [], "grid": {}, "error": "history too short or not clean"}
        dates = [x[0] for x in b]
        closes = [x[4] for x in b]
        vols = [x[5] for x in b]

        bb = clean_bars(bench) if bench else []
        b_dates = [x[0] for x in bb]
        b_closes = [x[4] for x in bb]

        def bench_upto(day):
            """Index closes up to and including `day` (never beyond it)."""
            lo, hi = 0, len(b_dates)
            while lo < hi:
                mid = (lo + hi) // 2
                if b_dates[mid] <= day:
                    lo = mid + 1
                else:
                    hi = mid
            return b_closes[:lo]

        def fwd(ds, cs, day, h):
            """Pct return from the last close on/before `day` to the first
            close on/after day + h calendar days; None when not yet known."""
            try:
                tgt = (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=h)).strftime("%Y-%m-%d")
            except (TypeError, ValueError):
                return None
            base = None
            for d, c in zip(ds, cs):
                if d > day:
                    break
                base = c
            if base is None:
                return None
            for d, c in zip(ds, cs):
                if d >= tgt:
                    return (c - base) / base * 100.0
            return None

        rows, grid = [], {}
        for i in range(WINDOW - 1, len(b) - 1, step):
            day = dates[i]
            w_closes = closes[i - WINDOW + 1:i + 1]
            w_vols = vols[i - WINDOW + 1:i + 1]
            px = w_closes[-1]
            o7 = fwd(dates, closes, day, 7)
            if o7 is None:
                continue                      # nothing to score yet
            try:
                rsi = calculate_rsi(w_closes)
                macd = calculate_macd(w_closes)
                trend = determine_trend(w_closes)
                va = calculate_volume_analysis(w_vols)
                forecast = calculate_price_forecast(w_closes, trend)
                signal = generate_signal(w_closes, rsi, macd, trend, va, news_sentiment=None)
                bc = bench_upto(day)
                timing = compute_timing(
                    w_closes, volumes=w_vols,
                    benchmark_closes=(bc[-WINDOW:] if len(bc) >= 60 else None),
                    expected_price=px,
                    now=datetime.strptime(day, "%Y-%m-%d").date())
                vol = annual_vol(w_closes)
                regime = regime_tag(bc) if len(bc) >= 210 else None
                info = {"current_price": px}
                dec = make_decision(info=info, signal=signal, forecast=forecast,
                                    timing=timing, regime=regime, annual_vol_pct=vol,
                                    learned=None, ticker=ticker)
            except Exception:
                continue
            if not (isinstance(dec, dict) and dec.get("ok")):
                continue
            comps = dec.get("components") or {}
            probs = {}
            for f in (forecast or {}).get("forecasts") or []:
                if isinstance(f, dict) and f.get("days") in (7, 30):
                    probs[f["days"]] = _num(f.get("prob_up"))
            o30, o60 = fwd(dates, closes, day, 30), fwd(dates, closes, day, 60)
            bo = {h: fwd(b_dates, b_closes, day, h) for h in HORIZONS} if bb else {}

            def ex(o, h):
                return None if (o is None or bo.get(h) is None) else round(o - bo[h], 3)

            rows.append({
                "ticker": ticker, "date": day, "price": px,
                "technical": _num(comps.get("technical")),
                "forecast": _num(comps.get("forecast")),
                "timing_score": _num(timing.get("timing_score")) if timing.get("ok") else None,
                "timing_grade": timing.get("grade") if timing.get("ok") else None,
                "base_action": dec.get("base_action"),
                "p7": probs.get(7), "p30": probs.get(30),
                "vol": round(vol, 2) if vol is not None else None,
                "regime": regime,
                "signals": signal_snapshot(timing, signal),
                "o7": round(o7, 3),
                "o30": round(o30, 3) if o30 is not None else None,
                "o60": round(o60, 3) if o60 is not None else None,
                "ex7": ex(o7, 7), "ex30": ex(o30, 30), "ex60": ex(o60, 60),
            })

            # Exit grid: entries in an established uptrend (the only kind of
            # name Symbols to Buy holds), with a full hold of history after.
            if vol is None or i + HOLD_SESSIONS >= len(b) or len(w_closes) < 200:
                continue
            if px < sum(w_closes[-200:]) / 200.0:
                continue
            daily = vol / math.sqrt(252.0) / 100.0
            if daily <= 0:
                continue
            path = [(x[1], x[2], x[3], x[4]) for x in b[i + 1:i + 1 + HOLD_SESSIONS]]
            cells = exit_cells(px, daily, path)
            slot = grid.setdefault(_half(day), {}).setdefault(bucket_of(vol), {})
            for (a, bm), (ret, days, why) in cells.items():
                key = "%g|%g" % (a, bm)
                acc = slot.setdefault(key, [0, 0.0, 0.0, 0, 0, 0])
                acc[0] += 1
                acc[1] += ret
                acc[2] += ret * ret
                acc[3] += 1 if why == "stop" else 0
                acc[4] += 1 if why == "target" else 0
                acc[5] += days
        return {"rows": rows, "grid": grid, "error": None}
    except Exception as e:
        return {"rows": [], "grid": {}, "error": str(e)[:200]}


# ─────────────────────────────────────────────────────────────────────────────
# Store
# ─────────────────────────────────────────────────────────────────────────────

def store_ticker(ticker, result):
    """Replace one stock's replay rows and exit grid. Returns rows written."""
    rows = (result or {}).get("rows") or []
    if not rows:
        return 0
    t = str(ticker).upper()
    now = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    with _lock:
        conn = _conn()
        try:
            with conn:
                conn.execute("DELETE FROM replay_rows WHERE ticker = ?", (t,))
                conn.executemany(
                    "INSERT OR REPLACE INTO replay_rows VALUES "
                    "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    [(t, r["date"], r["price"], r["technical"], r["forecast"],
                      r["timing_score"], r["timing_grade"], r["base_action"],
                      r["p7"], r["p30"], r["vol"], r["regime"],
                      json.dumps(r["signals"]) if r["signals"] else None,
                      r["o7"], r["o30"], r["o60"], r["ex7"], r["ex30"], r["ex60"])
                     for r in rows])
                conn.execute("INSERT OR REPLACE INTO replay_exits VALUES (?, ?, ?)",
                             (t, now, json.dumps(result.get("grid") or {})))
                conn.execute("INSERT OR REPLACE INTO replay_meta VALUES ('last_build', ?)", (now,))
        finally:
            conn.close()
    return len(rows)


def built_at():
    """{ticker: 'YYYY-MM-DD HH:MM:SS' last replayed}. Empty on any error."""
    try:
        conn = _conn()
        try:
            return {t: at for t, at in conn.execute("SELECT ticker, built_at FROM replay_exits")}
        finally:
            conn.close()
    except Exception:
        return {}


def stale_tickers(universe=None, max_age_days=7, today=None):
    """Stocks never replayed, or last replayed more than max_age_days ago."""
    have = built_at()
    now = datetime.strptime(today, "%Y-%m-%d") if today else datetime.utcnow()
    out = []
    for t in universe or UNIVERSE:
        at = have.get(str(t).upper())
        try:
            fresh = at and (now - datetime.strptime(at[:10], "%Y-%m-%d")).days <= max_age_days
        except (TypeError, ValueError):
            fresh = False
        if not fresh:
            out.append(str(t).upper())
    return out


def load_rows(since=None):
    """Replay rows in the shape the learners read (the verdict-ledger shape),
    flagged replay=True. Missing components are None, never a guess."""
    out = []
    try:
        conn = _conn()
        try:
            q = ("SELECT ticker, date, price, technical, forecast, timing_score, timing_grade, "
                 "base_action, p7, p30, vol, regime, signals, o7, o30, o60, ex7, ex30, ex60 "
                 "FROM replay_rows")
            args = ()
            if since:
                q += " WHERE date >= ?"
                args = (since,)
            for (t, d, px, tech, fc, ts, tg, ba, p7, p30, vol, rg, sg,
                 o7, o30, o60, e7, e30, e60) in conn.execute(q, args):
                try:
                    sig = json.loads(sg) if sg else {}
                except (TypeError, ValueError):
                    sig = {}
                out.append({
                    "ticker": t, "date": d, "price": px, "replay": True,
                    "components": {"technical": tech, "forecast": fc},
                    "timing_score": ts, "timing_grade": tg, "base_action": ba, "action": ba,
                    "prob_up_7_raw": p7, "prob_up_30_raw": p30, "prob_up_30": p30,
                    "vol": vol, "regime": rg, "signals": sig,
                    "outcome_7": o7, "outcome_30": o30, "outcome_60": o60,
                    "ex_7": e7, "ex_30": e30, "ex_60": e60,
                })
        finally:
            conn.close()
    except Exception:
        return []
    return out


def exit_grid():
    """All stocks' exit grids summed: {half-year: {bucket: {"a|b": [n, sum,
    sum of squares, stops, targets, sessions held]}}}."""
    total = {}
    try:
        conn = _conn()
        try:
            for (g,) in conn.execute("SELECT grid FROM replay_exits"):
                try:
                    grid = json.loads(g or "{}")
                except (TypeError, ValueError):
                    continue
                for half, buckets in grid.items():
                    for bk, cells in buckets.items():
                        slot = total.setdefault(half, {}).setdefault(bk, {})
                        for key, acc in cells.items():
                            cur = slot.setdefault(key, [0, 0.0, 0.0, 0, 0, 0])
                            for j in range(6):
                                cur[j] += acc[j]
        finally:
            conn.close()
    except Exception:
        return {}
    return total


def status():
    """Counts for the health endpoint. Never raises."""
    out = {"tickers": 0, "rows": 0, "last_build": None, "universe": len(UNIVERSE)}
    try:
        conn = _conn()
        try:
            out["tickers"] = conn.execute("SELECT COUNT(*) FROM replay_exits").fetchone()[0]
            out["rows"] = conn.execute("SELECT COUNT(*) FROM replay_rows").fetchone()[0]
            row = conn.execute("SELECT value FROM replay_meta WHERE key='last_build'").fetchone()
            out["last_build"] = row[0] if row else None
            rng = conn.execute("SELECT MIN(date), MAX(date) FROM replay_rows").fetchone()
            out["from"], out["to"] = rng[0], rng[1]
        finally:
            conn.close()
    except Exception as e:
        out["error"] = str(e)[:120]
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Optional S3 copy — saves re-fetching years of history after every deploy.
# Losing it costs nothing but time: replay rebuilds itself.
# ─────────────────────────────────────────────────────────────────────────────

S3_KEY = "portfolio/replay.db"


def backup_to_s3():
    try:
        from predictions import db_persistence as dbp
        s3 = dbp._get_s3()
        path = db_path()
        if s3 is None or not os.path.exists(path):
            return False
        tmp = path + ".snap"
        with _lock:
            src = sqlite3.connect(path, timeout=30)
            try:
                dst = sqlite3.connect(tmp)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
        try:
            with open(tmp, "rb") as fh:
                s3.put_object(Bucket=dbp.S3_BUCKET, Key=S3_KEY, Body=fh)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        return True
    except Exception:
        return False


def _local_rows(path):
    """Replayed rows in the local store; 0 when it is missing or unreadable."""
    try:
        if not os.path.exists(path) or os.path.getsize(path) == 0:
            return 0
        c = sqlite3.connect(path, timeout=30)
        try:
            return int(c.execute("SELECT COUNT(*) FROM replay_rows").fetchone()[0])
        finally:
            c.close()
    except Exception:
        return 0


def restore_from_s3():
    """Fetch the stored replay file when the local store holds no replayed
    rows. A file that does not open as a healthy replay database is discarded.

    "Holds no rows", not "does not exist": any status read creates an empty
    local database, and that empty file used to block the restore after every
    restart."""
    try:
        path = db_path()
        if _local_rows(path) > 0:
            return False
        from predictions import db_persistence as dbp
        s3 = dbp._get_s3()
        if s3 is None:
            return False
        tmp = path + ".dl"
        s3.download_file(dbp.S3_BUCKET, S3_KEY, tmp)
        try:
            chk = sqlite3.connect(tmp)
            try:
                ok = chk.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                chk.execute("SELECT COUNT(*) FROM replay_rows").fetchone()
            finally:
                chk.close()
        except Exception:
            ok = False
        if not ok:
            os.remove(tmp)
            return False
        with _lock:
            if _local_rows(path) > 0:      # a build got there first: keep it
                os.remove(tmp)
                return False
            for ext in ("-wal", "-shm", "-journal"):
                try:
                    os.remove(path + ext)
                except OSError:
                    pass
            os.replace(tmp, path)
        return True
    except Exception:
        try:
            os.remove(db_path() + ".dl")
        except OSError:
            pass
        return False
