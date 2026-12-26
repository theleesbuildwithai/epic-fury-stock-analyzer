"""
Standalone verification for the event-intelligence round.

Covers:
  1. event_taxonomy.classify_headlines — detection, recency, garbage safety
  2. event_taxonomy.assess_conflict_theaters — theater detection, tiers, escalation
  3. event_taxonomy.get_event_read — bounded adjustment, systemic alert, fail-safe
  4. news_sentiment recency discipline — steeper decay, 48h cutoff values
  5. decision_engine events wiring — bounded tilt, fail-safe when absent

No pytest dependency — run directly:  python3 test_event_taxonomy.py
"""

import sys

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def h(title, age=2.0):
    return {"title": title, "age_hours": age, "source": "CNBC"}


# ─────────────────────────────────────────────────────────────────────────────
print("\n[1] event_taxonomy.classify_headlines")
from analysis.event_taxonomy import (
    classify_headlines, assess_conflict_theaters, get_event_read,
    EVENT_CLASSES, CONFLICT_THEATERS, _MAX_ADJUSTMENT,
)

# 1a. Outage detection
dets = classify_headlines([h("Microsoft cloud outage disrupts services worldwide")])
check("1a cloud outage detected", any(d["class"] == "TECH_OUTAGE" for d in dets))

# 1b. Aviation detection
dets = classify_headlines([h("FAA orders nationwide ground stop after system failure")])
classes = {d["class"] for d in dets}
check("1b aviation disruption detected", "AVIATION_DISRUPTION" in classes)

# 1c. Security threat detected AND carries zero index impact (history: noise)
dets = classify_headlines([h("Bomb threat forces evacuation near Capitol in DC")])
sec = next((d for d in dets if d["class"] == "SECURITY_THREAT"), None)
check("1c bomb threat classified", sec is not None)
check("1d bomb threat index impact is 0", sec and sec["index_impact"] == 0.0)

# 1e. IPO detection is a positive signal
dets = classify_headlines([h("Anthropic files for IPO seeking record valuation")])
ipo = next((d for d in dets if d["class"] == "IPO_ACTIVITY"), None)
check("1e IPO filing classified", ipo is not None)
check("1f IPO impact positive", ipo and ipo["index_impact"] > 0)

# 1g. Recency: old headline counts but not as recent
dets = classify_headlines([h("Ransomware cyberattack shuts major pipeline", age=40.0)])
cyb = next((d for d in dets if d["class"] == "CYBER_INFRA_ATTACK"), None)
check("1g old headline detected, recent_count 0", cyb and cyb["count"] == 1 and cyb["recent_count"] == 0)

# 1h. Garbage safety
check("1h garbage input → empty", classify_headlines(None) == [] and classify_headlines([{}, {"title": 5}, "x"]) == [])

# 1i. Every class has required profile fields
ok = all(all(k in m for k in ("label", "keywords", "tier", "index_impact", "note", "precedent", "watch"))
         for m in EVENT_CLASSES.values())
check("1i all event classes carry full historical profiles", ok)

# ─────────────────────────────────────────────────────────────────────────────
print("\n[2] event_taxonomy.assess_conflict_theaters")

# 2a. Taiwan headline → systemic theater detected
th = assess_conflict_theaters([h("China launches military drills around Taiwan strait")])
tw = next((t for t in th if t["key"] == "taiwan_strait"), None)
check("2a taiwan theater detected", tw is not None)
check("2b taiwan tier SYSTEMIC", tw and tw["tier"] == "SYSTEMIC")
check("2c escalation flagged (drill... 'strike' terms)", tw and isinstance(tw["escalating"], bool))

# 2d. Middle East with escalation term
th = assess_conflict_theaters([h("Israel launches air strike on Hezbollah targets in Lebanon")])
me = next((t for t in th if t["key"] == "middle_east"), None)
check("2d middle east detected + escalating", me is not None and me["escalating"] is True)
check("2e channels present", me and "crude oil" in me["channels"])

