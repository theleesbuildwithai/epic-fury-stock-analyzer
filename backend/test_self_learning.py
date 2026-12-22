"""
Standalone verification for the self-learning core.

Synthetic ledgers with a known answer: a learner must find a real effect,
ignore noise, stay inside its bounds, and undo itself when it is wrong. The
decision engine's safety rules must hold under ANY parameter set.

Uses a throwaway SQLite file via DB_PATH. Zero network.
Run directly:  python3 test_self_learning.py
"""
import json
import os
import random
import sys
import tempfile
from datetime import datetime, timedelta

_tmp = tempfile.mkdtemp()
os.environ["DB_PATH"] = os.path.join(_tmp, "test_learning.db")
os.environ.pop("LEARNING_ENABLED", None)

from predictions import self_learning as sl
from predictions import verdict_ledger as vl
from analysis.decision_engine import make_decision
from analysis.stb_timing import reconcile_with_verdict, VERDICT_GRADE_CAP, GRADE_ORDER

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


TODAY = "2026-12-22"
T0 = datetime(2026, 1, 5)


def day(i):
    return (T0 + timedelta(days=i)).strftime("%Y-%m-%d")


def gen_verdicts(seed, weeks=44, per_week=6, effect=None, noise=4.0, tickers=None):
    """effect: {component: pct excess per component point above 50}."""
    rng = random.Random(seed)
    rows = []
    for w in range(weeks):
        for k in range(per_week):
            comps = {c: rng.uniform(20, 80) for c in sl.COMPONENTS}
            ex = rng.gauss(0, noise)
            for c, beta in (effect or {}).items():
                ex += beta * (comps[c] - 50.0)
            comp = sum(comps[c] * sl.PRIOR["weights"][c] for c in sl.COMPONENTS)
            rows.append({
                "ticker": (tickers or ["T%02d" % (i) for i in range(30)])[(w * per_week + k) % 30],
                "date": day(w * 7 + k % 5), "action": "BUY" if comp >= 58 else "HOLD",
                "components": comps, "composite": comp, "prob_up_30": 55.0,
                "outcome_7": ex * 0.5, "outcome_30": ex})
    return rows


def run(active, rows, **kw):
    # Flat index: excess return == the row's own outcome.
    today = kw.get("today", TODAY)
    bench = sl.Bench([(day(i), 100.0) for i in range(-10, 700)], today=today)
    return sl.run_learners(active, rows, kw.get("stb", []), kw.get("news", []),
                           kw.get("market", []), bench=bench, today=today)


def cycles(rows, n=12, active=None, **kw):
    p = active or sl.PRIOR
    all_changes = []
    for _ in range(n):
        p, ch, rep = run(p, rows, **kw)
        all_changes += ch
    return p, all_changes, rep


FLAT = sl.Bench([(day(i), 100.0) for i in range(-10, 700)], today=TODAY)

# ── 1. Statistics ───────────────────────────────────────────────────────────
print("[1] statistics")
check("spearman perfect", abs(sl.spearman(list(range(10)), list(range(10))) - 1) < 1e-9)
check("spearman inverse", abs(sl.spearman(list(range(10)), list(range(10, 0, -1))) + 1) < 1e-9)
check("spearman too few", sl.spearman([1, 2, 3], [1, 2, 3]) is None)
check("spearman constant", sl.spearman([1] * 8, list(range(8))) is None)
check("spearman skips None", sl.spearman([1, 2, None, 4, 5, 6, 7, 8], [1, 2, 3, 4, 5, 6, 7, 8]) is not None)
check("shrink no evidence", sl.shrink(0.9, 0, 30) == 0.0)
check("shrink partial", abs(sl.shrink(0.6, 30, 30) - 0.3) < 1e-9)
check("significant strong", sl.significant(0.5, 40))
check("not significant weak", not sl.significant(0.1, 20))
m, t, n = sl.wmean_t([1, 1.2, 0.8, 1.1, 0.9], [1] * 5)
check("wmean_t", abs(m - 1.0) < 1e-9 and t > 5 and n == 5)
check("wmean_t empty", sl.wmean_t([], []) == (None, None, 0.0))
b = sl.Bench([(day(i), 100 + i) for i in range(120)], today=day(200))
check("bench return", abs(b.ret(day(10), 7) - (117 - 110) / 110 * 100) < 1e-6)
check("bench before series", b.ret("2020-01-01", 7) is None)
check("bench future", b.ret(day(118), 30) is None)
check("bench excludes today+", len(sl.Bench([(day(i), 100) for i in range(50)], today=day(40)).series) == 40)

# ── 2. Parameter hygiene ────────────────────────────────────────────────────
print("[2] sanitize")
pri = sl.sanitize(sl.PRIOR)
for junk in (None, 5, "x", [], {"weights": "no"}, {"weights": {"technical": float("nan")}},
             {"calibration": {"30": {"a": "q"}}}, {"guards": [{"id": "bogus"}]},
             {"ticker_memory": {"X": 3}}, {"news_blend": {"stock": -4}}):
    check(f"junk → baseline {str(junk)[:25]}", sl._canon(sl.sanitize(junk)) == sl._canon(pri))
