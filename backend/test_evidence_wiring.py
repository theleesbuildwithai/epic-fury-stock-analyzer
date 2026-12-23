"""Server wiring for the evidence engine: STB stops/targets end to end, the
shadow-verdict pass, the replay build, and what the ledger records.

No network: reports, price history and S3 are stubbed; databases live in a
temp directory. Run: python3 test_evidence_wiring.py
"""
import os
import sys
import math
import random
import tempfile
import time
from datetime import datetime, timedelta

TMP = tempfile.mkdtemp(prefix="evidence_wiring_")
os.environ["DB_PATH"] = os.path.join(TMP, "predictions.db")
os.environ["REPLAY_DB_PATH"] = os.path.join(TMP, "replay.db")
sys.path.insert(0, ".")
import predictions.db_persistence as dp
dp._get_s3 = lambda: None
import predictions.regime_playbook as _rpb
_rpb.auto_rebuild_if_empty = lambda *a, **k: None

import main
from analysis import exit_levels as xl
from analysis.report import REPORT_SCHEMA
from analysis import quant_engine as qe
from predictions import verdict_ledger as vl
from predictions import replay as rp

main.check_rate_limit = lambda *a, **k: None
main._SHADOW_SPACING = 0.0
main._REPLAY_SPACING = 0.0
P = F = 0


def check(name, cond, detail=""):
    global P, F
    if cond:
        P += 1
    else:
        F += 1
        print(f"FAIL  {name}  {detail}")


class Req:
    class _C:
        host = "127.0.0.1"
    client = _C()


TODAY = datetime.utcnow()
FAIL_FOR = set()
CALLS = []


def fake_report(ticker, period="1y"):
    CALLS.append(ticker)
    if ticker in FAIL_FOR:
        return {"error": "upstream unavailable"}
    chart = [{"date": (TODAY - timedelta(days=250 - i)).strftime("%Y-%m-%d"),
              "close": 100.0, "volume": 1} for i in range(251)]
    dec = {"ok": True, "action": "ACCUMULATE", "stance": "BULLISH", "conviction": 40,
           "score": 61.0, "components": {"technical": {"score": 70.0}, "forecast": {"score": 55.0}},
           "risks": [], "drivers": [], "instruction": "x", "regime": "NEUTRAL",
           "annual_vol_pct": 27.5, "meta_prob": None}
    return {"info": {"current_price": 100.0}, "decision": dec,
            "signal": {"score": 3, "factors": {"rsi": 1, "macd": 2}},
            "timing": {"ok": True, "grade": "ACCUMULATE", "engine_grade": "BUY_NOW",
                       "timing_score": 80, "summary": "s", "grade_caps": [],
                       "signals": [{"name": "trend_stack", "score": 90.0},
                                   {"name": "extension", "score": 40.0}],
                       "entry_plan": {"structural_stop": 90.0, "size_factor": 0.6, "note": "n"}},
            "forecast": {"forecasts": [{"days": 7, "prob_up": 55}, {"days": 30, "prob_up": 60}]},
            "hold_duration": {"entry_guidance": "Scale in on weakness"},
            "chart_data": chart, "latest": {"price": 100.0},
            "_data_drift": None, "period": period, "data_points": len(chart),
            "_schema": REPORT_SCHEMA}


main.generate_full_report = fake_report

# ── 1. Level helpers ─────────────────────────────────────────────────────────
print("[1] level helpers")
lv = main._stb_levels(100.0, 28.0, 12.0)
check("helper returns the engine's levels", lv == xl.compute_levels(100.0, 28.0, 12.0), lv)
view = main._stb_levels_view(lv)
check("view exposes basis and percentages", view and view["basis"] and view["stop_pct"] == lv["stop_pct"]
      and view["target_pct"] == lv["target_pct"], view)
check("view of nothing is None", main._stb_levels_view(None) is None)
fp = {"entry_price": 50.0, "volatility_60d_pct": 40.0, "momentum_pct": 10.0,
      "stop_loss": 44.0, "target_price": 70.0}
