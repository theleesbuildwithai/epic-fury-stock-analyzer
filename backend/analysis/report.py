"""
Report Generator — combines all the analysis into one clean report.
This is like the "final grade" that puts everything together.
"""

from analysis.market_data import get_stock_info, get_historical_data
from analysis.technical import (
    calculate_sma,
    calculate_ema,
    calculate_rsi,
    calculate_macd,
    calculate_bollinger_bands,
    calculate_support_resistance,
    calculate_volume_analysis,
    calculate_risk_score,
    determine_trend,
    calculate_price_forecast,
    calculate_pivot_points,
    calculate_hold_duration,
    calculate_adx,
    calculate_stochastic,
    calculate_rsi2,
    calculate_obv,
    calculate_bollinger_pct_b,
    calculate_atr,
    calculate_mfi,
    calculate_vwap,
    calculate_fibonacci_levels,
    calculate_ichimoku,
)
from analysis.news_sentiment import get_stock_sentiment


def generate_full_report(ticker: str, period: str = "2y") -> dict:
    """
    Generates the complete analysis report for a stock.
    This is the main function that ties everything together.
    """
    # 1. Get real data
    info = get_stock_info(ticker)
    history = get_historical_data(ticker, period)

    if not history:
        return {"error": f"No data found for ticker '{ticker}'. Make sure it's a valid stock symbol."}

    # Extract price and volume arrays
    closes = [d["close"] for d in history]
    highs = [d["high"] for d in history]
    lows = [d["low"] for d in history]
    volumes = [d["volume"] for d in history]
    dates = [d["date"] for d in history]
    # The series exactly as the data source returned it. The entry-timing
    # engine grades THIS, not the rescaled copy below: if history and the live
    # quote disagree by more than 5% its price-integrity gate withholds the
    # entry call instead of grading bars that were stretched to fit.
    raw_closes = list(closes)

    # DATA INTEGRITY SANITY + RESCALE: detect corrupt historical data and
    # normalize bars to the live current price when yfinance returns a
    # different split-adjustment than the live quote.
    #
    # Two problems this solves:
    #   1. (Was a 404 epidemic 2026-05-29): the 10% drift threshold was
    #      too tight — split adjustments and EOD/realtime feed mismatches
    #      legitimately cross 10% — every common ticker was 404'ing.
    #   2. (Chart price changing with lookback): different periods (1mo,
    #      1y, 2y) sometimes return different split-adjusted series, so
    #      the "current" price displayed on the chart shifted depending
    #      on the user's period selector.
    #
    # New policy:
    #   - drift > 50%  -> true corruption, return error (still 404s)
    #   - drift 5-50%  -> warning surfaced in _data_drift, AND historical
    #                     series gets multiplied by (live_p / last_close)
    #                     so all displayed prices align with the live quote
    #                     regardless of which period the user selected
    #   - drift < 5%   -> silent pass, normal flow
    data_drift_info = None
    try:
        live_p = float((info or {}).get("current_price") or 0)
        last_close = float(closes[-1]) if closes else 0.0
        if live_p > 0 and last_close > 0:
            drift = abs(live_p - last_close) / live_p
            if drift > 0.50:
                return {"error": (
                    f"Data integrity check failed for {ticker}: "
                    f"live ${live_p:.2f} vs last close ${last_close:.2f} "
                    f"(drift {drift*100:.1f}%). Refusing to cache corrupt data — "
                    f"please retry in a moment."
                )}
            if drift > 0.05:
                # Re-scale the historical series so chart + analytics line up
                # with the live quote.  Multiply all OHLC by live/last so the
                # series is structure-preserving but anchored to today.
                _scale = live_p / last_close
                # Work on copies: the fetched bars are shared with the history
                # cache, and scaling them in place handed the stretched series
                # to every later caller.
                history = [dict(_h) for _h in history]
                closes = [round(c * _scale, 2) for c in closes]
                highs = [round(h * _scale, 2) for h in highs]
                lows  = [round(l * _scale, 2) for l in lows]
                # Also rewrite history records so downstream chart endpoint
                # serves the same numbers
                for _h in history:
                    try:
                        _h["close"] = round(float(_h["close"]) * _scale, 2)
                        _h["open"]  = round(float(_h["open"])  * _scale, 2)
                        _h["high"]  = round(float(_h["high"])  * _scale, 2)
                        _h["low"]   = round(float(_h["low"])   * _scale, 2)
                    except Exception:
                        pass
                data_drift_info = {
                    "drift_pct": round(drift * 100, 2),
                    "live_price": round(live_p, 2),
                    "last_close_before_rescale": round(last_close, 2),
                    "scale_applied": round(_scale, 4),
                    "note": "Historical bars rescaled to align with live quote.",
                }
    except Exception:
        pass  # never block analysis on the sanity check itself

    # 2. Calculate all technical indicators
    sma_20 = calculate_sma(closes, 20)
    sma_50 = calculate_sma(closes, 50)
    sma_200 = calculate_sma(closes, 200)
    ema_12 = calculate_ema(closes, 12)
    ema_26 = calculate_ema(closes, 26)
    rsi = calculate_rsi(closes)
    macd = calculate_macd(closes)
    bollinger = calculate_bollinger_bands(closes)
    support_resistance = calculate_support_resistance(closes)
    volume_analysis = calculate_volume_analysis(volumes)
    risk = calculate_risk_score(closes, rsi, volumes)
    trend = determine_trend(closes)

    # 3. Pivot points
    pivot_points = calculate_pivot_points(closes)

    # 3b. Advanced indicators (Phase 5 upgrade)
    adx = calculate_adx(highs, lows, closes)
    stochastic = calculate_stochastic(highs, lows, closes)
    rsi2 = calculate_rsi2(closes)
    obv = calculate_obv(closes, volumes)
    bollinger_pct_b = calculate_bollinger_pct_b(closes)
    atr = calculate_atr(highs, lows, closes)
    mfi = calculate_mfi(highs, lows, closes, volumes)
    vwap = calculate_vwap(highs, lows, closes, volumes)
    fibonacci = calculate_fibonacci_levels(closes)
    ichimoku = calculate_ichimoku(highs, lows, closes)

    # 4. News + geopolitical/political scan BEFORE the forecast, so the
    # probability model can see the tape. All reads come from the shared
    # news cache (one RSS sweep per TTL across the whole app) — fail-safe
    # to neutral so a feed outage can never break the analysis.
    try:
        news_sentiment = get_stock_sentiment(
            ticker,
            company_name=info.get("name", "")
        )
    except Exception:
        news_sentiment = {"stock_sentiment": 0, "market_sentiment": {"label": "Unavailable"}}
    try:
        from analysis.news_sentiment import assess_geopolitical_risk, assess_tariff_risk
        geo_risk = assess_geopolitical_risk()
        tariff_risk = assess_tariff_risk()
    except Exception:
        geo_risk, tariff_risk = {}, {}
    # Event intelligence — taxonomy read of the same cached tape (outages,
    # security threats, IPO activity, conflict theaters). Fail-safe to None.
    try:
        from analysis.news_sentiment import get_event_intelligence
        event_intel = get_event_intelligence()
    except Exception:
        event_intel = None

    # Sentiment tilt: stock-specific headlines dominate, market tape seasons.
    # Bounded to [-1, 1]; the forecast model then caps the drift effect at
    # ±0.10 daily sigma so news can nudge but never fabricate a trend.
    try:
        _stock_s = float(news_sentiment.get("stock_sentiment") or 0.0)
        _mkt_s = float((news_sentiment.get("market_sentiment") or {}).get("score") or 0.0)
        sentiment_tilt = max(-1.0, min(1.0, 0.6 * _stock_s + 0.4 * _mkt_s))
    except Exception:
        sentiment_tilt = 0.0
    _geo_level = (geo_risk.get("risk_level") or "LOW").upper()
    event_risk = {"CRITICAL": 1.0, "ELEVATED": 0.5}.get(_geo_level, 0.0)
    if (tariff_risk.get("tariff_direction") or "").upper() == "ESCALATING":
        event_risk = min(1.0, event_risk + 0.3)

    # 5. Price forecast with probabilities — now news/geo aware
    forecast = calculate_price_forecast(
        closes, trend,
        sentiment_tilt=sentiment_tilt,
        event_risk=event_risk,
    )

    # 5b. Self-learned parameters: one snapshot for the whole report, so the
    # forecast shown and the verdict built on it use the same version.
    # Fail-safe: None = hand-set baseline everywhere below.
    try:
        from predictions.self_learning import active_params, calibrate_forecast
        learned = active_params()
        forecast = calibrate_forecast(forecast, learned)
    except Exception:
        learned = None

    # 6. Generate the prediction signal (technical + news confirmation)
    signal = generate_signal(closes, rsi, macd, trend, volume_analysis,
                             news_sentiment=news_sentiment)

    # 7. Hold duration recommendation
    hold_duration = calculate_hold_duration(closes, rsi, trend, forecast)

    # 7b. Cross-source price verification — second opinion on the one number
    # every verdict depends on. Fail-safe: infrastructure down = UNVERIFIED
    # (proceed, labeled); only a measured >10% mismatch withholds the verdict.
    try:
        from analysis.price_verify import verify_price
        _live_px = info.get("current_price") or (closes[-1] if closes else None)
        price_verification = verify_price(ticker, _live_px)
    except Exception:
        price_verification = {"status": "UNVERIFIED", "deviation_pct": None,
                              "reference_price": None, "source": "cnbc"}

    # 7c. Earnings proximity — pure local SQLite read; zero network on the
    # analyze path. The date is normally written by the analyze-extras
    # endpoint, which runs AFTER this report, so the first verdict for a
    # ticker used to be blind to an earnings print days away. The quote
    # payload already fetched above usually carries the next earnings date:
    # seed the cache from it when the cache has nothing, at zero extra cost.
    try:
        from predictions.earnings_cache import (
            get_days_until_earnings, save_next_earnings)
        earnings_days = get_days_until_earnings(ticker)
        if earnings_days is None:
            _ned = (info or {}).get("next_earnings_date")
            if _ned and save_next_earnings(ticker, _ned):
                earnings_days = get_days_until_earnings(ticker)
    except Exception:
        earnings_days = None

    # 7d. Entry timing — the SAME engine that grades Symbols-to-Buy entries,
    # run on the history this report is built from. Pure arithmetic, zero
    # network. None when it cannot be computed.
    timing_raw = _entry_timing(raw_closes, volumes, dates, info,
                               news_sentiment, earnings_days,
                               signal_trust=(learned or {}).get("signal_trust")
                               if isinstance(learned, dict) else None)

    # 7e. Market regime and this stock's own volatility — both recorded with
    # the verdict so the learner can tell which evidence works in which market.
    try:
        from analysis.decision_engine import regime_tag, annual_vol
        _bc = _benchmark_closes(dates[-1] if dates else None, strict=False)
        regime = regime_tag(_bc) if _bc is not None else None
        annual_vol_pct = annual_vol(raw_closes)
    except Exception:
        regime, annual_vol_pct = None, None

    # 8. Autonomous decision — the single "what to do" verdict combining
    # technicals, forecast edge, news, geopolitics, fundamentals and the
    # entry-timing read. Pure arithmetic over data already in hand.
    decision, timing = decide_with_timing(
        info=info,
        signal=signal,
        forecast=forecast,
        news_sentiment=news_sentiment,
        geo=geo_risk,
        tariff=tariff_risk,
        earnings_days=earnings_days,
        price_check=price_verification,
        events=event_intel,
        timing=timing_raw,
        learned=learned,
        ticker=ticker,
        regime=regime,
        annual_vol_pct=annual_vol_pct,
    )

    # The entry guidance beside the hold-duration card must say what the
    # verdict says. It used to be derived from RSI/EMA alone, so it could read
    # "Buy at current levels" next to a REDUCE verdict.
    try:
        if isinstance(decision, dict) and decision.get("ok"):
            _eg = _VERDICT_ENTRY_GUIDANCE.get(decision.get("action"))
            if _eg and isinstance(hold_duration, dict):
                hold_duration["technical_entry_guidance"] = hold_duration.get("entry_guidance")
                hold_duration["entry_guidance"] = _eg
    except Exception:
        pass

    # Build the chart data (dates + prices + indicators aligned)
    chart_data = []
    for i in range(len(dates)):
        point = {
            "date": dates[i],
            "close": closes[i],
            "volume": volumes[i],
            "sma_20": sma_20[i],
            "sma_50": sma_50[i],
            "ema_12": ema_12[i],
            "rsi": rsi[i],
            "macd": macd["macd_line"][i],
            "macd_signal": macd["signal_line"][i],
            "macd_histogram": macd["histogram"][i],
            "bb_upper": bollinger["upper"][i],
            "bb_middle": bollinger["middle"][i],
            "bb_lower": bollinger["lower"][i],
        }
        if i < len(sma_200):
            point["sma_200"] = sma_200[i]
        chart_data.append(point)

    return {
        "info": info,
        "_data_drift": data_drift_info,
        "price_verification": price_verification,
        "signal": signal,
        "decision": decision,
        # Entry call, already reconciled with the verdict above. Every page
        # that shows an entry call for this ticker shows THIS object.
        "timing": timing,
        "geo_risk": {
            "risk_level": geo_risk.get("risk_level", "LOW"),
            "risk_score": geo_risk.get("risk_score", 0),
            "active_hotspots": geo_risk.get("active_hotspots", [])[:5],
            "ceasefire_detected": geo_risk.get("ceasefire_detected", False),
            "tariff_direction": tariff_risk.get("tariff_direction", "QUIET"),
        },
        "event_intelligence": ({
            "events": (event_intel.get("events") or [])[:5],
            "theaters": (event_intel.get("theaters") or [])[:5],
            "systemic_alert": bool(event_intel.get("systemic_alert")),
            "market_adjustment": event_intel.get("market_adjustment", 0.0),
            "notes": (event_intel.get("notes") or [])[:4],
        } if isinstance(event_intel, dict) else None),
        "forecast": forecast,
        "trend": trend,
        "risk": risk,
        "support_resistance": support_resistance,
        "volume_analysis": volume_analysis,
        "pivot_points": pivot_points,
        "hold_duration": hold_duration,
        "news_sentiment": news_sentiment,
        "advanced_indicators": {
            "adx": adx,
            "stochastic": stochastic,
            "rsi2": rsi2,
            "obv": obv,
            "bollinger_pct_b": bollinger_pct_b,
            "atr": atr,
            "mfi": mfi,
            "vwap": vwap,
            "fibonacci": fibonacci,
            "ichimoku": ichimoku,
        },
        "chart_data": chart_data,
        "latest": {
            "price": closes[-1],
            "rsi": next((r for r in reversed(rsi) if r is not None), None),
            "macd": macd["macd_line"][-1],
            "macd_signal": macd["signal_line"][-1],
            "sma_20": sma_20[-1],
            "sma_50": sma_50[-1],
            "ema_9": hold_duration.get("ema_9"),
            "ema_21": hold_duration.get("ema_21"),
            "ema_50": hold_duration.get("ema_50"),
            "bb_upper": bollinger["upper"][-1],
            "bb_lower": bollinger["lower"][-1],
        },
        "period": period,
        "data_points": len(history),
        "_schema": REPORT_SCHEMA,
    }


