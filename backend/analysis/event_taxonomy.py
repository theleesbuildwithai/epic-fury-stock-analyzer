"""
Event Taxonomy — "the market moves on people, not companies."

Pure classification layer: takes already-fetched headlines and maps them to
event classes, each carrying a HISTORICAL REACTION PROFILE — how people
actually traded this class of event in the past, not how it "should" matter.
Core examples the profiles are calibrated on:

  - CrowdStrike/Microsoft global IT outage (Jul 2024): CRWD -11%, airlines
    grounded, S&P 500 roughly flat. Outages are idiosyncratic, not systemic.
  - FAA NOTAM failure (Jan 2023): nationwide ground stop, airlines dipped
    under 2% intraday and recovered; the index did not care.
  - Bomb threats / building evacuations without an actual attack: decades of
    history show zero durable index reaction. Noise, not signal.
  - Soleimani strike (Jan 2020): oil +4%, S&P -0.7%, fully recovered in days.
  - Russia invades Ukraine (Feb 24, 2022): S&P -2.6% intraday, closed +1.5%.
    "Sell the buildup, buy the invasion" — panic at event-day lows was wrong.
  - Colonial Pipeline ransomware (May 2021): gas futures up, index flat,
    cybersecurity names bid.
  - 2018-19 35-day government shutdown: S&P rose ~10% during it.
  - COVID (Mar 2020): -34% — the rare health event that WAS systemic; but
    SARS/ebola/zika barely registered in US equities.
  - Mega-IPO activity (ARM Sep 2023 +25% debut): a risk-appetite signal that
    lifts the sector tape.

NO network I/O, NO caching, NO side effects. Fail-safe: any garbage input
produces a neutral read. Scoring impact is bounded (see _MAX_ADJUSTMENT) so
event intelligence can tilt a verdict but never fabricate one.
"""

_MAX_ADJUSTMENT = 6.0   # hard cap, points on the 0-100 macro component scale
_RECENT_HOURS = 24      # only headlines this fresh move the score
_UNKNOWN_AGE = 999      # sentinel for unparseable publication dates

