"""
Event tracker — which market events are still going on, and which are over.

A headline is only today's news. An EVENT (a war, a shutdown, an outage) can
run for months or years. This module keeps one record per event the tape is
talking about, updates it on every news refresh, and retires it when the
tape itself says it is over:

  ACTIVE   fresh headlines, no sign it has stopped
  PAUSED   a ceasefire, truce, suspension or pause was reported
  ENDED    a peace deal, an end, a lifting or a resolution was reported

An event stays tracked for as long as it keeps producing fresh headlines,
however long ago it began. Once it ends it is shown as ended for two days and
then scrapped from the page and from every risk read; after a week with no
headline at all its record is deleted. A paused or ended event comes back to
ACTIVE the moment the tape reports it has resumed or escalated.

A conflict is held to a stricter standard than a generic event: a war is
only "over" when a headline says the war itself ended or a peace was signed
— lifted sanctions or a withdrawn unit do not end a war.

How each event moves the market is measured, not assumed: the days an event
was on the tape are matched to what the index did next on the system's own
market ledger.

Pure functions plus one small persistence wrapper. Never raises.
"""

import json
import re
from datetime import datetime, timedelta

ACTIVE, PAUSED, ENDED = "ACTIVE", "PAUSED", "ENDED"

ENDED_KEEP_DAYS = 2        # an ended event is shown as ended this long, then scrapped
QUIET_DROP_DAYS = 7        # no headline for this long: scrapped
MAX_DAYS_KEPT = 400        # dates remembered per event
MIN_EFFECT_DAYS = 5        # days on the tape before a measured effect is stated

# ── The library ──────────────────────────────────────────────────────────────
# Words that say something is being discussed or hoped for, not that it has
# happened. A headline carrying one of these is never read as an ending.
_HYPOTHETICAL = re.compile(
    r"\b(to end|could|may|might|would|will|should|hopes?|hoping|seeks?|seeking|calls? for|"
    r"urges?|urging|pushes? for|push for|demands?|proposal|proposes?|proposed|plans? to|"
    r"wants?|vows?|pledges?|talks? (on|about|over|to|aimed)|negotiat\w+|considers?|weighs?|"
    r"mulls?|if|unless|whether|ahead of|expected|expects?|likely|unlikely|rejects?|refuses?|"
    r"denies|no sign|not yet|far from|fears?|risk of|threat\w* to|warns?)\b|\?", re.I)

_THING = (r"(war|conflict|fighting|hostilities|offensive|invasion|siege|blockade|shutdown|"
          r"strike|walkout|outage|disruption|emergency|outbreak|crisis|standoff|lockdown|"
          r"sanctions?|tariffs?|embargo|ban|curfew|ground stop|evacuation|probe|trial)")
_STOP = r"(truce|cease-?fire|armistice|pause|peace talks|talks|peace deal|deal|agreement|accord)"

# RESUMED — checked first. The thing that had stopped the event has itself
# stopped, or the event is reported as starting again.
RESUME_PATTERNS = [
    _STOP + r"\b[^.;:]{0,40}\b(ends|ended|is over|collaps\w+|broken|breaks? down|broke down|"
            r"violat\w+|expire[sd]?|fail(s|ed)?|falls? apart|fell apart|scrapped|shattered|"
            r"unravel\w*|abandoned|called off)\b",
    r"\b(end|collapse|breakdown|violation|failure|expiry) of (the |a |an )?(\w+ )?" + _STOP,
    r"\b(after|as|hours after|days after) (the |a )?(\w+ )?" + _STOP + r" (ends|ended|expire[sd]|collaps\w+)",
    r"\b(resum\w+|renew\w+|restart\w+|reignit\w+|relaunch\w+|reimpos\w+|re-impos\w+|reinstat\w+)\b",
    r"\b(fighting|strikes?|attacks?|hostilities|shelling|bombing|war|clashes)\b[^.;:]{0,20}"
    r"\b(erupt\w* again|flare\w* again|break\w* out again|return\w*)\b",
    r"\bback (on|in force|at war)\b",
    # the stop itself is broken: "strike ends ceasefire", "Israel abandons truce"
    r"\b(ends|ended|breaks|broke|shatters?|shattered|violat\w+|scraps|abandons?|abandoned|tears? up|"
    r"pulls? out of|withdraws? from|quits|walks? out of)\b (the |a |an |its |their )?"
    r"((?!with|after|as|in|on|by|amid|following)\w+ )?(truce|cease-?fire|armistice|pause|peace talks|talks)\b",
]

