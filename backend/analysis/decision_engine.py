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


def _score_news(news_sentiment, sector=None, blend=None):
    """Stock headlines + overall market tape + the stock's own sector tone."""
    b_stock, b_mkt, b_sec = 0.55, 0.25, 0.20
    if isinstance(blend, dict):
        try:
            vals = [float(blend["stock"]), float(blend["market"]), float(blend["sector"])]
            tot = sum(vals)
            if all(0.05 <= v <= 0.95 for v in vals) and tot > 0:
                b_stock, b_mkt, b_sec = (v / tot for v in vals)
        except (KeyError, TypeError, ValueError):
            pass
    drivers, risks = [], []
    ns = _dict(news_sentiment)
    stock_s = _clamp(_num(ns.get("stock_sentiment"), 0.0) or 0.0, -1.0, 1.0)
    mkt = _dict(ns.get("market_sentiment"))
    mkt_s = _clamp(_num(mkt.get("score"), 0.0) or 0.0, -1.0, 1.0)
    sec_s = 0.0
    sec = _dict(ns.get("sector_sentiment")).get(sector) if sector else None
    if isinstance(sec, dict):
        sec_s = _clamp(_num(sec.get("score"), 0.0) or 0.0, -1.0, 1.0)
    combined = b_stock * stock_s + b_mkt * mkt_s + b_sec * sec_s  # -1..1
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


def _score_macro_geo(geo, tariff, sector=None, geo_scores=None):
    """Geopolitical + political(tariff/policy) scan mapped to this sector."""
    drivers, risks = [], []
    score = 55.0  # quiet world = mild tailwind
    level = _label(geo, "risk_level", "LOW") or "LOW"
    # Learned alarm levels can only soften the hand-set penalty, inside
    # CRITICAL 25-40 and ELEVATED 40-48; anything else is ignored.
    gs = geo_scores if isinstance(geo_scores, dict) else {}
    crit = _num(gs.get("CRITICAL"), 25.0)
    elev = _num(gs.get("ELEVATED"), 40.0)
    crit = _clamp(crit if crit is not None else 25.0, 25.0, 40.0)
    elev = _clamp(elev if elev is not None else 40.0, 40.0, 48.0)
    if level == "CRITICAL":
        score = crit
        risks.append("Geopolitical risk CRITICAL — active conflict headlines")
    elif level == "ELEVATED":
        score = elev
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


_NOTCH_DOWN = {"BUY": "ACCUMULATE", "ACCUMULATE": "HOLD"}

# ─────────────────────────────────────────────────────────────────────────────
# Market regime + confidence model inputs (shared with the self-learning layer
# so what is trained and what is applied can never be computed two ways)
# ─────────────────────────────────────────────────────────────────────────────

REGIMES = ("RISK_ON", "NEUTRAL", "RISK_OFF")


def regime_tag(index_closes):
    """Market regime from an index close series (oldest first), using only the
    series itself so the same rule can be replayed on any past date.

      RISK_OFF  index below its 200-day average, or 20-day realised volatility
                above 28% annualised
      RISK_ON   index above its 50-day average, 50-day above 200-day, and
                volatility below 18%
      NEUTRAL   everything else
    Returns None when the series is too short or unusable."""
    try:
        cl = [float(x) for x in index_closes if x is not None]
        if len(cl) < 210 or any(c <= 0 or c != c for c in cl[-210:]):
            return None
        last = cl[-1]
        sma50 = sum(cl[-50:]) / 50.0
        sma200 = sum(cl[-200:]) / 200.0
        import math
        rets = [math.log(cl[i] / cl[i - 1]) for i in range(len(cl) - 20, len(cl))]
        mean = sum(rets) / len(rets)
        vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)) * math.sqrt(252.0) * 100.0
        if last < sma200 or vol > 28.0:
            return "RISK_OFF"
        if last > sma50 > sma200 and vol < 18.0:
            return "RISK_ON"
        return "NEUTRAL"
    except Exception:
        return None