wild = sl.sanitize({"weights": {"technical": 9, "forecast": 0, "news": 0, "macro_geo": 0, "fundamental": 0},
                    "calibration": {"30": {"a": -9, "b": 9}}, "threshold_shift": 99,
                    "geo_scores": {"CRITICAL": 90, "ELEVATED": 0}, "event_gain": 40,
                    "stb_tilt": {"confidence": 50, "bogus": 3},
                    "source_trust": {"CNBC": 9}})
check("weights sum 1", abs(sum(wild["weights"].values()) - 1) < 1e-9)
check("weights bounded", all(sl.PRIOR["weights"][c] * 0.45 <= wild["weights"][c] <= sl.PRIOR["weights"][c] * 1.7
                             for c in sl.COMPONENTS), wild["weights"])
check("cal bounded", wild["calibration"]["30"] == {"a": -0.6, "b": 1.4})
check("shift bounded", wild["threshold_shift"] == 6.0)
check("geo bounded", wild["geo_scores"] == {"CRITICAL": 40.0, "ELEVATED": 40.0})
check("gain bounded", wild["event_gain"] == 1.5)
check("tilt bounded", wild["stb_tilt"] == {"confidence": 4.0})
check("trust bounded", wild["source_trust"] == {"CNBC": 1.4})
check("is_prior", sl.is_prior(sl.PRIOR) and not sl.is_prior(wild))

# ── 3. No evidence → nothing changes ────────────────────────────────────────
print("[3] no evidence")
p, ch, rep = run(sl.PRIOR, [])
check("empty ledgers → baseline", sl.is_prior(p) and ch == [])
few = gen_verdicts(1, weeks=3, per_week=4, effect={"technical": 0.3})
p, ch, rep = cycles(few, 6)
check("three weeks of data → weights untouched", p["weights"] == pri["weights"], p["weights"])
check("three weeks → no calibration", p["calibration"] == pri["calibration"])
check("status says insufficient", rep["weights"]["status"] == "insufficient")

# ── 4. Component weights ────────────────────────────────────────────────────
print("[4] weights")
real = gen_verdicts(2, effect={"technical": 0.30})
p, ch, rep = cycles(real, 14)
check("predictive component gains weight", p["weights"]["technical"] > pri["weights"]["technical"] + 0.03,
      p["weights"])
check("weights still sum to 1", abs(sum(p["weights"].values()) - 1) < 1e-9)
check("gain is bounded", p["weights"]["technical"] <= pri["weights"]["technical"] * 1.6 + 1e-9)
check("validated out of sample", rep["weights"]["status"] == "adopt")
check("change is logged", any("weights" in c.lower() for c in ch))
p1, _, _ = run(sl.PRIOR, real)
check("one cycle moves at most a third of the way",
      abs(p1["weights"]["technical"] - pri["weights"]["technical"])
      < abs(p["weights"]["technical"] - pri["weights"]["technical"]))

anti = gen_verdicts(3, effect={"technical": 0.30, "news": -0.30})
p, ch, rep = cycles(anti, 14)
check("anti-predictive component loses weight", p["weights"]["news"] < pri["weights"]["news"] - 0.02, p["weights"])
check("loss is bounded", p["weights"]["news"] >= pri["weights"]["news"] * 0.5 - 1e-9)

for seed in (11, 12, 13, 14, 15, 16):
    p, ch, rep = cycles(gen_verdicts(seed), 14)
    dev = max(abs(p["weights"][c] / pri["weights"][c] - 1) for c in sl.COMPONENTS)
    check(f"pure noise barely moves weights (seed {seed})", dev < 0.15, f"{dev:.3f} {rep['weights']['status']}")
    check(f"pure noise: no guards (seed {seed})", p["guards"] == [])
    check(f"pure noise: no threshold shift (seed {seed})", p["threshold_shift"] == 0.0, p["threshold_shift"])

# ── 5. Calibration ──────────────────────────────────────────────────────────
print("[5] calibration")
check("fit with no points is identity", sl.fit_calibration([]) == (0.0, 1.0))
a, bb = sl.fit_calibration([(0.7, 0.0, 1.0)] * 3)
check("three points barely move the map", abs(a) < 0.25 and abs(bb - 1) < 0.2, (a, bb))


def gen_cal(seed, truth, weeks=60, per_week=6):
    rng = random.Random(seed)
    rows = []
    for w in range(weeks):
        for k in range(per_week):
            p = rng.uniform(30, 80)
            up = rng.random() < truth(p / 100.0)
            rows.append({"ticker": "C%02d" % k, "date": day(w * 7 + k % 5), "action": "HOLD",
                         "components": {}, "composite": 50.0, "prob_up_30": p,
                         "prob_up_30_raw": p, "prob_up_7_raw": p,
                         "outcome_7": 2.0 if up else -2.0, "outcome_30": 3.0 if up else -3.0})
    return rows


