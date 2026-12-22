"""
Standalone verification for the evidence engine and the learners built on it:
exit levels, exit settlement, per-signal snapshots, market regime, the
confidence model, historical replay (including a no-look-ahead proof),
signal trust with false-discovery control, learned stops/targets, regime
weights and the champion/challenger gate.

Synthetic data with known answers. Throwaway SQLite files. Zero network.
Run directly:  python3 test_learning_lab.py
"""
import json
import math
import os
import random
import sys
import tempfile
from datetime import datetime, timedelta

_tmp = tempfile.mkdtemp()
os.environ["DB_PATH"] = os.path.join(_tmp, "lab.db")
os.environ["REPLAY_DB_PATH"] = os.path.join(_tmp, "lab_replay.db")
os.environ.pop("LEARNING_ENABLED", None)

from analysis import exit_levels as xl
from analysis import decision_engine as de
from analysis.decision_engine import make_decision
from analysis.stb_timing import compute_timing, SIGNAL_WEIGHTS
from predictions import verdict_ledger as vl
from predictions import self_learning as sl
from predictions import replay as rp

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

# ─────────────────────────────────────────────────────────────────────────────
print("[1] exit levels")
lv = xl.compute_levels(100.0, 28.0)
check("levels built", lv and lv["stop_dist"] > 0 and lv["target_dist"] > 0, lv)
d28 = 28.0 / math.sqrt(252) / 100
check("mid-vol stop = 10x daily vol", abs(lv["stop_pct"] - 10.0 * d28 * 100) < 0.11, lv)
check("mid-vol target = 15x daily vol", abs(lv["target_pct"] - 15.0 * d28 * 100) < 0.11, lv)
check("reward/risk reported truthfully", abs(lv["reward_risk"] - lv["target_dist"] / lv["stop_dist"]) < 0.011)
check("measured vol is labelled measured", lv["vol_source"] == "measured" and lv["bucket"] == "mid")
lo, hi = xl.compute_levels(100.0, 12.0), xl.compute_levels(100.0, 90.0)
check("quiet stock gets a tighter stop than a wild one", lo["stop_pct"] < lv["stop_pct"] < hi["stop_pct"],
      (lo["stop_pct"], lv["stop_pct"], hi["stop_pct"]))
check("stop never above 20%", hi["stop_pct"] <= 20.0 and hi["capped"], hi)
check("stop never below 6%", xl.compute_levels(100.0, 5.5)["stop_pct"] >= 6.0)
check("target never above 60%", xl.compute_levels(100.0, 150.0)["target_pct"] <= 60.0)
check("capped stop says so", "capped" in hi["basis"].lower())
prev = None
mono = True
for v in range(8, 120):
    cur = xl.compute_levels(250.0, float(v))
    if prev and (cur["stop_pct"] + 1e-9 < prev["stop_pct"] or cur["target_pct"] + 1e-9 < prev["target_pct"]):
        mono = False
    prev = cur
check("levels never shrink as volatility rises (no jump at a bucket edge)", mono)
for v in (6, 15, 22, 28, 35, 45, 60, 100, 180):
    for px in (3.17, 48.0, 470.13, 5210.0):
        c = xl.compute_levels(px, float(v))
        ok = c and xl.levels_valid(px, px - c["stop_dist"], px + c["target_dist"]) \
            and c["reward_risk"] >= xl.MIN_RR - 0.05
        if not ok:
            check(f"levels valid vol={v} px={px}", False, c)
            break
    else:
        continue
    break
else:
    check("every volatility x price combination is inside the hard limits", True)
check("no price → no levels", xl.compute_levels(0, 30) is None and xl.compute_levels(None, 30) is None
      and xl.compute_levels("x", 30) is None)
est = xl.compute_levels(100.0, None, 40.0)
check("missing vol falls back to the estimate and says so",
      est["vol_source"] == "estimated" and "not measured" in est["basis"])
check("no vol at all → default, still valid", xl.compute_levels(100.0)["vol_source"] == "default")
check("garbage vol ignored", xl.compute_levels(100.0, -4)["vol_source"] == "default"
      and xl.compute_levels(100.0, float("nan"))["vol_source"] == "default")
wild = xl.sanitize({"low": {"a": 999, "b": -5}, "mid": "junk", "high": {"a": None}})
check("learned multipliers clamped", wild["low"]["a"] == xl.A_BOUNDS[1] and wild["low"]["b"] == xl.B_BOUNDS[0]
      and wild["mid"] == xl.PRIOR["mid"] and wild["high"]["a"] == xl.PRIOR["high"]["a"], wild)
learned = xl.compute_levels(100.0, 28.0, params={"mid": {"a": 12.0, "b": 12.0}})
check("learned multipliers are used", learned["stop_pct"] > lv["stop_pct"])
check("levels_valid rejects inverted / tight / wide",
      not xl.levels_valid(100, 101, 120) and not xl.levels_valid(100, 99, 130)
      and not xl.levels_valid(100, 70, 130) and not xl.levels_valid(100, 90, 105)
      and not xl.levels_valid(100, 90, 190) and xl.levels_valid(100, 88, 118))

# ─────────────────────────────────────────────────────────────────────────────
print("[2] exit settlement")
r = vl.resolve_exit(100, 90, 120, [(101, 99, 100), (103, 100, 102), (121, 110, 118)], matured=False)
check("target hit", r["result"] == "target" and r["days"] == 3 and abs(r["ret"] - 20.0) < 1e-6, r)
r = vl.resolve_exit(100, 90, 120, [(101, 99, 100), (100, 89, 91)], matured=False)
check("stop hit", r["result"] == "stop" and r["days"] == 2 and abs(r["ret"] + 10.0) < 1e-6, r)
r = vl.resolve_exit(100, 90, 120, [(125, 85, 100)], matured=False)
check("both touched in one session counts as the stop", r["result"] == "stop", r)
check("still open → None", vl.resolve_exit(100, 90, 120, [(101, 99, 100)], matured=False) is None)
r = vl.resolve_exit(100, 90, 120, [(101, 99, 100), (104, 100, 103)], matured=True)
check("time exit at the last close", r["result"] == "time" and abs(r["ret"] - 3.0) < 1e-6
      and abs(r["mfe"] - 4.0) < 1e-6 and abs(r["mae"] + 1.0) < 1e-6, r)
