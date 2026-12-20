"""One record per ticker per day: the analyze cache, ledger and STB wiring.

No network: the report generator and S3 are stubbed, the database lives in a
temp directory. Run: python3 test_unified_record.py
"""
import os
import sys
import json
import shutil
import tempfile
from datetime import datetime, timedelta

TMP = tempfile.mkdtemp(prefix="unified_record_")
os.environ["DB_PATH"] = os.path.join(TMP, "predictions.db")
sys.path.insert(0, ".")
import predictions.db_persistence as dp
dp._get_s3 = lambda: None
# A fresh database would otherwise start a background market-data rebuild.
import predictions.regime_playbook as _rp
_rp.auto_rebuild_if_empty = lambda *a, **k: None

import main
from analysis.report import REPORT_SCHEMA
from predictions import verdict_ledger as vl
from predictions.earnings_cache import save_next_earnings

main.check_rate_limit = lambda *a, **k: None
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


CALLS = []
MODE = {"action": "ACCUMULATE", "ok": True, "drift": None, "price": 100.0}
TODAY = datetime.utcnow()


def fake_report(ticker, period="1y"):
    CALLS.append((ticker, period))
    n = {"1y": 250, "5y": 1250}.get(period, 250)
    chart = [{"date": (TODAY - timedelta(days=n - i)).strftime("%Y-%m-%d"),
              "close": MODE["price"], "volume": 1} for i in range(n + 1)]
    action = MODE["action"] if period == "1y" else "REDUCE"
    dec = ({"ok": True, "action": action, "stance": "BULLISH", "conviction": 40,
            "score": 61.0, "components": {}, "risks": [], "drivers": [],
            "instruction": "x"} if MODE["ok"] else {"ok": False, "action": "UNRATED"})
    grade = {"BUY": "BUY_NOW", "ACCUMULATE": "ACCUMULATE"}.get(action, "WAIT")
    return {"info": {"current_price": MODE["price"]}, "decision": dec,
            "timing": {"ok": True, "grade": grade, "engine_grade": "BUY_NOW",
                       "timing_score": 80, "summary": "s", "grade_caps": [],
                       "entry_plan": {"structural_stop": MODE["price"] * 0.9,
                                      "size_factor": 0.6, "note": "n"}},
            "forecast": {"forecasts": [{"days": 30, "prob_up": 60}]},
            "hold_duration": {"entry_guidance": "Scale in on weakness"},
            "chart_data": chart, "latest": {"price": MODE["price"]},
            "_data_drift": MODE["drift"], "period": period, "data_points": len(chart),
            "_schema": REPORT_SCHEMA}


main.generate_full_report = fake_report


def ledger(t):
    return [r for r in vl.ledger_rows("verdict") if r["ticker"] == t]


# 1. Computed once, then served from the record
r1 = main.analyze_stock(Req(), "AAA")
r2 = main.analyze_stock(Req(), "AAA")
check("one computation for two requests", CALLS == [("AAA", "1y")], CALLS)
check("second request is cached", r2.get("_cache_source") in ("memory", "persistent"), r2.get("_cache_source"))
check("same verdict both times", r1["decision"]["action"] == r2["decision"]["action"] == "ACCUMULATE")
check("ledger row written once", len(ledger("AAA")) == 1, ledger("AAA"))
check("record pinned", r1.get("_pinned") is True)

# 2. Survives a restart (memory wiped) without recomputing
main._analyze_cache.clear()
r3 = main.analyze_stock(Req(), "AAA")
check("served from SQLite after a restart", r3.get("_cache_source") == "persistent" and len(CALLS) == 1, (r3.get("_cache_source"), CALLS))
check("cache age reflects the original compute", r3.get("_cache_age_seconds") is not None)

# 3. Another chart period adopts the canonical verdict and is never ledgered
r5 = main.analyze_stock(Req(), "AAA", period="5y")
check("5y shows the canonical verdict", r5["decision"]["action"] == "ACCUMULATE", r5["decision"])
check("5y keeps its own read for reference", r5.get("period_decision", {}).get("action") == "REDUCE")
check("5y shows the canonical entry call", r5["timing"]["grade"] == "ACCUMULATE")
check("5y has its own chart", len(r5["chart_data"]) > len(r3["chart_data"]))
check("5y adds no ledger row", len(ledger("AAA")) == 1)
CALLS.clear()
r5b = main.analyze_stock(Req(), "BBB", period="5y")
check("5y first computes the canonical record", CALLS == [("BBB", "1y"), ("BBB", "5y")], CALLS)
check("only the canonical verdict is ledgered", [x["action"] for x in ledger("BBB")] == ["ACCUMULATE"], ledger("BBB"))

