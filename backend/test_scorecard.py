"""Scorecard: the good/bad rubric, cause attribution, session breadth logging
and the /api/learning-scorecard endpoint.

No network: the index series, the daily summary and S3 are stubbed; the
database lives in a temp directory. Run: python3 test_scorecard.py
"""
import json
import os
import random
import sys
import tempfile
from datetime import datetime, timedelta

TMP = tempfile.mkdtemp(prefix="scorecard_")
os.environ["DB_PATH"] = os.path.join(TMP, "predictions.db")
os.environ["REPLAY_DB_PATH"] = os.path.join(TMP, "replay.db")
sys.path.insert(0, ".")
import predictions.db_persistence as dp
dp._get_s3 = lambda: None
import predictions.regime_playbook as _rpb
_rpb.auto_rebuild_if_empty = lambda *a, **k: None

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
        print(f"FAIL  {name}  {detail}")


def V(action, ex30=None, ex7=None, **kw):
    r = {"ticker": kw.pop("ticker", "AAA"), "date": kw.pop("date", "2026-10-05"), "action": action,
         "outcome_30": ex30, "ex_30": ex30, "outcome_7": ex7, "ex_7": ex7}
    r.update(kw)
    return r


# ── 1. Noise band ────────────────────────────────────────────────────────────
print("[1] band")
check("band widens with volatility", sc.band(30, 60) > sc.band(30, 28) > sc.band(30, 10))
check("band widens with the horizon", sc.band(30, 28) > sc.band(7, 28) > sc.band(1, 28))
check("band never drops under its floor", sc.band(30, 5) == 2.0 and sc.band(7, 5) == 1.0)
check("junk volatility falls back to the default",
      sc.band(30, None) == sc.band(30, "x") == sc.band(30, float("nan")) == sc.band(30, -4) == sc.band(30, 28))
check("junk horizon does not raise", isinstance(sc.band("x", 28), float))

# ── 2. Verdict rubric ────────────────────────────────────────────────────────
print("[2] verdicts")
b = sc.band(30, None)
g = sc.grade_verdict
check("bullish call that beat the index is GOOD", g(V("BUY", b + 0.1))["grade"] == "GOOD")
check("bullish call that lagged the index is BAD", g(V("ACCUMULATE", -b - 0.1))["grade"] == "BAD")
check("bullish call inside the band is NEUTRAL",
      g(V("BUY", b - 0.1))["grade"] == "NEUTRAL" and g(V("BUY", -b + 0.1))["grade"] == "NEUTRAL")
check("bearish call that lagged is GOOD", g(V("REDUCE", -b - 0.1))["grade"] == "GOOD")
check("bearish call on a stock that kept winning is BAD", g(V("AVOID", b + 0.1))["grade"] == "BAD")
check("HOLD inside twice the band is GOOD",
      g(V("HOLD", 2 * b - 0.1))["grade"] == "GOOD" and g(V("HOLD", -2 * b + 0.1))["grade"] == "GOOD")
check("HOLD that missed a run is a BAD missed gain",
      g(V("HOLD", 2 * b + 0.1)) ["kind"] == "missed gain" and g(V("HOLD", 2 * b + 0.1))["grade"] == "BAD")
check("HOLD that missed a fall is a BAD missed warning", g(V("HOLD", -2 * b - 0.1))["kind"] == "missed warning")
check("unscored verdict is PENDING", g(V("BUY"))["grade"] == "PENDING")
check("7-day result is an early read, not final",
      g(V("BUY", None, 5.0))["grade"] == "GOOD" and g(V("BUY", None, 5.0))["final"] is False)
check("30-day result wins over the 7-day one",
      g(V("BUY", -9.0, 9.0))["grade"] == "BAD" and g(V("BUY", -9.0, 9.0))["final"] is True)
check("volatile stock needs a bigger move", g(V("BUY", 4.0, vol=80))["grade"] == "NEUTRAL"
      and g(V("BUY", 4.0, vol=20))["grade"] == "GOOD")
check("raw return stands in when no index figure exists",
      g({"ticker": "A", "date": "2026-10-05", "action": "BUY", "outcome_30": 9.0})["grade"] == "GOOD")
for junk in (None, {}, {"action": None}, {"action": "??", "outcome_30": 5}, {"action": "BUY", "outcome_30": "x"},
             {"action": "BUY", "outcome_30": float("nan")}, [], "x", 7):
    try:
        r = g(junk) if isinstance(junk, dict) else g(junk if isinstance(junk, dict) else {"action": junk})
        ok = r["grade"] == "PENDING"
    except Exception as e:
        ok = False
    check(f"junk verdict {junk!r} is PENDING, never an error", ok)

# ── 3. Picks ─────────────────────────────────────────────────────────────────
print("[3] picks")
gp = sc.grade_pick
check("target reached is GOOD", gp({"entry_call": "BUY_NOW", "exit_result": "target", "exit_return": 22.0})["grade"] == "GOOD")
check("stop hit is BAD", gp({"entry_call": "ACCUMULATE", "exit_result": "stop", "exit_return": -14.0})["grade"] == "BAD")
check("stop beats a positive 30-day figure",
      gp({"entry_call": "BUY_NOW", "exit_result": "stop", "exit_return": -14.0, "outcome_30": 9, "ex_30": 9})["grade"] == "BAD")
check("open trade graded at 30 days", gp({"entry_call": "BUY_NOW", "outcome_30": 8, "ex_30": 8})["grade"] == "GOOD")
check("time exit graded on its 30/60-day result",
      gp({"entry_call": "BUY_NOW", "exit_result": "time", "outcome_60": -9, "ex_60": -9})["grade"] == "BAD")
check("WAIT is GOOD when nothing ran away", gp({"entry_call": "WAIT", "outcome_30": 3, "ex_30": 3})["grade"] == "GOOD")
check("WAIT is BAD when the stock ran without us",
      gp({"entry_call": "WAIT", "outcome_30": 15, "ex_30": 15})["kind"] == "ran without us")
check("a stop on a WAIT pick is not booked as a loss (nothing was bought)",
      gp({"entry_call": "WAIT", "exit_result": "stop", "outcome_30": -15, "ex_30": -15})["grade"] == "GOOD")