check("bad levels → None", vl.resolve_exit(100, 110, 120, [(1, 1, 1)], True) is None
      and vl.resolve_exit(None, 90, 120, [], True) is None)

conn = vl._conn()
conn.execute("INSERT INTO stb_pick_ledger (ticker,date,entry_call,system_action,price,stop,target) "
             "VALUES ('EXA','2026-06-01','BUY_NOW','BUY',100,90,120)")
conn.execute("INSERT INTO stb_pick_ledger (ticker,date,entry_call,system_action,price,stop,target) "
             "VALUES ('EXB','2026-06-01','BUY_NOW','BUY',100,90,120)")
conn.execute("INSERT INTO stb_pick_ledger (ticker,date,entry_call,system_action,price,stop,target) "
             "VALUES ('EXC','2026-12-15','BUY_NOW','BUY',100,90,120)")
conn.commit()
conn.close()


def bars_for(start, closes, hl=1.0):
    d0 = datetime.strptime(start, "%Y-%m-%d")
    out, i = [], 0
    for c in closes:
        while (d0 + timedelta(days=i)).weekday() >= 5:
            i += 1
        out.append({"date": (d0 + timedelta(days=i)).strftime("%Y-%m-%d"),
                    "open": c, "high": c + hl, "low": c - hl, "close": c, "volume": 1e6})
        i += 1
    return out


up = bars_for("2026-05-25", [100] * 6 + [100 + j * 1.5 for j in range(1, 80)])
vl.score_pending("EXA", up, as_of=TODAY)
flat = bars_for("2026-05-25", [100] * 6 + [100 + (j % 3) for j in range(1, 100)])
vl.score_pending("EXB", flat, as_of=TODAY)
vl.score_pending("EXC", bars_for("2026-12-10", [100, 100, 100, 100, 101, 102]), as_of=TODAY)
rows = {r["ticker"]: r for r in vl.ledger_rows("stb")}
check("ledger pick settles at its target", rows["EXA"]["exit_result"] == "target"
      and rows["EXA"]["exit_return"] == 20.0, rows["EXA"])
check("ledger pick that never reaches either level is a time exit",
      rows["EXB"]["exit_result"] == "time" and rows["EXB"]["exit_days"] >= 55, rows["EXB"])
check("a fresh pick stays open", rows["EXC"]["exit_result"] is None, rows["EXC"])
ex = vl.stb_accuracy_summary()["exits"]
check("exit summary counts", ex["settled"] == 2 and ex["open"] == 1 and ex["target"] == 1
      and ex["time"] == 1 and ex["target_rate_pct"] == 50.0, ex)
before = dict(rows["EXA"])
vl.score_pending("EXA", bars_for("2026-05-25", [100] * 6 + [50] * 80), as_of=TODAY)
after = {r["ticker"]: r for r in vl.ledger_rows("stb")}["EXA"]
check("a settled exit is never rewritten", after["exit_result"] == before["exit_result"]
      and after["exit_return"] == before["exit_return"])
check("unsettled old pick is put on the sweep list",
      "EXZ" in (lambda: (vl._conn().execute(
          "INSERT INTO stb_pick_ledger (ticker,date,entry_call,system_action,price,stop,target,"
          "outcome_7,outcome_30,outcome_60) VALUES ('EXZ','2026-06-01','BUY_NOW','BUY',100,90,120,1,1,1)"
      ).connection.commit(), vl.pending_matured_tickers(as_of=TODAY))[1])())

# ─────────────────────────────────────────────────────────────────────────────
print("[3] signal snapshot + ledger columns")
rng = random.Random(7)
series = [100.0]
for _ in range(299):
    series.append(series[-1] * (1 + rng.gauss(0.0006, 0.012)))
tm = compute_timing(series, volumes=[1e6] * 300, expected_price=series[-1])
check("timing computes on synthetic series", tm["ok"], tm.get("reason"))
snap = vl.signal_snapshot(tm, {"factors": {"rsi": 1, "macd": -2, "bad": "x"}})
check("snapshot holds every timing signal", set(snap["t"]) == {s["name"] for s in tm["signals"]}
      and snap["ts"] == tm["timing_score"], snap)
check("snapshot holds numeric factors only", snap["f"] == {"rsi": 1.0, "macd": -2.0}, snap.get("f"))
check("snapshot of nothing is None", vl.signal_snapshot(None, None) is None
      and vl.signal_snapshot({"signals": "x"}, {"factors": []}) is None)
dec = make_decision(info={"current_price": 50.0}, signal={"score": 4}, timing=tm,
                    regime="RISK_ON", annual_vol_pct=31.26)
check("decision carries regime and vol", dec["regime"] == "RISK_ON" and dec["annual_vol_pct"] == 31.3
      and dec["meta_prob"] is None, {k: dec.get(k) for k in ("regime", "annual_vol_pct", "meta_prob")})
check("unknown regime is dropped, not stored", make_decision(
    info={"current_price": 50.0}, regime="PANIC")["regime"] is None)
ok = vl.record_verdict("SNAP", dec, price=50.0, date="2026-12-01", timing=tm,
                       signal={"factors": {"rsi": 2}}, source="shadow")
row = [r for r in vl.ledger_rows("verdict") if r["ticker"] == "SNAP"][0]
check("verdict row stores signals, regime, vol and source", ok and row["regime"] == "RISK_ON"
      and row["source"] == "shadow" and row["vol"] == 31.3 and row["signals"]["f"] == {"rsi": 2.0}
      and len(row["signals"]["t"]) >= 10, {k: row.get(k) for k in ("regime", "source", "vol")})
vl.record_verdict("SNAP2", dec, price=50.0, date="2026-12-01", source="nonsense")
check("unknown source is stored as a page view",
      [r for r in vl.ledger_rows("verdict") if r["ticker"] == "SNAP2"][0]["source"] == "user")
acc = vl.accuracy_summary()
check("accuracy reports verdicts by source", acc["by_source"].get("shadow") == 1
      and acc["by_source"].get("user") == 1, acc.get("by_source"))

