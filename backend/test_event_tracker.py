"""Current-events discipline: only dated, current headlines count; ongoing
events are followed from day to day and scrapped when the tape says they are
over.

No network: every fetcher is stubbed; the database lives in a temp directory.
Run: python3 test_event_tracker.py
"""
import io
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

TMP = tempfile.mkdtemp(prefix="events_")
os.environ["DB_PATH"] = os.path.join(TMP, "predictions.db")
sys.path.insert(0, ".")
import predictions.db_persistence as dp
dp._get_s3 = lambda: None

from analysis import event_tracker as et
from analysis import event_taxonomy as tx
from analysis import news_sentiment as ns

P = F = 0


def check(name, cond, detail=""):
    global P, F
    if cond:
        P += 1
    else:
        F += 1
        print(f"FAIL  {name}  {str(detail)[:400]}")


# ── 1. The library: ended / paused / resumed ─────────────────────────────────
print("[1] signal library")
CASES = [
    # resumed — the thing that stopped it has stopped
    ("Russian strikes leave large swathes of Kyiv without power as Christmas truce ends", "resumed"),
    ("Russia resumes strikes on Kyiv hours after end of Christmas ceasefire", "resumed"),
    ("Ceasefire collapses as fighting resumes", "resumed"),
    ("Israel says ceasefire is over, strikes Gaza", "resumed"),
    ("Ukraine peace talks collapse", "resumed"),
    ("Iran nuclear talks break down", "resumed"),
    ("Hostilities resume in Sudan", "resumed"),
    ("Truce broken within hours, both sides say", "resumed"),
    ("Trump reimposes tariffs on steel", "resumed"),
    ("Deal falls apart as shutdown deadline nears", "resumed"),
    ("Fighting erupts again along the border", "resumed"),
    ("Ceasefire violated overnight, monitors report", "resumed"),
    # ended
    ("Israel-Hamas war ends as peace deal signed", "ended"),
    ("Peace agreement signed between Russia and Ukraine", "ended"),
    ("Government shutdown ends after 35 days", "ended"),
    ("Senate passes bill; government reopens", "ended"),
    ("Tariffs on Canada lifted", "ended"),
    ("US lifts sanctions on Syria", "ended"),
    ("The war is over, president declares", "ended"),
    ("Microsoft says outage resolved", "ended"),
    ("Services restored after global IT outage", "ended"),
    ("Ground stop lifted at JFK", "ended"),
    ("Port strike ends with tentative deal", "ended"),
    ("China ends ban on Japanese seafood", "ended"),
    ("Russian troops withdraw from Kherson", "ended"),
    ("WHO says outbreak has ended", "ended"),
    ("State of emergency lifted in Ecuador", "ended"),
    ("Blockade lifted after three weeks", "ended"),
    # paused
    ("Israel and Hamas agree to ceasefire", "paused"),
    ("Ceasefire takes effect in Gaza", "paused"),
    ("Truce holds for third day", "paused"),
    ("Trump pauses tariffs on Mexico for 30 days", "paused"),
    ("Fed pauses rate cuts", "paused"),
    ("Port strike suspended until January", "paused"),
    ("Humanitarian pause announced for Gaza aid", "paused"),
    ("Russia halts offensive near Kharkiv", "paused"),
    ("Tariffs on chips postponed until March", "paused"),
    ("India and Pakistan de-escalate after talks", "paused"),
    # nothing — talk, hopes, questions, or unrelated uses of the same words
    ("Kyiv residents skeptical of Christmas truce after massive Russian attack", None),
    ("Talks to end the war in Ukraine continue", None),
    ("Trump says war could end soon", None),
    ("Will the shutdown end this week?", None),
    ("More than 100 killed in strike", None),
    ("Fears of war over Taiwan grow", None),
    ("Finland says it shot down a Russian cruise missile", None),
    ("Hamas rejects ceasefire proposal", None),
    ("Stocks end higher as rally continues", None),
    ("Oil ends week lower", None),
    ("Apple ends production of iPhone mini", None),
    ("Zelensky calls for ceasefire", None),
    ("Markets hope for peace deal", None),
    ("Democrats push for end to shutdown", None),
    ("Analysts expect tariffs to be lifted next year", None),
    ("Israel vows to continue war until Hamas is destroyed", None),
    ("Over 2,000 flights canceled in storm", None),
    ("Iran warns it may end nuclear talks", None),
]
miss = [(t, e, et.headline_signal(t)) for t, e in CASES if et.headline_signal(t) != e]
check(f"{len(CASES)} realistic headlines are read correctly", not miss, miss[:4])
T_CASES = [
    ("Israel-Hamas war ends as peace deal signed", "ended"),
    ("The war is over, president declares", "ended"),
    ("Hamas says the war has ended", "ended"),
    ("Peace agreement signed between Russia and Ukraine", "ended"),
    ("Russia ends its invasion of Ukraine", "ended"),
    ("Last Russian troops withdraw from Ukraine", "ended"),
    ("Israel and Hamas agree to ceasefire", "paused"),
    ("Truce holds for third day", "paused"),
    ("Russia halts offensive near Kharkiv", "paused"),
    ("Israel pauses strikes on Gaza for aid deliveries", "paused"),
    ("India and Pakistan de-escalate after talks", "paused"),
    ("Israeli strike ends ceasefire in Lebanon", "resumed"),
    ("Hamas abandons truce after raid", "resumed"),
    # a war is not over because of these
    ("US lifts sanctions on Syria", None),
    ("Russian troops withdraw from Kherson", None),
    ("Russia halts gas exports to Europe", None),
    ("China suspends rare earth exports amid Taiwan strait tension", None),
    ("Iran ban on dollar trades lifted", None),
    ("Israel ends fuel shipments to Gaza", None),
    ("Ukraine grain deal suspended", None),
    ("Russia Reopens Crimea Bridge to Cars Under Temporary Plan", None),
]
tmiss = [(t, e, et.headline_signal(t, "theater")) for t, e in T_CASES if et.headline_signal(t, "theater") != e]
check(f"{len(T_CASES)} conflict headlines are read by the stricter conflict rules", not tmiss, tmiss[:4])
check("a strike that breaks a ceasefire is a resumption, not an ending, under either rule",
      et.headline_signal("Israeli strike ends ceasefire in Lebanon") == "resumed")