# ============================================================
#  EVENT CLASSES — keywords + historical reaction profiles
#  index_impact: expected tilt per recent confirmed hit, in points on the
#  0-100 macro scale. Deliberately small; history says most of these are
#  smaller than headlines make them feel.
# ============================================================
EVENT_CLASSES = {
    "TECH_OUTAGE": {
        "label": "Technology / cloud outage",
        "keywords": [
            "outage", "service disruption", "systems down", "cloud outage",
            "global it outage", "servers down", "service restored",
            "microsoft outage", "azure outage", "aws outage", "google cloud outage",
            "down for millions", "widespread disruption", "system failure",
            "software glitch", "update breaks", "crowdstrike",
        ],
        "tier": "CONTAINED",
        "index_impact": -0.5,
        "note": ("History: outages are idiosyncratic. The vendor falls 2-11%, "
                 "direct dependents wobble, the index stays flat."),
        "precedent": ("CrowdStrike/Microsoft outage Jul 2024: CRWD -11%, "
                      "S&P 500 ~flat; recovered within weeks."),
        "watch": ["MSFT", "CRWD", "AMZN", "GOOGL"],
    },
    "AVIATION_DISRUPTION": {
        "label": "Aviation / air-traffic disruption",
        "keywords": [
            "ground stop", "flights grounded", "grounded flights",
            "faa", "air traffic control", "notam", "mass cancellations",
            "flight cancellations", "airline outage", "airport shutdown",
            "airspace shut", "united airlines outage", "airline system",
        ],
        "tier": "CONTAINED",
        "index_impact": -0.5,
        "note": ("History: ground stops hit airlines 1-3% intraday and "
                 "recover within days. No index transmission."),
        "precedent": ("FAA NOTAM failure Jan 2023: nationwide ground stop, "
                      "airlines dipped <2%, S&P unmoved."),
        "watch": ["UAL", "DAL", "AAL", "LUV", "BA"],
    },
    "SECURITY_THREAT": {
        "label": "Security threat (no confirmed attack)",
        "keywords": [
            "bomb threat", "suspicious package", "evacuation order",
            "building evacuated", "capitol evacuated", "security threat",
            "active shooter reported", "shelter in place", "police standoff",
            "white house lockdown", "capitol lockdown",
        ],
        "tier": "CONTAINED",
        "index_impact": 0.0,
        "note": ("History: threats without a confirmed attack produce zero "
                 "durable market reaction. Treat as noise unless it becomes "
                 "a confirmed attack."),
        "precedent": ("Decades of DC/NYSE bomb threats and evacuations: no "
                      "measurable index move absent an actual attack."),
        "watch": [],
    },
    "TERROR_ATTACK": {
        "label": "Confirmed terror attack",
        "keywords": [
            "terror attack", "terrorist attack", "bombing kills",
            "explosion kills", "mass casualty attack", "suicide bombing",
            "truck attack", "attack claimed by",
        ],
        "tier": "REGIONAL",
        "index_impact": -2.0,
        "note": ("History: sharp risk-off day-of, then fast recovery. "
                 "Boston 2013: -2.3% day-of, recovered in days. Paris 2015: "
                 "CAC flat next session. 9/11 is the outlier (-11.6% first "
                 "week, recovered in ~1 month)."),
        "precedent": "Boston Marathon 2013, Paris Nov 2015, 9/11 (outlier).",
        "watch": [],
    },
    "CYBER_INFRA_ATTACK": {
        "label": "Cyberattack on infrastructure",
        "keywords": [
            "ransomware", "cyberattack", "cyber attack", "hackers breach",
            "data breach", "pipeline shut", "grid attack", "hack forces",
            "systems breached", "held hostage by hackers",
        ],
        "tier": "CONTAINED",
        "index_impact": -0.75,
        "note": ("History: victim-specific damage, index flat, cybersecurity "
                 "names bid. Colonial Pipeline 2021 moved gas futures, not "
                 "the S&P."),
        "precedent": "Colonial Pipeline May 2021; MGM/Clorox 2023.",
        "watch": ["CRWD", "PANW", "FTNT", "S"],
    },
    "IPO_ACTIVITY": {
        "label": "IPO filings / debuts",
        "keywords": [
            "files for ipo", "ipo filing", "files s-1", "s-1 filing",
            "confidentially filed", "plans to go public", "going public",
            "public debut", "ipo prices", "prices ipo", "ipo raises",
            "direct listing", "lists on nasdaq", "lists on nyse",
            "ipo values", "seeks valuation", "anthropic ipo",
        ],
        "tier": "CONTAINED",
        "index_impact": 0.75,
        "note": ("History: mega-IPO filings and strong debuts are a risk-"
                 "appetite signal — people queueing to buy new paper is "
                 "bullish tape. A crowded calendar late-cycle can drain "
                 "liquidity, so the signal is mild, not a regime call."),
        "precedent": ("ARM Sep 2023 +25% debut lifted the tech tape; "
                      "2021 IPO flood marked peak risk appetite."),
        "watch": [],
    },
    "GOVT_DYSFUNCTION": {
        "label": "Government shutdown / fiscal standoff",
        "keywords": [
            "government shutdown", "shutdown deadline", "continuing resolution",
            "debt ceiling", "debt limit", "default deadline", "funding bill fails",
        ],
        "tier": "CONTAINED",
        "index_impact": -0.5,
        "note": ("History: shutdowns themselves barely move the index (S&P "
                 "rose ~10% during the 35-day 2018-19 shutdown). Debt-ceiling "
                 "standoffs are the dangerous variant (Aug 2011: -17% "
                 "peak-to-trough around the downgrade)."),
        "precedent": "2018-19 shutdown (benign) vs Aug 2011 debt ceiling (not).",
        "watch": [],
    },
    "FED_SURPRISE": {
        "label": "Central-bank surprise action",
        "keywords": [
            "emergency rate", "intermeeting", "surprise hike", "surprise cut",
            "emergency meeting", "fed intervenes", "unscheduled meeting",
        ],
        "tier": "SYSTEMIC",
        "index_impact": -2.0,
        "note": ("History: emergency central-bank action means officials see "
                 "something breaking. Mar 2020 emergency cuts preceded further "
                 "selling, not relief."),
        "precedent": "Mar 3 & 15, 2020 emergency cuts — S&P fell after both.",
        "watch": [],
    },
    "HEALTH_EMERGENCY": {
        "label": "Pandemic / health emergency",
        "keywords": [
            "pandemic", "who declares", "health emergency", "new variant",
            "outbreak spreads", "quarantine ordered", "virus spreads",
        ],
        "tier": "REGIONAL",
        "index_impact": -1.0,
        "note": ("History: most outbreaks (SARS, ebola, zika) barely touched "
                 "US equities. COVID was the systemic exception — escalate "
                 "only on evidence of US spread + mobility restrictions."),
        "precedent": "COVID Mar 2020 (-34%) vs SARS/ebola/zika (negligible).",
        "watch": [],
    },
}