# A database that predates the new columns, hit by several writers at once:
# every write must land (the upgrade is serialized, nothing is lost).
import sqlite3
import threading
_lost = 0
_keep = os.environ["DB_PATH"]
for trial in range(12):
    pth = os.path.join(_tmp, "old%d.db" % trial)
    c = sqlite3.connect(pth)
    c.execute("CREATE TABLE verdict_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT NOT NULL, "
              "date TEXT NOT NULL, action TEXT NOT NULL, stance TEXT, conviction INTEGER, composite REAL, "
              "components TEXT, prob_up_30 REAL, price REAL NOT NULL, outcome_7 REAL, outcome_30 REAL, "
              "scored_at TEXT, UNIQUE(ticker, date))")
    c.execute("INSERT INTO verdict_ledger (ticker,date,action,price) VALUES ('OLD','2026-01-01','HOLD',5)")
    c.commit()
    c.close()
    os.environ["DB_PATH"] = pth
    got = []
    th = [threading.Thread(target=lambda i=i: got.append(vl.record_verdict(
        "W%s" % "ABCDEFGH"[i], dec, price=10.0, date="2026-12-01", source="shadow"))) for i in range(8)]
    [t.start() for t in th]
    [t.join() for t in th]
    rws = vl.ledger_rows("verdict")
    if len(rws) != 9 or not all(got) or not any(r["ticker"] == "OLD" and r["source"] is None for r in rws):
        _lost += 1
os.environ["DB_PATH"] = _keep
check("old-schema database + 8 simultaneous writers: no write lost, old rows intact", _lost == 0, _lost)

# ─────────────────────────────────────────────────────────────────────────────
print("[4] market regime + confidence model")
calm_up = [100 * (1.0006 ** i) * (1 + 0.003 * math.sin(i)) for i in range(300)]
check("steady uptrend is RISK_ON", de.regime_tag(calm_up) == "RISK_ON", de.regime_tag(calm_up))
down = [100 * (0.999 ** i) for i in range(300)]
check("below the 200-day is RISK_OFF", de.regime_tag(down) == "RISK_OFF")
rng = random.Random(3)
wild_up = [100.0]
for i in range(299):
    wild_up.append(wild_up[-1] * (1.002 + rng.gauss(0, 0.03)))
check("violent tape is RISK_OFF", de.regime_tag(wild_up) == "RISK_OFF", de.regime_tag(wild_up))
check("short / bad series → None", de.regime_tag([1, 2, 3]) is None and de.regime_tag(None) is None
      and de.regime_tag([100.0] * 250 + [0.0]) is None)
check("annual vol of a flat series is ~0", de.annual_vol([100.0] * 80) == 0.0)
check("annual vol garbage → None", de.annual_vol([1, 2]) is None and de.annual_vol(None) is None)
fx = de.meta_features({"technical": 75, "forecast": 50, "news": None}, 80, 50)
check("meta features: length, centring, missing = 0", len(fx) == len(de.META_FEATURES)
      and fx[0] == 1.0 and fx[1] == 0.0 and fx[2] == 0.0 and fx[5] == 1.0 and fx[7] == 1.0, fx)
model = {"active": True, "intercept": 0.0, "coef": [1.0, 0, 0, 0, 0, 0, 0, 0]}
p_hi = de.meta_probability(model, {"technical": 90}, None, None)
p_lo = de.meta_probability(model, {"technical": 10}, None, None)
check("meta probability follows the model", p_hi > 0.8 and p_lo < 0.2, (p_hi, p_lo))
check("inactive / malformed / out-of-bounds model → None",
      de.meta_probability({"active": False, "intercept": 0, "coef": [1] * 8}, {}, None, None) is None
      and de.meta_probability({"active": True, "intercept": 0, "coef": [1] * 3}, {}, None, None) is None
      and de.meta_probability({"active": True, "intercept": 0, "coef": [9] * 8}, {}, None, None) is None
      and de.meta_probability(None, {}, None, None) is None)

bull_in = dict(info={"current_price": 50.0, "pe_ratio": 12, "fifty_two_week_high": 52,
                     "fifty_two_week_low": 30},
               signal={"score": 8},
               forecast={"forecasts": [{"days": d, "prob_up": 70} for d in (7, 30, 90)]})
base = make_decision(**bull_in)
check("baseline bullish verdict", base["action"] in ("BUY", "ACCUMULATE"), base["action"])
sour = {"meta_model": {"active": True, "intercept": -1.2, "coef": [0.0] * 7 + [0.01]}}
low = make_decision(**bull_in, learned=sour)
check("confidence model lowers conviction, never the action",
      low["action"] == base["action"] and low["conviction"] < base["conviction"]
      and low["meta_prob"] is not None and low["meta_prob"] < 45, (low["conviction"], base["conviction"]))
check("low confidence is stated as a risk", any("Confidence model" in r for r in low["risks"]))
sweet = {"meta_model": {"active": True, "intercept": 1.2, "coef": [0.0] * 7 + [0.01]}}
high = make_decision(**bull_in, learned=sweet)
check("confidence model can raise conviction by at most 1.3x, action unchanged",
      high["action"] == base["action"] and base["conviction"] < high["conviction"] <= min(97, round(base["conviction"] * 1.3) + 1),
      (high["conviction"], base["conviction"]))
hold = make_decision(info={"current_price": 50.0}, learned=sweet)
check("no confidence read on a HOLD", hold["action"] == "HOLD" and hold["meta_prob"] is None)

# Regime weights: used only for the matching regime, and only when valid.
rw = {"regime_weights": {"RISK_OFF": {"technical": 0.17, "forecast": 0.28, "news": 0.18,
                                      "macro_geo": 0.19, "fundamental": 0.18}}}
a = make_decision(**bull_in, learned=rw, regime="RISK_OFF")
b = make_decision(**bull_in, learned=rw, regime="RISK_ON")
check("regime weights apply in their regime only", a["score"] != base["score"] and b["score"] == base["score"],
      (a["score"], b["score"], base["score"]))
bad_rw = {"regime_weights": {"RISK_OFF": {"technical": 0.99, "forecast": 0.0025, "news": 0.0025,
                                          "macro_geo": 0.0025, "fundamental": 0.0025}}}
check("out-of-bounds regime weights are ignored",
      make_decision(**bull_in, learned=bad_rw, regime="RISK_OFF")["score"] == base["score"])