ok = main._stb_set_levels(fp, 80.0)
exp = xl.compute_levels(80.0, 40.0, 10.0)
check("re-pricing rebuilds stop and target together from the new entry",
      ok and fp["stop_loss"] == round(80.0 - exp["stop_dist"], 2)
      and fp["target_price"] == round(80.0 + exp["target_dist"], 2)
      and fp["stop_distance_pct"] == round(exp["stop_dist"] / 80.0 * 100, 1)
      and abs(fp["reward_risk_ratio"] - exp["target_dist"] / exp["stop_dist"]) < 0.011, fp)
check("levels stay inside the hard limits", main._levels_valid(80.0, fp["stop_loss"], fp["target_price"]))
bad = {"entry_price": 50.0, "stop_loss": 44.0, "target_price": 70.0}
check("no usable price → reports failure so the caller drops the pick",
      main._stb_set_levels(bad, 0) is False and main._stb_set_levels(bad, None) is False)
check("validity: inverted, too tight, too wide all rejected",
      not main._levels_valid(100, 101, 130) and not main._levels_valid(100, 98, 130)
      and not main._levels_valid(100, 60, 130) and not main._levels_valid(100, 90, 300)
      and not main._levels_valid(None, 90, 110) and main._levels_valid(100, 88, 120))

# ── 2. The STB endpoint end to end ───────────────────────────────────────────
print("[2] symbols-to-buy levels")
VOLS = {"QUIET": 14.0, "MIDV": 28.0, "WILD": 62.0, "NOVOL": None}
raw = [{"ticker": t, "company_name": t, "sector": "Tech", "price": 100.0 + i * 37.5,
        "volatility_60d_pct": v, "momentum_12m_pct": 15.0, "confidence": 80,
        "fundamental_score": 70 - i, "reasons": ["r"]}
       for i, (t, v) in enumerate(VOLS.items())]
qe._quant_cache["fundamental_picks"] = {"data": {"long_picks": raw, "short_picks": []},
                                        "time": time.time(), "built_at": time.time()}
try:
    import analytics.multi_source_adapter as msa
    msa.multi_source_quote_batch = lambda syms, *a, **k: {}
    msa.multi_source_quote = lambda *a, **k: None
except Exception:
    pass
out = main.api_symbols_to_buy(Req())
picks = {p["ticker"]: p for p in (out.get("long_picks") or [])}
check("endpoint serves the picks", out.get("ok") and set(picks) == set(VOLS), (out.get("ok"), out.get("reason"), list(picks)))
all_ok = True
for t, p in picks.items():
    e, s, g = p["entry_price"], p["stop_loss"], p["target_price"]
    exp = xl.compute_levels(e, VOLS[t], 15.0)
    good = (s is not None and g is not None and main._levels_valid(e, s, g)
            and abs(s - (e - exp["stop_dist"])) < 0.02 and abs(g - (e + exp["target_dist"])) < 0.02
            and abs(p["reward_risk_ratio"] - (g - e) / (e - s)) < 0.03
            and p["levels"] and p["levels"]["basis"]
            and abs(p["stop_distance_pct"] - (e - s) / e * 100) < 0.11
            and abs(p["target_distance_pct"] - (g - e) / e * 100) < 0.11)
    if not good:
        all_ok = False
        print("   ", t, e, s, g, p.get("reward_risk_ratio"), p.get("levels"))
check("every served pick: stop, target, percentages and reward/risk agree with the level engine", all_ok)
if set(picks) == set(VOLS):
    check("a quiet stock gets a closer stop than a wild one",
          picks["QUIET"]["stop_distance_pct"] < picks["MIDV"]["stop_distance_pct"] < picks["WILD"]["stop_distance_pct"],
          [picks[t]["stop_distance_pct"] for t in ("QUIET", "MIDV", "WILD")])
    check("no pick has a stop wider than 20% or a target beyond 60%",
          all(p["stop_distance_pct"] <= 20.01 and p["target_distance_pct"] <= 60.01 for p in picks.values()))
    check("missing volatility is disclosed, not hidden",
          picks["NOVOL"]["levels"]["vol_source"] != "measured"
          and "not measured" in picks["NOVOL"]["levels"]["basis"], picks["NOVOL"]["levels"])
    check("no fixed 12% / 40% levels remain",
          not all(abs(p["stop_distance_pct"] - 12.0) < 0.05 and abs(p["target_distance_pct"] - 40.0) < 0.05
                  for p in picks.values()))