# ENDED — the event itself is reported as over.
END_PATTERNS = [
    r"\b" + _THING + r"\b[^.;:]{0,30}\b(ends|ended|is over|are over|has ended|have ended|"
                     r"comes? to an end|came to an end|concludes?|concluded|lifted|removed|"
                     r"resolved|contained|settled|dropped|called off|withdrawn|scrapped)\b",
    r"\b(ends|ended|lifts|lifted|removes|removed|scraps|scrapped|drops|dropped|settles|settled|"
    r"resolves|resolved)\b[^.;:]{0,30}\b" + _THING + r"\b",
    r"\b(is|are|was|were|declared|officially|finally|now|formally) (over|ended|finished)\b",
    r"\b(has|have|had) (ended|concluded|been lifted|been resolved|been restored)\b",
    r"\b(peace (deal|agreement|accord|treaty)|permanent cease-?fire|final agreement)\b[^.;:]{0,30}"
    r"\b(signed|reached|sealed|struck|agreed|ratified|takes effect|in effect)\b",
    r"\b(sign\w*|reach\w*|seal\w*|strike|strikes|struck|ratif\w+)\b[^.;:]{0,30}"
    r"\b(peace (deal|agreement|accord|treaty)|permanent cease-?fire)\b",
    r"\b(troops?|forces?) (withdraw\w*|pull\w* out|have left|complete\w* withdrawal)\b",
    r"\b(withdrawal|pull-?out) (complete|completed|finished)\b",
    r"\b(government|agencies) reopen\w*\b",
    r"\b(service|services|power|systems?|flights?|operations?) (restored|resum\w+ normal|back to normal|back online)\b",
    r"\b(all clear|no longer a threat|threat is over|state of emergency lifted)\b",
]

# PAUSED — stopped for now, not settled.
PAUSE_PATTERNS = [
    r"\b(cease-?fire|truce|armistice)\b[^.;:]{0,30}\b(agreed|announced|declared|reached|signed|"
    r"takes effect|took effect|in effect|begins?|began|holds?|holding|extended|starts?|started|in place)\b",
    r"\b(agree\w*|announc\w+|declar\w+|reach\w*|sign\w*|accept\w*|extend\w*)\b[^.;:]{0,30}"
    r"\b(cease-?fire|truce|armistice)\b",
    r"\b(humanitarian|temporary|tactical) (pause|truce|cease-?fire|halt)\b",
    r"\b(paus\w+|suspend\w+|halt\w+|postpon\w+|delay\w+|defer\w+|freez\w+|froze|frozen)\b",
    r"\b(on hold|put on hold|stands? down|stood down|de-?escalat\w+|temporary halt)\b",
]

# A conflict is over only on these — the war itself ending, or a peace signed.
_WAR = r"(war|conflict|fighting|hostilities|invasion|siege|blockade)"
THEATER_END_PATTERNS = [
    r"\b" + _WAR + r"\b[^.;:]{0,25}\b(ends|ended|is over|are over|has ended|have ended|"
                    r"comes? to an end|came to an end|concludes|concluded|lifted)\b",
    r"\b(ends|ended)\b (the |a |its |their )?(\w+ ){0,3}" + _WAR + r"\b",
    END_PATTERNS[4], END_PATTERNS[5],
    r"\b(all|last|remaining) (\w+ )?(troops?|forces?) (withdraw\w*|pull\w* out|have left)\b",
    r"\b(withdrawal|pull-?out) (complete|completed|finished)\b",
]
# A conflict is paused only on a ceasefire or a named halt in the fighting.
THEATER_PAUSE_PATTERNS = [
    PAUSE_PATTERNS[0], PAUSE_PATTERNS[1], PAUSE_PATTERNS[2],
    r"\b(paus\w+|suspend\w+|halt\w+|freez\w+|stops?|stopped)\b (the |its |their |all )?(\w+ ){0,2}"
    r"(offensive|strikes?|attacks?|operations?|fighting|bombing|bombardment|invasion|shelling|advance|drills?|hostilities)\b",
    r"\b(de-?escalat\w+|stands? down|stood down)\b",
]

_RESUME = [re.compile(p, re.I) for p in RESUME_PATTERNS]
_T_END = [re.compile(p, re.I) for p in THEATER_END_PATTERNS]
_T_PAUSE = [re.compile(p, re.I) for p in THEATER_PAUSE_PATTERNS]
_END = [re.compile(p, re.I) for p in END_PATTERNS]
_PAUSE = [re.compile(p, re.I) for p in PAUSE_PATTERNS]


def headline_signal(title, kind=None):
    """What a headline says about whether its event is still going on:
    "resumed", "ended", "paused" or None. A resumption outranks an ending
    ("truce ends" means the fighting is back, not that the war is over), and
    talk about a possible ending is not an ending. With kind="theater" the
    stricter conflict rules apply."""
    try:
        if not isinstance(title, str) or len(title) < 8:
            return None
        t = title.strip()
        if any(p.search(t) for p in _RESUME):
            return "resumed"
        if _HYPOTHETICAL.search(t):
            return None
        end, pause = (_T_END, _T_PAUSE) if kind == "theater" else (_END, _PAUSE)
        if any(p.search(t) for p in end):
            return "ended"
        if any(p.search(t) for p in pause):
            return "paused"
    except Exception:
        return None
    return None


