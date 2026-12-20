"""
Decision Engine — the autonomous "what to do" layer.

Pure arithmetic over inputs the caller already holds. NO network I/O, NO
caching, NO side effects. The engine never fetches anything: callers pass in
the technical signal, forecast, news sentiment, geopolitical read, and
fundamentals that were already computed for the page. That keeps the request
budget at zero and makes every function deterministic and unit-testable.

Two entry points:
  make_decision(...)   — per-stock verdict for the analyze page / any page
  market_decision(...) — site-wide session stance (risk-on / risk-off)

FAIL CLOSED: if price data is missing/degraded the engine returns UNRATED
rather than grading garbage. A wrong confident answer is worse than no answer.
"""

# Action thresholds on the 0-100 composite
_BUY_NOW = 68
_ACCUMULATE = 58
_HOLD_FLOOR = 42
_REDUCE_FLOOR = 32

# Component weights (sum to 1.0). Technicals carry the most weight because
# they are computed from full price history; news/geo are coarser reads.
_W_TECHNICAL = 0.34
_W_FORECAST = 0.18
_W_NEWS = 0.16
_W_MACRO = 0.16
_W_FUNDAMENTAL = 0.16

_ACTION_INSTRUCTIONS = {
    "BUY": "Enter a position today. Technicals, forecast and the news tape agree.",
    "ACCUMULATE": "Scale in on weakness. The setup is constructive but not fully confirmed.",
    "HOLD": "No edge either way. Hold existing exposure; do not add here.",
    "REDUCE": "Trim exposure into strength. The weight of evidence is deteriorating.",
    "AVOID": "Stand aside. The composite read is against this name right now.",
    "UNRATED": "Data integrity check failed — the system withholds a verdict rather than guess.",
}


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _num(v, default=None):
    """Safe float: returns default on None/NaN/garbage."""
    try:
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):  # NaN / inf
            return default
        return f
    except (TypeError, ValueError):
        return default


def _dict(v):
    """Safe dict: anything that isn't a dict becomes {}."""
    return v if isinstance(v, dict) else {}


def _label(d, key, default=""):
    """Safe uppercase string field from a dict-like input."""
    v = _dict(d).get(key)
    return v.upper() if isinstance(v, str) else default


# ─────────────────────────────────────────────────────────────────────────────
# Component scorers — each returns (score 0-100, drivers[], risks[])
# ─────────────────────────────────────────────────────────────────────────────

def _score_technical(signal):
    """Map the multi-factor signal score (~-10..+10) onto 0-100."""
    drivers, risks = [], []
    raw = _num((signal or {}).get("score"), 0.0)
    score = _clamp(50.0 + raw * 5.0, 0.0, 100.0)
    direction = (signal or {}).get("direction") or "Hold"
    if raw >= 3:
        drivers.append(f"Technical composite {direction} (score {raw:+.0f})")
    elif raw <= -3:
        risks.append(f"Technical composite {direction} (score {raw:+.0f})")
    return score, drivers, risks


def _score_forecast(forecast):
    """Probability edge: blend 7d/30d/90d prob_up into 0-100."""
    drivers, risks = [], []
    fc = _dict(forecast).get("forecasts")
    if not isinstance(fc, list):
        fc = []
    by_days = {f.get("days"): f for f in fc if isinstance(f, dict)}
    probs, weights = [], []
    for days, w in ((7, 0.3), (30, 0.45), (90, 0.25)):
        p = _num(_dict(by_days.get(days)).get("prob_up"))
        if p is not None:
            probs.append(p * w)
            weights.append(w)
    if not weights:
        return 50.0, drivers, risks
    blended = sum(probs) / sum(weights)  # 0-100 already
    # Center at 50 and stretch the edge ×2 so a 58% prob_up reads as 66.
    score = _clamp(50.0 + (blended - 50.0) * 2.0, 0.0, 100.0)
    p30 = _num(_dict(by_days.get(30)).get("prob_up"))
    if p30 is not None and p30 >= 56:
        drivers.append(f"30-day upside probability {p30:.0f}%")
    elif p30 is not None and p30 <= 44:
        risks.append(f"30-day upside probability only {p30:.0f}%")
    return score, drivers, risks