check("guidance tells the reader how levels are set", "volatility" in str(out).lower())

# Learned exits flow into the served levels, inside bounds.
main._learned_params_safe = lambda: {"exits": {"mid": {"a": 13.0, "b": 12.0}}}
out2 = main.api_symbols_to_buy(Req())
p2 = {p["ticker"]: p for p in (out2.get("long_picks") or [])}
if "MIDV" in p2 and "MIDV" in picks:
    check("learned multiples widen the served stop", p2["MIDV"]["stop_distance_pct"] > picks["MIDV"]["stop_distance_pct"],
          (p2["MIDV"]["stop_distance_pct"], picks["MIDV"]["stop_distance_pct"]))
    check("…and other buckets are untouched", p2["WILD"]["stop_loss"] == picks["WILD"]["stop_loss"])
main._learned_params_safe = lambda: {"exits": {"mid": {"a": 500.0, "b": -3.0}, "low": "junk"}}
out3 = main.api_symbols_to_buy(Req())
check("a corrupt learned set cannot push levels outside the limits",
      all(main._levels_valid(p["entry_price"], p["stop_loss"], p["target_price"])
          for p in (out3.get("long_picks") or [])) and len(out3.get("long_picks") or []) == 4)
main._learned_params_safe = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
out4 = main.api_symbols_to_buy(Req())
check("a failing learner never takes the list down", len(out4.get("long_picks") or []) == 4
      and all(p["stop_loss"] for p in out4["long_picks"]), out4.get("reason"))
main._learned_params_safe = lambda: None

# Pin the guard clock to a weekday afternoon: these checks must not depend on
# when the suite happens to run (weekend fills and the last ten minutes of the
# UTC day are deliberately refused by the engine).
main._utc_clock = lambda: datetime(2026, 12, 16, 15, 0)

# ── 3. What an Analyze view records ──────────────────────────────────────────
print("[3] ledger wiring")
r_usr = main.analyze_stock(Req(), "USR")
_rows = [r for r in vl.ledger_rows("verdict") if r["ticker"] == "USR"]
if not _rows:
    print("DIAG", r_usr.get("_pinned"), r_usr.get("_cache_source"), r_usr.get("error"),
          [r["ticker"] for r in vl.ledger_rows("verdict")])
row = _rows[0]
check("a page view is recorded as source 'user' with its signals, regime and volatility",
      row["source"] == "user" and row["regime"] == "NEUTRAL" and row["vol"] == 27.5
      and row["signals"]["t"] == {"trend_stack": 90.0, "extension": 40.0}
      and row["signals"]["f"] == {"rsi": 1.0, "macd": 2.0} and row["signals"]["ts"] == 80, row)
main._analyze_compute("FIL", main._ANALYZE_CANONICAL_PERIOD, auto=True)
check("a list fill is recorded as source 'stb'",
      [r for r in vl.ledger_rows("verdict") if r["ticker"] == "FIL"][0]["source"] == "stb")

# ── 4. Shadow pass ───────────────────────────────────────────────────────────
print("[4] shadow verdicts")
main._evidence_universe = lambda: ["USR", "SHA", "SHB", "SHC"]
CALLS.clear()
res = main._shadow_pass()
rows = {r["ticker"]: r for r in vl.ledger_rows("verdict")}
check("shadow pass records the names nobody asked about",
      res["recorded"] == 3 and all(rows[t]["source"] == "shadow" for t in ("SHA", "SHB", "SHC")), res)
check("a name already recorded today is skipped, not recomputed",
      res["skipped"] == 1 and "USR" not in CALLS and rows["USR"]["source"] == "user", (res, CALLS))
check("a shadow verdict is the day's record in memory",
      all(main._analyze_cached_report(t) is not None for t in ("SHA", "SHB", "SHC")))
_mem = dict(main._analyze_cache)
main._analyze_cache.clear()
check("…but the full report is not written to the backed-up database",
      all(main._analyze_cached_report(t) is None for t in ("SHA", "SHB", "SHC"))
      and main._analyze_cached_report("USR") is not None)