# ── Tracking ─────────────────────────────────────────────────────────────────
def _num(v, default=None):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if f != f or f in (float("inf"), float("-inf")):
        return default
    return f


def _day(s):
    try:
        return datetime.strptime(str(s)[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        return None


def sanitize(state):
    """A stored tracker read back defensively: anything malformed is dropped."""
    out = {}
    if not isinstance(state, dict):
        return out
    for key, e in list(state.items())[:200]:
        if not isinstance(key, str) or not isinstance(e, dict):
            continue
        first, last = _day(e.get("first_seen")), _day(e.get("last_seen"))
        if first is None or last is None or e.get("status") not in (ACTIVE, PAUSED, ENDED):
            continue
        days = sorted({str(d)[:10] for d in (e.get("days") or []) if _day(d) is not None})[-MAX_DAYS_KEPT:]
        out[key] = {
            "label": str(e.get("label") or key)[:120],
            "tier": e.get("tier") if e.get("tier") in ("SYSTEMIC", "REGIONAL", "CONTAINED") else "CONTAINED",
            "kind": "theater" if e.get("kind") == "theater" else "event",
            "effect": str(e.get("effect") or "")[:400],
            "first_seen": first.strftime("%Y-%m-%d"), "last_seen": last.strftime("%Y-%m-%d"),
            "days": days or [last.strftime("%Y-%m-%d")],
            "status": e["status"],
            "status_at": e.get("status_at") if isinstance(e.get("status_at"), str) else None,
            "status_headline": str(e.get("status_headline") or "")[:200] or None,
            "latest_headline": str(e.get("latest_headline") or "")[:200] or None,
        }
    return out


def update(state, headlines, now=None):
    """One refresh. `headlines` are today's current headlines (each a dict
    with title and age_hours). Returns the new state: events seen are created
    or extended, their status follows the newest headline that says anything
    about it, and events that are over or have gone quiet are scrapped."""
    try:
        from analysis.event_taxonomy import tag_headline, _ESCALATION_TERMS
    except Exception:
        return sanitize(state)
    now = now or datetime.utcnow()
    today = now.strftime("%Y-%m-%d")
    st = sanitize(state)
    # A record gone quiet is deleted first, so an event that starts again
    # after a long silence is followed as a new one.
    for key in list(st):
        quiet = (now - _day(st[key]["last_seen"])).days
        if quiet >= QUIET_DROP_DAYS or quiet < -1:      # quiet, or "seen in the future" (bad record)
            del st[key]
    # A generic event class (an outage, a shutdown) that ended is deleted
    # after two days, so the next one of its kind is followed afresh. An
    # ended conflict keeps its record — hidden — while headlines about it
    # continue, so post-war coverage cannot revive it; only a resumption can.
    for key in list(st):
        e = st[key]
        if e["status"] == ENDED and e["kind"] == "event" and _ended_days(e, now) >= ENDED_KEEP_DAYS:
            del st[key]
    seen = {}
    for h in headlines if isinstance(headlines, list) else []:
        if not isinstance(h, dict) or not isinstance(h.get("title"), str):
            continue
        age = _num(h.get("age_hours"))
        if age is None or age < -6 or age >= 48:
            continue                               # only dated, current headlines count
        tag = tag_headline(h["title"])
        if not tag:
            continue
        seen.setdefault(tag["key"], {"tag": tag, "items": []})["items"].append((age, h["title"]))
    for key, info in seen.items():
        tag, items = info["tag"], sorted(info["items"])           # newest first
        e = st.get(key)
        if e is None:
            e = st[key] = {"label": tag["label"], "tier": tag["tier"], "kind": tag["kind"],
                           "effect": tag["effect"], "first_seen": today, "last_seen": today,
                           "days": [], "status": ACTIVE, "status_at": None,
                           "status_headline": None, "latest_headline": None}
        e["label"], e["tier"], e["kind"], e["effect"] = tag["label"], tag["tier"], tag["kind"], tag["effect"]
        e["last_seen"] = today
        if today not in e["days"]:
            e["days"] = (e["days"] + [today])[-MAX_DAYS_KEPT:]
        e["latest_headline"] = items[0][1][:200]
        # The newest headline that says anything about the event's state wins,
        # provided it is newer than the one the current state rests on.
        for age, title in items:
            at = (now - timedelta(hours=age)).strftime("%Y-%m-%dT%H:%M:%S")
            if e["status_at"] and at <= e["status_at"]:
                break
            sig = headline_signal(title, tag["kind"])
            if sig is None and e["status"] in (PAUSED, ENDED) and age < 24:
                tl = title.lower()
                if tag["kind"] == "theater" and any(x in tl for x in _ESCALATION_TERMS):
                    sig = "resumed"                # fresh fighting after a pause or an end
            if sig is None:
                continue
            e["status"] = {"resumed": ACTIVE, "ended": ENDED, "paused": PAUSED}[sig]
            e["status_at"], e["status_headline"] = at, title[:200]
            break
    return st


def _ended_days(e, now):
    try:
        return (now - datetime.strptime(e["status_at"], "%Y-%m-%dT%H:%M:%S")).total_seconds() / 86400.0
    except (TypeError, ValueError):
        return float(ENDED_KEEP_DAYS)


def inactive_keys(state):
    """Events the tape says are over: these no longer count as live risk."""
    return {k for k, e in sanitize(state).items() if e["status"] == ENDED}


def paused_keys(state):
    return {k for k, e in sanitize(state).items() if e["status"] == PAUSED}


def measured_effect(days, market_rows):
    """What the index did after the days an event was on the tape, from the
    system's own market ledger: {days, avg_next_day, avg_three_day} in
    percent, or None with fewer than MIN_EFFECT_DAYS scored days."""
    try:
        want = {str(d)[:10] for d in days or []}
        one, three = [], []
        for r in market_rows or []:
            if not isinstance(r, dict) or str(r.get("date"))[:10] not in want:
                continue
            a, b = _num(r.get("outcome_1")), _num(r.get("outcome_3"))
            if a is not None:
                one.append(a)
            if b is not None:
                three.append(b)
        if len(one) < MIN_EFFECT_DAYS:
            return None
        return {"days": len(one), "avg_next_day": round(sum(one) / len(one), 2),
                "avg_three_day": round(sum(three) / len(three), 2) if len(three) >= MIN_EFFECT_DAYS else None}
    except Exception:
        return None


_TIER_ORDER = {"SYSTEMIC": 0, "REGIONAL": 1, "CONTAINED": 2}
_STATUS_ORDER = {ACTIVE: 0, PAUSED: 1, ENDED: 2}


def view(state, now=None, market_rows=None):
    """The tracker as a list for the page: live events first, widest reach
    first. Each entry says how long the event has been followed, what state
    it is in and why, how that kind of event has moved the market before, and
    — once there are enough scored days — what the index actually did."""
    now = now or datetime.utcnow()
    out = []
    for key, e in sanitize(state).items():
        first = _day(e["first_seen"])
        if e["status"] == ENDED and _ended_days(e, now) >= ENDED_KEEP_DAYS:
            continue                               # over for two days: scrapped from the page
        out.append({
            "key": key, "label": e["label"], "tier": e["tier"], "kind": e["kind"],
            "status": e["status"], "status_since": (e["status_at"] or "")[:10] or None,
            "status_headline": e["status_headline"], "latest_headline": e["latest_headline"],
            "first_seen": e["first_seen"], "last_seen": e["last_seen"],
            "days_tracked": max(1, (now - first).days + 1), "days_on_tape": len(e["days"]),
            "historical_effect": e["effect"],
            "measured_effect": measured_effect(e["days"], market_rows),
        })
    out.sort(key=lambda x: (_STATUS_ORDER[x["status"]], _TIER_ORDER.get(x["tier"], 3), -x["days_on_tape"]))
    return out


# ── Persistence (one row in trading_state; survives restarts via the S3 backup)
_KEY = "event_tracker"
_TABLE = ("CREATE TABLE IF NOT EXISTS trading_state (key TEXT PRIMARY KEY, value TEXT NOT NULL, "
          "updated_at TEXT DEFAULT CURRENT_TIMESTAMP)")       # same shape as predictions.models


def load():
    try:
        from predictions.models import get_db
        conn = get_db()
        try:
            conn.execute(_TABLE)
            row = conn.execute("SELECT value FROM trading_state WHERE key = ?", (_KEY,)).fetchone()
        finally:
            conn.close()
        return sanitize(json.loads(row[0])) if row else {}
    except Exception:
        return {}


def save(state):
    try:
        from predictions.models import get_db
        conn = get_db()
        try:
            conn.execute(_TABLE)
            conn.execute(
                "INSERT INTO trading_state (key, value, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP",
                (_KEY, json.dumps(sanitize(state))))
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception:
        return False


def refresh(headlines, now=None):
    """Load, update with today's headlines, store when anything changed.
    Returns the new state. Never raises."""
    try:
        before = load()
        after = update(before, headlines, now)
        if json.dumps(after, sort_keys=True) != json.dumps(before, sort_keys=True):
            save(after)
        return after
    except Exception:
        return {}