# Safety under random learned sets: nothing learned may create a bullish call.
rng = random.Random(11)
worst = 0
for _ in range(400):
    L = {"regime_weights": {rg: {c: rng.random() for c in sl.COMPONENTS} for rg in sl.REGIMES},
         "meta_model": {"active": True, "intercept": rng.uniform(-1.5, 1.5),
                        "coef": [rng.uniform(-1.5, 1.5) for _ in range(8)]},
         "signal_trust": {n: rng.uniform(0, 3) for n in SIGNAL_WEIGHTS},
         "exits": {k: {"a": rng.uniform(-5, 50), "b": rng.uniform(-5, 50)} for k in xl.BUCKETS}}
    L = sl.sanitize(L)
    weak = make_decision(info={"current_price": 20.0}, signal={"score": -6},
                         forecast={"forecasts": [{"days": 30, "prob_up": 30}]},
                         learned=L, regime=rng.choice(sl.REGIMES), annual_vol_pct=rng.uniform(5, 150))
    if weak["action"] in ("BUY", "ACCUMULATE"):
        worst += 1
    if not (5 <= weak["conviction"] <= 97):
        worst += 1
check("no learned set turns a bearish read bullish or breaks conviction bounds", worst == 0, worst)

# Timing signal trust: bounded, and ignored when malformed.
t_base = compute_timing(series, volumes=[1e6] * 300, expected_price=series[-1])
t_same = compute_timing(series, volumes=[1e6] * 300, expected_price=series[-1],
                        signal_trust={"bogus": 5, "trend_stack": "x", "extension": -2})
check("malformed trust changes nothing", t_same["timing_score"] == t_base["timing_score"])
t_ext = compute_timing(series, volumes=[1e6] * 300, expected_price=series[-1],
                       signal_trust={n: 100.0 for n in list(SIGNAL_WEIGHTS)[:3]})
t_cap = compute_timing(series, volumes=[1e6] * 300, expected_price=series[-1],
                       signal_trust={n: 1.4 for n in list(SIGNAL_WEIGHTS)[:3]})
check("trust is clamped to 1.4x", t_ext["timing_score"] == t_cap["timing_score"]
      and 0 <= t_ext["timing_score"] <= 100)
rng = random.Random(4)
never_up = True
for _ in range(300):
    ser = [100.0]
    for _i in range(299):
        ser.append(ser[-1] * (1 + rng.gauss(rng.uniform(-0.002, 0.002), 0.015)))
    tr = {n: rng.uniform(0.6, 1.4) for n in SIGNAL_WEIGHTS}
    a0 = compute_timing(ser, volumes=[1e6] * 300, expected_price=ser[-1])
    a1 = compute_timing(ser, volumes=[1e6] * 300, expected_price=ser[-1], signal_trust=tr)
    if a0["ok"] != a1["ok"] or (a0["ok"] and a1["timing_score"] > a0["timing_score"] + 1e-9):
        never_up = False
        break
    order = ["AVOID", "WAIT", "ACCUMULATE", "BUY_NOW"]
    if a0["ok"] and order.index(a1["grade"]) > order.index(a0["grade"]):
        never_up = False
        break
check("learned signal trust can lower an entry grade but never raise it (300 random cases)", never_up)
check("uniform trust leaves the score unchanged",
      abs(compute_timing(series, volumes=[1e6] * 300, expected_price=series[-1],
                         signal_trust={n: 1.3 for n in SIGNAL_WEIGHTS})["timing_score"]
          - t_base["timing_score"]) < 0.11)

# ─────────────────────────────────────────────────────────────────────────────
print("[5] replay")


def make_bars(n, seed, drift=0.0005, vol=0.014, start="2022-01-03"):
    rng = random.Random(seed)
    d0 = datetime.strptime(start, "%Y-%m-%d")
    out, px, i = [], 100.0, 0
    while len(out) < n:
        day = d0 + timedelta(days=i)
        i += 1
        if day.weekday() >= 5:
            continue
        o = px
        px = px * (1 + rng.gauss(drift, vol))
        out.append({"date": day.strftime("%Y-%m-%d"), "open": round(o, 4),
                    "high": round(max(o, px) * 1.004, 4), "low": round(min(o, px) * 0.996, 4),
                    "close": round(px, 4), "volume": 1e6 + rng.random() * 1e5})
    return out


bars = make_bars(700, 1)
bench = make_bars(700, 2, drift=0.0003, vol=0.008)
res = rp.replay_ticker("SYN", bars, bench)
check("replay produces rows", res["error"] is None and len(res["rows"]) > 60, (res["error"], len(res["rows"])))
r0 = res["rows"][10]
check("row shape", all(k in r0 for k in ("technical", "forecast", "signals", "o7", "ex7", "vol", "regime"))
      and isinstance(r0["signals"]["t"], dict) and isinstance(r0["signals"]["f"], dict), r0)
check("first replayed read needs a full window", res["rows"][0]["date"] >= bars[rp.WINDOW - 1]["date"])
check("every row is scored (no unscored replay rows)", all(r["o7"] is not None for r in res["rows"]))
check("excess = outcome - index over the same window",
      all(r["ex7"] is None or abs(r["ex7"]) < 60 for r in res["rows"])
      and any(r["ex7"] is not None for r in res["rows"]))

# NO LOOK-AHEAD: change every bar after a cut date. Nothing computed for a
# date on or before the cut may change — only the outcomes may.
cut_i = 480
cut_day = bars[cut_i]["date"]
tampered = [dict(b) for b in bars]
for b in tampered[cut_i + 1:]:
    for k in ("open", "high", "low", "close"):
        b[k] = round(b[k] * 1.5, 4)
tb = [dict(b) for b in bench]
for b in tb[cut_i + 1:]:
    for k in ("open", "high", "low", "close"):
        b[k] = round(b[k] * 0.7, 4)
res2 = rp.replay_ticker("SYN", tampered, tb)
feat = ("technical", "forecast", "timing_score", "timing_grade", "base_action", "p7", "p30",
        "vol", "regime", "signals", "price")
by2 = {r["date"]: r for r in res2["rows"]}
same = [all(r[k] == by2[r["date"]][k] for k in feat)
        for r in res["rows"] if r["date"] <= cut_day and r["date"] in by2]