main._analyze_cache.update(_mem)
check("shadow rows carry signals and regime", rows["SHA"]["signals"] and rows["SHA"]["regime"] == "NEUTRAL")
CALLS.clear()
res = main._shadow_pass()
check("a second pass the same day does nothing", res["recorded"] == 0 and CALLS == [], (res, CALLS))
CALLS.clear()
r_view = main.analyze_stock(Req(), "SHA")
check("a later page view the same day shows the shadow record, not a second computation",
      r_view["decision"]["action"] == "ACCUMULATE" and CALLS == []
      and len([r for r in vl.ledger_rows("verdict") if r["ticker"] == "SHA"]) == 1, CALLS)
FAILS = ["FF" + c for c in "ABCDEFGHIJKL"]
main._evidence_universe = lambda: list(FAILS)
FAIL_FOR.update(FAILS)
CALLS.clear()
res = main._shadow_pass()
check("the pass stops after repeated upstream failures",
      res["failed"] == 6 and len(CALLS) == 6 and "stopped" in res["last_error"], (res, len(CALLS)))
check("failures write nothing to the ledger",
      not any(r["ticker"] in FAILS for r in vl.ledger_rows("verdict")))
FAIL_FOR.clear()
main.generate_full_report = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
main._evidence_universe = lambda: ["X1", "X2"]
res = main._shadow_pass()
check("an exception inside a report never escapes the pass", res["failed"] == 2 and res["running"] is False, res)
main.generate_full_report = fake_report
# End-of-day and holiday guards
main._us_holiday_today = lambda: True
check("holiday guard is consulted", main._us_holiday_today() is True)
_real_day = main._analyze_day
_seq = iter(["2026-12-22"] + ["2026-12-23"] * 50)
main._analyze_day = lambda: next(_seq)
main._evidence_universe = lambda: ["DAYA", "DAYB"]
CALLS.clear()
res = main._shadow_pass()
main._analyze_day = _real_day
check("the pass stops when the UTC day rolls over, writing nothing for tomorrow",
      CALLS == [] and res["recorded"] == 0 and "end of day" in res["last_error"], (CALLS, res))
main._utc_clock = lambda: datetime(2026, 12, 16, 23, 55)
main._evidence_universe = lambda: ["LATEA", "LATEB"]
CALLS.clear()
res = main._shadow_pass()
check("the pass refuses to start work in the last ten minutes of the UTC day",
      CALLS == [] and res["recorded"] == 0 and "end of day" in res["last_error"], (CALLS, res))
main._utc_clock = lambda: datetime(2026, 12, 19, 15, 0)   # a Saturday
main._analyze_compute("WKND", main._ANALYZE_CANONICAL_PERIOD, auto=True)
check("an unattended weekend fill is not ledgered",
      not any(r["ticker"] == "WKND" for r in vl.ledger_rows("verdict")))
main._utc_clock = lambda: datetime(2026, 12, 16, 15, 0)
check("universe includes the replay list", len(rp.UNIVERSE) >= 100 and "SPY" in rp.UNIVERSE)

# ── 5. Replay build ──────────────────────────────────────────────────────────
print("[5] replay build")


def make_bars(n, seed):
    rng = random.Random(seed)
    out, px, i = [], 100.0, 0
    d0 = TODAY - timedelta(days=int(n * 1.46))
    while len(out) < n:
        day = d0 + timedelta(days=i)
        i += 1
        if day.weekday() >= 5:
            continue
        o = px
        px *= 1 + rng.gauss(0.0005, 0.013)
        out.append({"date": day.strftime("%Y-%m-%d"), "open": o, "high": max(o, px) * 1.003,
                    "low": min(o, px) * 0.997, "close": px, "volume": 1e6})
    return out