check("unscored pick is PENDING", gp({"entry_call": "BUY_NOW"})["grade"] == "PENDING")
check("7-day pick result is early", gp({"entry_call": "BUY_NOW", "outcome_7": 6, "ex_7": 6})["final"] is False)

# ── 4. News and tape ─────────────────────────────────────────────────────────
print("[4] news")
gn, gt = sc.grade_news, sc.grade_tape
check("weak tone is not a call", gn({"stock_sentiment": 0.1, "headlines": 5, "outcome_3": 9, "ex_3": 9})["grade"] == "NO_CALL")
check("tone without headlines is not a call",
      gn({"stock_sentiment": 0.9, "headlines": 0, "outcome_3": 9, "ex_3": 9})["grade"] == "NO_CALL")
check("positive news, stock rose: GOOD", gn({"stock_sentiment": 0.6, "headlines": 3, "outcome_3": 3, "ex_3": 3})["grade"] == "GOOD")
check("positive news, stock fell: BAD", gn({"stock_sentiment": 0.6, "headlines": 3, "outcome_3": -3, "ex_3": -3})["grade"] == "BAD")
check("negative news, stock fell: GOOD", gn({"stock_sentiment": -0.6, "headlines": 3, "outcome_3": -3, "ex_3": -3})["grade"] == "GOOD")
check("clear news not yet scored: PENDING", gn({"stock_sentiment": -0.6, "headlines": 3})["grade"] == "PENDING")
check("tape: weak read is not a call", gt({"market_score": 0.05, "outcome_3": 2})["grade"] == "NO_CALL")
check("tape: negative read, index fell: GOOD", gt({"market_score": -0.3, "outcome_3": -1.2})["grade"] == "GOOD")
check("tape: negative read, index rose: BAD", gt({"market_score": -0.3, "outcome_3": 1.2})["grade"] == "BAD")
check("tape: small index move is NEUTRAL", gt({"market_score": -0.3, "outcome_3": 0.2})["grade"] == "NEUTRAL")
check("tape: a breadth-only row is not a call", gt({"adv_pct": 70.0, "outcome_3": 2})["grade"] == "NO_CALL")

# ── 5. Attribution ───────────────────────────────────────────────────────────
print("[5] attribution")
comps = {"technical": 85.0, "forecast": 55.0, "news": 45.0, "macro_geo": 50.0, "fundamental": 52.0}
row = V("BUY", -9.0, components=comps)
a = sc.attribute(row, g(row))
check("a bad bullish call blames the input that argued hardest for it", a and a["component"] == "technical", a)
row = V("BUY", 9.0, components=comps)
check("a good bullish call credits the same input", sc.attribute(row, g(row))["component"] == "technical")
row = V("REDUCE", 9.0, components={"technical": 20.0, "forecast": 48.0, "news": 10.0, "macro_geo": 50.0, "fundamental": 50.0})
check("a bad bearish call blames the most bearish weighted input", sc.attribute(row, g(row))["component"] == "technical")
row = V("HOLD", 12.0, components={"technical": 70.0, "forecast": 60.0, "news": 50.0, "macro_geo": 12.0, "fundamental": 55.0})
check("a missed gain blames the input that held the call back", sc.attribute(row, g(row))["component"] == "macro_geo")
row = V("HOLD", -12.0, components={"technical": 45.0, "forecast": 50.0, "news": 50.0, "macro_geo": 50.0, "fundamental": 90.0})
check("a missed warning blames the input that hid the risk", sc.attribute(row, g(row))["component"] == "fundamental")
row = V("BUY", -9.0, components={c: 50.0 for c in sc.COMPONENTS})
check("no input stands out → no blame invented", sc.attribute(row, g(row)) is None)
check("missing or junk components → None, no error",
      sc.attribute(V("BUY", -9.0), g(V("BUY", -9.0))) is None
      and sc.attribute(V("BUY", -9.0, components="x"), g(V("BUY", -9.0))) is None
      and sc.attribute(V("BUY", -9.0, components={"technical": "x"}), g(V("BUY", -9.0))) is None)
check("scorecard weights match the engine's baseline weights",
      all(abs(sc._WEIGHT[c] - sl.PRIOR["weights"][c]) < 1e-9 for c in sc.COMPONENTS)
      and tuple(sc.COMPONENTS) == tuple(sl.COMPONENTS))

# ── 6. Tally ─────────────────────────────────────────────────────────────────
print("[6] tally")
rows = [V("BUY", 9.0, date="2026-10-05"), V("BUY", 9.0, date="2026-10-06"), V("BUY", 9.0, date="2026-10-07"),
        V("BUY", -9.0, date="2026-10-13"), V("BUY", 0.5, date="2026-10-14"), V("BUY"),
        V("BUY", None, 9.0, date="2026-10-20")]
graded = [(r, g(r)) for r in rows]
t = sc.tally(graded)
check("tally counts good, bad, neutral and pending separately",
      (t["good"], t["bad"], t["neutral"], t["pending"]) == (3, 1, 1, 2), t)
check("good rate is over decided calls only", t["good_rate"] == 75.0)
check("the same stock in the same week is one independent test", t["independent"] == 2, t)
check("the interval is wide when independent evidence is thin",
      t["range"] and t["range"][1] - t["range"][0] > 40, t["range"])
check("empty tally is all zeros with no rate",
      sc.tally([]) == {"graded": 0, "good": 0, "bad": 0, "neutral": 0, "pending": 0,
                       "good_rate": None, "independent": 0, "range": None})
check("wilson bounds stay inside 0-100", sc.wilson(10, 10)[1] <= 100.0 and sc.wilson(0, 10)[0] >= 0.0
      and sc.wilson(0, 0) == (None, None))

# ── 7. Session record ────────────────────────────────────────────────────────
print("[7] sessions")
series, d, px = [], datetime(2026, 6, 1), 100.0
rng = random.Random(3)
while len(series) < 140:
    if d.weekday() < 5:
        px *= 1 + rng.gauss(0.0004, 0.008)
        series.append((d.strftime("%Y-%m-%d"), px))
    d += timedelta(days=1)
bench = sl.Bench(series, today="2027-01-01")
mk = [{"ticker": "SPY", "date": dt, "adv_pct": (72.0 if i % 3 == 0 else 30.0 if i % 3 == 1 else 50.0)}
      for i, (dt, _) in enumerate(series[20:80])]