# Bumped whenever the verdict rules or the payload contract change, so a
# report computed by older code is recomputed instead of being served from
# the day cache beside reports computed under the new rules.
REPORT_SCHEMA = 2

# Entry wording per verdict — one phrase per action, used by every page.
_VERDICT_ENTRY_GUIDANCE = {
    "BUY": "Enter at current levels",
    "ACCUMULATE": "Scale in on weakness",
    "HOLD": "Do not add here",
    "REDUCE": "Trim into strength",
    "AVOID": "Stand aside — no entry",
}


def decide_with_timing(info=None, signal=None, forecast=None, news_sentiment=None,
                       geo=None, tariff=None, earnings_days=None, price_check=None,
                       events=None, timing=None, learned=None, ticker=None,
                       regime=None, annual_vol_pct=None):
    """The verdict and the entry call, produced together so they cannot disagree.

    Returns (decision, timing_view):
      decision     decision_engine.make_decision() result, or None on failure
      timing_view  `timing` reconciled with that decision
                   (stb_timing.reconcile_with_verdict), or None when no timing
                   read exists
    Pure and fail-safe: never raises. A failed decision yields (None, <timing
    capped as "verdict pending">) — the entry call is withheld, never guessed.
    """
    try:
        from analysis.decision_engine import make_decision
        decision = make_decision(
            info=info,
            signal=signal,
            forecast=forecast,
            news_sentiment=news_sentiment,
            geo=geo,
            tariff=tariff,
            timing=timing,
            earnings_days=earnings_days,
            price_check=price_check,
            events=events,
            learned=learned,
            ticker=ticker,
            regime=regime,
            annual_vol_pct=annual_vol_pct,
        )
    except Exception:
        decision = None
    try:
        from analysis.stb_timing import reconcile_with_verdict
        timing_view = reconcile_with_verdict(timing, decision)
    except Exception:
        timing_view = None
    return decision, timing_view


