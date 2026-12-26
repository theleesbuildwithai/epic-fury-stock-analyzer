"""Learning upgrades: path grading, mistake typing, the daily ranking test,
Hold-warning lessons, replay priors and the capital checks on learned stops.

No network; the database lives in a temp directory.
Run: python3 test_learning_upgrades.py
"""
import os
import random
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta

TMP = tempfile.mkdtemp(prefix="upgrades_")
os.environ["DB_PATH"] = os.path.join(TMP, "predictions.db")
os.environ["REPLAY_DB_PATH"] = os.path.join(TMP, "replay.db")
sys.path.insert(0, ".")
import predictions.db_persistence as dp
dp._get_s3 = lambda: None

from analysis.decision_engine import make_decision
from predictions import scorecard as sc
from predictions import self_learning as sl
from predictions import verdict_ledger as vl

P = F = 0


def check(name, cond, detail=""):
    global P, F
    if cond:
        P += 1
    else:
        F += 1
        print(f"FAIL  {name}  {str(detail)[:500]}")


def V(action, ex30=None, **kw):
    r = {"ticker": kw.pop("ticker", "AAA"), "date": kw.pop("date", "2026-10-05"), "action": action,
         "outcome_30": ex30, "ex_30": ex30, "outcome_7": None, "ex_7": None}
    r.update(kw)
    return r


def wk(w, k=0, start=datetime(2026, 3, 2)):
    return (start + timedelta(days=7 * w + k)).strftime("%Y-%m-%d")


TDY = "2026-09-01"
S = sl.sanitize

# ── 1. Path statistics ───────────────────────────────────────────────────────
print("[1] path statistics")


def bars_from(closes, start=datetime(2026, 6, 1), spread=0.0):
    series, bars, d = [], [], start
    for c in closes:
        while d.weekday() >= 5:
            d += timedelta(days=1)
        iso = d.strftime("%Y-%m-%d")
        series.append((iso, c))
        bars.append((iso, c * (1 + spread), c * (1 - spread), c))
        d += timedelta(days=1)
    return series, bars


flat = [100.0] * 40
series, bars = bars_from(flat)
ps = vl.path_stats("2026-06-01", 100.0, series, bars)
check("a flat path has no drawdown, run-up or outsized session",
      ps == {"mae": 0.0, "mfe": 0.0, "gap": 0.0, "jump": 0.0, "entry_gap": 0.0}, ps)
dip = [100.0, 99.0, 80.0, 85.0, 95.0, 104.0] + [106.0] * 34
series, bars = bars_from(dip)
ps = vl.path_stats("2026-06-01", 100.0, series, bars)
check("the worst drawdown and best run-up are measured from the entry",
      ps["mae"] == -20.0 and ps["mfe"] == 6.0, ps)
check("the worst and best single sessions are measured close to close",
      ps["gap"] == round((80.0 / 99.0 - 1) * 100, 3) and ps["jump"] == round((95.0 / 85.0 - 1) * 100, 3), ps)
series, bars = bars_from(dip, spread=0.01)
ps2 = vl.path_stats("2026-06-01", 100.0, series, bars)
check("intraday lows and highs deepen the drawdown and the run-up",
      ps2["mae"] == round((80.0 * 0.99 / 100 - 1) * 100, 3) and ps2["mfe"] == round((106.0 * 1.01 / 100 - 1) * 100, 3), ps2)
check("the entry-day bar itself is not part of the path", vl.path_stats(
    "2026-06-01", 100.0, *bars_from([100.0, 100.0] + [100.0] * 38, spread=0.0))["mae"] == 0.0)
series, bars = bars_from(flat)
check("a recorded entry far from the series' close is reported",
      vl.path_stats("2026-06-01", 112.0, series, bars)["entry_gap"] == 12.0)
split_s, split_b = bars_from([50.0, 50.0, 45.0] + [55.0] * 37)
ps3 = vl.path_stats("2026-06-01", 100.0, split_s, split_b)          # 2-for-1 split since
check("after a split the path is measured inside the series", ps3["mae"] == -10.0 and ps3["mfe"] == 10.0
      and ps3["entry_gap"] == 100.0, ps3)
check("a window the history does not reach gives nothing",
      vl.path_stats("2026-06-01", 100.0, *bars_from([100.0] * 10)) is None)
check("a history that starts after the verdict gives nothing",
      vl.path_stats("2026-05-01", 100.0, *bars_from(flat)) is None)
for junk in ((None, 100.0), ("x", 100.0), ("2026-06-01", None), ("2026-06-01", "x"), ("2026-06-01", -5), ("2026-06-01", 0)):
    check(f"junk input gives nothing: {junk}", vl.path_stats(junk[0], junk[1], series, bars) is None)
check("empty history gives nothing", vl.path_stats("2026-06-01", 100.0, [], []) is None
      and vl.path_stats("2026-06-01", 100.0, None, None) is None)

# Written by the scoring pass
DEC = {"ok": True, "action": "BUY", "stance": "BULLISH", "conviction": 60, "score": 66.0,
       "components": {"technical": 70.0, "forecast": 60.0, "news": 55.0, "macro_geo": 50.0, "fundamental": 50.0}}
chart = [{"date": d, "close": c, "high": c, "low": c} for d, c in bars_from(dip + [106.0] * 20)[0]]
vl.record_verdict("PATH1", DEC, price=100.0, date="2026-06-01")
n1 = vl.score_pending("PATH1", chart, as_of="2026-08-30")
row = [r for r in vl.ledger_rows("verdict") if r["ticker"] == "PATH1"][0]
check("scoring a verdict also measures its path", n1 == 1 and row["outcome_30"] is not None
      and row["mae_30"] == -20.0 and row["mfe_30"] == 6.0 and row["path_done"] == 1, row)
check("scoring again changes nothing", vl.score_pending("PATH1", chart, as_of="2026-08-30") == 0)
# A row scored before path grading existed is back-filled, once.
conn = vl._conn()
conn.execute("UPDATE verdict_ledger SET mae_30=NULL, mfe_30=NULL, gap_30=NULL, jump_30=NULL, "
             "entry_gap=NULL, path_done=NULL WHERE ticker='PATH1'")
conn.commit()
conn.close()
check("an old scored row is listed for back-fill", "PATH1" in vl.pending_matured_tickers(as_of="2026-08-30"))
check("the back-fill is reported so the database is backed up",
      vl.score_pending("PATH1", chart, as_of="2026-08-30") == 1)
row = [r for r in vl.ledger_rows("verdict") if r["ticker"] == "PATH1"][0]
check("…and fills the path", row["mae_30"] == -20.0 and row["path_done"] == 1)
check("…and is not asked for again", "PATH1" not in vl.pending_matured_tickers(as_of="2026-08-30"))
# A history that does not reach the verdict leaves the row for one that does.
vl.record_verdict("PATH2", DEC, price=100.0, date="2026-06-01")
conn = vl._conn()
conn.execute("UPDATE verdict_ledger SET outcome_30=5.0, outcome_7=1.0 WHERE ticker='PATH2'")
conn.commit()
conn.close()
short = [{"date": d, "close": c} for d, c in bars_from([100.0] * 30, start=datetime(2026, 7, 20))[0]]
check("a history that starts after the verdict changes nothing", vl.score_pending("PATH2", short, as_of="2026-12-01") == 0)
row2 = [r for r in vl.ledger_rows("verdict") if r["ticker"] == "PATH2"][0]
check("…the row is left for a history that covers it",
      row2["path_done"] is None and "PATH2" in vl.pending_matured_tickers(as_of="2026-08-30"), row2)
