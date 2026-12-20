"""STB ⇄ Analyze consistency: one verdict and one entry call per ticker.

Standalone (no pytest, no network). Run: python3 test_consistency.py
"""
import sys
import numpy as np

sys.path.insert(0, ".")
from analysis.stb_timing import (compute_timing, reconcile_with_verdict,
                                 VERDICT_GRADE_CAP, GRADE_ORDER)
from analysis.decision_engine import make_decision, apply_earnings_gate
from analysis.report import decide_with_timing, generate_signal
from analysis.technical import (calculate_rsi, calculate_macd, determine_trend,
                                calculate_volume_analysis, calculate_price_forecast,
                                calculate_support_resistance, calculate_vwap)
from analysis.stb_unify import unify_pick, unify_picks, record_state

P = F = 0


def check(name, cond, detail=""):
    global P, F
    if cond:
        P += 1
    else:
        F += 1
        print(f"FAIL  {name}  {detail}")


def rank(g):
    return GRADE_ORDER.index(g)


def series(seed, drift, vol=0.014, n=260, tail=None):
    rng = np.random.default_rng(seed)
    r = rng.normal(drift, vol, n)
    if tail:
        r[-len(tail):] = tail
    return list(100 * np.exp(np.cumsum(r)))


def record_for(closes, earnings_days=None, geo="LOW"):
    vols = [1_000_000.0] * len(closes)
    rsi = calculate_rsi(closes)
    macd = calculate_macd(closes)
    trend = determine_trend(closes)
    va = calculate_volume_analysis(vols)
    fc = calculate_price_forecast(closes, trend)
    sig = generate_signal(closes, rsi, macd, trend, va, news_sentiment={"stock_sentiment": 0})
    info = {"current_price": closes[-1], "sector": "Technology", "pe_ratio": 22,
            "fifty_two_week_high": max(closes), "fifty_two_week_low": min(closes)}
    t = compute_timing(np.asarray(closes, dtype=float), expected_price=closes[-1])
    d, tv = decide_with_timing(info=info, signal=sig, forecast=fc,
                               news_sentiment={"stock_sentiment": 0},
                               geo={"risk_level": geo}, tariff={},
                               earnings_days=earnings_days, price_check={"status": "VERIFIED"},
                               events=None, timing=t)
    return {"decision": d, "timing": tv, "forecast": fc,
            "latest": {"price": closes[-1]}, "info": info, "_raw_timing": t}


# 1. Invariant across many market paths: entry call <= verdict cap, <= engine grade
seen_actions, seen_grades = set(), set()
paths = []
for seed in range(60):
    for drift in (-0.004, -0.0015, 0.0, 0.0012, 0.003):
        paths.append(series(seed, drift))
    paths.append(series(seed, 0.002, tail=[-0.02] * 6))          # pullback in uptrend
    paths.append(series(seed, -0.002, tail=[0.015] * 4))         # bounce in downtrend
for c in paths:
    rec = record_for(c)
    d, t = rec["decision"], rec["timing"]
    check("decision produced", isinstance(d, dict) and d.get("ok"), d)
    seen_actions.add(d["action"])
    if isinstance(t, dict) and t.get("ok"):
        seen_grades.add(t["grade"])
        cap = VERDICT_GRADE_CAP[d["action"]]
        check("entry call within verdict cap", rank(t["grade"]) <= rank(cap), (d["action"], t["grade"]))
        check("entry call never above engine grade", rank(t["grade"]) <= rank(t["engine_grade"]))
        if d["action"] == "BUY":
            check("BUY requires a BUY_NOW timing read", rec["_raw_timing"]["grade"] == "BUY_NOW", t)
        if t["grade"] in ("BUY_NOW", "ACCUMULATE"):
            check("a buyable entry call implies a bullish verdict", d["action"] in ("BUY", "ACCUMULATE"))
        # forecast headwind: no bullish verdict against the projection
        p30 = next((f["prob_up"] for f in rec["forecast"]["forecasts"] if f["days"] == 30), None)
        if d["action"] in ("BUY", "ACCUMULATE") and p30 is not None:
            check("no bullish verdict with a negative 30-day projection", p30 >= 50, p30)
    # STB pick built from the SAME closes must show the same call
    pick = {"ticker": "TST", "entry_price": c[-1], "timing": rec["_raw_timing"], "reasons":
            ["Entry timing clean — trend, extension and momentum align", "ROE 30%"]}
    u = unify_pick(pick, rec)
    check("STB entry call == Analyze entry call",
          (u["timing"] or {}).get("grade") == (t or {}).get("grade"), (u["timing"], t))
    check("STB verdict == Analyze verdict", u["system_verdict"]["action"] == d["action"])
    check("no stale 'Entry timing' reason survives",
          not any(str(r).startswith("Entry timing") for r in u["reasons"]), u["reasons"])