check("no look-ahead: reads on or before the cut are identical when the future is rewritten",
      len(same) > 30 and all(same), (len(same), sum(same)))
later = [r for r in res["rows"] if r["date"] <= cut_day and r["o60"] is not None
         and (datetime.strptime(r["date"], "%Y-%m-%d") + timedelta(days=60)).strftime("%Y-%m-%d") > cut_day
         and r["date"] in by2]
check("…and the outcomes do see the rewritten future",
      any(abs(r["o60"] - by2[r["date"]]["o60"]) > 5 for r in later), len(later))

check("short history refused", rp.replay_ticker("S", make_bars(200, 3), bench)["error"])
split = [dict(b) for b in bars]
split[400]["close"] = split[400]["close"] * 3
check("a corrupt bar (unadjusted split) is refused", rp.replay_ticker("S", split, bench)["error"])
check("garbage input never raises", rp.replay_ticker("S", None, None)["rows"] == []
      and rp.replay_ticker("S", [{"date": 5}, "x", {}], "junk")["rows"] == [])
cb = rp.clean_bars([{"date": "2024-01-02", "close": 10, "high": 9, "low": 11, "open": 10.5},
                    {"date": "2024-01-01", "close": 0}, {"date": "2024-01-03", "close": 12}])
check("clean_bars sorts, drops bad prices, repairs high/low",
      [b[0] for b in cb] == ["2024-01-02", "2024-01-03"] and cb[0][2] >= 10.5 >= cb[0][3], cb)

ret, days, why = rp.walk_exit(100, 0.10, 0.20, [(100, 101, 99, 100), (85, 86, 84, 85)])
check("gap through the stop fills at the open, not the stop", why == "stop" and abs(ret + 0.15) < 1e-9)
ret, days, why = rp.walk_exit(100, 0.10, 0.20, [(100, 125, 99, 124)])
check("target fills at the target", why == "target" and abs(ret - 0.20) < 1e-9)
ret, days, why = rp.walk_exit(100, 0.10, 0.20, [(100, 104, 96, 103)] * 5)
check("time exit", why == "time" and days == 5 and abs(ret - 0.03) < 1e-9)
cells = rp.exit_cells(100.0, 0.02, [(100, 101, 99, 100)] * rp.HOLD_SESSIONS)
check("exit grid covers every cell", len(cells) == len(rp.GRID_A) * len(rp.GRID_B))
check("exit grid includes the baseline cells",
      all((xl.PRIOR[k]["a"], xl.PRIOR[k]["b"]) in cells for k in xl.BUCKETS))

n = rp.store_ticker("SYN", res)
check("replay rows stored", n == len(res["rows"]) and rp.status()["rows"] == n and rp.status()["tickers"] == 1)
rp.store_ticker("SYN", res)
check("re-storing a stock replaces, never duplicates", rp.status()["rows"] == n)
loaded = rp.load_rows()
check("loaded rows are flagged replay and carry no news/macro/fundamental",
      len(loaded) == n and all(r["replay"] for r in loaded)
      and all(set(r["components"]) == {"technical", "forecast"} for r in loaded))
check("load since filters", 0 < len(rp.load_rows(since="2024-01-01")) < n)
check("stale list: built today is fresh, the rest are not",
      "SYN" not in rp.stale_tickers(["SYN", "OTHER"]) and "OTHER" in rp.stale_tickers(["SYN", "OTHER"]))
check("replay older than a week is stale again",
      "SYN" in rp.stale_tickers(["SYN"], today=(datetime.now() + timedelta(days=10)).strftime("%Y-%m-%d")))
g = rp.exit_grid()
check("exit grid aggregates", isinstance(g, dict) and (not res["grid"] or len(g) == len(res["grid"])))
check("replay file is separate from the ledger database", rp.db_path() != os.environ["DB_PATH"]
      and os.path.exists(rp.db_path()))
check("S3 helpers fail safe without S3", rp.restore_from_s3() is False)

# ─────────────────────────────────────────────────────────────────────────────
print("[6] signal trust")
check("FDR keeps the strong, drops the noise",
      sl.fdr_pass({"a": 0.0001, "b": 0.5, "c": 0.9, "d": 0.3}) == {"a"})
check("FDR with nothing significant keeps nothing", sl.fdr_pass({"a": 0.4, "b": 0.6}) == set())
check("FDR handles empty", sl.fdr_pass({}) == set())
names = list(SIGNAL_WEIGHTS)


def trust_rows(n_weeks, per_week, good=None, bad=None, seed=5, replay=True):
    rng = random.Random(seed)
    out = []
    for w in range(n_weeks):
        d = (T0 - timedelta(days=7 * (n_weeks - w))).strftime("%Y-%m-%d")
        for k in range(per_week):
            sig = {n: rng.uniform(0, 100) for n in names}
            ex = rng.gauss(0, 6)
            if good:
                ex += (sig[good] - 50) * 0.25
            if bad:
                ex -= (sig[bad] - 50) * 0.25
            out.append({"ticker": f"T{k}", "date": d, "replay": replay,
                        "components": {"technical": 50.0, "forecast": 50.0},
                        "signals": {"t": sig, "ts": 55.0}, "ex_30": ex, "ex_7": ex / 2,
                        "outcome_30": ex, "outcome_7": ex / 2})
    return out


res = sl.learn_signal_trust(trust_rows(60, 40, good=names[0], bad=names[1]), "2026-01-05")
check("a signal that predicted is trusted more", res["status"] == "adopt"
      and res["proposal"].get(names[0], 1) > 1.05, (res["status"], res["proposal"]))
check("a signal that pointed the wrong way is trusted less", res["proposal"].get(names[1], 1) < 0.95)
check("the other signals are left alone",
      all(n in (names[0], names[1]) for n in res["proposal"]), res["proposal"])
check("trust stays inside 0.6-1.4", all(0.6 <= v <= 1.4 for v in res["proposal"].values()))
noise = sl.learn_signal_trust(trust_rows(60, 40), "2026-01-05")
check("pure noise: no signal is re-weighted", not noise["proposal"]
      and noise["status"] in ("rejected", "hold", "insufficient"), (noise["status"], noise["proposal"]))