# ============================================================
#  ACTIVE-CONFLICT REGISTRY — theaters, transmission channels, threat tiers.
#  The registry defines GEOGRAPHY and TRANSMISSION CHANNELS only. Live
#  headlines determine current intensity — nothing here asserts a stale
#  fact about who is winning or whether a ceasefire holds.
# ============================================================
CONFLICT_THEATERS = [
    {
        "key": "taiwan_strait",
        "name": "China–Taiwan / South China Sea",
        "tier": "SYSTEMIC",
        "terms": ["taiwan", "south china sea", "pla drill", "taiwan strait",
                  "chinese military", "chinese warships"],
        "channels": ["semiconductors (TSMC)", "global supply chains", "US-China trade"],
        "read": ("Highest systemic exposure of any theater: a blockade or "
                 "invasion scenario hits semiconductors first, then everything "
                 "downstream. Escalation headlines move chip names before the index."),
    },
    {
        "key": "middle_east",
        "name": "Middle East (Israel–Gaza–Lebanon–Iran–Red Sea)",
        "tier": "REGIONAL",
        "terms": ["israel", "gaza", "hezbollah", "lebanon", "iran", "tehran",
                  "houthi", "red sea", "yemen", "strait of hormuz", "west bank", "idf"],
        "channels": ["crude oil", "shipping (Suez/Red Sea)", "defense"],
        "read": ("Oil is the transmission channel — the index only cares when "
                 "crude supply is genuinely at risk (Strait of Hormuz). Pattern "
                 "(Soleimani 2020, Oct 2023): brief dip, recovery in days "
                 "unless an oil spike holds."),
    },
    {
        "key": "russia_ukraine",
        "name": "Russia–Ukraine",
        "tier": "REGIONAL",
        "terms": ["ukraine", "russia", "kyiv", "moscow", "crimea", "donbas",
                  "kharkiv", "zaporizhzhia", "zelensky", "putin"],
        "channels": ["energy", "grain", "European equities", "defense"],
        "read": ("The 2022 invasion shock is priced; the market trades the "
                 "delta (escalation vs ceasefire). Feb 24 2022: S&P -2.6% "
                 "intraday, closed +1.5% — panic selling event-day lows was wrong."),
    },
    {
        "key": "korea",
        "name": "Korean Peninsula",
        "tier": "CONTAINED",
        "terms": ["north korea", "pyongyang", "kim jong", "dmz"],
        "channels": ["South Korean equities", "semiconductors (tail risk)"],
        "read": ("Decades of missile tests have produced no durable S&P "
                 "reaction. Noise unless there is an actual exchange of fire."),
    },
    {
        "key": "india_pakistan",
        "name": "India–Pakistan (Kashmir)",
        "tier": "CONTAINED",
        "terms": ["kashmir", "india-pakistan", "line of control"],
        "channels": ["Indian equities", "regional risk premium"],
        "read": ("Historically contained skirmishes with no US transmission; "
                 "the nuclear tail is the only systemic path."),
    },
    {
        "key": "africa",
        "name": "Africa (Sudan / Sahel / Horn)",
        "tier": "CONTAINED",
        "terms": ["sudan", "sahel", "mali", "congo", "ethiopia", "somalia"],
        "channels": ["commodities (cocoa, cobalt, gold)"],
        "read": ("Severe humanitarian impact, minimal US equity transmission; "
                 "effects appear in specific commodities, not the index."),
    },
    {
        "key": "latam",
        "name": "Venezuela / Caribbean",
        "tier": "CONTAINED",
        "terms": ["venezuela", "maduro", "caracas"],
        "channels": ["crude oil (heavy grades)", "refiners"],
        "read": "Oil-specific; index impact only via sustained crude moves.",
    },
]