def annual_vol(closes, n=60):
    """Annualised volatility (%) of the last n daily log returns, or None."""
    try:
        import math
        cl = [float(x) for x in closes[-(n + 1):]]
        if len(cl) < 21 or any(c <= 0 or c != c for c in cl):
            return None
        rets = [math.log(cl[i] / cl[i - 1]) for i in range(1, len(cl))]
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
        return math.sqrt(var) * math.sqrt(252.0) * 100.0
    except Exception:
        return None


META_FEATURES = ("technical", "forecast", "news", "macro_geo", "fundamental",
                 "timing", "spread", "vol")


def meta_features(components, timing_score=None, vol=None):
    """Feature vector for the confidence model, in META_FEATURES order. Each
    is centred and scaled to roughly -1..1; a missing input is 0 (neutral)."""
    comps = components if isinstance(components, dict) else {}
    vals = []
    present = []
    for k in ("technical", "forecast", "news", "macro_geo", "fundamental"):
        v = _num(comps.get(k))
        if v is None:
            vals.append(0.0)
        else:
            vals.append(_clamp((v - 50.0) / 25.0, -2.0, 2.0))
            present.append(v)
    ts = _num(timing_score)
    vals.append(0.0 if ts is None else _clamp((ts - 55.0) / 25.0, -2.0, 2.0))
    spread = (max(present) - min(present)) if len(present) >= 2 else 0.0
    vals.append(_clamp(spread / 40.0 - 0.6, -1.0, 2.0))
    vv = _num(vol)
    vals.append(0.0 if vv is None else _clamp((vv - 30.0) / 20.0, -1.5, 2.5))
    return vals


def meta_probability(model, components, timing_score=None, vol=None):
    """P(this stock beats the index over the next 30 days) from the learned
    confidence model, in 0..1, or None when there is no usable model."""
    try:
        if not isinstance(model, dict) or not model.get("active"):
            return None
        coef = model.get("coef")
        b0 = _num(model.get("intercept"))
        if not isinstance(coef, (list, tuple)) or len(coef) != len(META_FEATURES) or b0 is None:
            return None
        cs = [_num(c) for c in coef]
        if any(c is None or abs(c) > 1.5 for c in cs) or abs(b0) > 1.5:
            return None
        import math
        z = b0 + sum(c * x for c, x in zip(cs, meta_features(components, timing_score, vol)))
        z = _clamp(z, -6.0, 6.0)
        return 1.0 / (1.0 + math.exp(-z))
    except Exception:
        return None