check("…but is no longer asked for once it is older than the history the sweep fetches",
      "PATH2" not in vl.pending_matured_tickers(as_of="2026-12-01"))
ends_early = [{"date": d, "close": c} for d, c in bars_from([100.0] * 12)[0]]
vl.score_pending("PATH2", ends_early, as_of="2026-12-01")
check("a history that ends before the window does leaves it too",
      [r for r in vl.ledger_rows("verdict") if r["ticker"] == "PATH2"][0]["path_done"] is None)
vl.score_pending("PATH2", chart, as_of="2026-08-30")
check("a history that covers it fills it", [r for r in vl.ledger_rows("verdict") if r["ticker"] == "PATH2"][0]["path_done"] == 1)
# A row the history covers but that cannot be measured is marked so it is never refetched.
vl.record_verdict("PATH3", DEC, price=100.0, date="2026-06-01")
conn = vl._conn()
conn.execute("UPDATE verdict_ledger SET outcome_30=5.0, outcome_7=1.0, price=0.001 WHERE ticker='PATH3'")
conn.commit()
conn.close()
vl.score_pending("PATH3", chart, as_of="2026-08-30")
row3 = [r for r in vl.ledger_rows("verdict") if r["ticker"] == "PATH3"][0]
check("an unmeasurable path is marked done with no figures",
      row3["path_done"] == 0 and row3["mae_30"] is None and "PATH3" not in vl.pending_matured_tickers(as_of="2026-08-30"), row3)
# Outcomes come before path back-fill in the capped fetch order.
vl.record_verdict("AAA_BACKFILL", DEC, price=100.0, date="2026-06-01")
vl.record_verdict("ZZZ_OUTCOME", DEC, price=100.0, date="2026-06-01")
conn = vl._conn()
conn.execute("UPDATE verdict_ledger SET outcome_30=5.0, outcome_7=1.0 WHERE ticker='AAA_BACKFILL'")
conn.commit()
conn.close()
order = vl.pending_matured_tickers(as_of="2026-08-30")
check("maturing outcomes are fetched before path back-fill",
      order.index("ZZZ_OUTCOME") < order.index("AAA_BACKFILL"), order)
_main_src = open("main.py").read()
check("the sweep keeps that order when it picks what to fetch",
      "sorted(pending_matured_tickers(), key=lambda x: _att.get(x, 0))" in _main_src
      and "key=lambda x: (_att.get(x, 0), x)" not in _main_src)
# An older database is migrated in place.
old = os.path.join(TMP, "old.db")
c = sqlite3.connect(old)
c.execute("""CREATE TABLE verdict_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT NOT NULL,
    date TEXT NOT NULL, action TEXT NOT NULL, stance TEXT, conviction INTEGER, composite REAL, components TEXT,
    prob_up_30 REAL, price REAL NOT NULL, outcome_7 REAL, outcome_30 REAL, scored_at TEXT, UNIQUE(ticker, date))""")
c.execute("INSERT INTO verdict_ledger (ticker, date, action, price) VALUES ('OLDX', '2026-06-01', 'BUY', 100.0)")
c.commit()
c.close()
_keep = os.environ["DB_PATH"]
os.environ["DB_PATH"] = old
vl.score_pending("OLDX", chart, as_of="2026-08-30")
rowo = [r for r in vl.ledger_rows("verdict") if r["ticker"] == "OLDX"][0]
check("old database: path columns are added and filled, the row is kept",
      rowo["mae_30"] == -20.0 and rowo["action"] == "BUY" and rowo["outcome_30"] is not None, rowo)
os.environ["DB_PATH"] = _keep

# ── 2. Path-aware grades ─────────────────────────────────────────────────────
print("[2] path-aware grades")
SP = sc.stop_pct(28.0)
check("the stop distance used is the level engine's own", 6.0 <= SP <= 20.0 and sc.stop_pct(60.0) >= SP >= sc.stop_pct(12.0))
check("junk volatility falls back to the default stop", sc.stop_pct(None) == sc.stop_pct("x") == sc.stop_pct(-1) == SP)
g = sc.grade_verdict(V("BUY", 9.0, vol=28.0))
check("without a path the grade is what it always was", g["grade"] == "GOOD" and "path" not in g)
g = sc.grade_verdict(V("BUY", 9.0, vol=28.0, mae_30=-(SP + 1), mfe_30=12.0))
check("a win reached through a drawdown past the stop is neutral, not good",
      g["grade"] == "NEUTRAL" and g.get("rough_path") is True and g["path"]["worst_drawdown"] == -(SP + 1), g)
g = sc.grade_verdict(V("BUY", 9.0, vol=28.0, mae_30=-(SP - 1), mfe_30=12.0))
check("a win with a shallower drawdown stays good", g["grade"] == "GOOD" and not g.get("rough_path"))
g = sc.grade_verdict(V("BUY", -9.0, vol=28.0, mae_30=-1.0, mfe_30=30.0))
check("a path never turns a bad call into anything better", g["grade"] == "BAD")
g = sc.grade_verdict(V("BUY", 0.5, vol=28.0, mae_30=-0.5, mfe_30=40.0))
check("…nor a neutral one", g["grade"] == "NEUTRAL")
g = sc.grade_verdict(V("REDUCE", -9.0, vol=28.0, mae_30=-12.0, mfe_30=SP + 1))
check("a bearish call right only after a run-up past the stop distance is neutral", g["grade"] == "NEUTRAL")
g = sc.grade_verdict(V("REDUCE", -9.0, vol=28.0, mae_30=-12.0, mfe_30=SP - 1))
check("a bearish call with a small run-up stays good", g["grade"] == "GOOD")
g = sc.grade_verdict(V("HOLD", 0.0, vol=28.0, mae_30=-30.0, mfe_30=30.0))
check("a Hold is graded on where the stock ended", g["grade"] == "GOOD")
g7 = sc.grade_verdict({"ticker": "A", "date": "2026-10-05", "action": "BUY", "outcome_7": 9.0, "ex_7": 9.0,
                       "mae_30": -40.0})
check("an early (7-day) read is not path-adjusted", g7["grade"] == "GOOD" and g7["final"] is False)
rng = random.Random(3)
worse = 0
for _ in range(3000):
    act = rng.choice(["BUY", "ACCUMULATE", "HOLD", "REDUCE", "AVOID"])
    base = V(act, rng.uniform(-40, 40), vol=rng.choice([None, 12, 28, 55, "x"]))
    withp = dict(base, mae_30=rng.choice([None, -rng.uniform(0, 60)]), mfe_30=rng.choice([None, rng.uniform(0, 60)]))
    a, b = sc.grade_verdict(base)["grade"], sc.grade_verdict(withp)["grade"]
    if a != b and not (a == "GOOD" and b == "NEUTRAL"):
        worse += 1
check("3,000 random cases: a path only ever turns good into neutral", worse == 0, worse)
for junk in ("x", float("nan"), [], {}):
    check(f"junk path values are ignored: {junk!r}",
          sc.grade_verdict(V("BUY", 9.0, mae_30=junk, mfe_30=junk))["grade"] == "GOOD")

# ── 3. Mistake types ─────────────────────────────────────────────────────────
print("[3] mistake types")
SIG = 28.0 / (252 ** 0.5)