rec = sc.session_record(mk, bench)
check("every logged session is counted", rec["sessions"] == 60 and set(rec["buckets"]) == {
    "broad advance", "broad decline", "mixed"}, rec["buckets"].keys())
check("each bucket reports next-day and three-day base rates",
      all(rec["buckets"][k]["next_1d"]["scored"] == 20 and rec["buckets"][k]["next_3d"]["up_rate"] is not None
          for k in rec["buckets"]))
dt0 = series[20][0]
idx = 20
exp = (series[idx + 1][1] - series[idx][1]) / series[idx][1] * 100.0
check("the forward return starts at that session's close (its own move is excluded)",
      abs(bench.ret(dt0, 1) - exp) < 1e-9 or datetime.strptime(dt0, "%Y-%m-%d").weekday() == 4)
few = sc.session_record(mk[:6], bench)
check("under five sessions a bucket shows counts but no rate",
      all(v["next_1d"]["up_rate"] is None for v in few["buckets"].values()))
check("latest session is reported with its bucket", rec["latest"]["bucket"] in rec["buckets"] and rec["latest"]["date"] == mk[-1]["date"])
check("no breadth rows → empty, no error", sc.session_record([{"ticker": "SPY", "date": "2026-10-05"}], bench)["sessions"] == 0
      and sc.session_record(None, None)["sessions"] == 0 and sc.session_record("x", bench)["sessions"] == 0)
check("breadth buckets", sc.breadth_bucket(60) == "broad advance" and sc.breadth_bucket(40) == "broad decline"
      and sc.breadth_bucket(50) == "mixed" and sc.breadth_bucket(None) is None)

# ── 8. build ─────────────────────────────────────────────────────────────────
print("[8] build")
vr = [V("BUY", 9.0, ticker="GOODX", date="2026-10-05", components=comps, regime="NEUTRAL"),
      V("BUY", -9.0, ticker="BADX", date="2026-10-05", components=comps, regime="RISK_OFF"),
      V("BUY", -8.0, ticker="BADX", date="2026-10-13", components=comps, regime="RISK_OFF"),
      V("HOLD", 0.5, ticker="GOODX", date="2026-10-13"), V("REDUCE", -7.0, ticker="GOODX", date="2026-10-20")]
sr = [{"ticker": "GOODX", "date": "2026-10-05", "entry_call": "BUY_NOW", "exit_result": "target", "exit_return": 20.0},
      {"ticker": "BADX", "date": "2026-10-05", "entry_call": "BUY_NOW", "exit_result": "stop", "exit_return": -12.0}]
nr = [{"ticker": "GOODX", "date": "2026-10-05", "stock_sentiment": 0.7, "headlines": 4, "outcome_3": 3.0, "ex_3": 3.0}]
out = sc.build(vr, sr, nr, mk, bench)
check("build returns every page", all(k in out for k in ("analyze", "stb", "news", "daily", "rules")) and out["ok"])
an = out["analyze"]
check("analyze record", (an["record"]["good"], an["record"]["bad"]) == (3, 2), an["record"])
check("analyze splits by call and by regime",
      an["by_call"]["BUY"]["bad"] == 2 and an["by_regime"]["RISK_OFF"]["bad"] == 2 and an["by_regime"]["NEUTRAL"]["good"] == 1)
check("mistakes are listed with their cause",
      len(an["mistakes"]) == 2 and all(m["cause"] == "Technical read" for m in an["mistakes"]), an["mistakes"])
check("what misled and what worked are tallied",
      an["what_misled"][0] == {"input": "Technical read", "calls": 2} and any(w["input"] == "Technical read" for w in an["what_worked"]))
check("a name missed in two separate weeks is a repeat miss",
      an["repeat_misses"] == [{"ticker": "BADX", "bad": 2, "good": 0, "weeks": 2}], an["repeat_misses"])
check("stb record", (out["stb"]["record"]["good"], out["stb"]["record"]["bad"]) == (1, 1))
check("news record", out["news"]["stock"]["record"]["good"] == 1 and out["news"]["tape"]["record"]["graded"] == 0)
one = sc.build(vr, sr, nr, mk, bench, ticker="badx")
check("ticker filter narrows the stock sections and keeps the market one",
      one["ticker"] == "BADX" and one["analyze"]["record"]["bad"] == 2 and one["analyze"]["record"]["good"] == 0
      and one["stb"]["record"]["bad"] == 1 and one["daily"]["sessions"] == 60)
check("unknown ticker → empty record, no error", sc.build(vr, sr, nr, mk, bench, ticker="ZZZ")["analyze"]["record"]["graded"] == 0)
for junk in (None, [], "x", [None, 3, "a", {}], [{"action": "BUY"}], [{"ticker": 5, "date": None, "action": 7}]):
    try:
        o = sc.build(junk, junk, junk, junk, None)
        ok = o["ok"] and o["analyze"]["record"]["good"] == 0 and o["daily"]["sessions"] == 0
        json.dumps(o)
    except Exception as e:
        ok = False
    check(f"build survives junk input {str(junk)[:30]}", ok)
json.dumps(out)
check("build output is plain JSON", True)

# Randomised: grading is total, symmetric and never raises.
rng = random.Random(11)
bad = 0
for _ in range(4000):
    ex = rng.uniform(-40, 40)
    vol = rng.choice([None, 12, 28, 60, 150, "x"])
    for act, mirror in (("BUY", "REDUCE"), ("ACCUMULATE", "AVOID")):
        g1, g2 = g(V(act, ex, vol=vol)), g(V(mirror, -ex, vol=vol))
        if g1["grade"] != g2["grade"] or g1["grade"] not in ("GOOD", "BAD", "NEUTRAL"):
            bad += 1
    h1, h2 = g(V("HOLD", ex, vol=vol)), g(V("HOLD", -ex, vol=vol))
    if h1["grade"] != h2["grade"]:
        bad += 1
check("grading is symmetric between bullish and bearish calls (4,000 random cases)", bad == 0, bad)

# ── 9. Ledger: session breadth ───────────────────────────────────────────────
print("[9] session ledger")
OV = {"total_stocks": 100, "advancing": 70, "declining": 28, "avg_change_pct": 0.8, "mood": "Bullish"}
D, TD = "2026-12-16", "2026-12-17"      # a Wednesday; "today" is the Thursday