check("too little evidence → insufficient",
      sl.learn_signal_trust(trust_rows(3, 4, good=names[0]), "2026-01-05")["status"] == "insufficient")
check("no signal data → insufficient", sl.learn_signal_trust([], TODAY)["status"] == "insufficient")

# ─────────────────────────────────────────────────────────────────────────────
print("[7] learned exits")


def grid_with(best_low=None, best_test=True, n=400):
    """Synthetic exit grid: every cell mediocre, one planted winner."""
    g = {}
    for h in ("2023H1", "2023H2", "2024H1", "2024H2", "2025H1", "2025H2"):
        is_test = h in ("2025H1", "2025H2")
        for bk in xl.BUCKETS:
            cells = {}
            for a in rp.GRID_A:
                for b in rp.GRID_B:
                    mean, sd = 0.02, 0.10
                    if best_low and bk == "low" and (a, b) == best_low and (best_test or not is_test):
                        mean = 0.05
                    cells["%g|%g" % (a, b)] = [n, mean * n, (sd * sd + mean * mean) * n,
                                               int(0.15 * n), int(0.15 * n), 50 * n]
            g.setdefault(h, {})[bk] = cells
    return g


res = sl.learn_exits(grid_with(best_low=(9.0, 12.0)))
check("a pair that wins in train AND on the held-out year is proposed",
      res["status"] == "adopt" and res["proposal"]["low"] == {"a": 9.0, "b": 12.0}, res["proposal"])
check("buckets with no winner stay on the baseline",
      res["proposal"]["mid"] == xl.PRIOR["mid"] and res["proposal"]["high"] == xl.PRIOR["high"])
res = sl.learn_exits(grid_with(best_low=(9.0, 12.0), best_test=False))
check("a pair that only wins in train is rejected", res["status"] == "hold"
      and res["proposal"]["low"] == xl.PRIOR["low"]
      and res["evidence"]["buckets"]["low"]["validated"] is False, res["proposal"])
g = grid_with()
for h in g:
    acc = g[h]["low"]["6|8"]
    acc[1], acc[2], acc[3] = 0.09 * acc[0], (0.01 + 0.0081) * acc[0], int(0.6 * acc[0])
res = sl.learn_exits(g)
check("a stop that noise hits too often is never chosen, however good it looks",
      res["proposal"]["low"] == xl.PRIOR["low"], res["proposal"]["low"])
check("thin grid → insufficient", sl.learn_exits(grid_with(n=20))["status"] == "insufficient"
      and sl.learn_exits({})["status"] == "insufficient" and sl.learn_exits(None)["status"] == "insufficient")

# ─────────────────────────────────────────────────────────────────────────────
print("[8] confidence model + regime weights")


def comp_rows(n_weeks, per_week, effect=0.0, regime=None, flip_in=None, seed=9, start=None,
              live=False):
    rng = random.Random(seed)
    start = start or T0
    out = []
    for w in range(n_weeks):
        d = (start - timedelta(days=7 * (n_weeks - w))).strftime("%Y-%m-%d")
        for k in range(per_week):
            tech, fc = rng.uniform(10, 90), rng.uniform(10, 90)
            rg = regime or rng.choice(sl.REGIMES)
            ex = rng.gauss(0, 5)
            if flip_in and rg == flip_in:
                ex += (fc - 50) * effect - (tech - 50) * effect
            else:
                ex += (tech - 50) * effect
            comps = {"technical": tech, "forecast": fc}
            if live:
                comps.update(news=50.0, macro_geo=50.0, fundamental=50.0)
            out.append({"ticker": f"C{k}", "date": d, "replay": not live, "regime": rg,
                        "action": "HOLD", "composite": 50.0, "price": 10.0,
                        "components": comps,
                        "timing_score": 55.0, "vol": 30.0,
                        "ex_30": ex, "ex_7": ex / 2, "outcome_30": ex, "outcome_7": ex / 2})
    return out


res = sl.learn_meta(comp_rows(70, 30, effect=0.3), "2026-01-05")
check("confidence model finds a real effect", res["status"] == "adopt"
      and res["proposal"]["active"] and res["proposal"]["coef"][0] > 0.2,
      (res["status"], res["evidence"]))
check("…and beats the base rate out of sample",
      res["evidence"]["oos_brier_model"] < res["evidence"]["oos_brier_base_rate"])
check("coefficients inside bounds", all(abs(c) <= sl.META_COEF for c in sl.sanitize(
    {"meta_model": res["proposal"]})["meta_model"]["coef"]))
res = sl.learn_meta(comp_rows(70, 30, effect=0.0), "2026-01-05")
check("no effect → the model is not switched on", res["status"] in ("rejected", "insufficient")
      and not (res["proposal"] or {}).get("active"), res["status"])
check("thin evidence → insufficient", sl.learn_meta(comp_rows(4, 3, 0.3), "2026-01-05")["status"] == "insufficient")
check("fit refuses tiny input", sl.fit_meta([[0] * 8] * 5, [1] * 5, [1] * 5) is None)

res = sl.learn_regime_weights(comp_rows(80, 45, effect=0.3, flip_in="RISK_OFF"), "2026-01-05",
                              sl.PRIOR["weights"])
check("a regime where the evidence flips gets its own weights",
      "RISK_OFF" in (res["proposal"] or {}), (res["status"], list(res["proposal"] or {})))
if "RISK_OFF" in (res["proposal"] or {}):
    w = res["proposal"]["RISK_OFF"]
    check("…shifted toward what worked there", w["forecast"] > sl.PRIOR["weights"]["forecast"]
          and w["technical"] < sl.PRIOR["weights"]["technical"], w)
    check("regime weights are a valid weight set", abs(sum(w.values()) - 1) < 1e-9
          and all(sl.PRIOR["weights"][c] * sl.W_REL_LO - 1e-9 <= w[c] <= sl.PRIOR["weights"][c] * sl.W_REL_HI + 1e-9
                  for c in sl.COMPONENTS))
res = sl.learn_regime_weights(comp_rows(80, 45, effect=0.0), "2026-01-05", sl.PRIOR["weights"])
check("no regime effect → no regime weights", not res["proposal"], res["proposal"])