_ESCALATION_TERMS = [
    "strike", "attack", "invasion", "missile", "escalat", "offensive",
    "troops", "bombing", "blockade", "retaliat", "drone", "shelling",
    "mobiliz", "warships", "incursion",
]


def _num(v, default=0.0):
    try:
        f = float(v)
        if f != f:
            return default
        return f
    except (TypeError, ValueError):
        return default


def _clean_headlines(headlines):
    """Garbage-safe: keep only dicts with a usable title."""
    out = []
    if not isinstance(headlines, list):
        return out
    for h in headlines:
        if isinstance(h, dict) and isinstance(h.get("title"), str) and len(h["title"]) >= 10:
            out.append(h)
    return out


def classify_headlines(headlines):
    """Map headlines onto EVENT_CLASSES.

    Returns list of detections:
      {class, label, tier, count, recent_count, index_impact, note,
       precedent, watch, examples[:2]}
    """
    detections = []
    hs = _clean_headlines(headlines)
    for cls, meta in EVENT_CLASSES.items():
        hits, recent = [], 0
        for h in hs:
            title = h["title"].lower()
            if any(kw in title for kw in meta["keywords"]):
                hits.append(h)
                age = _num(h.get("age_hours"), _UNKNOWN_AGE)
                if age < _RECENT_HOURS:
                    recent += 1
        if hits:
            detections.append({
                "class": cls,
                "label": meta["label"],
                "tier": meta["tier"],
                "count": len(hits),
                "recent_count": recent,
                "index_impact": meta["index_impact"],
                "note": meta["note"],
                "precedent": meta["precedent"],
                "watch": list(meta["watch"]),
                "examples": [h["title"][:140] for h in hits[:2]],
            })
    detections.sort(key=lambda d: (d["recent_count"], d["count"]), reverse=True)
    return detections


def tag_headline(title):
    """What kind of market event one headline is, and how that kind of event
    has moved the market before. Returns None when it matches no known event
    class or conflict theater, else:
      {kind: "event" | "theater", key, label, tier, effect}
    `effect` is one sentence on the historical market reaction. Never raises."""
    try:
        if not isinstance(title, str) or len(title) < 10:
            return None
        t = title.lower()
        for cls, meta in EVENT_CLASSES.items():
            if any(kw in t for kw in meta["keywords"]):
                return {"kind": "event", "key": cls, "label": meta["label"], "tier": meta["tier"],
                        "effect": meta["note"]}
        for theater in CONFLICT_THEATERS:
            if any(term in t for term in theater["terms"]):
                return {"kind": "theater", "key": theater["key"], "label": theater["name"],
                        "tier": theater["tier"], "effect": theater["read"],
                        "escalating": any(e in t for e in _ESCALATION_TERMS)}
    except Exception:
        return None
    return None