def _score_news(news_sentiment, sector=None):
    """Stock headlines + overall market tape + the stock's own sector tone."""
    drivers, risks = [], []
    ns = _dict(news_sentiment)
    stock_s = _clamp(_num(ns.get("stock_sentiment"), 0.0) or 0.0, -1.0, 1.0)
    mkt = _dict(ns.get("market_sentiment"))
    mkt_s = _clamp(_num(mkt.get("score"), 0.0) or 0.0, -1.0, 1.0)
    sec_s = 0.0
    sec = _dict(ns.get("sector_sentiment")).get(sector) if sector else None
    if isinstance(sec, dict):
        sec_s = _clamp(_num(sec.get("score"), 0.0) or 0.0, -1.0, 1.0)
    combined = 0.55 * stock_s + 0.25 * mkt_s + 0.20 * sec_s  # -1..1
    score = _clamp(50.0 + combined * 50.0, 0.0, 100.0)
    if stock_s >= 0.25:
        drivers.append(f"Stock-specific news tone positive ({stock_s:+.2f})")
    elif stock_s <= -0.25:
        risks.append(f"Stock-specific news tone negative ({stock_s:+.2f})")
    label = mkt.get("label")
    label = label if isinstance(label, str) else ""
    if "Bearish" in label:
        risks.append(f"Market news tape {label}")
    elif "Bullish" in label and "Slightly" not in label:
        drivers.append(f"Market news tape {label}")
    return score, drivers, risks


def _score_macro_geo(geo, tariff, sector=None):
    """Geopolitical + political(tariff/policy) scan mapped to this sector."""
    drivers, risks = [], []
    score = 55.0  # quiet world = mild tailwind
    level = _label(geo, "risk_level", "LOW") or "LOW"
    if level == "CRITICAL":
        score = 25.0
        risks.append("Geopolitical risk CRITICAL — active conflict headlines")
    elif level == "ELEVATED":
        score = 40.0
        risks.append("Geopolitical risk ELEVATED")
    # Sector-specific adjustment from the geo scan (defense up, etc.)
    sec_adj = _num(_dict(_dict(geo).get("sector_adjustments")).get(sector), 0.0) or 0.0
    score = _clamp(score + sec_adj * 4.0, 0.0, 100.0)
    if sec_adj >= 1:
        drivers.append(f"Geo backdrop favors {sector} (+{sec_adj:.0f})")
    elif sec_adj <= -1:
        risks.append(f"Geo backdrop pressures {sector} ({sec_adj:.0f})")
    # Tariff / trade-policy overlay
    t_dir = _label(tariff, "tariff_direction", "QUIET") or "QUIET"
    t_adj = _num(_dict(_dict(tariff).get("sector_adjustments")).get(sector), 0.0) or 0.0
    if t_dir == "ESCALATING":
        score = _clamp(score - 8.0 + t_adj * 3.0, 0.0, 100.0)
        if t_adj < 0:
            risks.append(f"Tariff escalation headwind for {sector}")
    elif t_dir == "DE_ESCALATING":
        score = _clamp(score + 5.0 + t_adj * 3.0, 0.0, 100.0)
        drivers.append("Trade tensions de-escalating")
    return score, drivers, risks