# ─────────────────────────────────────────────────────────────────────────────
print("[9] champion / challenger")
w_good = {"technical": 0.5, "forecast": 0.1, "news": 0.14, "macro_geo": 0.13, "fundamental": 0.13}
post = comp_rows(8, 30, effect=0.3, start=T0 + timedelta(days=70), live=True)
since = (T0 - timedelta(days=1)).strftime("%Y-%m-%d")
late = (T0 + timedelta(days=75)).strftime("%Y-%m-%d")
v, ev = sl.judge_challenger({"weights": w_good, "since": since}, sl.PRIOR["weights"], post, late)
check("challenger that ranks later calls better is promoted", v == "promote"
      and ev["ic_challenger"] >= ev["ic_champion"], (v, ev))
w_bad = {"technical": 0.17, "forecast": 0.29, "news": 0.18, "macro_geo": 0.18, "fundamental": 0.18}
v, ev = sl.judge_challenger({"weights": w_bad, "since": since}, sl.PRIOR["weights"], post, late)
check("challenger that ranks them worse is dropped", v == "drop", (v, ev))
v, _ = sl.judge_challenger({"weights": w_good, "since": late}, sl.PRIOR["weights"], post, late)
check("no calls after the proposal yet → wait", v == "wait")
young = (T0 + timedelta(days=72)).strftime("%Y-%m-%d")
v, _ = sl.judge_challenger({"weights": w_good, "since": (T0 + timedelta(days=66)).strftime("%Y-%m-%d")},
                           sl.PRIOR["weights"], post, young)
check("a challenger younger than the minimum shadow period waits", v == "wait")
v, _ = sl.judge_challenger({"weights": w_good, "since": "2024-01-01"}, sl.PRIOR["weights"], [], TODAY)
check("a challenger that never gets evidence expires", v == "drop")
check("malformed challenger is dropped", sl.judge_challenger({}, sl.PRIOR["weights"], [], TODAY)[0] == "drop")
only_replay = comp_rows(8, 30, effect=0.3, start=T0 + timedelta(days=70))
v, ev = sl.judge_challenger({"weights": w_good, "since": since}, sl.PRIOR["weights"], only_replay, late)
check("replayed reads can never promote a challenger", v == "wait" and "ic_challenger" not in ev, (v, ev))
w_news = {"technical": 0.34, "forecast": 0.18, "news": 0.25, "macro_geo": 0.15, "fundamental": 0.08}
v, ev = sl.judge_challenger({"weights": w_news, "since": since}, sl.PRIOR["weights"], post, late)
check("a tie with the live weights is not a win", v != "promote", (v, ev))

# Full cycle with the gate: a validated proposal is NOT adopted at once.
hist = comp_rows(70, 30, effect=0.3)
new, changes, rep = sl.run_learners(sl.PRIOR, [], [], [], [], today="2026-01-05",
                                    replay_rows=hist, prove_forward=True)
check("with the gate, validated weights go to shadow first",
      rep["weights"]["status"] == "proving" and new["weights"] == sl.sanitize(sl.PRIOR)["weights"]
      and isinstance(new["meta"].get("challenger"), dict), (rep["weights"]["status"], new["meta"]))
ch_since = new["meta"]["challenger"]["since"]
new2, changes2, rep2 = sl.run_learners(new, [], [], [], [], today="2026-01-08",
                                       replay_rows=hist, prove_forward=True)
check("still proving a few days later, weights untouched",
      rep2["weights"]["status"] == "proving" and new2["weights"] == new["weights"]
      and new2["meta"]["challenger"]["since"] == ch_since)
live_win = comp_rows(8, 30, effect=0.3, start=T0 + timedelta(days=70), seed=21, live=True)
new3, changes3, rep3 = sl.run_learners(new2, live_win, [], [], [], today=late,
                                       replay_rows=hist, prove_forward=True)
check("after it wins on later calls it is promoted and learning proceeds",
      new3["meta"]["challenger"].get("promoted") == late
      and new3["weights"]["technical"] > new2["weights"]["technical"]
      and any("promoted" in c for c in changes3), (rep3["weights"]["status"], changes3))
live_lose = comp_rows(8, 30, effect=-0.3, start=T0 + timedelta(days=70), seed=22, live=True)
new4, changes4, rep4 = sl.run_learners(new2, live_lose, [], [], [], today=late,
                                       replay_rows=hist, prove_forward=True)
more_replay = hist + comp_rows(8, 30, effect=0.3, start=T0 + timedelta(days=70), seed=23)
new6, changes6, rep6 = sl.run_learners(new2, [], [], [], [], today=late,
                                       replay_rows=more_replay, prove_forward=True)
check("more replayed evidence alone never promotes: still proving",
      new6["weights"] == new2["weights"] and not new6["meta"]["challenger"].get("promoted"),
      rep6["weights"]["status"])
check("if it loses on later calls nothing is adopted",
      new4["weights"] == new2["weights"] and "challenger" not in new4["meta"], (changes4,))
rolled = sl.sanitize(dict(new3))
rolled["meta"] = dict(new3["meta"], weights_since=(T0 + timedelta(days=80)).strftime("%Y-%m-%d"))
rolled["regime_weights"] = {"RISK_ON": dict(w_good)}
bad_live = comp_rows(10, 30, effect=-0.4, start=T0 + timedelta(days=170), seed=31, live=True)
new7, changes7, rep7 = sl.run_learners(rolled, bad_live, [], [], [],
                                       today=(T0 + timedelta(days=172)).strftime("%Y-%m-%d"),
                                       prove_forward=True)
if any("rolled back" in c for c in changes7):
    check("a weights rollback voids the challenger licence and the regime sets",
          "challenger" not in new7["meta"] and new7["regime_weights"] == {}
          and new7["weights"] == sl.sanitize(sl.PRIOR)["weights"], new7["meta"])
else:
    check("rollback scenario triggered", False, changes7)
new5, changes5, rep5 = sl.run_learners(sl.PRIOR, [], [], [], [], today="2026-01-05",
                                       replay_rows=hist, prove_forward=False)
check("without the gate the walk-forward test alone decides (unchanged behaviour)",
      new5["weights"]["technical"] > sl.PRIOR["weights"]["technical"])