def mrow(day):
    return [r for r in vl.ledger_rows("market") if r["date"] == day]


check("a live session read is written", vl.record_session(OV, D, final=False, today=TD) is True
      and mrow(D)[0]["adv_pct"] == 70.0 and mrow(D)[0]["breadth_final"] == 0)
check("a later live read replaces it",
      vl.record_session(dict(OV, advancing=55, declining=40), D, final=False, today=TD) and mrow(D)[0]["adv_pct"] == 55.0)
check("the closing read replaces the live one and is final",
      vl.record_session(dict(OV, advancing=62, declining=30), D, final=True, today=TD)
      and mrow(D)[0]["adv_pct"] == 62.0 and mrow(D)[0]["breadth_final"] == 1)
check("a final read is never replaced",
      vl.record_session(dict(OV, advancing=10, declining=80), D, final=True, today=TD) is False
      and vl.record_session(dict(OV, advancing=10, declining=80), D, final=False, today=TD) is False
      and mrow(D)[0]["adv_pct"] == 62.0)
check("one row per session", len(mrow(D)) == 1)
NS = {"market_sentiment": {"score": -0.2}}
check("the market read fills the same row without touching the breadth",
      vl.record_market(NS, {"risk_level": "ELEVATED", "risk_score": 3}, {}, {}, date=D) is True
      and len(mrow(D)) == 1 and mrow(D)[0]["market_score"] == -0.2 and mrow(D)[0]["geo_level"] == "ELEVATED"
      and mrow(D)[0]["adv_pct"] == 62.0)
check("a second market read the same day changes nothing",
      vl.record_market({"market_sentiment": {"score": 0.9}}, {"risk_level": "LOW"}, {}, {}, date=D) is False
      and mrow(D)[0]["market_score"] == -0.2)
D2 = "2026-12-15"
check("market read first, breadth second: one row with both",
      vl.record_market(NS, {"risk_level": "LOW"}, {}, {}, date=D2) is True
      and vl.record_session(OV, D2, final=True, today=TD) is True
      and len(mrow(D2)) == 1 and mrow(D2)[0]["market_score"] == -0.2 and mrow(D2)[0]["adv_pct"] == 70.0)
n0 = len(vl.ledger_rows("market"))
refused = [
    ("weekend", OV, "2026-12-12"), ("future", OV, "2026-12-18"), ("stale", OV, "2026-12-01"),
    ("bad date", OV, "yesterday"), ("no date", OV, None),
    ("too few stocks", dict(OV, total_stocks=10, advancing=6, declining=4), "2026-12-14"),
    ("more movers than stocks", dict(OV, advancing=90, declining=40), "2026-12-14"),
    ("mostly unpriced", dict(OV, advancing=10, declining=10), "2026-12-14"),
    ("negative", dict(OV, advancing=-1), "2026-12-14"), ("missing field", {"total_stocks": 100}, "2026-12-14"),
    ("nan", dict(OV, advancing=float("nan")), "2026-12-14"), ("not a dict", "x", "2026-12-14"), ("none", None, "2026-12-14"),
]
for name, ov, day in refused:
    check(f"refused: {name}", vl.record_session(ov, day, final=True, today=TD) is False)
check("refused reads wrote nothing", len(vl.ledger_rows("market")) == n0)
check("learners accept breadth-only rows",
      isinstance(sl.learn_market([{"ticker": "SPY", "date": D, "adv_pct": 60.0, "outcome_3": 1.0, "outcome_7": 1.0}],
                                 "2026-12-20"), dict)
      and isinstance(sl.learn_news([], [{"ticker": "SPY", "date": D, "adv_pct": 60.0, "outcome_3": 1.0}], "2026-12-20"), dict))

# An older database without the breadth columns is migrated in place.
import sqlite3
old_db = os.path.join(TMP, "old.db")
c = sqlite3.connect(old_db)
c.execute("""CREATE TABLE market_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT NOT NULL,
    date TEXT NOT NULL, market_score REAL, geo_level TEXT, geo_score REAL, tariff_direction TEXT,
    event_adj REAL, event_classes TEXT, outcome_1 REAL, outcome_3 REAL, outcome_7 REAL, scored_at TEXT,
    UNIQUE(ticker, date))""")
c.execute("INSERT INTO market_ledger (ticker, date, market_score, geo_level) VALUES ('SPY', ?, 0.3, 'LOW')", (D,))
c.commit()
c.close()
_keep = os.environ["DB_PATH"]
os.environ["DB_PATH"] = old_db
check("old database: breadth lands on the existing row, the market read is kept",
      vl.record_session(OV, D, final=True, today=TD) is True and mrow(D)[0]["adv_pct"] == 70.0
      and mrow(D)[0]["market_score"] == 0.3 and mrow(D)[0]["geo_level"] == "LOW")
os.environ["DB_PATH"] = _keep

# ── 10. Server wiring ────────────────────────────────────────────────────────
print("[10] server")
import main
main.check_rate_limit = lambda *a, **k: None


class Req:
    class _C:
        host = "127.0.0.1"
    client = _C()


def body(resp):
    return json.loads(resp.body) if hasattr(resp, "body") else resp


_REAL_BENCH = main._learning_benchmark
main._learning_benchmark = lambda: series
SUMMARY = {"gainers": [], "losers": [], "trading_date": TD, "market_open": True,
           "market_overview": dict(OV, advancing=66, declining=30)}
main.get_daily_summary = lambda watchlist_tickers=None: SUMMARY
_real_rs = vl.record_session
WRITES = []
vl.record_session = lambda ov, td, final=False, today=None: (
    WRITES.append((td, final)), _real_rs(ov, td, final=final, today="2026-12-18"))[1]
r = main.daily_summary(Req())
check("opening Daily Summary logs the session and still returns the page",
      r is SUMMARY and WRITES == [(TD, False)] and mrow(TD)[0]["adv_pct"] == 66.0, WRITES)
main.daily_summary(Req())
main.daily_summary(Req(), watchlist="AAPL")
check("an unchanged read is not written again", len(WRITES) == 1, WRITES)
SUMMARY = dict(SUMMARY, market_open=False)
main.daily_summary(Req())
check("the closing read is written as final", WRITES[-1] == (TD, True) and mrow(TD)[0]["breadth_final"] == 1)
# "Closed" before the bell on the session's own date is not a closing read.
_n_w = len(WRITES)
PRE = dict(SUMMARY, trading_date="2026-12-18", market_overview=dict(OV, advancing=5, declining=90))
main._utc_clock = lambda: datetime(2026, 12, 18, 13, 0)          # 08:00 New York
check("a pre-market 'closed' read dated today is not stored", main._record_session_safe(PRE) is False
      and len(WRITES) == _n_w and not mrow("2026-12-18"))