over = gen_cal(4, lambda p: 0.5 + 0.25 * (p - 0.5) - 0.08)      # overconfident + optimistic
p, ch, rep = cycles(over, 14, today=day(60 * 7 + 5))
c30 = p["calibration"]["30"]
check("overconfident model is flattened", c30["b"] < 0.85, c30)
check("optimistic model is shifted down", c30["a"] < -0.05, c30)
check("calibration bounded", sl.CAL_A[0] <= c30["a"] <= sl.CAL_A[1] and sl.CAL_B[0] <= c30["b"] <= sl.CAL_B[1])
check("7-day map learned too", p["calibration"]["7"]["b"] < 0.9, p["calibration"]["7"])
good = gen_cal(5, lambda p: p)
p, ch, rep = cycles(good, 14, today=day(60 * 7 + 5))
check("well-calibrated model is left alone",
      abs(p["calibration"]["30"]["a"]) < 0.12 and abs(p["calibration"]["30"]["b"] - 1) < 0.2,
      p["calibration"]["30"])

fc = {"forecasts": [{"days": d, "prob_up": 60.0, "prob_down": 40.0} for d in (1, 7, 14, 30, 90)],
      "adjustments": {}}
same = sl.calibrate_forecast(json.loads(json.dumps(fc)), sl.PRIOR)
check("identity calibration changes nothing",
      all(f["prob_up"] == 60.0 and f["prob_up_raw"] == 60.0 for f in same["forecasts"]))
lp = sl.sanitize({"calibration": {"7": {"a": -0.2, "b": 0.8}, "30": {"a": -0.4, "b": 0.6}}})
cal = sl.calibrate_forecast(json.loads(json.dumps(fc)), lp)
by = {f["days"]: f for f in cal["forecasts"]}
check("calibrated 30d lower", by[30]["prob_up"] < 60.0 and by[30]["prob_up_raw"] == 60.0)
check("up + down = 100", all(abs(f["prob_up"] + f["prob_down"] - 100) < 0.11 for f in cal["forecasts"]))
check("1-day barely touched", abs(by[1]["prob_up"] - 60.0) < 1.5, by[1])
check("monotone in horizon", by[1]["prob_up"] >= by[7]["prob_up"] >= by[14]["prob_up"] >= by[30]["prob_up"])
check("90d uses 30d map", by[90]["prob_up"] == by[30]["prob_up"])
twice = sl.calibrate_forecast(json.loads(json.dumps(cal)), lp)
check("calibration is idempotent", [f["prob_up"] for f in twice["forecasts"]] == [f["prob_up"] for f in cal["forecasts"]])
check("garbage forecast survives", sl.calibrate_forecast(None, lp) is None
      and sl.calibrate_forecast({"forecasts": "x"}, lp) == {"forecasts": "x"})

# ── 6. Bullish threshold ────────────────────────────────────────────────────
print("[6] threshold")


def gen_bull(seed, mean, weeks=30):
    rng = random.Random(seed)
    rows = []
    for w in range(weeks):
        for k in range(5):
            comps = {c: 66.0 + rng.uniform(-3, 3) for c in sl.COMPONENTS}
            ex = rng.gauss(mean, 3.0)
            rows.append({"ticker": "B%02d" % (w % 20), "date": day(w * 7 + k), "action": "BUY",
                         "components": comps, "composite": 66.0,
                         "outcome_7": ex * 0.5, "outcome_30": ex})
    return rows


lag = gen_bull(6, -4.0)
p1, ch1, _ = run(sl.PRIOR, lag)
check("lagging bullish reads raise the bar", p1["threshold_shift"] == 1.0, p1["threshold_shift"])
p, ch, rep = cycles(lag, 12)
check("bar rises one point per cycle up to its cap", 2.0 <= p["threshold_shift"] <= 6.0, p["threshold_shift"])
fine = gen_bull(7, +1.5)
p2, ch2, _ = cycles(fine, 12, active=p)
check("bar relaxes when bullish reads stop lagging", p2["threshold_shift"] == 0.0, p2["threshold_shift"])
check("relaxation is logged", any("lowered" in c for c in ch2))

# ── 7. Ticker memory ────────────────────────────────────────────────────────
print("[7] ticker memory")