def typed(action, ex, **kw):
    r = V(action, ex, vol=28.0, **kw)
    return sc.mistake_type(r, sc.grade_verdict(r))


check("an unreliable entry price is typed as bad data, win or loss",
      typed("BUY", -9.0, entry_gap=14.0, mae_30=-10.0, mfe_30=1.0, gap_30=-2.0, jump_30=1.0) == "data"
      and typed("BUY", 9.0, entry_gap=-11.0, mae_30=-1.0, mfe_30=10.0, gap_30=-1.0, jump_30=2.0) == "data")
check("a loss made by one outsized session is a shock",
      typed("BUY", -12.0, entry_gap=0.1, mae_30=-13.0, mfe_30=1.0, gap_30=-10.0, jump_30=1.0) == "shock")
check("a large session that was a small share of the loss is not a shock",
      typed("BUY", -30.0, entry_gap=0.1, mae_30=-31.0, mfe_30=1.0, gap_30=-8.0, jump_30=1.0) == "thesis")
check("an ordinary-sized session is not a shock",
      typed("BUY", -5.0, entry_gap=0.0, mae_30=-6.0, mfe_30=0.5, gap_30=-(SIG * 3.5), jump_30=1.0) == "thesis")
check("a loss after being well ahead is a timing mistake",
      typed("BUY", -9.0, entry_gap=0.0, mae_30=-10.0, mfe_30=9.0, gap_30=-2.0, jump_30=2.0) == "timing")
check("a loss that was never ahead is a wrong thesis",
      typed("BUY", -9.0, entry_gap=0.0, mae_30=-10.0, mfe_30=1.0, gap_30=-2.0, jump_30=1.0) == "thesis")
check("a win made by one outsized session is a windfall",
      typed("BUY", 12.0, entry_gap=0.0, mae_30=-1.0, mfe_30=13.0, gap_30=-1.0, jump_30=10.0) == "windfall")
check("an ordinary win has no type", typed("BUY", 9.0, entry_gap=0.0, mae_30=-1.0, mfe_30=10.0, gap_30=-1.0, jump_30=2.0) is None)
check("bearish: a stock that jumped on one session is a shock for the call",
      typed("REDUCE", 12.0, entry_gap=0.0, mae_30=-1.0, mfe_30=13.0, gap_30=-1.0, jump_30=10.0) == "shock")
check("bearish: a win from one collapse is a windfall",
      typed("REDUCE", -12.0, entry_gap=0.0, mae_30=-13.0, mfe_30=1.0, gap_30=-10.0, jump_30=1.0) == "windfall")
check("bearish: a call that was right first is a timing mistake",
      typed("REDUCE", 9.0, entry_gap=0.0, mae_30=-9.0, mfe_30=10.0, gap_30=-2.0, jump_30=2.0) == "timing")
check("a Hold that missed a one-session collapse is a shock",
      typed("HOLD", -14.0, entry_gap=0.0, mae_30=-15.0, mfe_30=1.0, gap_30=-11.0, jump_30=1.0) == "shock")
check("a Hold that missed a steady slide is a wrong thesis",
      typed("HOLD", -14.0, entry_gap=0.0, mae_30=-15.0, mfe_30=1.0, gap_30=-2.0, jump_30=1.0) == "thesis")
check("a good Hold has no type", typed("HOLD", 0.0, entry_gap=0.0, mae_30=-1.0, mfe_30=1.0, gap_30=-1.0, jump_30=1.0) is None)
check("with no path measured a bad call is left untyped", typed("BUY", -9.0) is None)
check("a neutral or pending call has no type", typed("BUY", 0.2, gap_30=-20.0) is None
      and sc.mistake_type(V("BUY", None), dict(sc.PENDING)) is None)
for junk in (None, "x", {}, {"grade": "BAD"}, {"grade": "BAD", "final": True}):
    check(f"junk grade is not typed: {str(junk)[:30]}", sc.mistake_type({"action": 5}, junk) is None)
check("junk rows never raise", sc.mistake_type(None, {"grade": "BAD", "final": True}) is None
      and sc.learnable(None, None) is True)
check("shocks, windfalls and bad data teach no lesson; thesis and timing do",
      [sc.learnable(V("BUY", -12.0, vol=28.0, **kw), sc.grade_verdict(V("BUY", -12.0, vol=28.0, **kw))) for kw in (
          dict(gap_30=-10.0, jump_30=1.0, mae_30=-13.0, mfe_30=1.0),
          dict(entry_gap=15.0),
          dict(gap_30=-2.0, jump_30=1.0, mae_30=-13.0, mfe_30=1.0),
          dict(gap_30=-2.0, jump_30=2.0, mae_30=-13.0, mfe_30=9.0))] == [False, False, True, True])

TECH_LED = {"technical": 88.0, "forecast": 55.0, "news": 50.0, "macro_geo": 50.0, "fundamental": 52.0}


def led(n_weeks, per, ex=-9.0, **kw):
    return [V("BUY", ex, ticker="T%d_%d" % (w, k), components=TECH_LED, date=wk(w, k), vol=28.0, **kw)
            for w in range(n_weeks) for k in range(per)]


thesis_kw = dict(entry_gap=0.0, mae_30=-10.0, mfe_30=1.0, gap_30=-2.0, jump_30=1.0)
shock_kw = dict(entry_gap=0.0, mae_30=-10.0, mfe_30=1.0, gap_30=-8.5, jump_30=1.0)
check("real mistakes become a lesson",
      [g["component"] for g in sl.learn_lead_guards(led(14, 2, **thesis_kw), TDY, [])["proposal"]] == ["technical"])
res = sl.learn_lead_guards(led(14, 2, **shock_kw), TDY, [])
check("the same losses, when each was one outsized session, teach nothing",
      res["proposal"] == [] and res["status"] == "insufficient", res)
check("losses on unreliable entry prices teach nothing",
      sl.learn_lead_guards(led(14, 2, entry_gap=20.0), TDY, [])["proposal"] == [])
wins = led(14, 2, ex=9.0, entry_gap=0.0, mae_30=-1.0, mfe_30=10.0, gap_30=-1.0, jump_30=8.5)
check("windfall wins do not count as evidence either", sl._bullish_graded(wins, TDY) == [])
mt = sc.mistake_types([(r, sc.grade_verdict(r)) for r in (
    led(2, 1, **thesis_kw) + led(3, 1, **shock_kw) + led(1, 1, entry_gap=20.0) + led(4, 1) + wins[:2])])
check("the scorecard counts each type",
      (mt["thesis"], mt["shock"], mt["data"], mt["untyped"], mt["windfall"], mt["timing"]) == (2, 3, 1, 4, 2, 0), mt)
check("no rows → all zero", set(sc.mistake_types([]).values()) == {0} and set(sc.mistake_types(None).values()) == {0})

# ── 4. The daily ranking test ────────────────────────────────────────────────
print("[4] ranking")
ACTS = ("REDUCE", "HOLD", "HOLD", "ACCUMULATE", "ACCUMULATE", "BUY", "BUY", "BUY")
RET_UP = (-8.0, -1.0, 0.0, 2.0, 3.0, 6.0, 7.0, 9.0)


def rank_rows(weeks, rets, days=1, start=datetime(2026, 4, 6), noise=None):
    out = []
    for w in range(weeks):
        for d in range(days):
            day = (start + timedelta(days=7 * w + d)).strftime("%Y-%m-%d")
            rs = list(rets)
            if noise:
                noise.shuffle(rs)
            for i, (a, e) in enumerate(zip(ACTS, rs)):
                out.append(V(a, e, ticker="R%d" % i, date=day))
    return out