main._utc_clock = lambda: datetime(2026, 12, 18, 20, 30)         # 15:30 New York, flag wrong
check("…nor before the close if the open flag is wrong", main._record_session_safe(PRE) is False and len(WRITES) == _n_w)
main._utc_clock = lambda: datetime(2026, 12, 17, 13, 0)
check("a read dated after today is not stored", main._record_session_safe(PRE) is False and len(WRITES) == _n_w)
main._utc_clock = lambda: datetime(2026, 12, 18, 21, 30)         # 16:30 New York
check("the same read after the close is stored as final", main._record_session_safe(PRE) is True
      and WRITES[-1] == ("2026-12-18", True) and mrow("2026-12-18")[0]["breadth_final"] == 1)
vl.record_session = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
main._session_log["key"] = None
check("a failing ledger never breaks the page", main.daily_summary(Req()) is SUMMARY)
vl.record_session = _real_rs
for junk in (None, {}, {"trading_date": TD}, {"market_overview": "x", "trading_date": TD}, "x", []):
    check(f"session logger ignores {str(junk)[:40]}", main._record_session_safe(junk) is False)

# Unattended log after the close
CALLS = []
main.get_daily_summary = lambda watchlist_tickers=None: (CALLS.append(1), SUMMARY)[1]
main._session_log.update(key=None, done_day=None)
main._utc_clock = lambda: datetime(2026, 12, 17, 15, 0)
main._session_autolog()
check("no unattended read during the session", CALLS == [])
main._utc_clock = lambda: datetime(2026, 12, 19, 21, 0)
main._session_autolog()
check("no unattended read on a weekend", CALLS == [])
main._utc_clock = lambda: datetime(2026, 12, 17, 21, 0)
main._session_autolog()
main._session_autolog()
main._session_autolog()
check("after the close: exactly one read for the day", len(CALLS) == 1, len(CALLS))
main._session_log.update(key=None, done_day=None)
SUMMARY = dict(SUMMARY, market_open=True)
main._session_autolog()
main._session_autolog()
check("while the market still reads open it keeps checking", len(CALLS) == 3, len(CALLS))
main.get_daily_summary = lambda watchlist_tickers=None: (_ for _ in ()).throw(RuntimeError("boom"))
check("a failing summary never escapes the unattended log", main._session_autolog() is False)

# Endpoint
for i, (act, o30) in enumerate((("BUY", 12.0), ("BUY", -12.0), ("HOLD", 0.0), ("REDUCE", -12.0))):
    vl.record_verdict("SCX", {"ok": True, "action": act, "stance": "X", "conviction": 50, "composite": 60.0,
                              "components": comps}, price=100.0, date=series[30 + i * 6][0])
conn = vl._conn()
for i, o30 in enumerate((12.0, -12.0, 0.0, -12.0)):
    conn.execute("UPDATE verdict_ledger SET outcome_30=?, outcome_7=? WHERE ticker='SCX' AND date=?",
                 (o30, o30 / 2, series[30 + i * 6][0]))
conn.commit()
conn.close()
main._scorecard_cache["at"] = 0.0
res = body(main.learning_scorecard(Req()))
check("endpoint returns the scorecard", res.get("ok") and res["analyze"]["record"]["graded"] >= 3
      and "rules" in res and "corrections" in res and res["benchmark"] is True, str(res)[:300])
check("endpoint grades net of the index", all(m["excess"] is not None for m in res["analyze"]["mistakes"]))
one = body(main.learning_scorecard(Req(), ticker="scx"))
check("endpoint narrows to one ticker", one["ticker"] == "SCX" and one["analyze"]["record"]["graded"] >= 3 and "memory" in one)
check("unknown ticker is an empty record", body(main.learning_scorecard(Req(), ticker="NOPE"))["analyze"]["record"]["graded"] == 0)
for badt in ("../etc", "A B", "DROP TABLE x", "x" * 11, "<script>"):
    try:
        main.learning_scorecard(Req(), ticker=badt)
        ok = False
    except Exception as e:
        ok = getattr(e, "status_code", None) == 400
    check(f"bad ticker {badt!r} is rejected", ok)
READS = []
_rl = sl._read_ledgers
sl._read_ledgers = lambda: (READS.append(1), _rl())[1]
main._scorecard_cache["at"] = 0.0
main.learning_scorecard(Req())
main.learning_scorecard(Req(), ticker="SCX")
main.learning_scorecard(Req())
check("three requests, one database read", len(READS) == 1, len(READS))
sl._read_ledgers = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
main._scorecard_cache.update(at=0.0, data=None)
res = main.learning_scorecard(Req())
check("a failing ledger read returns an error body, not an exception", isinstance(res, dict) and res.get("ok") is False)
sl._read_ledgers = _rl
main._learning_benchmark = lambda: []
main._scorecard_cache.update(at=0.0, data=None)
res = body(main.learning_scorecard(Req()))
check("no index series: still graded (on raw returns) and flagged",
      res.get("ok") and res["benchmark"] is False and res["analyze"]["record"]["graded"] >= 3)

# ── 10b. Index series: validated, never silently stale ───────────────────────
print("[10b] index series")
import pandas as pd
import analysis.quant_engine as qe
import analysis.market_data as md

main._learning_benchmark = _REAL_BENCH
NOW = datetime(2026, 12, 23, 4, 0)
main._utc_clock = lambda: NOW


def daily(n, end, px0=100.0):
    out, d_, px_ = [], end, px0
    while len(out) < n:
        if d_.weekday() < 5:
            out.append((d_.strftime("%Y-%m-%d"), px_))
            px_ += 0.1
        d_ -= timedelta(days=1)
    return list(reversed(out))