# 2f. Contained theater stays contained
th = assess_conflict_theaters([h("Fighting intensifies in Sudan as conflict spreads")])
af = next((t for t in th if t["key"] == "africa"), None)
check("2f sudan → CONTAINED tier", af is not None and af["tier"] == "CONTAINED")

# 2g. Systemic theaters sort first
th = assess_conflict_theaters([
    h("Sudan conflict escalates with new offensive"),
    h("Chinese warships circle Taiwan in new drills"),
])
check("2g SYSTEMIC sorts first", th and th[0]["key"] == "taiwan_strait")

# 2h. Every theater has required fields
ok = all(all(k in t for k in ("key", "name", "tier", "terms", "channels", "read"))
         for t in CONFLICT_THEATERS)
check("2h registry entries complete", ok)
check("2i registry tiers valid", all(t["tier"] in ("SYSTEMIC", "REGIONAL", "CONTAINED") for t in CONFLICT_THEATERS))

# ─────────────────────────────────────────────────────────────────────────────
print("\n[3] event_taxonomy.get_event_read")

# 3a. Neutral on empty
r = get_event_read([])
check("3a empty tape → neutral", r["ok"] and r["market_adjustment"] == 0.0 and r["events"] == [])

# 3b. Bomb threat alone moves nothing
r = get_event_read([h("Bomb threat prompts evacuation of federal building in DC")])
check("3b bomb threat → zero adjustment", r["market_adjustment"] == 0.0)
check("3c but IS acknowledged on the tape", any(e["class"] == "SECURITY_THREAT" for e in r["events"]))

# 3d. Adjustment is hard-capped even under a flood of bad events
flood = []
for kw_title in ["Terror attack kills dozens in city center",
                 "Terrorist attack claimed by militant group",
                 "Emergency rate cut announced at unscheduled meeting",
                 "Fed intervenes with emergency meeting on markets",
                 "Pandemic declared as outbreak spreads to US",
                 "Ransomware cyberattack cripples hospital systems",
                 "Massive cloud outage takes down services",
                 "FAA ground stop orders flights grounded nationwide"]:
    flood.append(h(kw_title))
r = get_event_read(flood)
check("3d adjustment capped at -6", -_MAX_ADJUSTMENT <= r["market_adjustment"] <= _MAX_ADJUSTMENT,
      f"got {r['market_adjustment']}")
check("3e notes present and bounded", 0 < len(r["notes"]) <= 5)

# 3f. Systemic alert: 2+ fresh escalating Taiwan headlines
r = get_event_read([
    h("Chinese military drills simulate blockade of Taiwan"),
    h("PLA drill fires missile over Taiwan strait"),
])
check("3f systemic alert on fresh Taiwan escalation", r["systemic_alert"] is True)
check("3g systemic alert tilts negative", r["market_adjustment"] < 0)

# 3h. IPO tape alone tilts positive but small
r = get_event_read([h("Anthropic files for IPO on Nasdaq")])
check("3h IPO tilt positive and small", 0 < r["market_adjustment"] <= 2.0)

# 3i. Fail-safe on garbage
r = get_event_read("not a list")
check("3i garbage → neutral ok read", r["ok"] and r["market_adjustment"] == 0.0)

# ─────────────────────────────────────────────────────────────────────────────
print("\n[4] news_sentiment recency discipline")
from analysis.news_sentiment import (
    _recency_weight, _STALE_CUTOFF_HOURS, _GEO_MAX_AGE_HOURS, _UNKNOWN_AGE,
)