def _score_fundamental(info):
    """Valuation + quality read from available fundamentals. Starts neutral."""
    drivers, risks = [], []
    score = 50.0
    inf = info or {}

    pe = _num(inf.get("pe_ratio"))
    if pe is not None and pe > 0:
        if pe < 15:
            score += 10
            drivers.append(f"Inexpensive at {pe:.1f}x trailing earnings")
        elif pe < 28:
            score += 4
        elif pe > 60:
            score -= 10
            risks.append(f"Rich valuation at {pe:.1f}x trailing earnings")
        elif pe > 40:
            score -= 5
            risks.append(f"Elevated valuation ({pe:.1f}x)")
    elif pe is not None and pe <= 0:
        # trailingPE of 0 from the feed means "unknown", not free — ignore.
        pass

    # Position in the 52-week range: strength is information, basing is risk.
    px = _num(inf.get("current_price"))
    hi = _num(inf.get("fifty_two_week_high"))
    lo = _num(inf.get("fifty_two_week_low"))
    if px and hi and lo and hi > lo > 0:
        pos = _clamp((px - lo) / (hi - lo), 0.0, 1.0)
        if pos >= 0.80:
            score += 8
            drivers.append(f"Trading in top {100 - pos * 100:.0f}% of 52-week range")
        elif pos <= 0.20:
            score -= 8
            risks.append(f"Near 52-week lows ({pos * 100:.0f}% of range)")

    # The quote feed reports the yield in percent (0.74 = 0.74%). The old
    # "below 1 means a fraction" guess turned every sub-1% yielder into a
    # 26-92% payer and awarded the bonus. Implausible yields are ignored.
    dy = _num(inf.get("dividend_yield"), 0.0) or 0.0
    if 2.5 <= dy <= 25:
        score += 4
        drivers.append(f"Pays {dy:.1f}% dividend")

    beta = _num(inf.get("beta"))
    if beta is not None and beta > 1.8:
        score -= 4
        risks.append(f"High beta {beta:.1f} — amplifies any market selloff")

    mc = _num(inf.get("market_cap"), 0.0) or 0.0
    if 0 < mc < 2e9:
        score -= 5
        risks.append("Small cap — thinner liquidity, wider swings")

    return _clamp(score, 0.0, 100.0), drivers, risks


# ─────────────────────────────────────────────────────────────────────────────
# Per-stock decision
# ─────────────────────────────────────────────────────────────────────────────

_TIMING_GRADES = ("BUY_NOW", "ACCUMULATE", "WAIT", "AVOID")
# Horizons (calendar days) a new position is expected to live through.
_HEADWIND_HORIZONS = (7, 14, 30, 60, 90)
_EDGE_DOWN = 45.0  # same "edge down" line the forecast panel draws


def _forecast_headwind(forecast):
    """One-line reason when the price projection argues against a new entry.

    Returns "" when there is no headwind or no usable forecast (missing data is
    never treated as a headwind). Triggers on either:
      * the 30-day probability of a gain is below 50% (median projection down)
      * any horizon out to 90 days reads "edge down" (<= 45% probability up)
    """
    rows = _dict(forecast).get("forecasts")
    if not isinstance(rows, (list, tuple)):
        return ""
    probs = {}
    for fc in rows:
        if not isinstance(fc, dict):
            continue
        d = _num(fc.get("days"))
        p = _num(fc.get("prob_up"))
        if d is None or p is None or not (0.0 <= p <= 100.0):
            continue
        probs[int(d)] = p
    worst_days, worst_p = None, None
    for d in _HEADWIND_HORIZONS:
        p = probs.get(d)
        if p is not None and (worst_p is None or p < worst_p):
            worst_days, worst_p = d, p
    if worst_p is not None and worst_p <= _EDGE_DOWN:
        return (f"{worst_days}-day projection reads edge down ({worst_p:.0f}% probability "
                f"of a gain) — new entries withheld")
    p30 = probs.get(30)
    if p30 is not None and p30 < 50.0:
        return (f"30-day projection is negative ({p30:.0f}% probability of a gain) — "
                f"new entries withheld")
    return ""


def _event_tilt(events):
    """Bounded tilt from event intelligence (outages, threats, IPOs...).

    Each event class carries a historical reaction profile; the module caps
    its own adjustment at ±6 and we clamp again here — belt and suspenders.
    Returns (tilt_points, drivers[], risks[]). Fail-safe: garbage → neutral.
    """
    ev = _dict(events)
    tilt = _clamp(_num(ev.get("market_adjustment"), 0.0) or 0.0, -6.0, 6.0)
    drivers, risks = [], []
    notes = ev.get("notes")
    notes = [n for n in notes if isinstance(n, str)] if isinstance(notes, list) else []
    if tilt > 0:
        drivers.extend(notes[:2])
    elif tilt < 0 or ev.get("systemic_alert"):
        risks.extend(notes[:2])
    return tilt, drivers, risks