GOOD = daily(250, datetime(2026, 12, 22))
STALE = daily(250, datetime(2026, 11, 20))
check("clean drops junk rows, de-duplicates and sorts",
      main._bench_clean([("2026-12-02", 5), ("2026-12-01", "4"), ("bad", 3), ("2026-12-03", -1), ("2026-12-04", float("nan")),
                         None, ("2026-12-01", 6), (0, 1), ("2026-12-05",)])
      == [("2026-12-01", 6.0), ("2026-12-02", 5.0)])
check("usable: a year of closes reaching this week", main._bench_usable(GOOD) is True)
check("not usable: stopped updating a month ago", main._bench_usable(STALE) is False)
check("not usable: too short / empty / junk", not main._bench_usable(GOOD[-50:]) and not main._bench_usable([])
      and not main._bench_usable(None) and not main._bench_usable([("x", 1)] * 300))


def frame(series_, tz=False, ints=False):
    idx = list(range(len(series_))) if ints else pd.to_datetime([d_ for d_, _ in series_])
    if tz and not ints:
        idx = idx.tz_localize("US/Eastern")
    return pd.DataFrame({"Close": [c for _, c in series_]}, index=idx)


HIST = []
FETCH = []
md.get_historical_data = lambda t, period="1y", *a, **k: (FETCH.append(t), HIST)[1]
qe._PRICE_DATA_LASTGOOD.clear()
qe._PRICE_DATA_LASTGOOD["SPY"] = {"df": frame(GOOD), "ts": 0}
r = main._learning_benchmark()
check("a fresh resident series is used, with no request", r == GOOD and FETCH == []
      and main._bench_info["source"] == "resident" and main._bench_info["last"] == "2026-12-22")
qe._PRICE_DATA_LASTGOOD["SPY"] = {"df": frame(GOOD, tz=True), "ts": 0}
check("a timezone-aware resident index reads the same", main._learning_benchmark() == GOOD)
HIST = [{"date": d_, "close": c} for d_, c in GOOD]
for name, ent in (("stale", {"df": frame(STALE), "ts": 0}), ("integer-indexed", {"df": frame(GOOD, ints=True), "ts": 0}),
                  ("short", {"df": frame(GOOD[-30:]), "ts": 0}), ("no Close column", {"df": pd.DataFrame({"x": [1]}), "ts": 0}),
                  ("multi-column", {"df": pd.DataFrame({("Close", "SPY"): [1.0], ("Close", "QQQ"): [2.0]}), "ts": 0}),
                  ("not a frame", {"df": "junk"}), ("None", None)):
    qe._PRICE_DATA_LASTGOOD["SPY"] = ent
    FETCH.clear()
    r = main._learning_benchmark()
    check(f"resident series {name}: falls through to the history request", r == GOOD and FETCH == ["SPY"]
          and main._bench_info["source"] == "history", (len(r), FETCH, main._bench_info))
qe._PRICE_DATA_LASTGOOD.clear()
for name, h in (("empty", []), ("stale", [{"date": d_, "close": c} for d_, c in STALE]), ("junk", ["x", None, {"date": 1}]),
                ("None", None)):
    HIST = h
    check(f"history {name}: no series rather than a wrong one", main._learning_benchmark() == []
          and main._bench_info["source"] == "none")
md.get_historical_data = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
check("a failing history request never escapes", main._learning_benchmark() == [])

# The learning cycle: nothing is learned without the index, and it retries.
RUNS = []
_real_cycle = sl.run_cycle
sl.run_cycle = lambda benchmark_series=None, today=None: (RUNS.append(len(benchmark_series or [])), {"changed": False})[1]
main._learning_state.update(running=False, skipped=None, skips=0)
check("no index series: the cycle is skipped, not run blind", main._run_learning_cycle() is None and RUNS == []
      and main._learning_state["skipped"] == "index series unavailable" and main._learning_state["running"] is False)
SLEEPS = []
ATT = {"n": 0}


def flaky(t, period="1y", *a, **k):
    ATT["n"] += 1
    return [{"date": d_, "close": c} for d_, c in GOOD] if ATT["n"] >= 3 else []


md.get_historical_data = flaky
check("the cycle retries every ten minutes until the index arrives, then runs once",
      main._learning_cycle_with_retry(SLEEPS.append) is True and SLEEPS == [600.0, 600.0] and RUNS == [250]
      and main._learning_state["skipped"] is None, (SLEEPS, RUNS))
md.get_historical_data = lambda *a, **k: []
SLEEPS.clear()
RUNS.clear()
check("it gives up after six retries and leaves the settings alone",
      main._learning_cycle_with_retry(SLEEPS.append) is False and len(SLEEPS) == 6 and RUNS == [])
sl.run_cycle = _real_cycle

# The scorecard does not hold a missing index for ten minutes.
main._scorecard_cache.update(at=0.0, data=None)
res = body(main.learning_scorecard(Req()))
check("scorecard without the index says so and names the source",
      res["benchmark"] is False and res["benchmark_source"]["source"] == "none")
md.get_historical_data = lambda *a, **k: [{"date": d_, "close": c} for d_, c in GOOD]
import time as _tm
_real_time = _tm.time
_T0 = _real_time()
_tm.time = lambda: _T0 + 61
res = body(main.learning_scorecard(Req()))
_tm.time = _real_time
check("…and picks the index up a minute later, not ten",
      res["benchmark"] is True and res["benchmark_source"]["source"] == "history", res.get("benchmark_source"))
sh = body(main.system_health(Req()))
check("system-health reports the index series, skipped cycles and the session log",
      sh["learning"]["index_series"]["source"] == "history" and "cycle_skipped" in sh["learning"]
      and "session_log" in sh["learning"], sh.get("learning"))
main._utc_clock = lambda: datetime.utcnow()

# ── 11. The record drives adjustments ────────────────────────────────────────
print("[11] adjustments")
from analysis.decision_engine import make_decision, market_decision

TECH_LED = {"technical": 88.0, "forecast": 55.0, "news": 50.0, "macro_geo": 50.0, "fundamental": 52.0}
NEWS_LED = {"technical": 52.0, "forecast": 52.0, "news": 95.0, "macro_geo": 50.0, "fundamental": 50.0}


def led_rows(comps_, n_weeks, per_week, bad_from=0, bad_to=None, start=datetime(2026, 3, 2)):
    """Bullish verdicts, one stock per row, spread over n_weeks; weeks in
    [bad_from, bad_to) graded bad, the rest good."""
    out = []
    bad_to = n_weeks if bad_to is None else bad_to
    for w in range(n_weeks):
        for k in range(per_week):
            ex = -9.0 if bad_from <= w < bad_to else 9.0
            out.append(V("BUY", ex, ticker="T%d_%d" % (w, k), components=comps_,
                         date=(start + timedelta(days=7 * w + k)).strftime("%Y-%m-%d")))
    return out