check("a labor strike ending with a deal is still an ending", et.headline_signal("Port strike ends with tentative deal") == "ended"
      and et.headline_signal("Shutdown ends after talks") == "ended")
check("a resumption outranks an ending in the same headline",
      et.headline_signal("War resumes after peace deal signed last year collapses") == "resumed")
for junk in (None, "", "x", 5, [], {}, "short"):
    check(f"junk is no signal: {junk!r}", et.headline_signal(junk) is None)
check("the library is non-trivial", len(et.END_PATTERNS) >= 8 and len(et.PAUSE_PATTERNS) >= 4 and len(et.RESUME_PATTERNS) >= 5)

# ── 2. Tagging a headline with its event ─────────────────────────────────────
print("[2] tagging")
t = tx.tag_headline("Russian strikes leave large swathes of Kyiv without water")
check("a war headline is tagged with its theater and how it moves markets",
      t and t["kind"] == "theater" and t["key"] == "russia_ukraine" and t["tier"] == "REGIONAL"
      and len(t["effect"]) > 20 and t["escalating"] is True, t)
t = tx.tag_headline("Global IT outage grounds flights and hits banks")
check("an event-class headline is tagged with its historical reaction",
      t and t["kind"] == "event" and t["key"] in tx.EVENT_CLASSES and "History" in t["effect"], t)
check("an unrelated headline has no tag", tx.tag_headline("Apple unveils new iPhone at annual event") is None)
for junk in (None, "", 5, [], "short"):
    check(f"junk is not tagged: {junk!r}", tx.tag_headline(junk) is None)

# ── 3. The tracker lifecycle ─────────────────────────────────────────────────
print("[3] tracker")
D0 = datetime(2026, 3, 2, 12, 0)


def H(title, age=2.0):
    return {"title": title, "age_hours": age}


WAR = "Russian strikes hit Kyiv as Ukraine war grinds on"
st = et.update({}, [H(WAR)], D0)
check("a new event starts being followed as active",
      list(st) == ["russia_ukraine"] and st["russia_ukraine"]["status"] == et.ACTIVE
      and st["russia_ukraine"]["first_seen"] == "2026-03-02" and st["russia_ukraine"]["days"] == ["2026-03-02"], st)