check("paths exercised several verdicts", len(seen_actions) >= 3, seen_actions)
check("paths exercised several grades", len(seen_grades) >= 3, seen_grades)

# 2. Pending / stale picks are never shown as a buy
c = series(3, 0.002)
rec = record_for(c)
raw = dict(rec["_raw_timing"]); raw["grade"] = "BUY_NOW"; raw["ok"] = True
pick = {"ticker": "TST", "entry_price": c[-1], "timing": raw, "reasons": []}
u = unify_pick(pick, None)
check("no record -> pending", u["verdict_state"] == "pending" and not u["system_verdict"]["ok"])
check("no record -> entry call capped at WAIT", u["timing"]["grade"] == "WAIT", u["timing"]["grade"])
check("no record -> size 0", u["timing"]["entry_plan"]["size_factor"] == 0.0)
moved = dict(pick, entry_price=c[-1] * 1.05)
check("price moved 5% -> stale", record_state(moved, rec) == "stale")
u = unify_pick(moved, rec)
check("stale -> capped at WAIT", u["timing"]["grade"] in ("WAIT", "AVOID"))
check("within 3% -> ready", record_state(dict(pick, entry_price=c[-1] * 1.02), rec) == "ready")
check("inputs not mutated", pick["timing"]["grade"] == "BUY_NOW" and pick["reasons"] == [])
check("garbage tolerated", unify_pick({"ticker": "X"}, {"decision": "x"})["verdict_state"] == "pending")
check("None pick tolerated", isinstance(unify_pick(None, None), dict))

# 3. Verdict gate keeps the floor
raw_np = dict(raw); raw_np["entry_plan"] = None


def mk(i, action, raw=raw_np):
    return ({"ticker": f"T{i}", "entry_price": 100.0, "timing": dict(raw), "reasons": []},
            {"decision": {"ok": True, "action": action, "score": 50}, "timing": dict(raw),
             "latest": {"price": 100.0}})
picks, recs = [], {}
for i in range(20):
    pk, rc = mk(i, "REDUCE" if i in (2, 5, 9, 11, 13, 17, 19) else "ACCUMULATE")
    picks.append(pk); recs[pk["ticker"]] = rc
out, meta = unify_picks(picks, recs)
check("gate stops at the floor of 15", len(out) == 15, len(out))
check("gate removes from the bottom", meta["gated"] == ["T19", "T17", "T13", "T11", "T9"], meta["gated"])
check("order preserved", [p["ticker"] for p in out][:3] == ["T0", "T1", "T2"])
for p in out:
    a = p["system_verdict"]["action"]
    check("gated list respects cap", rank(p["timing"]["grade"]) <= rank(VERDICT_GRADE_CAP[a]))

# 4. Decision rules
base = dict(info={"current_price": 100, "sector": "Technology"},
            signal={"direction": "Strong Buy", "confidence": 90, "composite_score": 8},
            forecast={"forecasts": [{"days": d, "prob_up": 70} for d in (7, 14, 30, 60, 90)]},
            news_sentiment={"stock_sentiment": 0.6, "market_sentiment": {"score": 0.5}},
            price_check={"status": "VERIFIED"})