TDY = "2026-09-01"
res = sl.learn_lead_guards(led_rows(TECH_LED, 14, 2), TDY, [])
check("an input that keeps leading bad bullish calls becomes a lesson",
      [g["component"] for g in res["proposal"]] == ["technical"] and res["status"] == "adopt", res)
check("the lesson carries its evidence", res["proposal"][0]["bad"] == 28 and res["proposal"][0]["good"] == 0
      and res["proposal"][0]["n"] >= 12)
check("an input with a good record is never a lesson",
      sl.learn_lead_guards(led_rows(TECH_LED, 14, 2, bad_from=99), TDY, [])["proposal"] == [])
check("a coin-flip record is not a lesson",
      sl.learn_lead_guards(led_rows(TECH_LED, 14, 2, bad_from=0, bad_to=7), TDY, [])["proposal"] == [])
check("fewer than twelve independent tests → no lesson",
      sl.learn_lead_guards(led_rows(TECH_LED, 5, 2), TDY, [])["proposal"] == [])
one_stock = [V("BUY", -9.0, ticker="SAME", components=TECH_LED,
               date=(datetime(2026, 3, 2) + timedelta(days=i)).strftime("%Y-%m-%d")) for i in range(40)]
r1 = sl.learn_lead_guards(one_stock, TDY, [])
check("forty bad calls on one stock over six weeks are six tests, not forty: no lesson",
      r1["proposal"] == [] and r1["evidence"]["technical"]["independent"] < 12, r1["evidence"])
check("a record that has recovered in its later half is not a lesson",
      sl.learn_lead_guards(led_rows(TECH_LED, 20, 2, bad_from=0, bad_to=9), TDY, [])["proposal"] == [])
mixed = led_rows(TECH_LED, 14, 2) + led_rows(NEWS_LED, 14, 2, bad_from=99, start=datetime(2026, 3, 3))
check("only the offending input is named",
      [g["component"] for g in sl.learn_lead_guards(mixed, TDY, [])["proposal"]] == ["technical"])
check("bearish and hold calls are not part of this lesson",
      sl.learn_lead_guards([dict(r, action="REDUCE") for r in led_rows(TECH_LED, 14, 2)], TDY, [])["status"] == "insufficient")
check("no rows / junk rows → insufficient, no error",
      sl.learn_lead_guards([], TDY, [])["status"] == "insufficient"
      and sl.learn_lead_guards([{"action": "BUY"}, {"action": None, "date": "x"}], TDY, [])["proposal"] == [])