st2 = et.update(st, [H(WAR)], D0 + timedelta(hours=3))
check("several refreshes in one day count as one day", st2["russia_ukraine"]["days"] == ["2026-03-02"])
# An event that began long ago is followed for as long as it keeps producing headlines.
long_run = dict(st)
for d in range(1, 400):
    long_run = et.update(long_run, [H(WAR)], D0 + timedelta(days=d))
e = long_run["russia_ukraine"]
check("an event still on the tape after 400 days is still followed, from its first day",
      e["status"] == et.ACTIVE and e["first_seen"] == "2026-03-02" and len(e["days"]) == 400
      and et.view(long_run, D0 + timedelta(days=399))[0]["days_tracked"] == 400, (e["first_seen"], len(e["days"])))
# Paused
now = D0 + timedelta(days=400)
paused = et.update(long_run, [H("Russia and Ukraine agree to ceasefire", 1.0), H(WAR, 20.0)], now)
check("a reported ceasefire pauses the event; it is still followed",
      paused["russia_ukraine"]["status"] == et.PAUSED and "agree to ceasefire" in paused["russia_ukraine"]["status_headline"])
check("an older headline never overrides a newer state",
      et.update(paused, [H("Ukraine war ends, peace deal signed", 30.0)], now + timedelta(hours=1))["russia_ukraine"]["status"] == et.PAUSED)
resumed = et.update(paused, [H("Ukraine ceasefire collapses as fighting resumes", 0.5)], now + timedelta(days=1))
check("a collapsed ceasefire puts it back to active", resumed["russia_ukraine"]["status"] == et.ACTIVE)
esc = et.update(paused, [H("Russian missile strike hits Odesa port", 0.5)], now + timedelta(days=1))
check("fresh fighting after a pause puts it back to active, even without the word 'resumes'",
      esc["russia_ukraine"]["status"] == et.ACTIVE)
calm = et.update(paused, [H("Ukraine grain exports rise as Kyiv markets reopen", 0.5)], now + timedelta(days=1))
check("ordinary news about a paused event leaves it paused", calm["russia_ukraine"]["status"] == et.PAUSED)
# Ended → shown as ended, then scrapped
ended = et.update(paused, [H("Russia and Ukraine sign peace treaty", 0.5)], now + timedelta(days=2))
check("a signed peace ends the event", ended["russia_ukraine"]["status"] == et.ENDED)
check("an ended event is no longer live risk", et.inactive_keys(ended) == {"russia_ukraine"} and et.paused_keys(ended) == set()
      and et.paused_keys(paused) == {"russia_ukraine"})
day1 = et.update(ended, [H("Kyiv celebrates as Ukraine peace takes hold", 1.0)], now + timedelta(days=3))
check("it is still shown as ended the next day", day1.get("russia_ukraine", {}).get("status") == et.ENDED)
t4 = now + timedelta(days=4, hours=6)
gone = et.update(day1, [H("Kyiv celebrates as Ukraine peace takes hold", 1.0)], t4)
check("two days after it ended it is scrapped from the page and from live risk",
      et.view(gone, t4) == [] and et.inactive_keys(gone) == {"russia_ukraine"}, gone)
later = gone
for d in range(5, 40):
    later = et.update(later, [H("Ukraine rebuilds: Kyiv markets reopen as exports recover", 1.0)], now + timedelta(days=d))
check("post-war coverage never revives a finished war",
      et.view(later, now + timedelta(days=39)) == [] and et.inactive_keys(later) == {"russia_ukraine"})
check("…but real fighting does", et.update(later, [H("Russian missile strike hits Kyiv", 0.5)],
                                             now + timedelta(days=40))["russia_ukraine"]["status"] == et.ACTIVE)
gone = et.update(gone, [], t4 + timedelta(days=8))
check("after a week of silence the finished war's record is deleted", gone == {})
back = et.update(gone, [H("Russian strikes hit Kyiv again", 1.0)], now + timedelta(days=30))
check("if it starts again later it is followed as a new event",
      back["russia_ukraine"]["status"] == et.ACTIVE and back["russia_ukraine"]["first_seen"] == (now + timedelta(days=30)).strftime("%Y-%m-%d"))