def make_decision(info=None, signal=None, forecast=None, news_sentiment=None,
                  geo=None, tariff=None, timing=None, earnings_days=None,
                  price_check=None, events=None):
    """Combine every scanner into one autonomous verdict.

    All inputs optional; missing inputs score neutral (50). Returns a dict:
      action, conviction, stance, score, components{}, drivers[], risks[],
      instruction, ok, earnings_blackout, earnings_days, base_action,
      timing_grade

    `timing` is a stb_timing.compute_timing() result. Together with
    stb_timing.reconcile_with_verdict() it guarantees the verdict and the
    entry call shown beside it can never contradict each other:
      BUY            only with a BUY_NOW entry read (or no graded read at all)
      ACCUMULATE     entry read ACCUMULATE or WAIT
      HOLD/REDUCE/AVOID   no new entry
    """
    # FAIL CLOSED — no usable price means no verdict.
    px = _num((info or {}).get("current_price"))
    if px is None or px <= 0:
        return {
            "ok": False,
            "action": "UNRATED",
            "stance": "NEUTRAL",
            "conviction": 0,
            "score": None,
            "components": {},
            "drivers": [],
            "risks": ["Price data unavailable or failed integrity checks"],
            "instruction": _ACTION_INSTRUCTIONS["UNRATED"],
            "earnings_blackout": False,
            "earnings_days": None,
            "base_action": "UNRATED",
            "timing_grade": None,
        }

    # FAIL CLOSED — two independent sources disagree on the price itself.
    # Only an actual measured MISMATCH withholds; UNVERIFIED never does.
    pc = _dict(price_check)
    pc_status = _label(pc, "status", "")
    if pc_status == "MISMATCH":
        dev = _num(pc.get("deviation_pct"))
        ref = _num(pc.get("reference_price"))
        detail = ""
        if dev is not None and ref is not None:
            detail = f" (live ${px:,.2f} vs reference ${ref:,.2f}, {dev:.1f}% apart)"
        return {
            "ok": False,
            "action": "UNRATED",
            "stance": "NEUTRAL",
            "conviction": 0,
            "score": None,
            "components": {},
            "drivers": [],
            "risks": [f"Cross-source price mismatch{detail} — verdict withheld until sources agree"],
            "instruction": _ACTION_INSTRUCTIONS["UNRATED"],
            "earnings_blackout": False,
            "earnings_days": None,
            "base_action": "UNRATED",
            "timing_grade": None,
        }

    sector = (info or {}).get("sector")
    if sector in ("N/A", "Unknown", ""):
        sector = None

    t_score, t_dr, t_rk = _score_technical(signal)
    f_score, f_dr, f_rk = _score_forecast(forecast)
    n_score, n_dr, n_rk = _score_news(news_sentiment, sector)
    m_score, m_dr, m_rk = _score_macro_geo(geo, tariff, sector)
    u_score, u_dr, u_rk = _score_fundamental(info)

    # Event intelligence tilt — historical-reaction read of outages, security
    # threats, IPO tape, shutdowns etc. Bounded ±6 on the macro component so
    # it can tilt a verdict, never create one. Absent/garbage input = 0.
    ev_tilt, ev_dr, ev_rk = _event_tilt(events)
    if ev_tilt:
        m_score = _clamp(m_score + ev_tilt, 0.0, 100.0)
    m_dr = m_dr + ev_dr
    m_rk = m_rk + ev_rk

    composite = (
        t_score * _W_TECHNICAL
        + f_score * _W_FORECAST
        + n_score * _W_NEWS
        + m_score * _W_MACRO
        + u_score * _W_FUNDAMENTAL
    )

    drivers = t_dr + f_dr + n_dr + m_dr + u_dr
    risks = t_rk + f_rk + n_rk + m_rk + u_rk

    # Entry-timing read from the STB timing engine when available. Only a
    # graded read (ok=True, one of the four grades) is ever consumed — a
    # withheld/UNRATED timing result is ignored, never treated as a veto.
    timing_grade = None
    if isinstance(timing, dict) and timing.get("ok"):
        _g = str(timing.get("grade") or "").upper()
        if _g in _TIMING_GRADES:
            timing_grade = _g

    if composite >= _BUY_NOW:
        action = "BUY"
    elif composite >= _ACCUMULATE:
        action = "ACCUMULATE"
    elif composite >= _HOLD_FLOOR:
        action = "HOLD"
    elif composite >= _REDUCE_FLOOR:
        action = "REDUCE"
    else:
        action = "AVOID"
    base_action = action

    # Guard lines (vetoes, caps, evidence warnings) are collected separately
    # and listed FIRST, so the reason an action was cut can never be pushed
    # off the end of the six-line risk list by lower-value component notes.
    guards = []

    # ── Rule order: the one promotion first, then every cap. ────────────────
    # A cap applied after the promotion cannot be undone by it, so capital
    # preservation always has the last word.
    #
    # 1. Timing confirmation (the only promotion): a constructive composite
    #    with a clean entry becomes BUY.
    if timing_grade == "BUY_NOW" and action == "ACCUMULATE":
        action = "BUY"
        drivers.append("Entry timing engine confirms BUY NOW")

    # 2. Timing caps. BUY means "enter at current levels", so it requires the
    #    timing engine to agree; anything less is at most a scale-in, and a
    #    hostile entry read withholds new entries altogether.
    if timing_grade == "AVOID" and action in ("BUY", "ACCUMULATE"):
        action = "HOLD"
        guards.append("Entry timing engine reads AVOID — new entries withheld")
    elif timing_grade in ("WAIT", "ACCUMULATE") and action == "BUY":
        action = "ACCUMULATE"
        guards.append(
            "BUY capped to ACCUMULATE: entry timing reads "
            + ("WAIT — scale in on weakness, do not chase" if timing_grade == "WAIT"
               else "ACCUMULATE — scale in, full size not confirmed"))

    # 3. Geopolitical cap.
    level = _label(geo, "risk_level", "LOW") or "LOW"
    if level == "CRITICAL" and action == "BUY":
        action = "ACCUMULATE"
        guards.append("BUY capped to ACCUMULATE: geopolitical risk is CRITICAL")

    # 4. Forecast headwind. The system never issues a bullish verdict against
    #    its own price projection: a negative 30-day median, or an outright
    #    "edge down" read at any horizon out to 90 days, withholds new entries.
    headwind = _forecast_headwind(forecast)
    if headwind and action in ("BUY", "ACCUMULATE"):
        action = "HOLD"
        guards.append(headwind)

    # 5. Earnings blackout — a known binary event inside 7 days gates new entries.
    earnings_blackout = False
    ed = _num(earnings_days)
    ed = int(ed) if ed is not None and ed >= 0 else None
    if ed is not None and ed <= 7 and action in ("BUY", "ACCUMULATE"):
        action = "HOLD"
        earnings_blackout = True
        guards.append(f"Earnings in {ed}d — binary event; new entries withheld until the print clears")

    stance = ("BULLISH" if composite >= _ACCUMULATE
              else "BEARISH" if composite < _HOLD_FLOOR
              else "NEUTRAL")
    # Conviction = distance from 50, scaled; agreement across components adds.
    comp_scores = [t_score, f_score, n_score, m_score, u_score]
    same_side = sum(1 for c in comp_scores
                    if (c - 50) * (composite - 50) > 0 and abs(c - 50) >= 3)
    conviction = _clamp(round(abs(composite - 50) * 2.2 + same_side * 6), 5, 97)
    # Disagreement guard — accuracy means never being confidently wrong.
    # When the components span a wide range (the chart says one thing, the
    # world says another), the composite is a coin toss dressed up as a
    # number: cut conviction and say so out loud.
    spread = max(comp_scores) - min(comp_scores)
    if spread >= 45:
        conviction = _clamp(round(conviction * 0.65), 5, 97)
        guards.append(f"Evidence split — component scores span {spread:.0f} points; conviction reduced")
    # Cross-source tolerance band — sources differ but not enough to withhold.
    if pc_status == "TOLERANCE":
        dev = _num(pc.get("deviation_pct"))
        conviction = _clamp(round(conviction * 0.8), 5, 97)
        guards.append(
            "Price sources differ by "
            + (f"{dev:.1f}%" if dev is not None else "3-10%")
            + " — verdict stands, conviction reduced")
    risks = guards + risks

    # A bullish read that a guard cut to HOLD is not "no edge either way":
    # say that the setup is constructive and why the entry is withheld.
    vetoed = bool(action == "HOLD" and base_action in ("BUY", "ACCUMULATE"))
    instruction = _ACTION_INSTRUCTIONS[action]
    if vetoed:
        instruction = ("Constructive read, entry withheld. Hold existing exposure; "
                       "do not add until the guard listed first under risks clears.")
        conviction = min(conviction, 50)

    return {
        "ok": True,
        "action": action,
        "stance": stance,
        "conviction": int(conviction),
        "score": round(composite, 1),
        "components": {
            "technical": round(t_score, 1),
            "forecast": round(f_score, 1),
            "news": round(n_score, 1),
            "macro_geo": round(m_score, 1),
            "fundamental": round(u_score, 1),
        },
        "drivers": drivers[:6],
        "risks": risks[:6],
        "instruction": instruction,
        "vetoed": vetoed,
        "earnings_blackout": earnings_blackout,
        "earnings_days": ed,
        # What the composite alone said, and the entry-timing grade that was
        # consumed (None = no graded timing read was available).
        "base_action": base_action,
        "timing_grade": timing_grade,
    }