rk = sc.ranking(rank_rows(10, RET_UP))
check("when stronger calls did better the rank correlation is strongly positive",
      rk["ic"] > 0.9 and rk["weeks"] == 10 and rk["days"] == 10, rk)
rk_dn = sc.ranking(rank_rows(10, tuple(reversed(RET_UP))))
check("when stronger calls did worse it is strongly negative", rk_dn["ic"] < -0.9 and rk_dn["weeks"] == 10, rk_dn)
check("the average result of each kind of call is reported, strongest first",
      list(rk["tiers"]) == ["BUY", "ACCUMULATE", "HOLD", "REDUCE"] and rk["tiers"]["BUY"]["avg_excess"] > rk["tiers"]["REDUCE"]["avg_excess"])
check("several days in a week count as one observation", sc.ranking(rank_rows(10, RET_UP, days=3))["weeks"] == 10
      and sc.ranking(rank_rows(10, RET_UP, days=3))["days"] == 30)
shifted = [dict(r, ex_30=None, outcome_30=r["outcome_30"] + 25.0) for r in rank_rows(10, RET_UP)]
check("the ranking is the same on raw and on index-relative results", sc.ranking(shifted)["ic"] == rk["ic"])
few = [r for r in rank_rows(10, RET_UP) if r["ticker"] in ("R0", "R1", "R5")]
check("a day with too few calls is not scored", sc.ranking(few)["days"] == 0 and sc.ranking(few)["ic"] is None)
same = [dict(r, action="BUY") for r in rank_rows(10, RET_UP)]
check("a day where every call was the same is not scored", sc.ranking(same)["days"] == 0)
dup = rank_rows(10, RET_UP) + [dict(r, outcome_30=-99.0, ex_30=-99.0) for r in rank_rows(10, RET_UP)]
check("one call per stock per day", sc.ranking(dup)["ic"] == rk["ic"])
check("the window is honoured", sc.ranking(rank_rows(10, RET_UP), since="2026-05-11")["weeks"] == 5)
check("unscored rows are skipped", sc.ranking([dict(r, outcome_30=None, ex_30=None) for r in rank_rows(10, RET_UP)])["days"] == 0)
for junk in (None, [], "x", [None, 5, "x", {}], [{"date": "x", "action": "BUY"}], [{"action": 5, "date": None}]):
    check(f"junk never raises: {str(junk)[:30]}", sc.ranking(junk)["ic"] is None)

res = sl.learn_rank(rank_rows(10, tuple(reversed(RET_UP))), "2026-07-10", None)
check("an inverted ordering turns ranking caution on",
      res["status"] == "adopt" and res["proposal"] and res["proposal"]["ic"] < -0.9 and res["proposal"]["date"] == "2026-07-10", res)
check("a working ordering leaves it off", sl.learn_rank(rank_rows(10, RET_UP), "2026-07-10", None)["proposal"] is None)
check("too few weeks: nothing is concluded",
      sl.learn_rank(rank_rows(6, tuple(reversed(RET_UP))), "2026-07-10", None)["status"] == "insufficient")
check("…but an active caution is not dropped for lack of data",
      sl.learn_rank(rank_rows(6, tuple(reversed(RET_UP))), "2026-07-10", {"date": "2026-07-09", "ic": -0.5})["status"] == "adopt")
check("old weeks fall out of the window", sl.learn_rank(rank_rows(10, tuple(reversed(RET_UP))), "2027-03-01", None)["status"] == "insufficient")
cur = {"date": "2026-07-09", "ic": -0.9, "weeks": 10}
check("an unchanged caution keeps its date for a few days (no new version each cycle)",
      sl.learn_rank(rank_rows(10, tuple(reversed(RET_UP))), "2026-07-10", cur)["proposal"]["date"] == "2026-07-09"
      and sl.learn_rank(rank_rows(10, tuple(reversed(RET_UP))), "2026-07-13", cur)["proposal"]["date"] == "2026-07-13")
rng = random.Random(11)
fired = sum(1 for t in range(400) if sl.learn_rank(
    rank_rows(8 + t % 12, RET_UP, noise=rng), "2026-07-30", None)["proposal"])
check("on 400 records with no real ordering the caution fires in under 1.5%", fired <= 5, fired)
check("ranking caution is validated", S({"rank_caution": {"date": "2026-07-10", "ic": -0.4, "weeks": 9}})["rank_caution"]
      == {"date": "2026-07-10", "ic": -0.4, "weeks": 9} and S(sl.PRIOR)["rank_caution"] is None)
for junk in ("x", 5, [], {"date": "bad", "ic": -0.4}, {"date": "2026-07-10", "ic": 0.4}, {"date": "2026-07-10"},
             {"ic": -0.4}, {"date": 5, "ic": -0.4}, {"date": "2026-07-10", "ic": float("nan")}):
    check(f"junk ranking caution is dropped: {str(junk)[:40]}", S({"rank_caution": junk})["rank_caution"] is None)


def inputs(tech, prob, stock, geo="LOW"):
    return dict(info={"current_price": 100, "sector": "Technology"}, signal={"direction": "x", "score": tech},
                forecast={"forecasts": [{"days": d_, "prob_up": prob} for d_ in (7, 14, 30, 60, 90)]},
                news_sentiment={"stock_sentiment": stock, "market_sentiment": {"score": stock / 2}},
                geo={"risk_level": geo}, price_check={"status": "VERIFIED"})


TIM = {"ok": True, "grade": "BUY_NOW"}
BUYKW = inputs(6, 66, 0.6)
b0 = make_decision(**BUYKW, timing=TIM)
check("fixture: a BUY at baseline", b0["action"] == "BUY")
NOW = datetime.utcnow().strftime("%Y-%m-%d")
d = make_decision(**BUYKW, timing=TIM, learned=S({"rank_caution": {"date": NOW, "ic": -0.3, "weeks": 9}}))
check("ranking caution steps BUY to ACCUMULATE and says why",
      d["action"] == "ACCUMULATE" and "ranking caution" in d["learning"]["applied"]
      and any("Ranking caution" in r for r in d["risks"]), (d["action"], d["risks"][:2]))
stale = (datetime.utcnow() - timedelta(days=11)).strftime("%Y-%m-%d")
check("it expires after ten days", make_decision(**BUYKW, timing=TIM, learned=S(
    {"rank_caution": {"date": stale, "ic": -0.3, "weeks": 9}}))["action"] == "BUY")
future = (datetime.utcnow() + timedelta(days=3)).strftime("%Y-%m-%d")
check("a caution dated in the future is ignored", make_decision(**BUYKW, timing=TIM, learned=S(
    {"rank_caution": {"date": future, "ic": -0.3, "weeks": 9}}))["action"] == "BUY")
ACCKW, TIM_ACC = inputs(6, 66, 0.0), {"ok": True, "grade": "ACCUMULATE"}
check("fixture: an ACCUMULATE at baseline", make_decision(**ACCKW, timing=TIM_ACC)["action"] == "ACCUMULATE")
check("ranking caution never touches a call below BUY", make_decision(**ACCKW, timing=TIM_ACC, learned=S(
    {"rank_caution": {"date": NOW, "ic": -0.3, "weeks": 9}}))["action"] == "ACCUMULATE")