d0 = make_decision(**base)
d1 = make_decision(**base, geo={"risk_level": "CRITICAL"}, timing={"ok": True, "grade": "BUY_NOW"})
check("geo CRITICAL cap is not undone by timing promotion", d1["action"] != "BUY", d1["action"])
d2 = make_decision(**base, timing={"ok": True, "grade": "WAIT"})
check("timing WAIT caps BUY", d2["action"] != "BUY", d2["action"])
d3 = make_decision(**base, timing={"ok": True, "grade": "AVOID"})
check("timing AVOID withholds entries", d3["action"] == "HOLD" and d3["vetoed"], d3["action"])
check("vetoed verdict does not say 'no edge'", "No edge" not in d3["instruction"])
check("veto reason listed first", "AVOID" in d3["risks"][0], d3["risks"][:1])
hw = dict(base, forecast={"forecasts": [{"days": 7, "prob_up": 60}, {"days": 30, "prob_up": 47}]})
d4 = make_decision(**hw, timing={"ok": True, "grade": "BUY_NOW"})
check("negative 30-day projection withholds entries", d4["action"] == "HOLD", d4["action"])
d5 = make_decision(**base, timing={"ok": True, "grade": "BUY_NOW"}, earnings_days=3)
check("earnings inside 7d withholds entries", d5["action"] == "HOLD" and d5["earnings_blackout"])
g = apply_earnings_gate(d0, 3)
if d0["action"] in ("BUY", "ACCUMULATE"):
    check("post-hoc earnings gate lowers to HOLD", g["action"] == "HOLD" and g["earnings_blackout"])
    check("post-hoc gate does not mutate", d0["action"] in ("BUY", "ACCUMULATE"))
check("post-hoc gate no-op outside window", apply_earnings_gate(d0, 30) is d0)
check("post-hoc gate no-op on unknown date", apply_earnings_gate(d0, None) is d0)
check("post-hoc gate tolerates garbage", apply_earnings_gate(None, 3) is None)
dv = make_decision(**dict(base, info={"current_price": 100, "sector": "Technology", "dividend_yield": 0.74}))
check("0.74% yield is not printed as 74%", not any("dividend" in x for x in dv["drivers"]), dv["drivers"])
dv = make_decision(**dict(base, info={"current_price": 100, "sector": "Technology", "dividend_yield": 3.1}))
check("3.1% yield is credited", any("3.1% dividend" in x for x in dv["drivers"]), dv["drivers"])
di = make_decision(**dict(base, info={"current_price": 100, "sector": "Technology", "pe_ratio": float("inf")}))
check("infinite P/E never printed", not any("inf" in str(x) for x in di["risks"] + di["drivers"]))

# 5. Technical fixes
up = series(5, 0.003); dn = series(6, -0.003)
for name, c in (("uptrend", up), ("downtrend", dn)):
    sr = calculate_support_resistance(c)
    check(f"support below price [{name}]", all(x < c[-1] for x in sr["support"]), sr)
    check(f"resistance above price [{name}]", all(x > c[-1] for x in sr["resistance"]), sr)
z = calculate_vwap([10.0] * 30, [9.0] * 30, [9.5] * 30, [0] * 30)
check("zero-volume VWAP does not raise", z["signal"] == "neutral" and z["vwap"] == 0)
va = calculate_volume_analysis([1e6] * 300 + [2.2e6])
check("volume baseline is the prior 20 sessions", abs(va["avg_volume_20d"] - 1e6) < 1 and va["unusual_volume"], va)
f1 = calculate_price_forecast(up, determine_trend(up))
r30 = next(x for x in f1["forecasts"] if x["days"] == 30)
r7 = next(x for x in f1["forecasts"] if x["days"] == 7)
def _w(x):
    return float(x["targets"]["bull"]["pct"]) - float(x["targets"]["bear"]["pct"])
check("forecast cone widens with horizon", _w(r30) > _w(r7))
check("30-day cone scales by trading sessions (about sqrt(30/7) wider)", 1.6 < _w(r30) / _w(r7) < 2.6, _w(r30) / _w(r7))

# 6. Reconcile is idempotent for every grade x verdict
for gname in GRADE_ORDER:
    t = dict(rec["_raw_timing"]); t["grade"] = gname; t["ok"] = True
    for dec in [None, {"ok": False}] + [{"ok": True, "action": a} for a in VERDICT_GRADE_CAP]:
        a = reconcile_with_verdict(t, dec)
        check("reconcile idempotent", reconcile_with_verdict(a, dec) == a)
        check("reconcile re-entrant", reconcile_with_verdict(a, {"ok": True, "action": "BUY"})
              == reconcile_with_verdict(t, {"ok": True, "action": "BUY"}))
        cap = VERDICT_GRADE_CAP.get((dec or {}).get("action"), "WAIT")
        check("grade within cap", rank(a["grade"]) <= rank(cap))

print("=" * 60)
print(f"RESULT: {P} passed, {F} failed")
print("=" * 60)
sys.exit(1 if F else 0)