def apply_earnings_gate(decision, earnings_days):
    """Post-hoc earnings blackout for a verdict computed before the earnings
    date was known. Pure: returns the SAME object when nothing changes, else a
    gated copy. Only ever lowers BUY/ACCUMULATE to HOLD. Never raises."""
    try:
        if not isinstance(decision, dict) or not decision.get("ok"):
            return decision
        ed = _num(earnings_days)
        if ed is None or ed < 0 or ed > 7:
            return decision
        if decision.get("action") not in ("BUY", "ACCUMULATE"):
            return decision
        ed = int(ed)
        out = dict(decision)
        out["action"] = "HOLD"
        out["earnings_blackout"] = True
        out["earnings_days"] = ed
        out["vetoed"] = True
        out["conviction"] = min(int(_num(decision.get("conviction"), 50) or 50), 50)
        out["instruction"] = ("Constructive read, entry withheld. Hold existing exposure; "
                              "do not add until the guard listed first under risks clears.")
        note = f"Earnings in {ed}d — binary event; new entries withheld until the print clears"
        out["risks"] = ([note] + [r for r in (decision.get("risks") or []) if r != note])[:6]
        return out
    except Exception:
        return decision


# ─────────────────────────────────────────────────────────────────────────────
# Site-wide market stance
# ─────────────────────────────────────────────────────────────────────────────