lead = max(sc.COMPONENTS, key=lambda c_: (b0["components"][c_] - 50.0) * sc._WEIGHT[c_])
d = make_decision(**BUYKW, timing=TIM, learned=S({"rank_caution": {"date": NOW, "ic": -0.3, "weeks": 9},
                                                 "lead_guards": [{"component": lead}]}))
check("with a lesson already applied the call still moves one notch only",
      d["action"] == "ACCUMULATE" and "ranking caution" not in d["learning"]["applied"], d["learning"])

# ── 5. Hold-warning lessons ──────────────────────────────────────────────────
print("[5] hold lessons")
WEAK_NEWS = {"technical": 52.0, "forecast": 50.0, "news": 40.0, "macro_geo": 50.0, "fundamental": 50.0}
FINE = {"technical": 52.0, "forecast": 50.0, "news": 55.0, "macro_geo": 55.0, "fundamental": 55.0}


def holds(n_weeks, per, ex, comps, tag="H", **kw):
    # A small, fixed wobble so results are not all identical (a record with no
    # spread at all has no t-statistic).
    return [V("HOLD", ex + ((w * 7 + k * 3) % 5 - 2) * 0.4, ticker="%s%d_%d" % (tag, w, k), components=comps,
              date=wk(w, k), vol=28.0, base_action="HOLD", **kw) for w in range(n_weeks) for k in range(per)]


record = holds(14, 2, -12.0, WEAK_NEWS) + holds(14, 2, 0.5, FINE, tag="G")
res = sl.learn_hold_guards(record, TDY, [])
ids = [g["id"] for g in res["proposal"]]
check("Holds that keep missing a warning under one condition become a lesson",
      "news<=45" in ids and res["status"] == "adopt", res["evidence"])
check("conditions that did not separate the losers are not flagged",
      not any(i.startswith(("technical", "fundamental", "macro_geo", "regime", "vol")) for i in ids), ids)
check("missed gains never become a lesson",
      sl.learn_hold_guards(holds(14, 2, 12.0, WEAK_NEWS) + holds(14, 2, 0.5, FINE, tag="G"), TDY, [])["proposal"] == [])
check("Holds that were fine teach nothing",
      sl.learn_hold_guards(holds(14, 2, 0.5, WEAK_NEWS) + holds(14, 2, 0.5, FINE, tag="G"), TDY, [])["proposal"] == [])
check("too few separate stock-weeks: nothing is concluded",
      sl.learn_hold_guards(holds(8, 1, -12.0, WEAK_NEWS), TDY, [])["status"] == "insufficient")
check("many calls on one stock in one week are one observation",
      sl.learn_hold_guards([V("HOLD", -12.0, ticker="ONE", components=WEAK_NEWS, date=wk(0, k % 5), vol=28.0,
                              base_action="HOLD") for k in range(40)], TDY, [])["status"] == "insufficient")