relapse = et.update(ended, [H("Russia resumes strikes on Kyiv", 0.2)], now + timedelta(days=2, hours=5))
check("an ended event that resumes before it is scrapped goes back to active, keeping its history",
      relapse["russia_ukraine"]["status"] == et.ACTIVE and relapse["russia_ukraine"]["first_seen"] == "2026-03-02")
# Quiet → scrapped
quiet = et.update(st, [], D0 + timedelta(days=6))
check("six quiet days: still followed", "russia_ukraine" in quiet)
check("a week with no headline: scrapped", "russia_ukraine" not in et.update(st, [], D0 + timedelta(days=7)))
# Only dated, current headlines count
for name, hl in (("undated", {"title": WAR}), ("unknown age", H(WAR, 999)), ("older than 48h", H(WAR, 60.0)),
                 ("dated in the future", H(WAR, -30.0)), ("junk age", H(WAR, "x")), ("nan age", H(WAR, float("nan")))):
    check(f"a headline that is {name} starts nothing", et.update({}, [hl], D0) == {})
check("an old headline cannot keep a quiet event alive",
      "russia_ukraine" not in et.update(st, [H(WAR, 200.0)], D0 + timedelta(days=7)))
# Event classes too
out = et.update({}, [H("Global IT outage grounds flights and hits banks")], D0)
k = list(out)[0]
check("an outage is followed like any other event", out[k]["kind"] == "event" and out[k]["status"] == et.ACTIVE)
out2 = et.update(out, [H("Microsoft says global IT outage resolved, services restored", 0.5)], D0 + timedelta(hours=8))
check("…and ends when it is reported resolved", out2[k]["status"] == et.ENDED)
out3 = et.update(out2, [H("Airlines count the cost of the global IT outage", 1.0)], D0 + timedelta(days=3))
check("a finished outage is deleted after two days, so the next one is followed afresh",
      out3[k]["status"] == et.ACTIVE and out3[k]["first_seen"] == (D0 + timedelta(days=3)).strftime("%Y-%m-%d"), out3)
multi = et.update({}, [H(WAR), H("Israel strikes Gaza after Hamas attack"), H("China holds drills near Taiwan strait")], D0)
check("several events are followed at once", len(multi) == 3)
for junk in (None, "x", 5, [None, 5, "x", {}, {"title": 5}, {"title": None, "age_hours": 1}], {"a": 1}):
    try:
        ok = et.update(st, junk, D0) == et.sanitize(st)
    except Exception:
        ok = False
    check(f"junk headlines never raise or change anything: {str(junk)[:30]}", ok)
for junk in (None, "x", 5, [], {"a": 1}, {"a": {"status": "BOGUS", "first_seen": "2026-01-01", "last_seen": "2026-01-01"}},
             {"a": {"status": "ACTIVE", "first_seen": "bad", "last_seen": "2026-01-01"}}, {5: {}}, {"a": None}):
    check(f"a junk stored tracker reads as empty: {str(junk)[:40]}", et.sanitize(junk) == {})