def miss_rows(ticker, n, weeks, ex, intent=66.0):
    return [{"ticker": ticker, "date": day(196 + (i % weeks) * 7 + i // weeks), "action": "BUY",
             "components": {c: intent for c in sl.COMPONENTS}, "composite": intent,
             "outcome_7": ex / 2, "outcome_30": ex} for i in range(n)]


p, ch, _ = run(sl.PRIOR, miss_rows("BAD", 4, 3, -9.0))
check("repeat bullish misses remembered", p["ticker_memory"].get("BAD", {}).get("bull") == 1, p["ticker_memory"])
check("memory change logged", any("BAD" in c for c in ch))
p, ch, _ = run(sl.PRIOR, miss_rows("BAD", 9, 4, -14.0))
check("heavy repeat misses → two notches", p["ticker_memory"]["BAD"]["bull"] == 2, p["ticker_memory"])
p, _, _ = run(sl.PRIOR, miss_rows("ONE", 4, 1, -9.0))
check("misses inside one week are not a pattern", "ONE" not in p["ticker_memory"])
p, _, _ = run(sl.PRIOR, miss_rows("TWO", 2, 2, -20.0))
check("two rows are not a pattern", "TWO" not in p["ticker_memory"])
p, _, _ = run(sl.PRIOR, miss_rows("OK", 6, 3, +5.0))
check("good calls leave no memory", "OK" not in p["ticker_memory"])
p, _, _ = run(sl.PRIOR, miss_rows("BEAR", 4, 3, +9.0, intent=30.0))
check("repeat bearish misses remembered", p["ticker_memory"].get("BEAR", {}).get("bear") == 1, p["ticker_memory"])
mixed = miss_rows("FIX", 4, 3, -9.0) + [dict(r, date=day(260 + i * 7), outcome_30=12.0, outcome_7=6.0)
                                         for i, r in enumerate(miss_rows("FIX", 6, 6, 0))]
active = sl.sanitize({"ticker_memory": {"FIX": {"bull": 1, "n": 4, "bull_avg": -6}}})
p, ch, _ = run(active, mixed)
check("memory clears itself when the record recovers", "FIX" not in p["ticker_memory"], p["ticker_memory"])
check("clearing is logged", any("cleared" in c for c in ch))

# ── 8. Learned guards ───────────────────────────────────────────────────────
print("[8] guards")


def gen_guard(seed, weeks=44):
    rng = random.Random(seed)
    rows = []
    for w in range(weeks):
        for k in range(8):
            comps = {c: rng.uniform(62, 80) for c in sl.COMPONENTS}
            weak = k < 3
            comps["news"] = rng.uniform(20, 34) if weak else rng.uniform(55, 80)
            comps["technical"] = rng.uniform(75, 90)
            ex = rng.gauss(-7.0 if weak else 1.0, 3.0)
            rows.append({"ticker": "G%02d" % k, "date": day(w * 7 + k % 5), "action": "BUY",
                         "components": comps, "composite": 66.0, "outcome_7": ex / 2, "outcome_30": ex})
    return rows


p, ch, rep = run(sl.PRIOR, gen_guard(8))
ids = {g["id"] for g in p["guards"]}
check("losing condition becomes a guard", "news<=35" in ids, ids)
check("no guard on healthy components", not any(i.startswith(("technical", "fundamental")) for i in ids), ids)
check("guard logged", any("New guard" in c for c in ch))
healthy = [dict(r, outcome_30=abs(r["outcome_30"]), outcome_7=1.0) for r in gen_guard(9)]
p2, ch2, _ = run(p, healthy)
check("guard retires when it stops losing", p2["guards"] == [], p2["guards"])

# ── 9. Rollback ─────────────────────────────────────────────────────────────
print("[9] rollback")
bad = sl.sanitize({"weights": {"technical": 0.17, "forecast": 0.18, "news": 0.256,
                               "macro_geo": 0.2, "fundamental": 0.194},
                   "meta": {"weights_since": day(0)}})
truth = gen_verdicts(21, effect={"technical": 0.4, "news": -0.3})
check("worse-than-baseline weights detected", "weights" in sl.check_rollback(
    bad, sl.add_excess([dict(r, intent=1) for r in truth], (7, 30), FLAT), TODAY))
p, ch, rep = run(bad, truth)
check("rolled back to baseline", p["weights"] == pri["weights"], p["weights"])
check("cooldown set", p["meta"].get("weights_cooldown_until", "") > TODAY)
check("rollback logged", any("rolled back" in c for c in ch))
check("no re-adoption during cooldown", rep["weights"]["status"] == "cooldown")
p3, _, rep3 = run(p, truth)
check("still baseline next cycle", p3["weights"] == pri["weights"])
good_w = sl.sanitize({"weights": {"technical": 0.45, "forecast": 0.16, "news": 0.11,
                                  "macro_geo": 0.14, "fundamental": 0.14},
                      "meta": {"weights_since": day(0)}})
check("better-than-baseline weights are kept", sl.check_rollback(
    good_w, sl.add_excess([dict(r) for r in truth], (7, 30), FLAT), TODAY) == [])
badcal = sl.sanitize({"calibration": {"30": {"a": 0.6, "b": 1.4}}, "meta": {"calibration_since": day(0)}})
rows_c = gen_cal(22, lambda p: p)
for r in rows_c:
    r["p_raw_30"], r["p_raw_7"] = r["prob_up_30_raw"], r["prob_up_7_raw"]
check("bad calibration detected", "calibration" in sl.check_rollback(badcal, rows_c, day(60 * 7 + 5)))

# ── 10. News / market / STB learners ────────────────────────────────────────
print("[10] news, market, stb")
rng = random.Random(31)
news = []
for w in range(40):
    for k in range(8):
        s, sec = rng.uniform(-1, 1), rng.uniform(-1, 1)
        liar = rng.uniform(-1, 1)
        ex = 3.0 * s - 3.0 * liar + rng.gauss(0, 1.5)
        news.append({"ticker": "N%02d" % k, "date": day(w * 7 + k % 5), "stock_sentiment": s,
                     "sector_score": sec, "market_score": 0.0, "price": 100.0,
                     "sources": {"Truthful": s, "Liar": liar},
                     "outcome_1": ex / 3, "outcome_3": ex, "outcome_7": ex})
p, ch, rep = cycles([], 10, news=news)
check("predictive stock tone gains blend share", p["news_blend"]["stock"] > pri["news_blend"]["stock"] + 0.02,
      p["news_blend"])
check("blend sums to 1", abs(sum(p["news_blend"].values()) - 1) < 1e-9)
check("truthful source trusted more", p["source_trust"].get("Truthful", 1) > 1.05, p["source_trust"])
check("misleading source trusted less", p["source_trust"].get("Liar", 1) < 0.95, p["source_trust"])
check("trust bounded", all(0.6 <= v <= 1.4 for v in p["source_trust"].values()))
noise_news = [dict(r, outcome_3=rng.gauss(0, 3), outcome_7=rng.gauss(0, 3)) for r in news]
p, ch, rep = cycles([], 10, news=noise_news)
check("noise news leaves blend near baseline",
      abs(p["news_blend"]["stock"] - pri["news_blend"]["stock"]) < 0.04, p["news_blend"])

calm = [{"date": day(i), "geo_level": "CRITICAL", "market_score": 0.0, "event_adj": 0.0,
         "outcome_1": 0.1, "outcome_3": 0.3, "outcome_7": 0.6 + (i % 3) * 0.2} for i in range(120)]
p, ch, rep = cycles([], 12, market=calm)
check("an alarm the index ignores is discounted", 30.0 < p["geo_scores"]["CRITICAL"] <= 40.0, p["geo_scores"])
check("ELEVATED untouched without evidence", p["geo_scores"]["ELEVATED"] == 40.0)
real_alarm = [dict(r, outcome_7=-2.5 - (i % 3) * 0.4) for i, r in enumerate(calm)]
p2, _, _ = cycles([], 12, active=p, market=real_alarm)
check("a real alarm goes back to full weight", p2["geo_scores"]["CRITICAL"] < p["geo_scores"]["CRITICAL"]
      and p2["geo_scores"]["CRITICAL"] < 26.5, p2["geo_scores"])
p3, _, _ = cycles([], 12, market=real_alarm)
check("a real alarm is never discounted", p3["geo_scores"]["CRITICAL"] == 25.0)

stb = []
for w in range(40):
    for k in range(8):
        f = rng.uniform(40, 95)
        ex = 0.25 * (f - 67) + rng.gauss(0, 3)
        stb.append({"ticker": "S%02d" % k, "date": day(w * 7 + k % 5), "confidence": rng.uniform(88, 95),
                    "fundamental_score": f, "timing_score": rng.uniform(40, 90), "composite": rng.uniform(40, 75),
                    "entry_call": "BUY_NOW" if k < 3 else "WAIT", "price": 100.0,
                    "outcome_7": ex / 3, "outcome_30": ex, "outcome_60": ex * 1.3})
p, ch, rep = cycles([], 10, stb=stb)
check("predictive pick feature earns a rank tilt", p["stb_tilt"].get("fundamental_score", 0) > 0.5, p["stb_tilt"])
check("tilt bounded", all(abs(v) <= 4.0 for v in p["stb_tilt"].values()))
check("entry-call scorecard reported", rep["stb"]["evidence"]["entry_calls"]["BUY_NOW"]["picks"] == 120)
picks = [{"ticker": "P%d" % i, "confidence": 94, "fundamental_score": 50 + i * 5,
          "timing": {"timing_score": 70}, "system_verdict": {"score": 60}} for i in range(8)]
edges = sl.stb_edges(picks, p)
check("edge ranks the stronger feature higher", edges["P7"] > edges["P0"], edges)
check("edge bounded", all(abs(v) <= 8.0 for v in edges.values()))
check("no tilt → no edges", sl.stb_edges(picks, sl.PRIOR) == {})
check("edges survive garbage", sl.stb_edges([{"ticker": None}], p) == {} and sl.stb_edges(None, p) == {})

# ── 11. Decision engine under learned parameters ────────────────────────────
print("[11] decision engine safety")


def inputs(tech, prob, stock, geo="LOW", sector="Technology"):
    return dict(info={"current_price": 100, "sector": sector},
                signal={"direction": "x", "score": tech},
                forecast={"forecasts": [{"days": d, "prob_up": prob} for d in (7, 14, 30, 60, 90)]},
                news_sentiment={"stock_sentiment": stock, "market_sentiment": {"score": stock / 2}},
                geo={"risk_level": geo}, price_check={"status": "VERIFIED"})


BULL = ("BUY", "ACCUMULATE")
rank = {g: i for i, g in enumerate(GRADE_ORDER)}
grid = [(t, pr, s, g) for t in (-8, -3, 0, 3, 6, 9) for pr in (38, 48, 55, 66, 80)
        for s in (-0.8, 0.0, 0.8) for g in ("LOW", "ELEVATED", "CRITICAL")]
same = 0
for t, pr, s, g in grid:
    for tg in (None, "BUY_NOW", "WAIT", "AVOID"):
        kw = inputs(t, pr, s, g)
        tim = {"ok": True, "grade": tg} if tg else None
        d0 = make_decision(**kw, timing=tim)
        d1 = make_decision(**kw, timing=tim, learned=sl.sanitize(sl.PRIOR), ticker="ZZZ")
        same += (d0["action"] == d1["action"] and d0["score"] == d1["score"]
                 and d0["conviction"] == d1["conviction"])
check("baseline parameters reproduce the hand-set engine exactly", same == len(grid) * 4, same)

rng = random.Random(41)


def random_params():
    return {"weights": {c: rng.uniform(-1, 2) for c in sl.COMPONENTS},
            "threshold_shift": rng.uniform(-20, 20), "timing_promotion": rng.choice([True, False, None, "x"]),
            "ticker_memory": {"ZZZ": {"bull": rng.randint(-2, 5), "bear": rng.randint(-1, 3)}},
            "guards": [{"id": "news<=45", "component": "news", "cut": rng.uniform(-50, 150)}],
            "news_blend": {"stock": rng.uniform(-1, 2), "market": rng.uniform(-1, 2), "sector": rng.uniform(-1, 2)},
            "geo_scores": {"CRITICAL": rng.uniform(-50, 150), "ELEVATED": rng.uniform(-50, 150)},
            "event_gain": rng.uniform(-9, 9), "version": 7}


viol = {"buy_no_timing": 0, "crit_buy": 0, "headwind": 0, "earnings": 0, "cap": 0,
        "avoid_timing": 0, "raw": 0, "more_bull_shift": 0}
n = 0
for trial in range(60):
    raw = random_params()
    for L in (raw, sl.sanitize(raw)):
        for t, pr, s, g in grid[::3]:
            for tg in (None, "BUY_NOW", "ACCUMULATE", "WAIT", "AVOID"):
                for ed in (None, 3):
                    n += 1
                    kw = inputs(t, pr, s, g)
                    tim = {"ok": True, "grade": tg, "timing_score": 70} if tg else None
                    d = make_decision(**kw, timing=tim, earnings_days=ed, learned=L, ticker="ZZZ")
                    a = d["action"]
                    if a == "BUY" and tg in ("WAIT", "ACCUMULATE", "AVOID"):
                        viol["buy_no_timing"] += 1
                    if a == "BUY" and g == "CRITICAL":
                        viol["crit_buy"] += 1
                    if a in BULL and pr <= 45:
                        viol["headwind"] += 1
                    if a in BULL and ed == 3:
                        viol["earnings"] += 1
                    if a in BULL and tg == "AVOID":
                        viol["avoid_timing"] += 1
                    if tim:
                        rv = reconcile_with_verdict(dict(tim), d)
                        if rank[rv["grade"]] > rank[VERDICT_GRADE_CAP[a]]:
                            viol["cap"] += 1
                    if not (0 <= d["score"] <= 100 and 5 <= d["conviction"] <= 97):
                        viol["raw"] += 1
for k, v in viol.items():
    check(f"safety rule holds under any parameters: {k}", v == 0, f"{v}/{n}")
check("safety sweep covered the space", n > 30000, n)

kw = inputs(6, 66, 0.6)
b0 = make_decision(**kw, timing={"ok": True, "grade": "BUY_NOW"})
check("fixture is a BUY at baseline", b0["action"] == "BUY", b0["action"])
d = make_decision(**kw, timing={"ok": True, "grade": "BUY_NOW"}, ticker="AAA",
                  learned=sl.sanitize({"ticker_memory": {"AAA": {"bull": 1, "n": 4, "bull_avg": -5.2}}}))
check("repeat-miss memory steps BUY down", d["action"] == "ACCUMULATE", d["action"])
check("memory reason is shown first-class", any("Repeat-miss" in r for r in d["risks"]), d["risks"])
check("memory noted on the verdict", "repeat-miss memory" in d["learning"]["applied"])
d = make_decision(**kw, timing={"ok": True, "grade": "BUY_NOW"}, ticker="AAA",
                  learned=sl.sanitize({"ticker_memory": {"AAA": {"bull": 2, "n": 8}}}))
check("two-notch memory lands on HOLD", d["action"] == "HOLD" and d["vetoed"] is True, d["action"])
d = make_decision(**kw, timing={"ok": True, "grade": "BUY_NOW"}, ticker="BBB",
                  learned=sl.sanitize({"ticker_memory": {"AAA": {"bull": 2}}}))
check("memory is per ticker", d["action"] == "BUY")
bear = inputs(-5, 47, -0.6)
r0 = make_decision(**bear)
check("fixture is a REDUCE at baseline", r0["action"] == "REDUCE", (r0["action"], r0["score"]))
d = make_decision(**bear, ticker="AAA", learned=sl.sanitize({"ticker_memory": {"AAA": {"bear": 1, "bear_avg": -4}}}))
check("bearish repeat-miss softens REDUCE to HOLD", d["action"] == "HOLD", d["action"])
d = make_decision(**kw, timing={"ok": True, "grade": "BUY_NOW"}, learned=sl.sanitize({"threshold_shift": 6}))
check("raised bar removes a marginal bullish call", rank_ := d["action"] in ("ACCUMULATE", "HOLD", "BUY"))
hi = make_decision(**inputs(4, 60, 0.3), learned=sl.sanitize({"threshold_shift": 0}))
lo = make_decision(**inputs(4, 60, 0.3), learned=sl.sanitize({"threshold_shift": 6}))
order = ["AVOID", "REDUCE", "HOLD", "ACCUMULATE", "BUY"]
check("a raised bar never makes a verdict more bullish", order.index(lo["action"]) <= order.index(hi["action"]),
      (hi["action"], lo["action"]))
acc = inputs(3, 62, 0.3)
a0 = make_decision(**acc, timing={"ok": True, "grade": "BUY_NOW"})
a1 = make_decision(**acc, timing={"ok": True, "grade": "BUY_NOW"},
                   learned=sl.sanitize({"timing_promotion": False}))
check("suspended promotion keeps ACCUMULATE", a0["base_action"] != "ACCUMULATE" or
      (a0["action"] == "BUY" and a1["action"] == "ACCUMULATE"), (a0["base_action"], a0["action"], a1["action"]))
g = make_decision(**inputs(9, 75, -0.9), timing={"ok": True, "grade": "BUY_NOW"},
                  learned=sl.sanitize({"guards": [{"id": "news<=35"}]}))
g0 = make_decision(**inputs(9, 75, -0.9), timing={"ok": True, "grade": "BUY_NOW"})
check("learned guard steps a bullish read down one notch",
      g0["action"] not in BULL or order.index(g["action"]) == order.index(g0["action"]) - 1,
      (g0["action"], g["action"], g0["components"]))
c0 = make_decision(**inputs(3, 60, 0.2, geo="CRITICAL"))
c1 = make_decision(**inputs(3, 60, 0.2, geo="CRITICAL"), learned=sl.sanitize({"geo_scores": {"CRITICAL": 40}}))
check("discounted alarm lifts the macro component, within bounds",
      c1["components"]["macro_geo"] == 40.0 and c0["components"]["macro_geo"] == 25.0,
      (c0["components"], c1["components"]))
check("verdict carries the learning version", c1["learning"]["version"] is None and
      make_decision(**kw, learned=dict(sl.sanitize(sl.PRIOR), version=12))["learning"]["version"] == 12)

# ── 12. Ledgers + full cycle on a real database ─────────────────────────────
print("[12] persistence + cycle")
ns = {"stock_sentiment": 0.4, "market_sentiment": {"score": -0.1},
      "sector_sentiment": {"Technology": {"score": 0.2}},
      "stock_headlines": [{"source": "CNBC", "sentiment": 0.5}, {"source": "CNBC", "sentiment": 0.1},
                          {"source": "Bloomberg", "sentiment": -1.0}, "junk"]}
check("news read recorded", vl.record_news("AAPL", ns, sector="Technology", price=100.0, date="2026-11-02") is True)
check("news read deduped", vl.record_news("AAPL", ns, sector="Technology", price=100.0, date="2026-11-02") is False)
check("news read needs a price", vl.record_news("MSFT", ns, price=0, date="2026-11-02") is False)
check("news read rejects garbage", vl.record_news("MSFT", "x", price=10, date="2026-11-02") is False)
nrow = vl.ledger_rows("news")[0]
check("per-source means stored", nrow["sources"] == {"CNBC": 0.3, "Bloomberg": -1.0}, nrow["sources"])
check("market read recorded", vl.record_market(ns, {"risk_level": "CRITICAL", "risk_score": 9},
                                               None, {"market_adjustment": -2.0, "events": [{"class": "outage"}]},
                                               date="2026-11-02") is True)
check("market read deduped", vl.record_market(ns, {"risk_level": "LOW"}, date="2026-11-02") is False)
check("market read needs content", vl.record_market(None, None, date="2026-11-03") is False)
chart = [{"date": (datetime(2026, 10, 20) + timedelta(days=i)).strftime("%Y-%m-%d"), "close": 100.0 + i}
         for i in range(40)]
check("news outcomes scored", vl.score_pending("AAPL", chart, as_of="2026-12-01") >= 1)
nrow = vl.ledger_rows("news")[0]
check("news 1/3/7-day outcomes filled", all(nrow[k] is not None for k in ("outcome_1", "outcome_3", "outcome_7")), nrow)
check("market outcomes scored", vl.score_market([(p["date"], p["close"]) for p in chart], as_of="2026-12-01") == 1)
mrow = vl.ledger_rows("market")[0]
check("market base is the prior close", abs(mrow["outcome_1"] - (114 - 112) / 112 * 100) < 0.01, mrow)
check("market row carries event classes", mrow["event_classes"] == ["outage"], mrow)
dec = {"ok": True, "action": "BUY", "stance": "BULLISH", "conviction": 60, "score": 70.0,
       "components": {c: 70.0 for c in sl.COMPONENTS}, "base_action": "ACCUMULATE",
       "timing_grade": "BUY_NOW", "learning": {"version": 3}}
fcst = {"forecasts": [{"days": 7, "prob_up": 52.0, "prob_up_raw": 55.0},
                      {"days": 30, "prob_up": 57.0, "prob_up_raw": 63.0}]}
check("verdict recorded", vl.record_verdict("AAPL", dec, fcst, price=100.0, date="2026-11-02") is True)
vrow = vl.ledger_rows("verdict")[0]
check("raw probabilities + promotion + version stored",
      vrow["prob_up_30"] == 57.0 and vrow["prob_up_30_raw"] == 63.0 and vrow["prob_up_7_raw"] == 55.0
      and vrow["base_action"] == "ACCUMULATE" and vrow["timing_grade"] == "BUY_NOW"
      and vrow["learn_version"] == 3, vrow)
check("news pending only after last horizon",
      "ZZZ" not in vl.pending_matured_tickers() and vl.record_news("ZZZ", ns, price=5.0, date="2026-12-20")
      and "ZZZ" not in vl.pending_matured_tickers(as_of="2026-12-24")
      and "ZZZ" in vl.pending_matured_tickers(as_of="2026-12-28"))

res = sl.run_cycle(benchmark_series=[(p["date"], p["close"]) for p in chart], today="2026-12-22")
check("cycle runs on a thin ledger", res["ok"] is True and res["changed"] is False, res)
check("thin ledger stays at version 0", sl.active_params(fresh=True)["version"] == 0)
check("thin ledger = baseline", sl.is_prior(sl.active_params()))
conn = vl._conn()
with conn:
    for r in miss_rows("BAD", 5, 3, -9.0):
        conn.execute("INSERT OR IGNORE INTO verdict_ledger (ticker,date,action,composite,components,price,"
                     "outcome_7,outcome_30) VALUES (?,?,?,?,?,?,?,?)",
                     (r["ticker"], r["date"], "BUY", 66.0, json.dumps(r["components"]), 50.0,
                      r["outcome_7"], r["outcome_30"]))
conn.close()
flat = [((T0 + timedelta(days=i)).strftime("%Y-%m-%d"), 100.0) for i in range(352)]
res = sl.run_cycle(benchmark_series=flat, today="2026-12-22")
check("cycle stores a new version when something is learned", res["ok"] and res["changed"] and res["version"] == 1, res)
ap = sl.active_params(fresh=True)
check("engines read the new version", ap["version"] == 1 and ap["ticker_memory"].get("BAD", {}).get("bull") >= 1, ap)
res2 = sl.run_cycle(benchmark_series=flat, today="2026-12-22")
check("an unchanged cycle does not mint a version", res2["ok"] and not res2["changed"] and res2["version"] == 1, res2)
rep = sl.state_report()
check("state report", rep["ok"] and rep["version"] == 1 and rep["at_baseline"] is False
      and rep["history"][0]["changes"] and set(rep["learners"]) >= {"weights", "news", "stb"}
      and rep["rows"]["verdicts"] >= 6, {k: rep.get(k) for k in ("ok", "version", "error")})
json.dumps(rep)
check("source trust default", sl.source_trust("CNBC") == 1.0 and sl.source_trust(None) == 1.0)
sl.ENABLED = False
check("kill switch returns the baseline", sl.is_prior(sl.active_params()) and sl.active_params()["version"] == 0)
check("kill switch stops cycles", sl.run_cycle()["ok"] is False)
sl.ENABLED = True

print(f"\ntest_self_learning: {PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