def _learned_view(learned):
    """Read the self-learning parameter set defensively. Anything missing,
    malformed or out of bounds falls back to the hand-set value, so a bad
    parameter store can never produce a verdict the baseline rules forbid."""
    L = learned if isinstance(learned, dict) else {}
    base = {"technical": _W_TECHNICAL, "forecast": _W_FORECAST, "news": _W_NEWS,
            "macro_geo": _W_MACRO, "fundamental": _W_FUNDAMENTAL}
    def _valid(w):
        if not isinstance(w, dict):
            return None
        try:
            cand = {k: float(w[k]) for k in base}
            tot = sum(cand.values())
            if tot > 0 and all(base[k] * 0.45 <= cand[k] / tot <= base[k] * 1.7 for k in base):
                return {k: cand[k] / tot for k in base}
        except (KeyError, TypeError, ValueError):
            pass
        return None

    weights = _valid(L.get("weights")) or dict(base)
    regime_weights = {}
    rw = L.get("regime_weights")
    if isinstance(rw, dict):
        for rg in REGIMES:
            v = _valid(rw.get(rg))
            if v:
                regime_weights[rg] = v
    shift = _num(L.get("threshold_shift"), 0.0) or 0.0
    gain = _num(L.get("event_gain"), 1.0)
    mem = L.get("ticker_memory")
    guards = L.get("guards")
    return {
        "weights": weights,
        "regime_weights": regime_weights,
        "meta": L.get("meta_model") if isinstance(L.get("meta_model"), dict) else None,
        "shift": _clamp(shift, 0.0, 6.0),
        "promotion": L.get("timing_promotion") is not False,
        "memory": mem if isinstance(mem, dict) else {},
        "guards": guards if isinstance(guards, list) else [],
        "lead_guards": [g.get("component") for g in (L.get("lead_guards") or [])
                        if isinstance(g, dict) and g.get("component") in base]
                       if isinstance(L.get("lead_guards"), list) else [],
        "ctx_guards": [g.get("id") for g in (L.get("ctx_guards") or [])
                       if isinstance(g, dict) and isinstance(g.get("id"), str)]
                      if isinstance(L.get("ctx_guards"), list) else [],
        "breadth_caution": L.get("breadth_caution") if isinstance(L.get("breadth_caution"), dict) else None,
        "hold_guards": [g.get("id") for g in (L.get("hold_guards") or [])
                        if isinstance(g, dict) and isinstance(g.get("id"), str)][:4]
                       if isinstance(L.get("hold_guards"), list) else [],
        "rank_caution": L.get("rank_caution") if isinstance(L.get("rank_caution"), dict) else None,
        "blend": L.get("news_blend") if isinstance(L.get("news_blend"), dict) else None,
        "geo_scores": L.get("geo_scores") if isinstance(L.get("geo_scores"), dict) else None,
        "event_gain": _clamp(gain if gain is not None else 1.0, 0.5, 1.5),
        "version": L.get("version"),
    }