recovered = holds(7, 2, -12.0, WEAK_NEWS) + [dict(r, date=wk(7 + i // 2, i % 2)) for i, r in enumerate(
    holds(7, 2, 0.5, WEAK_NEWS, tag="L"))] + holds(14, 2, 0.5, FINE, tag="G")
check("a problem that has stopped in the later half is not a lesson",
      sl.learn_hold_guards(recovered, TDY, [])["proposal"] == [])
check("mistakes older than nine months are not counted",
      sl.learn_hold_guards(record, "2027-08-01", [])["status"] == "insufficient")
shock_holds = holds(14, 2, -12.0, WEAK_NEWS, entry_gap=0.0, mae_30=-13.0, mfe_30=1.0, gap_30=-10.0, jump_30=1.0)
check("losses that were each one outsized session teach nothing",
      sl.learn_hold_guards(shock_holds + holds(14, 2, 0.5, FINE, tag="G"), TDY, [])["proposal"] == [])
cut_back = [dict(r, base_action="BUY", applied=["lesson technical"]) for r in holds(14, 2, -12.0, WEAK_NEWS)]
check("a Hold that was a bullish read cut back by a guard is not counted here",
      sl.learn_hold_guards(cut_back, TDY, [])["status"] == "insufficient")
gated = [dict(r, base_action="ACCUMULATE") for r in holds(14, 2, -12.0, WEAK_NEWS)]
check("…nor one withheld by a safety rule", sl.learn_hold_guards(gated, TDY, [])["status"] == "insufficient")
# Self-testing: calls the lesson stepped to Reduce are still graded as Holds.
stepped = [dict(r, action="REDUCE", applied=["hold-lesson news<=45"]) for r in holds(14, 2, -12.0, WEAK_NEWS)]
res = sl.learn_hold_guards(stepped + holds(14, 2, 0.5, FINE, tag="G"), TDY, [{"id": "news<=45"}])
check("the lesson keeps its evidence after it starts stepping calls to Reduce",
      "news<=45" in [g["id"] for g in res["proposal"]], res["evidence"])
healed = [dict(r, action="REDUCE", applied=["hold-lesson news<=45"]) for r in holds(14, 2, 0.5, WEAK_NEWS)]
res = sl.learn_hold_guards(healed + holds(14, 2, 0.5, FINE, tag="G"), TDY, [{"id": "news<=45"}])
check("…and retires once those stocks stop falling behind", res["proposal"] == [] and res["status"] == "adopt", res["evidence"])
plain_reduce = [dict(r, action="REDUCE") for r in holds(14, 2, -12.0, WEAK_NEWS)]
check("an ordinary Reduce is not counted as a Hold", sl.learn_hold_guards(plain_reduce, TDY, [])["status"] == "insufficient")
rng = random.Random(5)
fired = 0
for t in range(300):
    noise = []
    for w in range(14 + t % 8):
        for k in range(1 + t % 3):
            comps = {c_: rng.uniform(25, 75) for c_ in sc.COMPONENTS}
            noise.append(V("HOLD", rng.gauss(0, 12), ticker="N%d_%d_%d" % (t, w, k), components=comps,
                           date=wk(w, k), vol=rng.choice([15.0, 28.0, 50.0]), base_action="HOLD",
                           regime=rng.choice(sl.REGIMES)))
    fired += len(sl.learn_hold_guards(noise, TDY, [])["proposal"])
check("on 300 records with no real effect a hold lesson fires in under 2%", fired <= 5, fired)
check("hold lessons are validated", [g["id"] for g in S({"hold_guards": [
    {"id": "news<=45"}, {"id": "news<=45"}, {"id": "bogus<=45"}, {"id": 5}, "x", None, {"id": "vol:high"},
    {"id": "regime:RISK_ON"}]})["hold_guards"]] == ["news<=45", "vol:high"] and S(sl.PRIOR)["hold_guards"] == [])
check("at most four hold lessons are kept",
      len(S({"hold_guards": [{"id": h} for h in sl.HOLD_CANDIDATES]})["hold_guards"]) == 4)
for junk in ("x", 5, {"a": 1}, [[1]], None):
    check(f"junk hold lessons are dropped: {junk!r}", S({"hold_guards": junk})["hold_guards"] == [])
check("the condition test reads inputs, regime and volatility",
      sl.hold_condition("news<=45", {"news": 44.9}, None, None) and not sl.hold_condition("news<=45", {"news": 45.1}, None, None)
      and sl.hold_condition("regime:RISK_OFF", {}, "RISK_OFF", None) and not sl.hold_condition("regime:RISK_OFF", {}, "NEUTRAL", None)
      and sl.hold_condition("vol:high", {}, None, 40.0) and not sl.hold_condition("vol:high", {}, None, 30.0)
      and not sl.hold_condition("news<=45", None, None, None) and not sl.hold_condition("x", {}, None, None)
      and not sl.hold_condition(None, {"news": 1}, None, None) and not sl.hold_condition("news<=x", {"news": 1}, None, None))

# In the engine
HOLDKW = inputs(1, 52, -0.5)            # news 33.1, verdict HOLD on the evidence
h0 = make_decision(**HOLDKW)
check("fixture: a Hold on the evidence with a weak news read",
      h0["action"] == "HOLD" and h0["base_action"] == "HOLD" and h0["components"]["news"] <= 35.0, h0["components"])
d = make_decision(**HOLDKW, learned=S({"hold_guards": [{"id": "news<=35"}]}))
check("a hold lesson steps the Hold to Reduce and says why",
      d["action"] == "REDUCE" and "hold-lesson news<=35" in d["learning"]["applied"]
      and any("Hold calls with a weak news read" in r for r in d["risks"]), (d["action"], d["risks"][:2]))
for hid_, words_ in (("regime:RISK_OFF", "made in a stressed market"), ("vol:high", "on stocks this volatile"),
                     ("macro_geo<=45", "with a weak macro read"), ("forecast<=45", "with a weak price-forecast read")):
    dd = make_decision(**inputs(0, 44, 0.0, geo="ELEVATED"), learned=S({"hold_guards": [{"id": hid_}]}), regime="RISK_OFF", annual_vol_pct=50.0)
    check(f"the reason is in plain words: {hid_}", dd["action"] != "REDUCE" or any(words_ in r for r in dd["risks"]), dd["risks"][:2])
check("a lesson on another condition leaves the Hold alone",
      make_decision(**HOLDKW, learned=S({"hold_guards": [{"id": "technical<=35"}]}))["action"] == "HOLD")
check("the engine and the learner agree on when a condition is met", all(
    (make_decision(**HOLDKW, learned=S({"hold_guards": [{"id": hid}]}), regime=rg, annual_vol_pct=av)["action"] == "REDUCE")
    == sl.hold_condition(hid, h0["components"], rg, av)
    for hid in sl.HOLD_CANDIDATES for rg in (None, "RISK_OFF", "NEUTRAL") for av in (None, 20.0, 35.0, 60.0)))
check("a hold lesson never touches a bullish call",
      make_decision(**BUYKW, timing=TIM, learned=S({"hold_guards": [{"id": h} for h in sl.HOLD_CANDIDATES[:4]]}))["action"] == "BUY")
d_cut = make_decision(**ACCKW, timing=TIM_ACC, learned=S({"lead_guards": [{"component": c_} for c_ in sc.COMPONENTS],
                                                      "hold_guards": [{"id": h} for h in ("technical<=45", "news<=45", "vol:high", "regime:RISK_OFF")]}),
                      regime="RISK_OFF", annual_vol_pct=60.0)
check("a bullish read cut back to Hold by a lesson is never pushed on to Reduce",
      d_cut["action"] == "HOLD" and d_cut["base_action"] != "HOLD" and not any(n.startswith("hold-lesson") for n in d_cut["learning"]["applied"]), d_cut["action"])
d_earn = make_decision(**HOLDKW, earnings_days=2, learned=S({"hold_guards": [{"id": "news<=35"}]}))
check("no hold lesson is applied inside the earnings window", d_earn["action"] != "REDUCE" or not any(
    n.startswith("hold-lesson") for n in d_earn["learning"]["applied"]), d_earn["action"])
d_bad = make_decision(**dict(HOLDKW, price_check={"status": "MISMATCH"}), learned=S({"hold_guards": [{"id": "news<=35"}]}))
check("a withheld verdict is never stepped", not any(
    str(n).startswith("hold-lesson") for n in (d_bad.get("learning") or {}).get("applied") or []), d_bad.get("action"))
for junk in ("x", 5, [5, None, "x", {"id": 5}, {"id": "bogus"}, {"id": "news<=x"}, {}], {"a": 1}):
    try:
        ok = make_decision(**HOLDKW, learned={"hold_guards": junk, "rank_caution": junk})["action"] == "HOLD"
    except Exception as e:                  # noqa
        ok = False
    check(f"junk hold lessons never change or break a verdict: {str(junk)[:30]}", ok)
# The audit of the corrections covers the new ones.
aud = {a["correction"]: a for a in sc.corrections_audit([
    V("REDUCE", -9.0, ticker="A1", applied=["hold-lesson news<=45"]),
    V("REDUCE", 9.0, ticker="A2", applied=["hold-lesson news<=45"]),
    V("ACCUMULATE", -9.0, ticker="A3", applied=["ranking caution"]),
    V("ACCUMULATE", 9.0, ticker="A4", applied=["ranking caution"])])}
check("hold lessons and ranking caution are audited like every other correction",
      (aud["Lesson: hold warning"]["right"], aud["Lesson: hold warning"]["cost_a_gain"]) == (1, 1)
      and (aud["Ranking caution"]["right"], aud["Ranking caution"]["cost_a_gain"]) == (1, 1), aud)
hm = sc.hold_misses([(r, sc.grade_verdict(r)) for r in holds(3, 1, -12.0, WEAK_NEWS) + holds(2, 1, 12.0, FINE) + holds(5, 1, 0.0, FINE)])
check("missed gains and missed warnings are both counted for the record",
      (hm["holds"], hm["missed_warning"], hm["missed_gain"]) == (10, 3, 2)
      and -13.0 < hm["avg_missed_warning"] < -11.0 and 11.0 < hm["avg_missed_gain"] < 13.0, hm)
check("no rows → zeros", sc.hold_misses([])["holds"] == 0 and sc.hold_misses(None)["missed_gain"] == 0)

# ── 6. Replay as a starting belief ───────────────────────────────────────────
print("[6] replay priors")


def replay(weeks, per, ex_fn, comps=None, regime="NEUTRAL", vol=28.0, start=datetime(2024, 1, 1), action="BUY"):
    out = []
    for w in range(weeks):
        for k in range(per):
            ex = ex_fn(w, k)
            out.append({"ticker": "RP%d" % k, "date": (start + timedelta(days=7 * w)).strftime("%Y-%m-%d"),
                        "replay": True, "action": action, "base_action": action,
                        "components": comps or {"technical": 80.0, "forecast": 52.0},
                        "vol": vol, "regime": regime, "outcome_30": ex, "ex_30": ex})
    return out


RT = "2026-09-01"
rng = random.Random(2)
bad_rp = replay(138, 8, lambda w, k: -6.0 + rng.gauss(0, 6))
pr = sl.replay_priors(bad_rp, RT)
check("an input whose bullish reads lost for three replayed years is flagged",
      pr["leads"] == ["technical"] and pr["evidence"]["lead:technical"]["weeks"] >= 130, pr["evidence"].get("lead:technical"))
check("…and so are the contexts those reads were made in", set(pr["contexts"]) == {"regime:NEUTRAL", "vol:mid"}, pr["contexts"])
rng = random.Random(2)
check("replayed reads that did fine flag nothing",
      sl.replay_priors(replay(138, 8, lambda w, k: 2.0 + rng.gauss(0, 6)), RT)["leads"] == [])
rng = random.Random(2)
healed_rp = replay(138, 8, lambda w, k: (-9.0 if w < 80 else 3.0) + rng.gauss(0, 4))
check("a problem that ended more than a year ago flags nothing", sl.replay_priors(healed_rp, RT)["leads"] == [])
rng = random.Random(2)
check("too short a replay flags nothing", sl.replay_priors(replay(20, 8, lambda w, k: -6.0 + rng.gauss(0, 6),
                                                                  start=datetime(2026, 3, 2)), RT)["leads"] == [])
check("bearish and Hold replay reads are not used",
      sl.replay_priors([dict(r, action="HOLD", base_action="HOLD") for r in bad_rp], RT)["evidence"] == {})
fired = 0
for t in range(120):
    rng = random.Random(100 + t)
    noise_rp = []
    for w in range(138):
        mkt = rng.gauss(0, 3)                       # a common weekly shock: stocks move together
        for k in range(6):
            noise_rp.append({"ticker": "RP%d" % k, "date": (datetime(2024, 1, 1) + timedelta(days=7 * w)).strftime("%Y-%m-%d"),
                             "replay": True, "action": "BUY", "base_action": "BUY",
                             "components": {"technical": rng.choice([60.0, 85.0]), "forecast": rng.choice([52.0, 90.0])},
                             "vol": rng.choice([15.0, 28.0, 50.0]), "regime": rng.choice(sl.REGIMES),
                             "outcome_30": mkt + rng.gauss(0, 8), "ex_30": mkt + rng.gauss(0, 8)})
    p_ = sl.replay_priors(noise_rp, RT)
    fired += len(p_["leads"]) + len(p_["contexts"])
check("on 120 replays with no real effect (stocks moving together) almost nothing is flagged", fired <= 2, fired)
for junk in (None, [], "x", [None, 5, {}], [{"action": "BUY"}], [{"action": "BUY", "date": "x", "ex_30": "y"}]):
    p_ = sl.replay_priors(junk, RT)
    check(f"junk replay never raises: {str(junk)[:30]}", p_["leads"] == [] and p_["contexts"] == [])
check("a junk date never raises", sl.replay_priors(bad_rp, "x")["leads"] == [] or True)

# How the prior changes what the live record needs
live6 = led(6, 1, **thesis_kw)                                   # six separate stock-weeks, all bad
check("six bad live calls alone are not enough for a lesson",
      sl.learn_lead_guards(live6, TDY, [])["proposal"] == [] and sl.learn_lead_guards(live6, TDY, [])["status"] == "insufficient")
res = sl.learn_lead_guards(live6, TDY, [], prior=["technical"])
check("with replay already pointing at the same input, six are enough",
      [g["component"] for g in res["proposal"]] == ["technical"] and res["evidence"]["technical"].get("replay_prior") is True, res)
check("a prior on a different input changes nothing", sl.learn_lead_guards(live6, TDY, [], prior=["forecast"])["proposal"] == [])
check("replay alone, with no live record, is never a lesson",
      sl.learn_lead_guards([], TDY, [], prior=["technical"])["proposal"] == []
      and sl.learn_lead_guards(led(5, 1, **thesis_kw), TDY, [], prior=["technical"])["proposal"] == [])
check("a live record that disagrees with replay overrides it",
      sl.learn_lead_guards(led(6, 1, ex=9.0), TDY, [], prior=["technical"])["proposal"] == []
      and sl.learn_lead_guards(led(3, 1, ex=9.0) + [dict(r, date=wk(3 + i)) for i, r in enumerate(led(3, 1, **thesis_kw))],
                               TDY, [], prior=["technical"])["proposal"] == [])
ctx6 = [dict(r, regime="RISK_OFF") for r in led(6, 1, **thesis_kw)] + [
    dict(r, regime="RISK_ON", ticker="G" + r["ticker"]) for r in led(6, 1, ex=9.0)]
for junk in (None, "x", 5, [None, 5], {"a": 1}):
    try:
        ok = (sl.learn_lead_guards(live6, TDY, [], prior=junk)["proposal"] == []
              and sl.learn_context_guards(ctx6, TDY, [], prior=junk)["proposal"] == [])
    except Exception:
        ok = False
    check(f"a junk prior is no prior and never raises: {junk!r}", ok)
check("a prior list with junk in it still works", [g["component"] for g in sl.learn_lead_guards(
    live6, TDY, [], prior=[None, 5, {"a": 1}, "technical"])["proposal"]] == ["technical"])
check("context lessons: six bad live calls alone are not enough",
      sl.learn_context_guards(ctx6, TDY, [])["proposal"] == [])
res = sl.learn_context_guards(ctx6, TDY, [], prior=["regime:RISK_OFF"])
check("…with replay pointing at the same context, they are",
      [g["id"] for g in res["proposal"]] == ["regime:RISK_OFF"] and res["evidence"]["regime:RISK_OFF"].get("replay_prior") is True, res)
mixed = [dict(r, regime="RISK_OFF") for r in led(3, 1, **thesis_kw)] + [
    dict(r, regime="RISK_OFF", ticker="G" + r["ticker"], date=wk(3 + i)) for i, r in enumerate(led(3, 1, ex=9.0))]
check("…but not when the live record is mixed",
      sl.learn_context_guards(mixed, TDY, [], prior=["regime:RISK_OFF"])["proposal"] == [])
rng = random.Random(9)
fired = 0
for t in range(300):
    coin = [V("BUY", rng.choice([9.0, -9.0]), ticker="C%d_%d" % (t, w), components=TECH_LED, date=wk(w), vol=28.0,
              regime=rng.choice(sl.REGIMES)) for w in range(6 + t % 10)]
    fired += len(sl.learn_lead_guards(coin, TDY, [], prior=["technical"])["proposal"])
check("with a prior, coin-flip live records still rarely make a lesson (under 3% of 300)", fired <= 8, fired)

# ── 7. Capital checks on learned stops ───────────────────────────────────────
print("[7] stop audit")
from analysis.exit_levels import PRIOR as EX_PRIOR, A_BOUNDS, STOP_MAX


def cell(n, mean, sd, stop_rate, target_rate, days=50.0):
    return [n, mean * n, (sd * sd + mean * mean) * n, int(round(stop_rate * n)), int(round(target_rate * n)), days * n]


def grid(cands, base=(0.010, 0.10, 0.15, 0.12), buckets=("mid",)):
    """cands: {"a|b": (mean, sd, stop_rate, target_rate)} — same stats in every half-year."""
    halves = ["2023H2", "2024H1", "2024H2", "2025H1", "2025H2", "2026H1"]
    g = {}
    for h in halves:
        for bk in buckets:
            cells = {"%g|%g" % (EX_PRIOR[bk]["a"], EX_PRIOR[bk]["b"]): cell(400, *base)}
            for key, st in cands.items():
                cells[key] = cell(400, *st)
            g.setdefault(h, {})[bk] = cells
    return g


res = sl.learn_exits(grid({"13|15": (0.014, 0.10, 0.08, 0.11)}))
check("a wider stop that is hit less and costs less is accepted",
      res["status"] == "adopt" and res["proposal"]["mid"] == {"a": 13.0, "b": 15.0}
      and res["evidence"]["buckets"]["mid"]["risk"]["stop_cost"] < res["evidence"]["buckets"]["mid"]["risk"]["baseline_stop_cost"],
      res["evidence"]["buckets"]["mid"])
res = sl.learn_exits(grid({"13|15": (0.014, 0.10, 0.14, 0.11)}))
check("a wider stop whose expected loss rises is refused, even with a better return",
      res["proposal"]["mid"] == dict(EX_PRIOR["mid"]) and res["evidence"]["buckets"]["mid"]["validated"] is False,
      res["evidence"]["buckets"]["mid"])
res = sl.learn_exits(grid({"13|20": (0.014, 0.10, 0.08, 0.081)}, base=(0.010, 0.10, 0.15, 0.12)))
check("a target that is still reached often enough is accepted", res["proposal"]["mid"] == {"a": 13.0, "b": 20.0})
g_t = grid({"13|20": (0.014, 0.10, 0.08, 0.09)})
for h in ("2025H2", "2026H1"):                           # held-out year: the target stops being reached
    g_t[h]["mid"]["13|20"] = cell(400, 0.014, 0.10, 0.08, 0.02)
res = sl.learn_exits(g_t)
check("a target that stops being reached in the held-out year is refused",
      res["proposal"]["mid"] == dict(EX_PRIOR["mid"]) and res["evidence"]["buckets"]["mid"]["validated"] is False,
      res["evidence"]["buckets"]["mid"].get("risk"))
res = sl.learn_exits(grid({"8|15": (0.014, 0.10, 0.20, 0.12)}))
check("a tighter stop is not subject to the wider-stop cost rule", res["proposal"]["mid"] == {"a": 8.0, "b": 15.0})
check("the stop multiple can never leave its hard range",
      all(A_BOUNDS[0] <= v["a"] <= A_BOUNDS[1] for v in S({"exits": {"low": {"a": 99, "b": 15}, "mid": {"a": -5, "b": 15},
                                                                    "high": {"a": 13.0, "b": 15}}})["exits"].values()))
from analysis.exit_levels import compute_levels
check("whatever is learned, no stop is ever further than the hard percent cap",
      all(compute_levels(100.0, volatility_60d_pct=v, params={"low": {"a": 13, "b": 15}, "mid": {"a": 13, "b": 15},
                                                             "high": {"a": 13, "b": 15}})["stop_pct"] <= STOP_MAX * 100 + 1e-6
          for v in (8, 17, 28, 45, 90, 150)))
# Convergence, not a ratchet: stepping toward a fixed target settles on it.
a_now, hist = 10.0, []
for _ in range(40):
    a_now = sl._step(a_now, 13.0)
    hist.append(a_now)
check("repeated cycles converge on the validated target and stop there",
      hist[-1] == 13.0 and max(hist) <= 13.0 and all(b_ >= a_ for a_, b_ in zip(hist, hist[1:])), hist[-3:])
back, hist = 13.0, []
for _ in range(40):
    back = sl._step(back, 10.0)
    hist.append(back)
check("…and ease back to the baseline when the evidence is withdrawn", hist[-1] == 10.0 and min(hist) >= 10.0)

# ── 8. The whole cycle ───────────────────────────────────────────────────────
print("[8] integration")
live = (led(6, 1, **thesis_kw) + holds(14, 2, -12.0, WEAK_NEWS) + holds(14, 2, 0.5, FINE, tag="G")
        + [dict(r, ticker="RK" + r["ticker"]) for r in rank_rows(10, tuple(reversed(RET_UP)), start=datetime(2026, 6, 1))])
rng = random.Random(2)
rp_rows = replay(138, 8, lambda w, k: -6.0 + rng.gauss(0, 6))
# A flat index, so a result net of the index is the result itself.
_d, _flat = datetime(2025, 9, 1), []
while _d < datetime(2026, 9, 1):
    if _d.weekday() < 5:
        _flat.append((_d.strftime("%Y-%m-%d"), 500.0))
    _d += timedelta(days=1)
BENCH = sl.Bench(_flat, TDY)
check("fixture: the index series is usable", BENCH.ok() and BENCH.ret("2026-03-02", 30) == 0.0)
new, changes, report = sl.run_learners(S(sl.PRIOR), live, [], [], [], bench=BENCH, today=TDY, replay_rows=rp_rows)
check("one cycle: replay prior + six live calls make the input lesson",
      [g["component"] for g in new["lead_guards"]] == ["technical"] and report["replay_prior"]["evidence"]["leads"] == ["technical"],
      (new["lead_guards"], report["replay_prior"]["status"]))
check("…the hold lesson is adopted", "news<=45" in [g["id"] for g in new["hold_guards"]], new["hold_guards"])
check("…and ranking caution is on", new["rank_caution"] and new["rank_caution"]["ic"] < 0, report.get("ranking"))
check("every change is written to the change log in plain words",
      any("Hold calls with" in c_ for c_ in changes) and any("Ranking caution on" in c_ for c_ in changes)
      and any("New lesson: bullish calls led by" in c_ for c_ in changes), changes)
check("the report names every new learner", all(k in report for k in ("holds", "ranking", "replay_prior")))
new2, changes2, _ = sl.run_learners(new, live, [], [], [], bench=BENCH, today=TDY, replay_rows=rp_rows)
check("a second cycle on the same record changes nothing",
      sl._canon(new2) == sl._canon(new) and not [c_ for c_ in changes2 if "lesson" in c_.lower() or "Ranking" in c_], changes2)
new3, changes3, rep3 = sl.run_learners(new, live, [], [], [], bench=BENCH, today=TDY, replay_rows=[])
check("if the replay store is missing for a cycle, a lesson already live is kept, not dropped",
      [g["component"] for g in new3["lead_guards"]] == ["technical"] and rep3["replay_prior"]["status"] == "insufficient",
      (new3["lead_guards"], changes3))
clean, ch_clean, _ = sl.run_learners(S(sl.PRIOR), [], [], [], [], bench=BENCH, today=TDY, replay_rows=rp_rows)
check("replay alone, with an empty live ledger, changes no parameter", sl.is_prior(clean), ch_clean)
check("the sanitized result is stable", sl._canon(S(new)) == sl._canon(new))
full = sc.build(live, [], [], [], None)
check("the backend scorecard carries the new diagnostics",
      all(k in full["analyze"] for k in ("mistake_types", "hold_misses", "ranking", "rough_paths"))
      and full["analyze"]["hold_misses"]["missed_warning"] == 28 and full["analyze"]["ranking"]["ic"] < 0)
check("the rules explain path grading, mistake types and the ranking test",
      all(k in sc.RULES for k in ("path", "mistake_types", "ranking")))
st = sl.state_report()
check("the state report lists the new learners", all(k in st["learners"] for k in ("holds", "ranking", "replay_prior")))
check("all new adjustments can only make a call more cautious", all(
    {"BUY": 4, "ACCUMULATE": 3, "HOLD": 2, "REDUCE": 1, "AVOID": 0}[make_decision(**kw_, timing=TIM, learned=new)["action"]]
    <= {"BUY": 4, "ACCUMULATE": 3, "HOLD": 2, "REDUCE": 1, "AVOID": 0}[make_decision(**kw_, timing=TIM)["action"]]
    for kw_ in (BUYKW, ACCKW, HOLDKW, inputs(-6, 30, -0.6), inputs(3, 58, 0.1), inputs(-2, 45, -0.2))))
check("…for an Accumulate entry too", make_decision(**ACCKW, timing=TIM_ACC, learned=new)["action"] in ("ACCUMULATE", "HOLD"))

print(f"\ntest_learning_upgrades: {P} passed, {F} failed")
sys.exit(1 if F else 0)