# 4. Side fetches (benchmarks for another page) never touch the ledger
main.analyze_stock(Req(), "SPY", period="1y", side=1)
check("side fetch is not ledgered", ledger("SPY") == [])
check("side fetch is still cached", main._analyze_cached_report("SPY") is not None)

# 5. Degraded computes are served but never pinned or ledgered
for label, patch in (("withheld verdict", {"ok": False}), ("rescaled series", {"drift": {"drift_pct": 9}}),
                     ("zero price", {"price": 0.0})):
    MODE.update(action="ACCUMULATE", ok=True, drift=None, price=100.0); MODE.update(patch)
    t = "D" + label[:2].upper().replace(" ", "X")
    rr = main.analyze_stock(Req(), t)
    check(f"{label}: served", isinstance(rr, dict) and "decision" in rr)
    check(f"{label}: not ledgered", ledger(t) == [], ledger(t))
    main._analyze_cache.clear()
    check(f"{label}: not pinned for the day", main._analyze_cached_report(t) is None)
MODE.update(action="ACCUMULATE", ok=True, drift=None, price=100.0)

# 6. A record written by older rules is not served
from predictions.models import set_trading_state
old = fake_report("OLD"); old["_schema"] = 1; old["decision"]["action"] = "BUY"
set_trading_state(f"analyze:OLD:1y:{main._analyze_day()}", json.dumps(old))
CALLS.clear()
ro = main.analyze_stock(Req(), "OLD")
check("old-rules record is recomputed", ("OLD", "1y") in CALLS and ro["decision"]["action"] == "ACCUMULATE", (CALLS, ro["decision"]))

# 7. Serve-time earnings gate
MODE["action"] = "BUY"
rb = main.analyze_stock(Req(), "EEE")
check("BUY before the earnings date is known", rb["decision"]["action"] == "BUY")
save_next_earnings("EEE", (TODAY + timedelta(days=3)).strftime("%Y-%m-%d"))
rg = main.analyze_stock(Req(), "EEE")
check("earnings inside 7d lowers the served verdict to HOLD", rg["decision"]["action"] == "HOLD" and rg["decision"]["earnings_blackout"], rg["decision"])
check("entry call follows the gated verdict", rg["timing"]["grade"] == "WAIT", rg["timing"]["grade"])
check("entry guidance follows", rg["hold_duration"]["entry_guidance"] == "Do not add here")
main._analyze_cache.clear()
check("gate persists across a restart", main.analyze_stock(Req(), "EEE")["decision"]["action"] == "HOLD")
MODE["action"] = "ACCUMULATE"

# 8. analyze-extras returns the record's entry call (earnings upstreams stubbed)
import types
import predictions.earnings_drift as _ed
_ed._fetch_earnings_dates = lambda t, lookback_quarters=8: []
_real_yf = sys.modules.get("yfinance")
_fake_yf = types.ModuleType("yfinance")
def _no_net(*a, **k):
    raise RuntimeError("network disabled in tests")
_fake_yf.Ticker = _no_net
sys.modules["yfinance"] = _fake_yf
ex = main.analyze_extras(Req(), "AAA")
check("extras timing comes from the record", ex.get("timing_source") == "record" and ex["timing"]["grade"] == "ACCUMULATE", ex.get("timing"))
check("extras reports the verdict", ex.get("verdict_action") == "ACCUMULATE")
exn = main.analyze_extras(Req(), "NOPE")
check("extras without a record never shows a buy", exn.get("timing") is None or exn["timing"].get("grade") not in ("BUY_NOW", "ACCUMULATE"), exn.get("timing"))

if _real_yf is not None:
    sys.modules["yfinance"] = _real_yf

# 9. STB picks take the record's verdict; missing records are queued, not guessed
queued = []
main._stb_fill_enqueue = lambda tickers, force=False: queued.append((list(tickers or []), force))
raw = {"ok": True, "grade": "BUY_NOW", "timing_score": 90, "summary": "clean", "grade_caps": [],
       "entry_plan": {"structural_stop": 90.0, "size_factor": 1.0, "note": "Full size."}}