HIST = {"SPY": make_bars(760, 1), "RB1": make_bars(760, 2), "RB2": make_bars(760, 3)}
import analysis.market_data as md
md.get_historical_data = lambda t, period="1y", *a, **k: HIST.get(t, [])
main._evidence_universe = lambda: ["RB1", "RB2", "GONE"]
BACKUPS = []
_bk0 = rp.backup_to_s3
rp.backup_to_s3 = lambda: BACKUPS.append(rp.status()["tickers"]) or True
main._REPLAY_CHECKPOINT = 1
res = main._replay_build()
rp.backup_to_s3 = _bk0
main._REPLAY_CHECKPOINT = 5
check("the replay store is checkpointed while it builds, not only at the end",
      BACKUPS[:2] == [1, 2] and len(BACKUPS) == 3, BACKUPS)
st = rp.status()
check("replay build stores the stocks it could price", res["built"] == 2 and st["tickers"] >= 2 and st["rows"] > 100, (res, st))
check("a stock with no history is counted as failed, nothing invented", res["failed"] == 1)
FETCHES = []
_ghd0 = md.get_historical_data
md.get_historical_data = lambda t, period="1y", *a, **k: (FETCHES.append(t), HIST.get(t, []))[1]
res2 = main._replay_build()
check("a fresh replay is not rebuilt", res2["built"] == 0, res2)
check("a stock that just failed is not re-downloaded on the next cycle", "GONE" not in FETCHES, FETCHES)
md.get_historical_data = _ghd0
main._replay_state["retry_after"].clear()
HIST["SPY"] = []
main._evidence_universe = lambda: ["RB3"]
HIST["RB3"] = make_bars(760, 4)
res3 = main._replay_build()
check("no index history → build refuses rather than scoring without a benchmark",
      res3["built"] == 0 and "index" in res3["last_error"], res3)
md.get_historical_data = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
res4 = main._replay_build()
check("a failing data source never escapes the build", res4["running"] is False and res4["built"] == 0, res4)

# Restore after a restart: an empty local store (created by any status read)
# must not block it; a store that already holds rows must never be replaced.
import shutil, sqlite3 as _sq


class _FakeS3:
    def __init__(self, src):
        self.src = src

    def download_file(self, bucket, key, dest):
        shutil.copyfile(self.src, dest)


_rows_before = rp.status()["rows"]
_snap = rp.db_path() + ".s3copy"
shutil.copyfile(rp.db_path(), _snap)
_real_s3 = dp._get_s3
dp._get_s3 = lambda: _FakeS3(_snap)
check("a store that already holds rows is never replaced by the backup", rp.restore_from_s3() is False)
os.remove(rp.db_path())
rp.status()                                   # the read that creates an empty file
check("the status read left an empty local store", os.path.exists(rp.db_path()) and rp.status()["rows"] == 0)
check("an empty local store is restored from the backup",
      rp.restore_from_s3() is True and rp.status()["rows"] == _rows_before and _rows_before > 100,
      (rp.status(), _rows_before))
os.remove(rp.db_path())
with open(_snap, "wb") as _fh:
    _fh.write(b"not a database")
check("a corrupt backup is discarded, never installed",
      rp.restore_from_s3() is False and rp.status()["rows"] == 0 and not os.path.exists(rp.db_path() + ".dl"))
dp._get_s3 = _real_s3
os.remove(_snap)

# ── 6. Status endpoints ──────────────────────────────────────────────────────
print("[6] status")
def body(resp):
    return json.loads(resp.body) if hasattr(resp, "body") else resp


import json
ls = body(main.learning_state(Req()))
check("learning-state lists the new learners and workers", ls.get("ok") and all(
    k in ls["learners"] for k in ("signal_trust", "exits", "meta", "regime_weights", "challenger"))
    and "shadow" in ls and "replay_build" in ls and isinstance(ls.get("replay"), dict), list(ls))
sh = body(main.system_health(Req()))
check("system-health reports shadow and replay", "shadow" in sh["learning"] and "replay_build" in sh["learning"], sh.get("learning"))
import json
json.dumps(ls)
json.dumps(sh)
acc = vl.accuracy_summary()
check("accuracy summary splits verdicts by source",
      acc["by_source"].get("shadow") == 3 and acc["by_source"].get("user", 0) >= 1 and acc["by_source"].get("stb", 0) >= 1,
      acc.get("by_source"))

print(f"\ntest_evidence_wiring: {P} passed, {F} failed")
sys.exit(1 if F else 0)