def market_decision(market_sentiment=None, geo=None, tariff=None, events=None):
    """Session-level stance for the whole site: RISK_ON / NEUTRAL / RISK_OFF.

    Pure function over already-fetched reads. Every page can render this
    without a single extra request.
    """
    ms = _dict(market_sentiment)
    score = _clamp(_num(ms.get("score"), 0.0) or 0.0, -1.0, 1.0)  # -1..1
    level = _label(geo, "risk_level", "LOW") or "LOW"
    t_dir = _label(tariff, "tariff_direction", "QUIET") or "QUIET"

    pts = score * 40.0  # news tape: -40..+40
    notes = []
    if level == "CRITICAL":
        pts -= 35
        notes.append("Geopolitical risk CRITICAL")
    elif level == "ELEVATED":
        pts -= 15
        notes.append("Geopolitical risk elevated")
    if t_dir == "ESCALATING":
        pts -= 10
        notes.append("Trade tensions escalating")
    elif t_dir == "DE_ESCALATING":
        pts += 6
        notes.append("Trade tensions easing")

    # Event intelligence — same bounded tilt the per-stock engine uses.
    ev_tilt, _, _ = _event_tilt(events)
    if ev_tilt:
        pts += ev_tilt
        ev_notes = _dict(events).get("notes")
        if isinstance(ev_notes, list) and ev_notes and isinstance(ev_notes[0], str):
            notes.append(ev_notes[0][:90])

    label = ms.get("label")
    if isinstance(label, str) and label:
        notes.insert(0, f"News tape {label}")

    if pts >= 12:
        stance, instruction = "RISK_ON", (
            "Favor long exposure. Lean into the strongest technical setups; "
            "the tape and macro backdrop support risk.")
    elif pts <= -12:
        stance, instruction = "RISK_OFF", (
            "Defense first. No new longs into weakness; tighten stops and "
            "let the macro picture clear before adding risk.")
    else:
        stance, instruction = "NEUTRAL", (
            "Mixed tape. Trade single-name setups only — no market-direction "
            "bets until the signal firms up.")

    return {
        "stance": stance,
        "score": round(pts, 1),
        "notes": notes[:4],
        "instruction": instruction,
    }