picks = [{"ticker": "AAA", "entry_price": 100.5, "timing": dict(raw), "confidence": 90, "reasons": ["Entry timing clean — x"]},
         {"ticker": "QQQQ", "entry_price": 50.0, "timing": dict(raw), "confidence": 88, "reasons": []},
         {"ticker": "BBB", "entry_price": 110.0, "timing": dict(raw), "confidence": 80, "reasons": []}]
out, v = main._stb_unify_served(picks)
by = {p["ticker"]: p for p in out}
check("STB entry call == Analyze entry call", by["AAA"]["timing"]["grade"] == r1["timing"]["grade"] == "ACCUMULATE")
check("STB verdict == Analyze verdict", by["AAA"]["system_verdict"]["action"] == r1["decision"]["action"])
check("no record -> withheld", by["QQQQ"]["timing"]["grade"] == "WAIT" and by["QQQQ"]["verdict_state"] == "pending")
check("price moved 10% -> withheld until re-graded", by["BBB"]["verdict_state"] == "stale" and by["BBB"]["timing"]["grade"] == "WAIT")
check("missing record queued", (["QQQQ"], False) in queued, queued)
check("stale record queued for a forced re-grade", (["BBB"], True) in queued, queued)
check("counts", v == {"ready": 1, "pending": 2, "total": 3, "gated": []}, v)
if TODAY.weekday() < 5:
    rows = [x for x in vl.ledger_rows("stb")]
    check("pick ledger row written for the ready pick only", [x["ticker"] for x in rows] == ["AAA"], rows)
    check("pick ledger records the shown call", rows and rows[0]["entry_call"] == "ACCUMULATE" and rows[0]["system_action"] == "ACCUMULATE", rows)
    main._stb_unify_served(picks)
    check("pick ledger row written once", len(vl.ledger_rows("stb")) == 1)

# 10. Unify failure is fail-closed
import analysis.stb_unify as su
_orig = su.unify_picks
su.unify_picks = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
out, v = main._stb_unify_served(picks)
su.unify_picks = _orig
check("unify failure withholds every entry call", all((p["timing"] or {}).get("grade") == "WAIT" for p in out) and v["ready"] == 0, [p["timing"] for p in out][:1])

# 11. Housekeeping + read endpoints
set_trading_state("analyze:XOLD:1y:2026-01-05", "{}")
set_trading_state("analyze_extras:XOLD:2026-01-05", "{}")
set_trading_state("portfolio_cash", "123")
vl.record_verdict("PEND", {"ok": True, "action": "HOLD", "score": 50}, price=10.0, date="2026-01-02")
main.get_historical_data = lambda *a, **k: []
import analysis.market_data as md
md.get_historical_data = lambda *a, **k: []
main._sweep_verdict_ledger()
from predictions.models import get_trading_state
check("old day records pruned", get_trading_state("analyze:XOLD:1y:2026-01-05", "") == "" and get_trading_state("analyze_extras:XOLD:2026-01-05", "") == "")
check("unrelated state untouched", get_trading_state("portfolio_cash", "") == "123")
check("today's record kept", main._analyze_cached_report("AAA") is not None)
lr = main.verdict_ledger_rows(Req(), table="verdict")
check("ledger endpoint returns rows", lr["ok"] and lr["count"] >= 3)
ls = main.verdict_ledger_rows(Req(), table="stb")
check("stb ledger endpoint ok", ls["ok"])
acc = main.decision_accuracy(Req())
check("accuracy includes stb picks", isinstance(acc, dict) and "stb_picks" in acc, list(acc)[:8] if isinstance(acc, dict) else acc)
sh = main.system_health(Req())
check("health reports persistence + ledgers", sh.get("persistence") is not None and sh.get("stb_ledger") is not None and "stb_fill" in sh, list(sh))
json.dumps([lr, ls, acc, sh, r5, rg], default=str)

shutil.rmtree(TMP, ignore_errors=True)
print("=" * 60)
print(f"RESULT: {P} passed, {F} failed")
print("=" * 60)
sys.stdout.flush()
os._exit(1 if F else 0)