# ─────────────────────────────────────────────────────────────────────────────
print("[10] replay evidence never leaks where it does not belong")
live = []
for w in range(30):
    d = (T0 - timedelta(days=7 * (30 - w))).strftime("%Y-%m-%d")
    for k in range(4):
        live.append({"ticker": f"L{k}", "date": d, "action": "HOLD", "composite": 50.0,
                     "components": {c: 50.0 for c in sl.COMPONENTS}, "price": 10.0,
                     "outcome_7": 0.5, "outcome_30": 1.0})
w_live = sl.evidence_weights(live, "2026-01-05")
mixed = live + [dict(r) for r in hist]
w_mixed = sl.evidence_weights(mixed, "2026-01-05")[:len(live)]
check("replay rows never dilute a live row's weight",
      all(abs(a - b) < 1e-12 for a, b in zip(w_live, w_mixed)))
one_live = sl.evidence_weights([{"date": "2026-01-05"}], "2026-01-05")[0]
one_rep = sl.evidence_weights([{"date": "2026-01-05", "replay": True}], "2026-01-05")[0]
check("a fresh replayed read counts half a fresh live one", abs(one_rep - 0.5 * one_live) < 1e-9)
old_rep = sl.evidence_weights([{"date": "2023-01-05", "replay": True}], "2026-01-05")[0]
check("old replayed reads fade", old_rep < 0.08)
new, changes, rep = sl.run_learners(sl.PRIOR, live, [], [], [], today="2026-01-05",
                                    replay_rows=comp_rows(70, 30, effect=-0.5))
check("replay cannot create ticker memory, guards or a threshold shift",
      new["ticker_memory"] == {} and new["guards"] == [] and new["threshold_shift"] == 0.0)
check("replay teaches nothing about news / macro / fundamentals",
      all(rep["weights"]["evidence"]["horizons"]["30"]["ic"][c] is None
          for c in ("news", "macro_geo", "fundamental")))
check("report counts replayed reads separately", rep["rows"]["replayed_reads"] == 2100
      and rep["rows"]["verdicts"] == len(live))
check("a ledger row claiming to be a replay is treated as live",
      sl.run_learners(sl.PRIOR, [dict(live[0], replay=True)], [], [], [],
                      today="2026-01-05")[2]["rows"]["replayed_reads"] == 0)

# ─────────────────────────────────────────────────────────────────────────────
print("[11] parameters, bounds, persistence")
p = sl.sanitize({"signal_trust": {"trend_stack": 9, "extension": 1.0, "nope": 1.2, "pullback": "x"},
                 "exits": {"low": {"a": 99, "b": 1}},
                 "regime_weights": {"RISK_ON": {"technical": 9, "forecast": 1, "news": 1,
                                                "macro_geo": 1, "fundamental": 1},
                                    "MOON": {c: 0.2 for c in sl.COMPONENTS}, "NEUTRAL": {"technical": 1}},
                 "meta_model": {"active": True, "intercept": 40, "coef": [50] * 8}})
check("signal trust: clamped, unknown and neutral entries dropped",
      p["signal_trust"] == {"trend_stack": 1.4}, p["signal_trust"])
check("exits clamped", p["exits"]["low"] == {"a": xl.A_BOUNDS[1], "b": xl.B_BOUNDS[0]}
      and p["exits"]["mid"] == xl.PRIOR["mid"])
check("regime weights: bounded, normalised, unknown regimes dropped",
      set(p["regime_weights"]) == {"RISK_ON"} and abs(sum(p["regime_weights"]["RISK_ON"].values()) - 1) < 1e-9
      and p["regime_weights"]["RISK_ON"]["technical"] <= sl.PRIOR["weights"]["technical"] * sl.W_REL_HI + 1e-9)
check("meta model clamped", p["meta_model"]["intercept"] == sl.META_COEF
      and all(c == sl.META_COEF for c in p["meta_model"]["coef"]))
check("an all-zero model is inactive", sl.sanitize(
    {"meta_model": {"active": True, "intercept": 0.3, "coef": [0.0] * 8}})["meta_model"]["active"] is False)
check("wrong-length model is discarded", sl.sanitize(
    {"meta_model": {"active": True, "coef": [1, 2]}})["meta_model"]["active"] is False)
check("the baseline is still the baseline", sl.is_prior(sl.PRIOR) and sl.is_prior({}) and sl.is_prior(None))
check("baseline exits match the level engine", sl.sanitize(sl.PRIOR)["exits"] == xl.sanitize(None)
      and sl.PRIOR["exits"] == xl.PRIOR)
check("grid bounds match the level engine", min(rp.GRID_A) >= xl.A_BOUNDS[0] and max(rp.GRID_A) <= xl.A_BOUNDS[1]
      and min(rp.GRID_B) >= xl.B_BOUNDS[0] and max(rp.GRID_B) <= xl.B_BOUNDS[1])
check("META_N matches the feature list", sl.META_N == len(de.META_FEATURES))
check("regime names agree across modules", tuple(sl.REGIMES) == tuple(de.REGIMES))

flat_idx = [((T0 - timedelta(days=400) + timedelta(days=i)).strftime("%Y-%m-%d"), 100.0) for i in range(760)]
res = sl.run_cycle(benchmark_series=flat_idx, today=TODAY)
check("full cycle runs with the replay store present", res["ok"], res)
st = sl.state_report()
check("state report lists every learner", st["ok"] and set(st["learners"]) >= {
    "signal_trust", "exits", "meta", "regime_weights", "challenger", "weights", "stb"}, st.get("error"))
check("state report carries replay status and baseline exits",
      isinstance(st.get("replay"), dict) and st["replay"]["rows"] > 0 and st["baseline"]["exits"] == xl.PRIOR)
json.dumps(st)
ap = sl.active_params(fresh=True)
check("engines can read the new parameter groups", all(k in ap for k in (
    "signal_trust", "exits", "regime_weights", "meta_model")))
sl.ENABLED = False
off = sl.active_params()
check("kill switch: baseline exits, no trust, no model", off["exits"] == xl.PRIOR
      and off["signal_trust"] == {} and off["meta_model"]["active"] is False and off["regime_weights"] == {})
sl.ENABLED = True

print(f"\ntest_learning_lab: {PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