def _benchmark_closes(last_date, strict=True):
    """SPY closes from the quant engine's resident price cache, or None.

    Zero network: only a series already in memory is used, and only when its
    last bar is the same session as the stock's last bar — a benchmark that
    ends on a different day would misstate relative strength. strict=False
    (the market-regime read, which moves slowly) accepts a series up to five
    days off.
    """
    try:
        import numpy as np
        import analysis.quant_engine as _qe
        ent = (getattr(_qe, "_PRICE_DATA_LASTGOOD", None) or {}).get("SPY")
        df = ent.get("df") if isinstance(ent, dict) else ent
        if df is None or "Close" not in getattr(df, "columns", []):
            return None
        s = df["Close"].dropna()
        if len(s) < 60:
            return None
        if str(s.index[-1])[:10] != str(last_date)[:10]:
            if strict:
                return None
            from datetime import datetime as _dt_bc
            try:
                gap = abs((_dt_bc.strptime(str(s.index[-1])[:10], "%Y-%m-%d")
                           - _dt_bc.strptime(str(last_date)[:10], "%Y-%m-%d")).days)
            except (TypeError, ValueError):
                return None
            if gap > 5:
                return None
        return np.asarray(s.values, dtype=float)
    except Exception:
        return None


def _entry_timing(closes, volumes, dates, info, news_sentiment, earnings_days,
                  signal_trust=None):
    """Entry-timing read for this report's own price history. None on failure."""
    try:
        from analysis.stb_timing import compute_timing
        info = info or {}

        px = None
        try:
            _p = float(info.get("current_price") or 0)
            if 0 < _p < 1_000_000:
                px = _p
        except (TypeError, ValueError):
            px = None

        sector = info.get("sector")
        if sector in ("N/A", "Unknown", ""):
            sector = None

        # Stock-specific headline tone -> the label vocabulary the timing
        # engine's event-risk read expects. Same +/-0.25 line generate_signal
        # uses; no relevant headlines means no label.
        news_view = None
        try:
            if (news_sentiment or {}).get("stock_headlines"):
                _s = float(news_sentiment.get("stock_sentiment") or 0.0)
                news_view = {"sentiment": ("VERY_NEGATIVE" if _s <= -0.5 else
                                           "NEGATIVE" if _s <= -0.25 else "NEUTRAL")}
        except (TypeError, ValueError):
            news_view = None

        return compute_timing(
            closes,
            volumes=volumes,
            benchmark_closes=_benchmark_closes(dates[-1] if dates else None),
            sector=sector,
            news=news_view,
            earnings_days=earnings_days,
            expected_price=px,
            signal_trust=signal_trust,
        )
    except Exception:
        return None