check("4a <1h weight 2.0", _recency_weight(0.5) == 2.0)
check("4b <6h weight 1.5", _recency_weight(3) == 1.5)
check("4c <24h weight 1.0", _recency_weight(12) == 1.0)
check("4d 24-36h decays to 0.5", _recency_weight(30) == 0.5)
check("4e 36-48h decays to 0.25", _recency_weight(40) == 0.25)
check("4f >=48h weight 0 (dead)", _recency_weight(60) == 0.0 and _recency_weight(200) == 0.0)
check("4g undated headline carries no weight", _recency_weight(_UNKNOWN_AGE) == 0.0)
check("4h constants sane", _GEO_MAX_AGE_HOURS < _STALE_CUTOFF_HOURS <= 72)

# get_event_intelligence shape without network (monkeypatch the fetcher)
import analysis.news_sentiment as ns
_orig = ns.get_market_news
ns.get_market_news = lambda: {"headlines": [h("Bomb threat forces evacuation in DC")]}
ns._news_cache.pop("event_intel", None)
try:
    intel = ns.get_event_intelligence()
    check("4i get_event_intelligence shape", all(k in intel for k in
          ("events", "theaters", "systemic_alert", "market_adjustment", "notes")))
    check("4j intelligence acknowledges the threat, scores it 0",
          intel["market_adjustment"] == 0.0 and len(intel["events"]) >= 1)
finally:
    ns.get_market_news = _orig
    ns._news_cache.pop("event_intel", None)

# ─────────────────────────────────────────────────────────────────────────────
print("\n[5] decision_engine events wiring")
from analysis.decision_engine import make_decision, market_decision

base_info = {"current_price": 100.0, "sector": "Technology"}

# 5a. No events arg → unchanged behavior
d0 = make_decision(info=base_info)
check("5a backward compatible without events", d0["ok"] and d0["action"] in ("HOLD", "ACCUMULATE"))

# 5b. Neutral events → identical macro component
d1 = make_decision(info=base_info, events={"market_adjustment": 0.0, "notes": []})
check("5b zero adjustment → same macro score",
      d1["components"]["macro_geo"] == d0["components"]["macro_geo"])

# 5c. Negative events reduce macro component, bounded
d2 = make_decision(info=base_info, events={"market_adjustment": -6.0,
                                           "notes": ["Systemic theater escalating"]})
check("5c negative tilt lowers macro", d2["components"]["macro_geo"] < d0["components"]["macro_geo"])
check("5d tilt bounded to 6", d0["components"]["macro_geo"] - d2["components"]["macro_geo"] <= 6.01)

# 5e. Oversized/garbage adjustment is clamped, never crashes
d3 = make_decision(info=base_info, events={"market_adjustment": -500})
check("5e oversized clamped", d0["components"]["macro_geo"] - d3["components"]["macro_geo"] <= 6.01)
d4 = make_decision(info=base_info, events={"market_adjustment": float("nan"), "notes": "x"})
check("5f NaN/garbage events → neutral", d4["components"]["macro_geo"] == d0["components"]["macro_geo"])
d5 = make_decision(info=base_info, events="garbage")
check("5g non-dict events → neutral", d5["components"]["macro_geo"] == d0["components"]["macro_geo"])

# 5h. Risk note surfaces on negative tilt
check("5h risk note surfaced", any("Systemic" in r for r in d2["risks"]))

# 5i. market_decision accepts events, bounded
m0 = market_decision(market_sentiment={"score": 0.0, "label": "Neutral"})
m1 = market_decision(market_sentiment={"score": 0.0, "label": "Neutral"},
                     events={"market_adjustment": -6.0, "notes": ["Event risk"]})
check("5i market stance tilts down", m1["score"] < m0["score"])
check("5j market tilt bounded", m0["score"] - m1["score"] <= 6.01)
m2 = market_decision(market_sentiment={"score": 0.0, "label": "Neutral"}, events=None)
check("5k events=None safe", m2["score"] == m0["score"])

# ─────────────────────────────────────────────────────────────────────────────
print(f"\n{'=' * 60}\nRESULT: {PASS} passed, {FAIL} failed\n{'=' * 60}")
sys.exit(1 if FAIL else 0)