check("a stored tracker survives a round trip unchanged", et.sanitize(et.sanitize(long_run)) == et.sanitize(long_run))
check("the dates remembered per event are capped",
      len(et.sanitize({"a": {"status": "ACTIVE", "first_seen": "2020-01-01", "last_seen": "2026-01-01",
                             "days": [(datetime(2020, 1, 1) + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(900)]}})["a"]["days"]) == et.MAX_DAYS_KEPT)

# View and measured effect
v = et.view(multi, D0)
check("the view lists the widest-reach event first", v[0]["tier"] == "SYSTEMIC" and [x["status"] for x in v] == ["ACTIVE"] * 3
      and all(x["historical_effect"] for x in v), [(x["label"], x["tier"]) for x in v])
mixed_state = dict(et.update({}, [H("China holds drills near Taiwan strait")], D0), **ended)
vv = et.view(mixed_state, now + timedelta(days=2))
check("live events come before ended ones", [x["status"] for x in vv] == ["ACTIVE", "ENDED"], [(x["label"], x["status"]) for x in vv])
days = [(D0 + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(8)]
mrows = [{"date": d, "outcome_1": -0.5, "outcome_3": -1.0} for d in days[:6]] + [{"date": "2025-01-01", "outcome_1": 9.0}]
me = et.measured_effect(days, mrows)
check("the measured effect averages the index after the days the event was on the tape",
      me == {"days": 6, "avg_next_day": -0.5, "avg_three_day": -1.0}, me)
check("under five scored days nothing is claimed", et.measured_effect(days, mrows[:4]) is None)
check("the three-day figure needs five scored days of its own",
      et.measured_effect(days, [{"date": d, "outcome_1": 0.2, "outcome_3": (1.0 if i < 3 else None)} for i, d in enumerate(days[:6])])["avg_three_day"] is None)
for junk in (None, "x", [None, 5, {}], [{"date": "x", "outcome_1": "y"}]):
    check(f"junk market rows give no effect: {str(junk)[:30]}", et.measured_effect(days, junk) is None)
check("the view carries the measured effect",
      et.view(st, D0, market_rows=[{"date": "2026-03-02", "outcome_1": 1.0}])[0]["measured_effect"] is None)

# Persistence
check("nothing stored reads as empty", et.load() == {})
check("the tracker is stored and read back", et.save(long_run) is True and et.load() == et.sanitize(long_run))
r1 = et.refresh([H(WAR)], D0 + timedelta(days=400))
check("a refresh loads, updates and stores", r1["russia_ukraine"]["last_seen"] == "2027-04-06" and et.load() == r1, r1["russia_ukraine"]["last_seen"])
_real_load = et.load
et.load = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
check("a failing store never raises", et.refresh([H(WAR)], D0) == {})
et.load = _real_load

# ── 4. Only current, dated headlines ─────────────────────────────────────────
print("[4] current headlines only")
NOW = datetime(2026, 12, 26, 12, 0)
check("a date written into the headline is read", int(ns._embedded_date_age_days("June 13, 2024 Israel-Hamas war", "", NOW)) == 926)
check("a date in the link is read", int(ns._embedded_date_age_days("x", "https://www.cnn.com/2022/10/25/middleeast/raid", NOW)) == 1523)
check("the older of the two counts", int(ns._embedded_date_age_days(
    "December 25, 2026 live updates", "https://www.cnn.com/2024/06/13/world/x", NOW)) == 926)
check("no date → none", ns._embedded_date_age_days("Fed holds rates", "https://www.cnbc.com/fed-holds", NOW) is None
      and ns._embedded_date_age_days(None, None, NOW) is None)
check("an impossible date is ignored", ns._embedded_date_age_days("February 31, 2024 update", "/2024/13/45/", NOW) is None)
cur = lambda **k: ns._is_current(dict({"title": "Fed holds rates steady", "link": "", "age_hours": 5.0}, **k), NOW)
check("a dated, recent headline is current", cur() is True)
check("an undated headline is not current", cur(age_hours=ns._UNKNOWN_AGE) is False and cur(age_hours=None) is False)
check("a headline past the cutoff is not current", cur(age_hours=48.0) is False and cur(age_hours=47.9) is True)
check("a headline dated well in the future is not current", cur(age_hours=-30.0) is False)
check("a fresh stamp on a page about a day long past is not current",
      cur(title="June 13, 2024 Israel-Hamas war") is False and cur(link="https://www.cnn.com/2022/10/25/middleeast/x") is False)
check("a link dated this week is current", cur(link="https://www.cnn.com/2026/12/25/europe/x") is True)
check("an undated headline now carries no weight at all", ns._recency_weight(ns._UNKNOWN_AGE) == 0.0)

# CNN: the live, dated source
def stamp(hours_ago):
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def url(loc, title, hours_ago, with_news=True):
    news = ("<news:news><news:publication><news:name>CNN</news:name></news:publication>"
            f"<news:publication_date>{stamp(hours_ago) if hours_ago is not None else ''}</news:publication_date>"
            f"<news:title>{title}</news:title></news:news>") if with_news else ""
    return f"<url><loc>{loc}</loc>{news}</url>"


SITEMAP = ('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns:news="http://www.google.com/schemas/sitemap-news/0.9" '
           'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
           + url("https://www.cnn.com/2026/12/25/europe/russia-ukraine-strikes", "Russian strikes hit Kyiv as truce ends", 8)
           + url("https://www.cnn.com/2026/12/26/business/fed-rates", "Fed signals pause on rate cuts", 2)
           + url("https://www.cnn.com/2026/12/26/health/e-bikes", "E-bike injuries rising in children", 1)
           + url("https://www.cnn.com/2026/12/26/sport/nba-final", "NBA final preview", 1)
           + url("https://www.cnn.com/2026/12/26/world/no-date", "A story with no date", None)
           + url("https://www.cnn.com/2026/12/26/world/no-news-block", "x", 1, with_news=False)
           + url("https://evil.example.com/2026/12/26/world/x", "Not CNN", 1)
           + url("https://www.cnn.com/specials/middleeast/israel", "Israel", 1)
           + "</urlset>")


class Resp:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body.encode("utf-8")


_real_open = ns.urllib.request.urlopen
ns.urllib.request.urlopen = lambda *a, **k: Resp(SITEMAP)
items = ns._fetch_cnn_news()
check("CNN: only dated articles from market-relevant sections are read, newest first",
      [i["title"] for i in items] == ["Fed signals pause on rate cuts", "Russian strikes hit Kyiv as truce ends"], [i["title"] for i in items])
check("CNN: every item carries a publication time the age parser reads",
      all(0 <= ns._get_headline_age_hours(i["pub_date"]) < 9 for i in items), [i["pub_date"] for i in items])
ns.urllib.request.urlopen = lambda *a, **k: Resp("<not xml")
check("CNN: a broken response gives nothing and does not raise", ns._fetch_cnn_news() == [])
ns.urllib.request.urlopen = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down"))
check("CNN: a failed request gives nothing and does not raise", ns._fetch_cnn_news() == [])
ns.urllib.request.urlopen = _real_open
src = open("analysis/news_sentiment.py").read()
check("the frozen CNN archive feeds and the dead Yahoo feeds are no longer requested",
      "rss.cnn.com/rss/" not in src.split("def get_market_news")[1] and "finance.yahoo.com/news/rssindex" not in src
      and "finance.yahoo.com/rss/topstories" not in src)
check("no unapproved source was added", "foxnews" not in src.lower() and "fox news" not in src.lower())

# The whole pipeline, with every source stubbed
def rfc(hours_ago):
    return format_datetime(datetime.now(timezone.utc) - timedelta(hours=hours_ago))


FEED = [
    {"title": "Fed holds rates steady as inflation cools", "link": "https://www.cnbc.com/a", "pub_date": rfc(3)},
    {"title": "Israel airstrike hits Gaza after Hamas missile attack on border", "link": "https://www.cnbc.com/b", "pub_date": rfc(5)},
    {"title": "June 13, 2024 Israel-Hamas war", "link": "https://www.cnn.com/world/live-news/x", "pub_date": ""},
    {"title": "June 12, 2024 Israel-Hamas war live updates", "link": "https://www.cnn.com/x", "pub_date": rfc(2)},
    {"title": "Several dead after Israeli forces raid in West Bank", "link": "https://www.cnn.com/2022/10/25/middleeast/x", "pub_date": rfc(4)},
    {"title": "Iran nuclear talks stall as sanctions bite harder", "link": "https://www.cnbc.com/c", "pub_date": "not a date"},
    {"title": "Russia invasion of Ukraine enters new phase with missile strikes", "link": "https://www.cnbc.com/d", "pub_date": rfc(72)},
]
_calls = []
ns._fetch_rss = lambda u, timeout=10: (_calls.append(u), [dict(i) for i in FEED] if "cnbc.com/id/100003114" in u else [])[1]
ns._fetch_cnn_news = lambda timeout=10: []
ns._news_cache.clear()
check("a record last seen in the future is scrapped, not kept alive", et.update(r1, [], D0) == {})
check("the stored tracker can be cleared", et.save({}) is True and et.load() == {})
news = ns.get_market_news()
titles = [h["title"] for h in news["headlines"]]
check("only the dated, current headlines survive",
      sorted(titles) == sorted([FEED[0]["title"], FEED[1]["title"]]) and news["dropped_stale"] == 5, titles)
check("every surviving headline has a known age inside the cutoff",
      all(0 <= h["age_hours"] < ns._STALE_CUTOFF_HOURS for h in news["headlines"]))
check("no request went to the frozen or dead feeds", not any("rss.cnn.com" in u or "finance.yahoo.com" in u for u in _calls), _calls)
me_ = news["macro_events"]
check("macro events are tagged with their event, its state and how it moves markets",
      any((e.get("event") or {}).get("key") == "middle_east" and e["event"]["status"] == "ACTIVE" and e["event"]["effect"] for e in me_), me_)
check("the events being followed are returned with the news",
      [t["key"] for t in news["tracked_events"]] == ["middle_east"] and news["tracked_events"][0]["status"] == "ACTIVE"
      and news["tracked_events"][0]["historical_effect"], news["tracked_events"])
ns._news_cache.pop("geo_risk", None)
g1 = ns.assess_geopolitical_risk()
check("fixture: while the conflict is live its fighting headlines count as geopolitical risk",
      "airstrike hits Gaza" in str(g1.get("military_events")) + str(g1.get("tension_events")), g1.get("military_events"))
ei = ns.get_event_intelligence()
check("the event read lists the live theater and carries the tracker",
      [t["key"] for t in ei["theaters"]] == ["middle_east"] and ei["theaters"][0]["status"] == "ACTIVE"
      and ei["tracked_events"] == news["tracked_events"], ei["theaters"])
# The war ends: the tape says so, and it is scrapped from live risk.
FEED[:] = [
    {"title": "Israel-Hamas war ends as peace deal signed in Cairo", "link": "https://www.cnbc.com/e", "pub_date": rfc(1)},
    {"title": "Israel airstrike hits Gaza after Hamas missile attack on border", "link": "https://www.cnbc.com/b", "pub_date": rfc(30)},
    {"title": "Fed holds rates steady as inflation cools", "link": "https://www.cnbc.com/a", "pub_date": rfc(3)},
]
ns._news_cache.clear()
news2 = ns.get_market_news()
check("when the tape reports the war over, the event is marked ended",
      news2["tracked_events"][0]["status"] == "ENDED" and "peace deal signed" in news2["tracked_events"][0]["status_headline"],
      news2["tracked_events"])
mt = [e["title"] for e in news2["macro_events"]]
check("older headlines about the ended event are scrapped; the one reporting the end stays",
      FEED[0]["title"] in mt and FEED[1]["title"] not in mt, mt)
check("the news carries the list of finished events", news2["ended_events"] == ["middle_east"])
ns._news_cache.pop("geo_risk", None)
g2 = ns.assess_geopolitical_risk()
check("old fighting headlines about a finished conflict no longer raise geopolitical risk",
      "airstrike hits Gaza" not in str(g2.get("military_events")) + str(g2.get("tension_events")), g2.get("military_events"))
ei2 = ns.get_event_intelligence()
check("an ended event is no longer a live theater and moves nothing", ei2["theaters"] == [] and ei2["systemic_alert"] is False, ei2["theaters"])
# get_event_read directly
hs = [{"title": "China warships surround Taiwan in blockade drill, missile launched", "age_hours": 1.0},
      {"title": "Chinese military strikes near Taiwan strait escalate", "age_hours": 2.0}]
base = tx.get_event_read(hs)
check("fixture: a systemic theater escalating triggers the defensive tilt", base["systemic_alert"] is True and base["market_adjustment"] < 0)
check("the same tape with the event ended moves nothing",
      tx.get_event_read(hs, ended={"taiwan_strait"})["market_adjustment"] == 0.0
      and tx.get_event_read(hs, ended={"taiwan_strait"})["theaters"] == [])
pz = tx.get_event_read(hs, paused={"taiwan_strait"})
check("a paused theater is listed but not read as escalating",
      pz["systemic_alert"] is False and pz["theaters"][0]["status"] == "PAUSED" and pz["theaters"][0]["escalating"] is False)
for junk in (None, "x", 5, {"a": 1}):
    check(f"junk ended/paused sets change nothing: {junk!r}",
          tx.get_event_read(hs, ended=junk, paused=junk)["market_adjustment"] == base["market_adjustment"])
check("the event read never produces a tilt beyond its cap", abs(base["market_adjustment"]) <= 6.0)
# A tracker failure never blocks the news.
_real_refresh = et.refresh
et.refresh = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
ns._news_cache.clear()
news3 = ns.get_market_news()
check("a failing tracker never blocks the news", news3["total_fetched"] == 3 and news3["tracked_events"] == []
      and len(news3["macro_events"]) >= 1)
et.refresh = _real_refresh

print(f"\ntest_event_tracker: {P} passed, {F} failed")
sys.exit(1 if F else 0)