def make_decision(info=None, signal=None, forecast=None, news_sentiment=None,
                  geo=None, tariff=None, timing=None, earnings_days=None,
                  price_check=None, events=None, learned=None, ticker=None,
                  regime=None, annual_vol_pct=None):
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

    # Self-learned parameters (predictions.self_learning). None = hand-set
    # baseline. Learned values re-weight evidence and can remove a bullish
    # call; nothing learned can create one the rules below would not allow.
    LV = _learned_view(learned)
    learned_notes = []

    t_score, t_dr, t_rk = _score_technical(signal)
    f_score, f_dr, f_rk = _score_forecast(forecast)
    n_score, n_dr, n_rk = _score_news(news_sentiment, sector, LV["blend"])
    m_score, m_dr, m_rk = _score_macro_geo(geo, tariff, sector, LV["geo_scores"])
    u_score, u_dr, u_rk = _score_fundamental(info)

    # Event intelligence tilt — historical-reaction read of outages, security
    # threats, IPO tape, shutdowns etc. Bounded ±6 on the macro component so
    # it can tilt a verdict, never create one. Absent/garbage input = 0.
    ev_tilt, ev_dr, ev_rk = _event_tilt(events)
    ev_tilt = _clamp(ev_tilt * LV["event_gain"], -6.0, 6.0)
    if ev_tilt:
        m_score = _clamp(m_score + ev_tilt, 0.0, 100.0)
    m_dr = m_dr + ev_dr
    m_rk = m_rk + ev_rk

    # Regime-specific weights when the learner has proven a set for the
    # current market regime; otherwise the all-weather set.
    regime = regime if regime in REGIMES else None
    _w = LV["weights"]
    if regime and regime in LV["regime_weights"]:
        _w = LV["regime_weights"][regime]
        learned_notes.append(f"{regime.lower().replace('_', '-')} weights")
    composite = (
        t_score * _w["technical"]
        + f_score * _w["forecast"]
        + n_score * _w["news"]
        + m_score * _w["macro_geo"]
        + u_score * _w["fundamental"]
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

    # The bullish lines can only be raised by learning, never lowered.
    _shift = LV["shift"]
    if composite >= _BUY_NOW + _shift:
        action = "BUY"
    elif composite >= _ACCUMULATE + _shift:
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
    if timing_grade == "BUY_NOW" and action == "ACCUMULATE" and LV["promotion"]:
        action = "BUY"
        drivers.append("Entry timing engine confirms BUY NOW")
    elif timing_grade == "BUY_NOW" and action == "ACCUMULATE":
        learned_notes.append("timing promotion suspended")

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

    # 6. Learned guards — conditions under which bullish reads have reliably
    #    lost to the index become a one-notch step down.
    _comp_now = {"technical": t_score, "forecast": f_score, "news": n_score,
                 "macro_geo": m_score, "fundamental": u_score}
    for g in LV["guards"][:12]:
        if not isinstance(g, dict) or action not in _NOTCH_DOWN:
            continue
        cv = _comp_now.get(g.get("component"))
        cut = _num(g.get("cut"))
        if cv is None or cut is None or cv > cut:
            continue
        action = _NOTCH_DOWN[action]
        guards.append(
            f"Learned guard: bullish reads with {g.get('component')} at or below {cut:.0f} "
            f"have lagged the index — stepped down to {action}")
        learned_notes.append(f"guard {g.get('id')}")
        break

    # 6b. Lessons from the graded record — when bullish calls led by one input
    #     have graded bad more often than good, a bullish call led by that
    #     input is stepped one notch down. At most one learned step from 6/6b.
    if action in _NOTCH_DOWN and not any(n.startswith("guard ") for n in learned_notes):
        _lead, _push = None, 0.5
        for _c, _w in (("technical", _W_TECHNICAL), ("forecast", _W_FORECAST), ("news", _W_NEWS),
                       ("macro_geo", _W_MACRO), ("fundamental", _W_FUNDAMENTAL)):
            _v = _num(_comp_now.get(_c))
            if _v is not None and (_v - 50.0) * _w > _push:
                _lead, _push = _c, (_v - 50.0) * _w
        if _lead and _lead in LV["lead_guards"]:
            action = _NOTCH_DOWN[action]
            guards.append(
                f"Lesson from the record: bullish calls led by the {_lead.replace('_', ' ')} read "
                f"have graded bad more often than good — stepped down to {action}")
            learned_notes.append(f"lesson {_lead}")

    # 6c. Context lessons — bullish calls made in this market regime, or on a
    #     stock this volatile, have graded bad more often than good. Still at
    #     most one learned step from 6 / 6b / 6c together.
    if action in _NOTCH_DOWN and LV["ctx_guards"] and not any(
            n.startswith(("guard ", "lesson ")) for n in learned_notes):
        _ctx_now = []
        if regime in REGIMES:
            _ctx_now.append(("regime:%s" % regime, {
                "RISK_ON": "a calm, rising market", "NEUTRAL": "a mixed market",
                "RISK_OFF": "a stressed market"}[regime]))
        _av = _num(annual_vol_pct)
        if _av is not None and _av > 0:
            _vb = "low" if _av < 22.0 else ("mid" if _av < 35.0 else "high")
            _ctx_now.append(("vol:%s" % _vb, {"low": "quiet stocks", "mid": "average-volatility stocks",
                                               "high": "volatile stocks"}[_vb]))
        for _cid, _words in _ctx_now:
            if _cid in LV["ctx_guards"]:
                action = _NOTCH_DOWN[action]
                guards.append(
                    f"Lesson from the record: bullish calls made in {_words} have graded bad more "
                    f"often than good — stepped down to {action}")
                learned_notes.append(f"context {_cid}")
                break

    # 6d. Ranking caution — on the system's own record, stronger calls have
    #     lately done worse than weaker ones, so the top call is not earning
    #     its place: BUY is stepped to ACCUMULATE. Expires after ten days
    #     unless the learning cycle renews it. Still one learned step in all.
    _rc = LV["rank_caution"]
    if action == "BUY" and _rc and not any(
            n.startswith(("guard ", "lesson ", "context ")) for n in learned_notes):
        try:
            from datetime import datetime as _dt_rc
            _age_rc = (_dt_rc.utcnow().date() - _dt_rc.strptime(str(_rc.get("date"))[:10], "%Y-%m-%d").date()).days
            _ic_rc = _num(_rc.get("ic"))
            if 0 <= _age_rc <= 10 and _ic_rc is not None and _ic_rc < 0:
                action = "ACCUMULATE"
                guards.append(
                    "Ranking caution: on the record, stronger calls have lately done worse than "
                    "weaker ones — stepped down to ACCUMULATE")
                learned_notes.append("ranking caution")
        except (TypeError, ValueError):
            pass

    # 6e. Hold lessons — a Hold the evidence itself produced (not a bullish
    #     read cut back by a guard) is stepped to REDUCE when Holds made under
    #     the same condition have gone on to lose to the index by a wide
    #     margin. Never applied to a withheld or unrated verdict.
    _ed_h = _num(earnings_days)
    if (action == "HOLD" and base_action == "HOLD" and LV["hold_guards"] and not earnings_blackout
            and not (_ed_h is not None and 0 <= _ed_h <= 7)):
        for _hid in LV["hold_guards"]:
            _hit = False
            if _hid == "regime:RISK_OFF":
                _hit = regime == "RISK_OFF"
            elif _hid == "vol:high":
                _hv = _num(annual_vol_pct)
                _hit = _hv is not None and _hv >= 35.0
            elif "<=" in _hid:
                _hc, _, _hcut = _hid.partition("<=")
                _hval, _hcut = _num(_comp_now.get(_hc)), _num(_hcut)
                _hit = _hval is not None and _hcut is not None and _hval <= _hcut
            if _hit:
                action = "REDUCE"
                if _hid == "regime:RISK_OFF":
                    _hw = "made in a stressed market"
                elif _hid == "vol:high":
                    _hw = "on stocks this volatile"
                else:
                    _hw = "with a weak " + {"technical": "technical", "forecast": "price-forecast", "news": "news",
                                            "macro_geo": "macro", "fundamental": "fundamental"}.get(
                        _hid.partition("<=")[0], "input") + " read"
                guards.append(
                    f"Lesson from the record: Hold calls {_hw} have gone on to lose to the index by a "
                    f"wide margin — stepped to REDUCE")
                learned_notes.append(f"hold-lesson {_hid}")
                break

    # 7. Repeat-miss memory — a name the system has kept getting wrong in the
    #    same direction is stepped one notch toward HOLD.
    _mem = LV["memory"].get(str(ticker or "").upper()) if ticker else None
    if isinstance(_mem, dict):
        _bull = int(_num(_mem.get("bull"), 0) or 0)
        _ba = _num(_mem.get("bull_avg"))
        for _i in range(max(0, min(_bull, 2))):
            if action in _NOTCH_DOWN:
                action = _NOTCH_DOWN[action]
                if _i == 0:
                    guards.append(
                        "Repeat-miss memory: earlier bullish calls on this name lagged the index"
                        + (f" by {abs(_ba):.1f}% on average" if _ba is not None else "")
                        + " — stepped down")
                    learned_notes.append("repeat-miss memory")
        if int(_num(_mem.get("bear"), 0) or 0) and action == "REDUCE":
            _ra = _num(_mem.get("bear_avg"))
            action = "HOLD"
            guards.append(
                "Repeat-miss memory: after earlier bearish calls this name beat the index"
                + (f" by {abs(_ra):.1f}% on average" if _ra is not None else "")
                + " — REDUCE softened to HOLD")
            learned_notes.append("repeat-miss memory (bearish)")

    stance = ("BULLISH" if composite >= _ACCUMULATE + _shift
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
    # Confidence model — the learned probability that this name beats the
    # index over the next month, read for the side of the verdict. It scales
    # conviction (0.6x-1.3x) and never touches the action.
    meta_prob = None
    _ts = _num(timing.get("timing_score")) if isinstance(timing, dict) and timing.get("ok") else None
    _p_beat = meta_probability(LV["meta"], _comp_now, _ts, annual_vol_pct)
    if _p_beat is not None and action != "HOLD":
        _p_side = _p_beat if action in ("BUY", "ACCUMULATE") else 1.0 - _p_beat
        meta_prob = round(_p_side * 100.0, 1)
        conviction = _clamp(round(conviction * _clamp(1.0 + 4.0 * (_p_side - 0.5), 0.6, 1.3)), 5, 97)
        learned_notes.append("confidence model")
        if _p_side < 0.45:
            guards.append(
                f"Confidence model: calls like this one have been right about {_p_side * 100:.0f}% "
                f"of the time — conviction reduced")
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
        # Market regime and stock volatility the verdict was formed in, and the
        # confidence model's read of it (None until a model has been proven).
        "regime": regime,
        "annual_vol_pct": (round(_num(annual_vol_pct), 1)
                           if _num(annual_vol_pct) is not None else None),
        "meta_prob": meta_prob,
        # Which self-learned parameter set produced this verdict.
        "learning": {"version": LV["version"], "applied": learned_notes[:4]},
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

def market_decision(market_sentiment=None, geo=None, tariff=None, events=None,
                    learned=None):
    """Session-level stance for the whole site: RISK_ON / NEUTRAL / RISK_OFF.

    Pure function over already-fetched reads. Every page can render this
    without a single extra request.
    """
    ms = _dict(market_sentiment)
    score = _clamp(_num(ms.get("score"), 0.0) or 0.0, -1.0, 1.0)  # -1..1
    level = _label(geo, "risk_level", "LOW") or "LOW"
    t_dir = _label(tariff, "tariff_direction", "QUIET") or "QUIET"

    # Self-learned read of the same alarms the per-stock engine uses: when the
    # record shows an alarm level has not been followed by a weaker index, its
    # penalty is discounted — by at most half, never removed.
    LV = _learned_view(learned)
    gs = LV["geo_scores"] or {}
    crit = _clamp(_num(gs.get("CRITICAL"), 25.0) or 25.0, 25.0, 40.0)
    elev = _clamp(_num(gs.get("ELEVATED"), 40.0) or 40.0, 40.0, 48.0)

    pts = score * 40.0  # news tape: -40..+40
    notes = []
    if level == "CRITICAL":
        pts -= 35 * (1.0 - 0.5 * (crit - 25.0) / 15.0)
        notes.append("Geopolitical risk CRITICAL")
    elif level == "ELEVATED":
        pts -= 15 * (1.0 - 0.5 * (elev - 40.0) / 8.0)
        notes.append("Geopolitical risk elevated")
    if t_dir == "ESCALATING":
        pts -= 10
        notes.append("Trade tensions escalating")
    elif t_dir == "DE_ESCALATING":
        pts += 6
        notes.append("Trade tensions easing")

    # Event intelligence — same bounded tilt the per-stock engine uses.
    ev_tilt, _, _ = _event_tilt(events)
    ev_tilt = _clamp(ev_tilt * LV["event_gain"], -6.0, 6.0)
    if ev_tilt:
        pts += ev_tilt
        ev_notes = _dict(events).get("notes")
        if isinstance(ev_notes, list) and ev_notes and isinstance(ev_notes[0], str):
            notes.append(ev_notes[0][:90])

    # Daily Summary breadth: the latest closed session's breadth has, on the
    # system's own log, been followed by a weaker index. Caution only — this
    # can lower the stance, never raise it — and it expires after four days.
    bc = LV["breadth_caution"]
    if bc:
        try:
            from datetime import datetime as _dt_bc
            _age = (_dt_bc.utcnow().date() - _dt_bc.strptime(str(bc.get("date"))[:10], "%Y-%m-%d").date()).days
            _avg = _num(bc.get("avg"))
            if 0 <= _age <= 4 and _avg is not None and _avg < 0 and isinstance(bc.get("bucket"), str):
                pts -= 5
                notes.append(f"Breadth caution: a {bc['bucket'][:20]} has been followed by a weaker index "
                             f"({_avg:+.1f}% over three days)")
        except (TypeError, ValueError):
            pass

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