def assess_conflict_theaters(headlines):
    """Which theaters are on today's tape, and is any escalating?

    Returns list of active theaters:
      {key, name, tier, channels, read, headline_count, recent_count,
       escalating, examples[:2]}
    """
    active = []
    hs = _clean_headlines(headlines)
    for theater in CONFLICT_THEATERS:
        hits, recent, escalating = [], 0, False
        for h in hs:
            title = h["title"].lower()
            if any(t in title for t in theater["terms"]):
                hits.append(h)
                age = _num(h.get("age_hours"), _UNKNOWN_AGE)
                if age < _RECENT_HOURS:
                    recent += 1
                if any(e in title for e in _ESCALATION_TERMS):
                    escalating = True
        if hits:
            active.append({
                "key": theater["key"],
                "name": theater["name"],
                "tier": theater["tier"],
                "channels": list(theater["channels"]),
                "read": theater["read"],
                "headline_count": len(hits),
                "recent_count": recent,
                "escalating": escalating,
                "examples": [h["title"][:140] for h in hits[:2]],
            })
    active.sort(key=lambda t: ({"SYSTEMIC": 0, "REGIONAL": 1, "CONTAINED": 2}
                               .get(t["tier"], 3), -t["recent_count"]))
    return active


def get_event_read(headlines, ended=(), paused=()):
    """One bounded market read over the whole event tape.

    `ended` / `paused` are event keys the tracker says are over or on hold:
    an ended event no longer counts at all, and a paused theater is not read
    as escalating.

    Returns:
      {ok, events[], theaters[], systemic_alert, market_adjustment, notes[]}

    market_adjustment is hard-capped to ±6.0 points on the 0-100 macro scale
    — event intelligence tilts a verdict, it never creates one. Fail-safe:
    any internal error returns a neutral read.
    """
    neutral = {"ok": True, "events": [], "theaters": [], "systemic_alert": False,
               "market_adjustment": 0.0, "notes": []}
    try:
        ended = set(ended) if isinstance(ended, (set, frozenset, list, tuple)) else set()
        paused = set(paused) if isinstance(paused, (set, frozenset, list, tuple)) else set()
        events = [e for e in classify_headlines(headlines) if e["class"] not in ended]
        theaters = [t for t in assess_conflict_theaters(headlines) if t["key"] not in ended]
        for t in theaters:
            t["status"] = "PAUSED" if t["key"] in paused else "ACTIVE"
            if t["key"] in paused:
                t["escalating"] = False
        for e in events:
            e["status"] = "PAUSED" if e["class"] in paused else "ACTIVE"

        adjustment = 0.0
        notes = []
        for ev in events:
            # Only fresh, confirmed hits move the number; the note explains
            # the historical base rate either way.
            contribution = ev["index_impact"] * min(ev["recent_count"], 2)
            adjustment += contribution
            if ev["recent_count"] > 0 and ev["index_impact"] != 0.0:
                notes.append(f"{ev['label']}: {ev['note']}")
            elif ev["recent_count"] > 0:
                notes.append(f"{ev['label']} on the tape — {ev['note']}")

        # Systemic theater escalating on fresh tape = extra defensive tilt.
        systemic_alert = any(
            t["tier"] == "SYSTEMIC" and t["escalating"] and t["recent_count"] >= 2
            for t in theaters
        )
        if systemic_alert:
            adjustment -= 2.0
            notes.insert(0, "SYSTEMIC theater escalating on fresh headlines — defensive tilt applied")

        adjustment = max(-_MAX_ADJUSTMENT, min(_MAX_ADJUSTMENT, adjustment))

        return {
            "ok": True,
            "events": events[:8],
            "theaters": theaters[:8],
            "systemic_alert": systemic_alert,
            "market_adjustment": round(adjustment, 2),
            "notes": notes[:5],
        }
    except Exception:
        return neutral