def generate_signal(closes, rsi, macd, trend, volume_analysis,
                    news_sentiment=None) -> dict:
    """
    Generates a buy/sell/hold signal using multi-factor analysis.
    Combines technical (EMA, RSI, MACD, pivot points) with trend, volume,
    and — when supplied — stock-specific news tone as a confirming factor.
    """
    import pandas as pd
    import numpy as np

    score = 0  # Positive = bullish, Negative = bearish
    reasons = []
    series = pd.Series(closes)
    # Points each factor contributed, kept so the learner can score every
    # factor on its own instead of only the total.
    factors = {}
    _mark = 0

    # --- Technical Factor 1: RSI with divergence detection ---
    latest_rsi = next((r for r in reversed(rsi) if r is not None), 50)
    if latest_rsi < 25:
        score += 3
        reasons.append(f"RSI deeply oversold at {latest_rsi:.0f} — strong reversal candidate")
    elif latest_rsi < 30:
        score += 2
        reasons.append(f"RSI oversold at {latest_rsi:.0f} — accumulation zone")
    elif latest_rsi < 40:
        score += 1
        reasons.append(f"RSI approaching oversold ({latest_rsi:.0f})")
    elif latest_rsi > 80:
        score -= 3
        reasons.append(f"RSI extremely overbought at {latest_rsi:.0f} — high reversal risk")
    elif latest_rsi > 70:
        score -= 2
        reasons.append(f"RSI overbought at {latest_rsi:.0f} — potential pullback")
    elif latest_rsi > 60:
        score -= 1
        reasons.append(f"RSI elevated at {latest_rsi:.0f}")

    factors["rsi"] = score - _mark
    _mark = score

    # --- Technical Factor 2: EMA crossovers ---
    if len(closes) >= 50:
        ema_9 = float(series.ewm(span=9, adjust=False).mean().iloc[-1])
        ema_21 = float(series.ewm(span=21, adjust=False).mean().iloc[-1])
        ema_50 = float(series.ewm(span=50, adjust=False).mean().iloc[-1])
        current = closes[-1]

        if current > ema_9 > ema_21 > ema_50:
            score += 2
            reasons.append("Perfect bullish EMA alignment (9>21>50)")
        elif current > ema_9 > ema_21:
            score += 1
            reasons.append("Bullish EMA alignment (price > 9 > 21 EMA)")
        elif current < ema_9 < ema_21 < ema_50:
            score -= 2
            reasons.append("Perfect bearish EMA alignment")
        elif current < ema_9 < ema_21:
            score -= 1
            reasons.append("Bearish EMA alignment")

    factors["ema"] = score - _mark
    _mark = score

    # --- Technical Factor 3: MACD with histogram momentum ---
    macd_val = macd["macd_line"][-1]
    signal_val = macd["signal_line"][-1]
    hist_val = macd["histogram"][-1]
    prev_hist = macd["histogram"][-2] if len(macd["histogram"]) > 1 else 0

    if macd_val > signal_val and hist_val > prev_hist:
        score += 2
        reasons.append("MACD bullish crossover with accelerating momentum")
    elif macd_val > signal_val:
        score += 1
        reasons.append("MACD above signal line (bullish)")
    elif macd_val < signal_val and hist_val < prev_hist:
        score -= 2
        reasons.append("MACD bearish crossover with accelerating selling")
    else:
        score -= 1
        reasons.append("MACD below signal line (bearish)")

    factors["macd"] = score - _mark
    _mark = score

    # --- Technical Factor 4: Trend strength ---
    if trend["direction"] == "bullish":
        score += 2
        reasons.append(f"Strong uptrend — {trend.get('strength', 0)}% strength")
    elif trend["direction"] == "slightly_bullish":
        score += 1
        reasons.append("Mild uptrend forming")
    elif trend["direction"] == "bearish":
        score -= 2
        reasons.append(f"Strong downtrend — {trend.get('strength', 0)}% strength")
    elif trend["direction"] == "slightly_bearish":
        score -= 1
        reasons.append("Mild downtrend pressure")

    factors["trend"] = score - _mark
    _mark = score

    # --- Technical Factor 5: Volume confirmation ---
    # Heavy volume confirms the move the PRICE made that session. It used to
    # add a point in whichever direction the score already leaned, so a
    # high-volume selloff in an oversold name was counted as bullish
    # confirmation and a high-volume breakout in an overbought one as bearish.
    if volume_analysis.get("unusual_volume"):
        _day_move = 0.0
        try:
            if len(closes) >= 2 and float(closes[-2]) > 0:
                _day_move = float(closes[-1]) / float(closes[-2]) - 1.0
        except (TypeError, ValueError):
            _day_move = 0.0
        if _day_move > 0:
            score += 1
            reasons.append("Unusual volume on an up session — buyers in control")
        elif _day_move < 0:
            score -= 1
            reasons.append("Unusual volume on a down session — distribution")
        else:
            reasons.append("Unusual volume with no price change — watch for a break")

    vol_trend = volume_analysis.get("volume_trend", "stable")
    if vol_trend == "increasing" and score > 0:
        reasons.append("Rising volume supports uptrend")
    elif vol_trend == "decreasing" and score > 0:
        reasons.append("Warning: declining volume in uptrend")

    factors["volume"] = score - _mark
    _mark = score

    # --- Factor 6: News confirmation (bounded to ±1) ---
    # Stock-specific headline tone can confirm — never create — a signal.
    # |sentiment| must clear 0.25 so neutral chatter stays out of the score.
    try:
        _news_s = float((news_sentiment or {}).get("stock_sentiment") or 0.0)
    except (TypeError, ValueError):
        _news_s = 0.0
    if _news_s >= 0.25:
        score += 1
        reasons.append(f"Stock-specific news tone positive ({_news_s:+.2f})")
    elif _news_s <= -0.25:
        score -= 1
        reasons.append(f"Stock-specific news tone negative ({_news_s:+.2f})")

    factors["news"] = score - _mark
    _mark = score

    # --- Determine final signal ---
    # WIDER DEAD ZONE: score in [-2, +2] = Hold, not Buy/Sell. Previously
    # score=+1 was "Buy" and score=-1 was "Sell" — meaning a tiny intraday
    # change in RSI or MACD could flip the same stock from Buy to Sell on
    # back-to-back page refreshes. With ~8 factors each adding ±1-3, the
    # noise floor is roughly ±1. Demanding |score| >= 3 to flip out of Hold
    # eliminates the flip-flop while still surfacing strong opinions.
    if score >= 5:
        direction = "Strong Buy"
        confidence = min(95, 65 + score * 3)
    elif score >= 3:
        direction = "Buy"
        confidence = min(80, 55 + score * 4)
    elif score <= -5:
        direction = "Strong Sell"
        confidence = min(95, 65 + abs(score) * 3)
    elif score <= -3:
        direction = "Sell"
        confidence = min(80, 55 + abs(score) * 4)
    else:
        direction = "Hold"
        confidence = 50

    return {
        "direction": direction,
        "confidence": confidence,
        "score": score,
        "factors": factors,
        "reasons": reasons,
        "disclaimer": "This is for educational purposes only. This is NOT financial advice. Always do your own research before investing.",
    }