# hysteresis: find a record whose upper bound sits between the two bars
found = None
for n_w in range(14, 40):
    for good_w in range(1, n_w // 2):
        rows_h = led_rows(TECH_LED, n_w, 1, bad_from=good_w)
        hi = sl.learn_lead_guards(rows_h, TDY, [])["evidence"]["technical"]["upper_good_rate"]
        if sl.LEAD_ADOPT <= hi < sl.LEAD_RETIRE:
            found = rows_h
            break
    if found:
        break
check("a borderline record exists for the hysteresis test", found is not None)
check("a borderline record does not start a lesson…", sl.learn_lead_guards(found, TDY, [])["proposal"] == [])
check("…but does keep a live one (no flip-flopping)",
      [g["component"] for g in sl.learn_lead_guards(found, TDY, [{"component": "technical"}])["proposal"]] == ["technical"])

# sanitize
S = sl.sanitize
check("baseline has no lessons and no caution", S(sl.PRIOR)["lead_guards"] == [] and S(sl.PRIOR)["breadth_caution"] is None
      and sl.is_prior(sl.PRIOR))
check("lesson list is validated", [g["component"] for g in S({"lead_guards": [
    {"component": "technical"}, {"component": "technical"}, {"component": "bogus"}, "x", None, {"component": "news", "n": "q"}]})
    ["lead_guards"]] == ["technical", "news"])
for junk in ("x", 5, {"a": 1}, [[1]], None):
    check(f"junk lessons {junk!r} → none", S({"lead_guards": junk})["lead_guards"] == [])
for junk in ("x", 5, [], {"bucket": "mixed"}, {"bucket": "bogus", "date": "2026-12-17", "avg": -1},
             {"bucket": "mixed", "date": "nope", "avg": -1}, {"bucket": "mixed", "date": "2026-12-17", "avg": 0.4},
             {"bucket": "mixed", "date": "2026-12-17", "avg": "x"}, {"bucket": "mixed", "date": 20261217, "avg": -1}):
    check(f"junk caution {str(junk)[:40]} → none", S({"breadth_caution": junk})["breadth_caution"] is None)
check("a valid caution survives, bounded",
      S({"breadth_caution": {"bucket": "broad decline", "date": "2026-12-17", "avg": -99, "n": 30}})["breadth_caution"]
      == {"bucket": "broad decline", "date": "2026-12-17", "avg": -20.0, "n": 30})

# engine


def inputs(tech, prob, stock, geo="LOW"):
    return dict(info={"current_price": 100, "sector": "Technology"}, signal={"direction": "x", "score": tech},
                forecast={"forecasts": [{"days": d_, "prob_up": prob} for d_ in (7, 14, 30, 60, 90)]},
                news_sentiment={"stock_sentiment": stock, "market_sentiment": {"score": stock / 2}},
                geo={"risk_level": geo}, price_check={"status": "VERIFIED"})


kw = inputs(6, 66, 0.6)
TIM = {"ok": True, "grade": "BUY_NOW"}
b0 = make_decision(**kw, timing=TIM)
lead = max(sc.COMPONENTS, key=lambda c: (b0["components"][c] - 50.0) * sc._WEIGHT[c])
other = [c for c in sc.COMPONENTS if c != lead][0]
check("fixture is a BUY at baseline", b0["action"] == "BUY", b0["action"])
d1 = make_decision(**kw, timing=TIM, learned=S({"lead_guards": [{"component": lead}]}))
check("a lesson on the leading input steps the call down one notch", d1["action"] == "ACCUMULATE", (lead, d1["action"]))
check("the reason is shown with the verdict", any("Lesson from the record" in r for r in d1["risks"])
      and ("lesson " + lead) in d1["learning"]["applied"], d1["risks"][:3])
d2 = make_decision(**kw, timing=TIM, learned=S({"lead_guards": [{"component": other}]}))
check("a lesson on another input leaves the call alone", d2["action"] == "BUY")
d3 = make_decision(**kw, timing=TIM, learned=S({"lead_guards": [{"component": c} for c in sc.COMPONENTS]}))
check("every input flagged: still one notch only", d3["action"] == "ACCUMULATE")
check("the engine's leading input is the one the scorecard would blame",
      sc.attribute({"action": "BUY", "components": b0["components"]}, {"kind": "lagged the index"})["component"] == lead)
ORDER = {"BUY": 4, "ACCUMULATE": 3, "HOLD": 2, "REDUCE": 1, "AVOID": 0}
rng = random.Random(5)
worse = moved_bear = 0
n_sweep = 0
for _ in range(3000):
    k_ = inputs(rng.uniform(-9, 9), rng.uniform(35, 85), rng.uniform(-1, 1), rng.choice(["LOW", "ELEVATED", "CRITICAL"]))
    tg = rng.choice([None, {"ok": True, "grade": rng.choice(["BUY_NOW", "ACCUMULATE", "WAIT", "AVOID"])}])
    L = S({"lead_guards": [{"component": c} for c in rng.sample(list(sc.COMPONENTS), rng.randint(0, 5))],
           "breadth_caution": {"bucket": "mixed", "date": "2026-12-17", "avg": -1.0}})
    a0 = make_decision(**k_, timing=tg)["action"]
    a1 = make_decision(**k_, timing=tg, learned=L)["action"]
    n_sweep += 1
    if ORDER[a1] > ORDER[a0]:
        worse += 1
    if ORDER[a0] <= 2 and a1 != a0:
        moved_bear += 1
check("lessons never make a verdict more bullish (3,000 random cases)", worse == 0, worse)
check("lessons never touch a Hold or bearish verdict", moved_bear == 0, moved_bear)

# session learner + market stance
sess = []
for i, (dt, _) in enumerate(series[10:120]):
    sess.append({"ticker": "SPY", "date": dt, "adv_pct": 30.0, "breadth_final": 1})
down = []
pxd = 100.0
dd = datetime(2026, 6, 1)
while len(down) < 140:
    if dd.weekday() < 5:
        pxd *= 0.996
        down.append((dd.strftime("%Y-%m-%d"), pxd))
    dd += timedelta(days=1)
bd = sl.Bench(down, today="2027-01-01")
last_day = sess[-1]["date"]
t_after = (datetime.strptime(last_day, "%Y-%m-%d") + timedelta(days=2)).strftime("%Y-%m-%d")
r = sl.learn_session(sess, bd, t_after)
check("breadth that has reliably preceded a weaker index raises a caution",
      r["proposal"] and r["proposal"]["bucket"] == "broad decline" and r["proposal"]["avg"] < 0
      and r["proposal"]["date"] == last_day, r)
flat = sl.Bench([(d_, 100.0 + (i % 2) * 0.01) for i, (d_, _) in enumerate(down)], today="2027-01-01")
check("no reliable weakness → no caution", sl.learn_session(sess, flat, t_after)["proposal"] is None)
check("fewer than twenty scored sessions → insufficient",
      sl.learn_session(sess[:12], bd, sess[11]["date"])["status"] == "insufficient")
check("a stale latest session raises nothing", sl.learn_session(sess, bd, "2027-03-01")["proposal"] is None)
check("live (not final) reads are ignored",
      sl.learn_session([dict(x, breadth_final=0) for x in sess], bd, t_after)["status"] == "insufficient")
check("no index series / junk → insufficient, no error",
      sl.learn_session(sess, None, t_after)["status"] == "insufficient"
      and sl.learn_session(None, bd, t_after)["status"] == "insufficient"
      and sl.learn_session([{"date": "x", "adv_pct": "q"}], bd, t_after)["status"] == "insufficient")

MS = {"score": 0.35, "label": "Bullish"}
m0 = market_decision(MS, {"risk_level": "LOW"}, {}, {})
fresh = datetime.utcnow().strftime("%Y-%m-%d")
m1 = market_decision(MS, {"risk_level": "LOW"}, {}, {}, learned=S(
    {"breadth_caution": {"bucket": "broad decline", "date": fresh, "avg": -0.8, "n": 25}}))
check("a fresh caution lowers the market score by five and says why",
      abs((m0["score"] - m1["score"]) - 5.0) < 1e-6 and any("Breadth caution" in n_ for n_ in m1["notes"]), (m0, m1))
m2 = market_decision(MS, {"risk_level": "LOW"}, {}, {}, learned=S(
    {"breadth_caution": {"bucket": "broad decline", "date": "2026-01-05", "avg": -0.8, "n": 25}}))
check("a stale caution is ignored", m2["score"] == m0["score"])
m3 = market_decision(MS, {"risk_level": "LOW"}, {}, {}, learned={"breadth_caution": {"bucket": 5, "date": None, "avg": "x"}})
check("an unsanitised junk caution is ignored", m3["score"] == m0["score"])

# full cycle: lessons flow through run_learners into the parameter set
new_p, changes, report = sl.run_learners(S(sl.PRIOR), led_rows(TECH_LED, 14, 2), [], [], sess, bench=bd, today=t_after)
check("run_learners adopts the lesson and logs it in plain words",
      [g["component"] for g in new_p["lead_guards"]] == ["technical"]
      and any("New lesson" in c for c in changes) and report["lessons"]["status"] == "adopt", changes)
check("run_learners adopts the breadth caution and logs it",
      new_p["breadth_caution"] and any("Market caution on" in c for c in changes), changes)
new_p2, changes2, _ = sl.run_learners(new_p, led_rows(TECH_LED, 14, 2, bad_from=99), [], [], [], bench=bd, today=t_after)
check("when the record recovers the lesson retires itself",
      new_p2["lead_guards"] == [] and any("Lesson retired" in c for c in changes2), changes2)
json.dumps(new_p)

print(f"\ntest_scorecard: {P} passed, {F} failed")
sys.exit(1 if F else 0)
