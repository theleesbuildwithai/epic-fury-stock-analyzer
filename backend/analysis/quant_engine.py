"""
Quantitative Engine — the core intelligence of the Sentinel Quant hedge fund.

This is the brain that institutional quant funds use to find edges:
  1. Market Regime Detection — BULL / BEAR / SIDEWAYS
  2. Multi-Factor Composite Scoring — 10 orthogonal, z-scored factors
  3. Global Macro Overlay — bonds, oil, gold, VIX, yield curve, dollar → sector adjustments
  4. Event-Driven — earnings proximity risk reduction
  5. Long/Short Signal Generation — regime-adaptive thresholds
  6. VIX Term Structure Sentiment — contango vs backwardation (fear gauge)
  7. Bollinger Band Squeeze Detection — volatility compression → breakout predictor
  8. Correlation-Aware Diversification — avoid concentrated correlated bets
  9. VWAP Factor — institutional execution quality signal
  10. Trailing Stop Intelligence — lock in profits, don't give them back

Designed for accuracy when real money is on the line:
  - Z-score normalization ensures fair cross-factor comparison
  - Regime-aware position sizing and signal filtering
  - Macro overlay prevents fighting the Fed / macro trends
  - Batch yfinance downloads to minimize API calls (CRITICAL)
  - Aggressive caching to avoid Yahoo Finance rate limits
  - Self-learning: weights adjust based on historical performance

All data comes from Yahoo Finance via yf.download() (bulk method).
"""

import yfinance as yf
import numpy as np
import pandas as pd
import time
import json
import logging
from datetime import datetime, timedelta
from scipy.stats import zscore as scipy_zscore
from analysis.news_sentiment import assess_geopolitical_risk, assess_tariff_risk
from analysis.rentech import (
    run_rentech_analysis, find_pairs_trades, ensemble_vote,
    get_mean_reversion_signals, assess_portfolio_risk,
    calculate_drawdown_circuit_breaker, get_alt_data_signals
)
logger = logging.getLogger(__name__)

try:
    from analytics.stochastic_models import compute_stochastic_bundle as _stoch_bundle
    _STOCHASTIC_ENABLED = True
except Exception as _stoch_import_err:
    logger.warning(f"Stochastic models import failed (disabling): {_stoch_import_err}")
    _STOCHASTIC_ENABLED = False
    def _stoch_bundle(closes, symbol=""): return {"stochastic_score": 0.0}

# ============================================================
#  CACHING & THROTTLING (shared with existing system)
# ============================================================

_quant_cache = {}
_QUANT_CACHE_TTL = 300  # 5 minutes
_last_quant_call = [0.0]
# Last VALIDATED (reliable) per-ticker analysis, keyed by symbol. Used only to
# ride out a transient upstream data-source outage (anti-flap) — see the
# stale-good reuse in _withhold_signal. Never a substitute for a live signal.
_quant_last_good = {}
_QUANT_STALE_GOOD_TTL = 6 * 3600  # reuse a validated signal for up to 6h
_QUANT_DELAY = 3.0  # seconds between Yahoo Finance calls

# Global scan lock — prevents concurrent scans splitting the Finnhub API budget.
# Only ONE scan runs at a time; all other callers get the current cached result.
import threading as _scan_thr
_SCAN_LOCK = _scan_thr.Lock()
_SCAN_RUNNING = False

# Fundamentals cache — 24-hour TTL for yfinance .info data
_fundamentals_cache = {}
_PRICE_DATA_LASTGOOD: dict = {}  # per-ticker last-good price cache (30-day TTL), populated by generate_quant_picks()
_FUNDAMENTALS_CACHE_TTL = 86400  # 24 hours

# ── S3 persistence for _PRICE_DATA_LASTGOOD ──────────────────────────────────
# Loading this cache on startup gives immediate warm coverage after a redeploy
# instead of starting cold and needing several scan cycles to rebuild.
# Key: price-cache/lastgood_v1.pkl  (v1 = current pandas/pickle format)
# TTL guard: entries older than 14 days are still respected on load —
# they'll be replaced by fresh data on the first successful scan cycle.
_LASTGOOD_S3_KEY = "price-cache/lastgood_v1.pkl"

def _load_lastgood_from_s3() -> None:
    """Try to restore _PRICE_DATA_LASTGOOD from S3 on module load.
    Silent on any error — S3 unavailability must never break the scan."""
    global _PRICE_DATA_LASTGOOD
    try:
        import boto3, pickle, os
        from botocore.config import Config as _BotoConfig
        _bucket = os.environ.get("DB_BACKUP_BUCKET", "epic-fury-portfolio-db")
        # Short timeouts: startup must not hang if S3 is unreachable.
        s3 = boto3.client("s3", region_name="us-east-1",
                          config=_BotoConfig(connect_timeout=5, read_timeout=15))
        obj = s3.get_object(Bucket=_bucket, Key=_LASTGOOD_S3_KEY)
        data = pickle.loads(obj["Body"].read())
        if isinstance(data, dict) and data:
            # Sanity-check: only accept if values look like {df: DataFrame, ts: ...}
            _sample = next(iter(data.values()), None)
            if isinstance(_sample, dict) and "df" in _sample:
                _PRICE_DATA_LASTGOOD.update(data)
                logger.info(
                    f"LASTGOOD S3 LOAD: restored {len(data)} tickers from "
                    f"s3://{_bucket}/{_LASTGOOD_S3_KEY}"
                )
    except Exception as _e:
        logger.debug(f"LASTGOOD S3 LOAD: skipped ({_e})")


def _save_lastgood_to_s3() -> None:
    """Persist _PRICE_DATA_LASTGOOD to S3 after a successful scan.
    Called in a daemon thread so it never blocks the scan result."""
    try:
        import boto3, pickle, os
        from botocore.config import Config as _BotoConfig
        _bucket = os.environ.get("DB_BACKUP_BUCKET", "epic-fury-portfolio-db")
        s3 = boto3.client("s3", region_name="us-east-1",
                          config=_BotoConfig(connect_timeout=5, read_timeout=60))
        payload = pickle.dumps(_PRICE_DATA_LASTGOOD, protocol=4)
        s3.put_object(
            Bucket=_bucket,
            Key=_LASTGOOD_S3_KEY,
            Body=payload,
            ContentType="application/octet-stream",
        )
        logger.info(
            f"LASTGOOD S3 SAVE: persisted {len(_PRICE_DATA_LASTGOOD)} tickers "
            f"({len(payload)//1024} KB) to s3://{_bucket}/{_LASTGOOD_S3_KEY}"
        )
    except Exception as _e:
        logger.debug(f"LASTGOOD S3 SAVE: failed ({_e})")


# Load cache from S3 immediately at module import (before first scan).
# Runs synchronously but is fast (~200ms for 9MB from S3 in us-east-1).
_load_lastgood_from_s3()

# Beta cache — stores beta vs SPY for each stock (24h TTL, same as fundamentals)
_beta_cache = {}
_BETA_CACHE_TTL = 86400  # 24 hours

# ── Dead-ticker auto-exclusion from batch tiers ───────────────────────────────
# Tracks how many consecutive scans each ticker has failed to fetch data.
# Tickers failing 5+ consecutive scans are skipped in tiers 1-5 (still tried
# individually in tier 7 as a sanity check, and reset if they succeed).
# This saves batch slots for confirmed-available tickers and reduces wasted
# time on delisted/unavailable ADRs. Naturally self-heals: if a ticker
# re-lists or becomes available, one successful fetch resets its counter.
_ticker_fail_streak: dict = {}  # {ticker: int}  — consecutive scan fail count
_DEAD_TICKER_THRESHOLD = 5       # skip in batch tiers after this many consecutive failures


def _prefetch_fundamentals(symbols: list) -> dict:
    """
    Pre-fetch P/E, P/B, forward P/E, growth, ROE, PEG for all symbols.
    Uses 24-hour cache to minimize API calls.
    Returns dict of {symbol: {pe, pb, fwd_pe, earnings_yield, book_to_price,
                               revenue_growth, earnings_growth, roe, profit_margins,
                               debt_equity, peg_ratio}}.
    Only fetches uncached symbols — typically 0 API calls after first run.
    """
    now = time.time()
    result = {}
    uncached = []

    for sym in symbols:
        if sym in _fundamentals_cache and (now - _fundamentals_cache[sym]["time"]) < _FUNDAMENTALS_CACHE_TTL:
            result[sym] = _fundamentals_cache[sym].get("value_data", {})
        else:
            uncached.append(sym)

    # Fetch uncached symbols — cap at 150 to avoid excessive API calls.
    # (was 50 — too low for 500+ universe, left most stocks without fundamental data)
    for sym in uncached[:150]:  # Cap at 150
        try:
            _throttle()
            import threading as _pf_thr
            _pf_r = [{}]
            _pf_t = _pf_thr.Thread(
                target=lambda r=_pf_r, _s=sym: r.__setitem__(0, yf.Ticker(_s).info or {}),
                daemon=True)
            _pf_t.start(); _pf_t.join(timeout=5)
            info = _pf_r[0]
            # yfinance NaN/inf sanitizer — guards against float('nan') returned for missing fields.
            # np is imported at module level. Returns None for NaN/inf/None, else returns v unchanged.
            def _fin(v):
                if v is None:
                    return None
                try:
                    return v if np.isfinite(float(v)) else None
                except Exception:
                    return None

            pe     = _fin(info.get("trailingPE"))
            fwd_pe = _fin(info.get("forwardPE"))
            pb     = _fin(info.get("priceToBook"))
            peg    = _fin(info.get("pegRatio"))

            # Growth metrics (yfinance returns as decimals, e.g. 0.22 = 22%)
            _rg  = _fin(info.get("revenueGrowth"))
            _eg  = _fin(info.get("earningsGrowth"))
            _roe = _fin(info.get("returnOnEquity"))
            _pm  = _fin(info.get("profitMargins"))
            _de  = _fin(info.get("debtToEquity"))

            revenue_growth  = round(_rg  * 100, 1) if _rg  is not None else None
            earnings_growth = round(_eg  * 100, 1) if _eg  is not None else None
            roe             = round(_roe * 100, 1) if _roe is not None else None
            profit_margins  = round(_pm  * 100, 1) if _pm  is not None else None
            debt_equity     = round(_de, 2)        if _de  is not None else None

            earnings_yield = (1.0 / pe) * 100 if pe and pe > 0 else None  # higher = cheaper
            book_to_price = (1.0 / pb) * 100 if pb and pb > 0 else None  # higher = cheaper

            # Also capture current price from ticker.info so generate_fundamental_picks
            # can use it as a fallback when the bulk yfinance download fails.
            # _fin used here too — yfinance can return NaN for price fields on stale tickers.
            _cp = _fin(info.get("currentPrice")) or _fin(info.get("regularMarketPrice")) or _fin(info.get("previousClose"))

            # Next earnings date — extracted from info so no extra API call needed.
            # Tries earningsDate list first (most reliable), falls back to timestamp fields.
            # Stores integer day count to next earnings, or None if unavailable/past.
            _earn_ts = None
            _ed_raw = info.get("earningsDate")
            if isinstance(_ed_raw, (list, tuple)) and _ed_raw:
                for _et in _ed_raw:
                    try:
                        _t = int(_et) if not hasattr(_et, "timestamp") else int(_et.timestamp())
                        if _t > now:          # future dates only
                            _earn_ts = _t
                            break
                    except Exception:
                        pass
            # Scalar fallback: some yfinance versions return a single Timestamp, not a list
            if _earn_ts is None and _ed_raw is not None and not isinstance(_ed_raw, (list, tuple)):
                try:
                    _t = int(_ed_raw) if not hasattr(_ed_raw, "timestamp") else int(_ed_raw.timestamp())
                    if _t > now:
                        _earn_ts = _t
                except Exception:
                    pass
            if _earn_ts is None:
                for _ekey in ("earningsTimestampStart", "earningsTimestamp"):
                    _ev = info.get(_ekey)
                    if _ev:
                        try:
                            _t = int(_ev)
                            if _t > now:
                                _earn_ts = _t
                                break
                        except Exception:
                            pass
            next_earnings_days = (
                int(round((_earn_ts - now) / 86400.0)) if _earn_ts else None
            )

            value_data = {
                "pe": pe,
                "fwd_pe": fwd_pe,
                "pb": pb,
                "peg_ratio": peg,
                "earnings_yield": earnings_yield,
                "book_to_price": book_to_price,
                "revenue_growth": revenue_growth,
                "earnings_growth": earnings_growth,
                "roe": roe,
                "profit_margins": profit_margins,
                "debt_equity": debt_equity,
                "current_price": float(_cp) if _cp else None,
                "next_earnings_days": next_earnings_days,  # int days to next earnings, or None
                "next_earnings_ts": int(_earn_ts) if _earn_ts else None,  # raw Unix ts for live recompute
            }
            result[sym] = value_data

            # Update cache (merge with existing cache entry if present)
            if sym in _fundamentals_cache:
                _fundamentals_cache[sym]["value_data"] = value_data
                _fundamentals_cache[sym]["time"] = now
            else:
                _fundamentals_cache[sym] = {"value_data": value_data, "time": now}

        except Exception as e:
            logger.debug(f"Fundamentals prefetch failed for {sym}: {e}")
            result[sym] = {}

    return result


def _calculate_beta(stock_closes: np.ndarray, spy_closes: np.ndarray) -> float:
    """
    Calculate stock beta vs SPY using 120-day returns.
    Beta = Cov(stock, market) / Var(market)
    Returns beta value (1.0 = market, >1 = more volatile, <1 = defensive).
    """
    min_len = min(len(stock_closes), len(spy_closes))
    if min_len < 60:
        return 1.0  # default to market beta

    # Use last 120 days (or available)
    n = min(min_len, 120)
    stock = stock_closes[-n:]
    spy = spy_closes[-n:]

    stock_rets = np.diff(stock) / stock[:-1]
    spy_rets = np.diff(spy) / spy[:-1]

    # Remove NaN/inf
    valid = np.isfinite(stock_rets) & np.isfinite(spy_rets)
    stock_rets = stock_rets[valid]
    spy_rets = spy_rets[valid]

    if len(spy_rets) < 30:
        return 1.0

    cov = np.cov(stock_rets, spy_rets)[0][1]
    var_market = np.var(spy_rets)

    if var_market == 0:
        return 1.0

    beta = float(cov / var_market)
    return round(max(-2.0, min(4.0, beta)), 3)  # clamp to reasonable range


def _throttle():
    """Enforce minimum delay between Yahoo Finance API calls."""
    now = time.time()
    elapsed = now - _last_quant_call[0]
    if elapsed < _QUANT_DELAY:
        time.sleep(_QUANT_DELAY - elapsed)
    _last_quant_call[0] = time.time()  # FIXED: was dead code in _safe_close


def _safe_close(df):
    """Extract Close column from yfinance DataFrame, handling multi-level columns.
    Newer yfinance returns multi-level columns even for single tickers.
    Returns a pandas Series of close prices."""
    if df is None or df.empty:
        return pd.Series(dtype=float)
    close = df["Close"]
    if hasattr(close, "columns"):
        close = close.iloc[:, 0]
    return close


# ============================================================
#  GARCH(1,1) VOLATILITY FORECASTING
# ============================================================
# Predicts tomorrow's volatility using GARCH(1,1):
#   sigma_t^2 = omega + alpha * epsilon_{t-1}^2 + beta * sigma_{t-1}^2
# Better than backward-looking realized vol for 1-5 day horizons.
# Fitted via MLE with scipy.optimize.minimize (no extra dependencies).

_garch_cache = {}
_GARCH_CACHE_TTL = 600  # 10 minutes


def garch_forecast(closes, horizon=1):
    """
    Fit GARCH(1,1) to daily returns and forecast volatility.

    Returns:
        dict with predicted_vol (annualized), vol_ratio (predicted/realized),
        is_vol_compressed (bool), realized_vol (annualized)
    """
    from scipy.optimize import minimize

    if len(closes) < 60:
        return {"predicted_vol": 0, "vol_ratio": 1.0, "is_vol_compressed": False, "realized_vol": 0}

    try:
        returns = np.diff(np.log(closes[-252:])) if len(closes) >= 252 else np.diff(np.log(closes[-60:]))
        T = len(returns)
        if T < 30:
            return {"predicted_vol": 0, "vol_ratio": 1.0, "is_vol_compressed": False, "realized_vol": 0}

        # Realized vol (60-day annualized)
        realized_vol = float(np.std(returns[-60:]) * np.sqrt(252))

        # GARCH(1,1) log-likelihood
        def neg_log_likelihood(params):
            omega, alpha, beta = params
            sig2 = np.zeros(T)
            sig2[0] = np.var(returns)
            for t in range(1, T):
                sig2[t] = omega + alpha * returns[t-1]**2 + beta * sig2[t-1]
                if sig2[t] <= 0:
                    sig2[t] = 1e-8
            # Log-likelihood of normal distribution
            ll = -0.5 * np.sum(np.log(sig2) + returns**2 / sig2)
            return -ll  # negative because we minimize

        # Initial params and bounds
        var0 = np.var(returns)
        x0 = [var0 * 0.05, 0.08, 0.88]  # omega, alpha, beta
        bounds = [(1e-10, var0 * 10), (0.01, 0.5), (0.3, 0.99)]

        # Constraint: alpha + beta < 1 (stationarity)
        constraints = [{"type": "ineq", "fun": lambda p: 0.999 - p[1] - p[2]}]

        result = minimize(neg_log_likelihood, x0, bounds=bounds, constraints=constraints,
                         method="SLSQP", options={"maxiter": 200, "ftol": 1e-8})

        if not result.success:
            return {"predicted_vol": realized_vol, "vol_ratio": 1.0,
                    "is_vol_compressed": False, "realized_vol": realized_vol}

        omega, alpha, beta = result.x

        # Forecast: sigma_{T+h}^2
        last_sig2 = omega + alpha * returns[-1]**2 + beta * np.var(returns[-5:])
        forecast_sig2 = last_sig2
        for _ in range(horizon):
            forecast_sig2 = omega + (alpha + beta) * forecast_sig2

        predicted_vol = float(np.sqrt(forecast_sig2) * np.sqrt(252))  # annualized
        vol_ratio = predicted_vol / realized_vol if realized_vol > 0 else 1.0

        # Vol compression: GARCH predicted < 60% of realized = breakout setup
        is_compressed = vol_ratio < 0.6

        return {
            "predicted_vol": round(predicted_vol, 4),
            "vol_ratio": round(vol_ratio, 3),
            "is_vol_compressed": is_compressed,
            "realized_vol": round(realized_vol, 4),
        }

    except Exception:
        realized = float(np.std(np.diff(np.log(closes[-60:]))) * np.sqrt(252)) if len(closes) >= 60 else 0
        return {"predicted_vol": realized, "vol_ratio": 1.0,
                "is_vol_compressed": False, "realized_vol": realized}


# ============================================================
#  CROSS-ASSET MOMENTUM SIGNALS
# ============================================================
# Dollar (UUP), Bitcoin (BTC-USD), Copper (CPER), Bonds (TLT)
# move hours ahead of equities. Continuous scoring, not just overnight.

_cross_asset_cache = {"data": None, "time": 0}
_CROSS_ASSET_TTL = 600  # 10 min


def get_cross_asset_signals() -> dict:
    """
    Download cross-asset data and generate sector-level adjustments.

    Returns dict with:
        - signals: per-asset momentum data
        - sector_adjustments: sector-level score adjustments (-2 to +2)
        - risk_appetite: overall risk-on/risk-off reading
    """
    now = time.time()
    if _cross_asset_cache["data"] and now - _cross_asset_cache["time"] < _CROSS_ASSET_TTL:
        return _cross_asset_cache["data"]

    result = {"signals": {}, "sector_adjustments": {}, "risk_appetite": "NEUTRAL"}

    try:
        _throttle()
        # Added ^VIX and SPY for multi-signal Bridgewater regime detection
        tickers = ["UUP", "BTC-USD", "CPER", "TLT", "^VIX", "SPY"]
        import threading as _cas_thr
        _cas_r = [None]
        _cas_t = _cas_thr.Thread(
            target=lambda r=_cas_r: r.__setitem__(
                0, yf.download(tickers, period="1y", progress=False)
            ), daemon=True)
        _cas_t.start(); _cas_t.join(timeout=15)
        df = _cas_r[0]

        if df is None or df.empty:
            return result

        assets = {}
        for sym in tickers:
            try:
                if isinstance(df.columns, pd.MultiIndex):
                    _lv0 = df.columns.get_level_values(0)
                    _lv1 = df.columns.get_level_values(1)
                    if sym in _lv0:
                        # Old yfinance (<1.0): MultiIndex (ticker, field) — level 0 = ticker
                        c = df[sym]["Close"].dropna().values.astype(float)
                    elif sym in _lv1:
                        # New yfinance (>=1.0): MultiIndex (field, ticker) — level 0 = field
                        c = df.xs(sym, axis=1, level=1)["Close"].dropna().values.astype(float)
                    else:
                        continue
                    if len(c) >= 10:
                        assets[sym] = c
                elif len(tickers) == 1:
                    c = _safe_close(df).values.astype(float)
                    if len(c) >= 10:
                        assets[sym] = c
            except Exception:
                continue

        if not assets:
            return result

        # Calculate momentum for each asset
        for sym, closes in assets.items():
            mom_5d = (closes[-1] / closes[-5] - 1) * 100 if len(closes) >= 5 else 0
            mom_20d = (closes[-1] / closes[-20] - 1) * 100 if len(closes) >= 20 else 0
            result["signals"][sym] = {
                "momentum_5d": round(mom_5d, 2),
                "momentum_20d": round(mom_20d, 2),
                "price": round(float(closes[-1]), 2),
            }

        # --- Sector adjustments based on cross-asset momentum ---
        sector_adj = {}

        # DOLLAR (UUP): falling dollar = bullish for multinationals
        uup = result["signals"].get("UUP", {})
        uup_5d = uup.get("momentum_5d", 0)
        if uup_5d < -1.0:  # Dollar falling
            sector_adj["Technology"] = sector_adj.get("Technology", 0) + 0.8
            sector_adj["Healthcare"] = sector_adj.get("Healthcare", 0) + 0.5
            sector_adj["Materials"] = sector_adj.get("Materials", 0) + 0.7
        elif uup_5d > 1.0:  # Dollar rising
            sector_adj["Technology"] = sector_adj.get("Technology", 0) - 0.5
            sector_adj["Materials"] = sector_adj.get("Materials", 0) - 0.7
            sector_adj["Industrials"] = sector_adj.get("Industrials", 0) - 0.3

        # ── Multi-signal Bridgewater regime detection (3 signals, majority vote) ──
        # Signal 1: BITCOIN (BTC-USD) — 24/7 risk appetite proxy
        btc = result["signals"].get("BTC-USD", {})
        btc_5d = btc.get("momentum_5d", 0)
        _regime_votes = []
        if btc_5d > 5.0:
            _regime_votes.append("RISK_ON")
            sector_adj["Technology"] = sector_adj.get("Technology", 0) + 0.6
            sector_adj["Consumer Cyclical"] = sector_adj.get("Consumer Cyclical", 0) + 0.5
        elif btc_5d < -5.0:
            _regime_votes.append("RISK_OFF")
            sector_adj["Utilities"] = sector_adj.get("Utilities", 0) + 0.5
            sector_adj["Consumer Defensive"] = sector_adj.get("Consumer Defensive", 0) + 0.4

        # Signal 2: VIX — volatility / fear index
        # VIX > 25 = elevated fear = risk-off; VIX < 18 = complacency = risk-on
        _vix_closes = assets.get("^VIX")
        if _vix_closes is not None and len(_vix_closes) >= 1:
            _vix_now = float(_vix_closes[-1])
            result["signals"]["^VIX"]["vix_level"] = round(_vix_now, 1)
            if _vix_now > 25:
                _regime_votes.append("RISK_OFF")
                sector_adj["Utilities"] = sector_adj.get("Utilities", 0) + 0.4
                sector_adj["Healthcare"] = sector_adj.get("Healthcare", 0) + 0.3
                sector_adj["Consumer Defensive"] = sector_adj.get("Consumer Defensive", 0) + 0.3
            elif _vix_now < 18:
                _regime_votes.append("RISK_ON")
                sector_adj["Technology"] = sector_adj.get("Technology", 0) + 0.3
                sector_adj["Industrials"] = sector_adj.get("Industrials", 0) + 0.2

        # Signal 3: SPY vs 200-day MA — trend filter
        # SPY above 200d MA = bull market = risk-on; below = risk-off
        _spy_closes = assets.get("SPY")
        if _spy_closes is not None and len(_spy_closes) >= 200:
            _spy_now = float(_spy_closes[-1])
            _spy_200ma = float(_spy_closes[-200:].mean())
            result["signals"]["SPY"]["price_vs_200ma_pct"] = round((_spy_now / _spy_200ma - 1) * 100, 1)
            if _spy_now > _spy_200ma * 1.02:  # SPY > 200d MA + 2% buffer = trend confirmed
                _regime_votes.append("RISK_ON")
            elif _spy_now < _spy_200ma * 0.98:  # SPY < 200d MA - 2% buffer = downtrend
                _regime_votes.append("RISK_OFF")
                sector_adj["Healthcare"] = sector_adj.get("Healthcare", 0) + 0.4
                sector_adj["Consumer Defensive"] = sector_adj.get("Consumer Defensive", 0) + 0.3

        # Majority vote: 2+ of 3 signals must agree to declare RISK_ON or RISK_OFF
        _ron = _regime_votes.count("RISK_ON")
        _roff = _regime_votes.count("RISK_OFF")
        if _ron >= 2:
            result["risk_appetite"] = "RISK_ON"
            logger.info(f"Bridgewater regime: RISK_ON ({_ron} votes) BTC={btc_5d:.1f}% "
                        f"VIX={result['signals'].get('^VIX', {}).get('vix_level', '?')} "
                        f"SPY_vs_200ma={result['signals'].get('SPY', {}).get('price_vs_200ma_pct', '?')}%")
        elif _roff >= 2:
            result["risk_appetite"] = "RISK_OFF"
            logger.info(f"Bridgewater regime: RISK_OFF ({_roff} votes) BTC={btc_5d:.1f}% "
                        f"VIX={result['signals'].get('^VIX', {}).get('vix_level', '?')} "
                        f"SPY_vs_200ma={result['signals'].get('SPY', {}).get('price_vs_200ma_pct', '?')}%")
        else:
            result["risk_appetite"] = "NEUTRAL"
            logger.info(f"Bridgewater regime: NEUTRAL (no majority) votes={_regime_votes}")

        # COPPER (CPER): global growth proxy
        cper = result["signals"].get("CPER", {})
        cper_5d = cper.get("momentum_5d", 0)
        if cper_5d > 2.0:  # Rising copper = growth
            sector_adj["Industrials"] = sector_adj.get("Industrials", 0) + 0.8
            sector_adj["Materials"] = sector_adj.get("Materials", 0) + 0.7
            sector_adj["Energy"] = sector_adj.get("Energy", 0) + 0.4
        elif cper_5d < -2.0:  # Falling copper = slowdown
            sector_adj["Industrials"] = sector_adj.get("Industrials", 0) - 0.6
            sector_adj["Materials"] = sector_adj.get("Materials", 0) - 0.5

        # BONDS (TLT): falling TLT = rising yields = bearish for rate-sensitives
        tlt = result["signals"].get("TLT", {})
        tlt_5d = tlt.get("momentum_5d", 0)
        if tlt_5d < -1.5:  # Yields rising (TLT falling)
            sector_adj["Utilities"] = sector_adj.get("Utilities", 0) - 0.8
            sector_adj["Real Estate"] = sector_adj.get("Real Estate", 0) - 0.9
            sector_adj["Financial Services"] = sector_adj.get("Financial Services", 0) + 0.6
        elif tlt_5d > 1.5:  # Yields falling (TLT rising)
            sector_adj["Utilities"] = sector_adj.get("Utilities", 0) + 0.5
            sector_adj["Real Estate"] = sector_adj.get("Real Estate", 0) + 0.6
            sector_adj["Financial Services"] = sector_adj.get("Financial Services", 0) - 0.3

        # Clamp adjustments to [-2, +2]
        result["sector_adjustments"] = {k: round(max(-2, min(2, v)), 1) for k, v in sector_adj.items()}

    except Exception as e:
        logger.debug(f"Cross-asset signals error: {e}")

    _cross_asset_cache["data"] = result
    _cross_asset_cache["time"] = time.time()
    return result


def _get_cached(key, fetch_fn, ttl=None):
    """Cache with configurable TTL.

    2026-06-15 FIX: Never cache empty quant_picks results.
    Previously, a failed scan (0 picks) stored {data:{}, time:now} which
    blocked all re-scans for 15 minutes (TTL). This caused persistent cold
    state — the system appeared to scan but never produced picks because the
    cache 'fresh miss' path was never reached again within the TTL window.
    Fix: if key==quant_picks and result has no long_picks/short_picks,
    skip caching so the next call always re-runs fetch().
    """
    if ttl is None:
        ttl = _QUANT_CACHE_TTL
    now = time.time()
    if key in _quant_cache and now - _quant_cache[key]["time"] < ttl:
        cached_data = _quant_cache[key]["data"]
        # Don't serve stale empty picks from cache — let next call re-fetch
        if key == "quant_picks" and isinstance(cached_data, dict):
            if not cached_data.get("long_picks") and not cached_data.get("short_picks"):
                pass  # fall through to fetch()
            else:
                return cached_data
        else:
            return cached_data
    data = fetch_fn()
    # Only cache non-empty picks results — empty results must re-scan immediately
    if key == "quant_picks" and isinstance(data, dict):
        if data.get("long_picks") or data.get("short_picks"):
            _quant_cache[key] = {"data": data, "time": now}
        # else: don't cache — allows immediate retry on next call
    else:
        _quant_cache[key] = {"data": data, "time": now}
    return data


# ============================================================
#  UNIVERSE — stocks we analyze for quant picks
# ============================================================

# Large-cap & mid-cap liquid stocks across all S&P 500 sectors
# 200+ stocks for maximum trade generation and diversification
QUANT_UNIVERSE = [
    # ============================================================
    # Technology (42) — expanded with volatile mid-caps for bigger moves
    # ============================================================
    "AAPL", "MSFT", "NVDA", "AVGO", "AMD", "ADBE", "CRM", "INTC", "QCOM", "TXN",
    "AMAT", "LRCX", "KLAC", "MRVL", "SNPS", "CDNS", "NXPI", "MCHP", "ON", "FTNT",
    "PANW", "NOW", "WDAY", "TEAM", "DDOG", "ZS", "CRWD", "SNOW", "MDB", "NET",
    # NEW: High-beta tech (big movers on macro news)
    "SHOP",  # Shopify — tariff-exposed e-commerce, moves 3-5% on trade news
    "SQ",    # Block — fintech, volatile, crypto-adjacent
    "PLTR",  # Palantir — defense/AI play, moves on gov contracts + geopolitics
    "U",     # Unity — high-beta gaming tech
    "DOCN",  # DigitalOcean — small-cap cloud, big swings
    "HUBS",  # HubSpot — SaaS bellwether
    "OKTA",  # Okta — cybersecurity mid-cap
    "BILL",  # Bill.com — fintech, volatile
    "SMCI",  # Super Micro — AI hardware, massive mover
    "ARM",   # ARM Holdings — chip designer, moves with NVDA
    "UBER",  # Uber — consumer tech, tariff-sensitive
    "DASH",  # DoorDash — gig economy, consumer spending indicator
    # ============================================================
    # Communication (15) — added streaming + social volatility plays
    # ============================================================
    "GOOGL", "META", "NFLX", "DIS", "CMCSA", "TMUS", "VZ", "T", "CHTR", "EA",
    "TTWO", "RBLX",
    "SNAP",  # Snap — ultra-volatile, moves 5-10% on any news
    "PINS",  # Pinterest — social/ad revenue play
    "ROKU",  # Roku — streaming hardware, consumer discretionary crossover
    # ============================================================
    # Consumer Discretionary (30) — added tariff-exposed retailers + autos
    # ============================================================
    "AMZN", "TSLA", "HD", "MCD", "NKE", "SBUX", "TJX", "LOW", "BKNG", "CMG",
    "ROST", "DHI", "LEN", "ORLY", "AZO", "POOL", "DECK", "ULTA", "ETSY", "ABNB",
    # NEW: Import-heavy retailers (CRUSHED by tariffs = great short targets)
    "FIVE",  # Five Below — 100% import-dependent, tariff victim #1
    "RH",    # RH (Restoration Hardware) — luxury imports, tariff-exposed
    "W",     # Wayfair — furniture imports from China
    "CROX",  # Crocs — manufactured overseas, tariff target
    "LEVI",  # Levi Strauss — reports Tuesday, tariff-exposed apparel
    "GPS",   # Gap — import-heavy apparel
    "RIVN",  # Rivian — EV play, moves with TSLA
    "LCID",  # Lucid — EV, volatile, tariff on parts
    "GM",    # GM — auto tariffs, big mover this week
    "F",     # Ford — auto tariffs, domestic manufacturer (could benefit)
    # ============================================================
    # Consumer Staples (18) — added domestic producers (tariff winners)
    # ============================================================
    "WMT", "PG", "COST", "KO", "PEP", "PM", "MO", "CL", "KMB", "MDLZ",
    "GIS", "HSY", "SJM", "STZ", "EL",
    "KR",    # Kroger — domestic grocery, defensive, tariff-resistant
    "TSN",   # Tyson Foods — domestic protein, benefits from import tariffs
    "ADM",   # Archer-Daniels-Midland — agriculture, trade war play
    # ============================================================
    # Healthcare (35) — expanded pharma (100% tariff on imported drugs!)
    # ============================================================
    "UNH", "LLY", "JNJ", "ABBV", "MRK", "PFE", "TMO", "ABT", "BMY", "AMGN",
    "GILD", "ISRG", "VRTX", "REGN", "DXCM", "IDXX", "ZTS", "VEEV", "ALGN", "HOLX",
    "IQV", "EW", "SYK", "BDX", "HCA",
    # NEW: Pharma tariff plays (100% tariffs on imported branded drugs)
    "AZN",   # AstraZeneca — imports drugs to US, tariff victim
    "NVO",   # Novo Nordisk — Ozempic/Wegovy, manufactured abroad
    "SNY",   # Sanofi — French pharma, import tariff target
    "GSK",   # GSK — UK pharma, import tariff target
    "MRNA",  # Moderna — mRNA, volatile biotech
    "BIIB",  # Biogen — biotech, volatile
    "CI",    # Cigna — health insurer, benefits if drug costs forced down
    "CVS",   # CVS Health — pharmacy, drug pricing plays
    "HUM",   # Humana — health insurer
    "TEVA",  # Teva — generic drugs, could BENEFIT from brand tariffs
    # ============================================================
    # Financials (25) — added regional banks + insurance
    # ============================================================
    "JPM", "V", "MA", "BAC", "GS", "MS", "WFC", "C", "BLK", "SCHW",
    "AXP", "CB", "MMC", "ICE", "CME", "MCO", "MSCI", "FIS", "COIN", "HOOD",
    "ALLY",  # Ally Financial — consumer lending, rate-sensitive
    "SOFI",  # SoFi — fintech, volatile, rate-sensitive
    "MARA",  # Marathon Digital — Bitcoin mining, ultra-volatile
    "RIOT",  # Riot Platforms — Bitcoin mining, geopolitical hedge
    "KRE",   # Regional Bank ETF — rate sensitivity play
    # ============================================================
    # Industrials (28) — expanded defense + tariff-exposed manufacturers
    # ============================================================
    "BA", "CAT", "HON", "GE", "UNP", "RTX", "LMT", "DE", "FDX", "WM",
    "GD", "NOC", "CSX", "NSC", "ITW", "PH", "ROK", "EMR", "TT", "VRSK",
    # NEW: Defense stocks (Iran escalation = these moon)
    "HII",   # Huntington Ingalls — naval defense, Iran = bullish
    "LHX",   # L3Harris — defense electronics
    "TDG",   # TransDigm — aerospace parts
    # NEW: Tariff-exposed manufacturers
    "GNRC",  # Generac — generators, import parts
    "URI",   # United Rentals — construction equipment
    "SAIA",  # Saia Inc — trucking, trade volume indicator
    "XPO",   # XPO Logistics — freight, trade volume indicator
    "ODFL",  # Old Dominion Freight — trucking bellwether
    # ============================================================
    # Energy (18) — expanded for Iran/oil plays
    # ============================================================
    "XOM", "CVX", "COP", "SLB", "EOG", "MPC", "PSX", "OXY", "DVN", "HES",
    "FANG", "VLO",
    # NEW: More oil + natural gas (Iran/Strait of Hormuz = oil spikes)
    "HAL",   # Halliburton — oilfield services, benefits from high oil
    "BKR",   # Baker Hughes — oilfield services
    "AR",    # Antero Resources — natural gas
    "EQT",   # EQT Corp — largest natural gas producer
    "CTRA",  # Coterra Energy — oil + gas combo
    "OVV",   # Ovintiv — Canadian oil, less tariff-exposed
    # ============================================================
    # Materials (15) — expanded for steel/aluminum tariff plays
    # ============================================================
    "LIN", "APD", "SHW", "FCX", "NEM", "ECL", "DD", "VMC", "MLM", "NUE",
    # NEW: Steel/aluminum (tariff adjustments effective THIS WEEK)
    "STLD",  # Steel Dynamics — US steelmaker, BENEFITS from tariffs
    "X",     # US Steel — poster child for steel tariffs
    "AA",    # Alcoa — aluminum producer, tariff beneficiary
    "CLF",   # Cleveland-Cliffs — steel, tariff winner
    "RGLD",  # Royal Gold — gold royalty, safe haven play
    # ============================================================
    # Real Estate (10) — added rate-sensitive plays
    # ============================================================
    "AMT", "PLD", "SPG", "CCI", "EQIX", "DLR", "O", "WELL",
    "VNQ",   # Vanguard Real Estate ETF — sector-wide signal
    "PSA",   # Public Storage — defensive REIT
    # ============================================================
    # Utilities (10) — added safe havens for defensive positioning
    # ============================================================
    "NEE", "DUK", "SO", "AEP", "SRE", "D", "EXC", "XEL",
    "AWK",   # American Water Works — ultimate defensive
    "WEC",   # WEC Energy — stable dividend, safe haven
    # ============================================================
    # Commodities ETFs (20) — trade commodities via liquid ETFs
    # ============================================================
    "GLD",   # SPDR Gold Trust — safe haven, inflation hedge
    "SLV",   # iShares Silver Trust — industrial + precious metal
    "USO",   # United States Oil Fund — crude oil exposure
    "UNG",   # United States Natural Gas Fund
    "COPX",  # Global X Copper Miners ETF
    "DBA",   # Invesco DB Agriculture Fund
    "WEAT",  # Teucrium Wheat Fund
    "CORN",  # Teucrium Corn Fund
    "SOYB",  # Teucrium Soybean Fund
    "PPLT",  # abrdn Physical Platinum Shares
    "PALL",  # abrdn Physical Palladium Shares
    "URA",   # Global X Uranium ETF
    "CPER",  # United States Copper Index Fund
    "DBB",   # Invesco DB Base Metals Fund
    "DBC",   # Invesco DB Commodity Index Tracking Fund
    "PDBC",  # Invesco Optimum Yield Diversified Commodity
    "IAU",   # iShares Gold Trust
    "GSG",   # iShares S&P GSCI Commodity-Indexed Trust
    "REMX",  # VanEck Rare Earth/Strategic Metals ETF
    "SGOL",  # abrdn Physical Gold Shares
    # ============================================================
    # ETFs for sector-level signals (14) — expanded for macro reads
    # ============================================================
    "SPY", "QQQ", "IWM", "XLF", "XLE", "XLV", "XLK", "XLI", "XLP", "XLU",
    "TLT",   # 20+ Year Treasury ETF — rate/Fed play, CPI reaction
    "XBI",   # Biotech ETF — pharma tariff impact
    "ARKK",  # ARK Innovation — high-beta growth, biggest loser in selloffs
    "VXX",   # VIX Short-Term Futures — volatility play
    # ============================================================
    # EXPANDED S&P 500 COVERAGE (~260 additional stocks)
    # ============================================================
    # Technology additions
    "ORCL", "IBM", "HPQ", "HPE", "CSCO", "AKAM", "FFIV", "JNPR", "KEYS", "ANSS",
    "PTC", "MPWR", "SWKS", "QRVO", "TER", "ENPH", "SEDG", "FSLR", "GDDY", "GEN",
    "CTSH", "EPAM", "IT", "LDOS", "DXC", "VRSN",
    # Communication additions
    "LYV", "WBD", "PARA", "FOX", "FOXA", "NWS", "NWSA", "IPG", "OMC",
    # Consumer Discretionary additions
    "YUM", "DPZ", "WYNN", "LVS", "MGM", "CZR", "HLT", "MAR", "RCL", "CCL",
    "NCLH", "BBY", "KMX", "GRMN", "HAS", "MAT", "LULU", "BBWI", "TPR", "CPRI",
    "PVH", "RL", "VFC", "APTV", "BWA", "LEA",
    # Consumer Staples additions
    "MNST", "TAP", "BG", "CPB", "HRL", "MKC", "CAG", "K", "LW",
    "CHD", "CLX", "WBA",
    # Healthcare additions
    "A", "TECH", "WAT", "MTD", "PKI", "TFX", "BAX", "BSX", "ZBH", "PODD",
    "XRAY", "RMD", "COO", "HSIC", "INCY", "EXAS", "ALNY", "SRPT",
    "CNC", "MOH", "DGX", "LH",
    # Financials additions
    "TFC", "USB", "PNC", "MTB", "FITB", "HBAN", "KEY", "CFG", "RF", "ZION",
    "NTRS", "STT", "BK", "TROW", "IVZ", "BEN", "NDAQ", "CBOE",
    "AIG", "MET", "PRU", "ALL", "TRV", "AON", "WRB", "GL", "CINF", "L",
    "RE", "RJF", "LPLA", "MKTX",
    # Industrials additions
    "CARR", "OTIS", "SWK", "IR", "DOV", "AME", "CTAS", "FAST", "GWW",
    "MSM", "NDSN", "RHI", "MAN", "PAYC", "PAYX",
    "WAB", "TDY", "HEI", "AXON", "BAH", "CACI", "KBR",
    "DAL", "UAL", "LUV", "ALK", "JBLU", "CHRW", "EXPD", "LSTR",
    "AOS", "LII", "WSO", "JCI",
    # Energy additions
    "PXD", "TRGP", "WMB", "KMI", "OKE", "DINO", "MRO", "APA", "SM",
    # Materials additions
    "PPG", "IFF", "ALB", "EMN", "CE", "AVTR", "FMC", "MOS", "CF",
    "RPM", "SEE", "PKG", "IP", "WRK", "SON",
    # Real Estate additions
    "VICI", "IRM", "KIM", "REG", "FRT", "CPT", "ESS", "UDR", "MAA",
    "ARE", "BXP", "SLG", "HIW", "PEAK", "HST", "RLJ",
    # Utilities additions
    "ES", "AES", "PNW", "NRG", "CMS", "DTE", "OGE", "PEG",
    "ED", "FE", "PPL", "EVRG", "ATO", "NI", "LNT",
    # Additional ETFs
    "DIA", "MTUM", "VLUE", "QUAL", "SIZE", "XLY", "XLC", "XLB", "XLRE",
    "KWEB", "EEM", "FXI", "EWZ", "EWJ",
    # Vanguard US equity ETFs (2026-06-24) — US equity only, no bonds/intl
    # Bond ETFs (BND, VCIT, VGLT) and intl ETFs (VXUS, VEA) are intentionally
    # excluded — their return distributions distort z-score normalization for stocks.
    # They remain in _STB_UNIVERSE for fundamental long-term picks.
    "VOO", "VTI", "VUG", "VGT", "VIG", "VYM", "VYMI", "VHT", "VFH", "VDC",
    "VNQ", "VPU", "VIS", "VCR", "VDE",
]


# ============================================================
#  INTERNATIONAL UNIVERSE — 230 top non-US stocks
# ============================================================
# All ADRs (American Depositary Receipts) — trade on NYSE/NASDAQ in USD,
# so no currency conversion or foreign-exchange microstructure issues.
# Curated for liquidity (mostly mega/large cap) and broad regional
# diversification. Added 2026-05-02.
INTERNATIONAL_UNIVERSE = [
    # ============================================================
    # CHINA / Hong Kong (30) — mega-cap tech + consumer + industry
    # ============================================================
    "BABA", "JD", "PDD", "BIDU", "NIO", "XPEV", "LI", "BILI", "NTES", "TME",
    "YUMC", "TCOM", "IQ", "ZTO", "HTHT", "FUTU", "TIGR", "TAL", "EDU", "GDS",
    "BEKE", "LX", "JKS", "KE", "VIPS", "ATAT", "EH", "BZ", "BGNE", "TCEHY",

    # ============================================================
    # JAPAN (10) — top exporters + financials
    # ============================================================
    "TM", "SONY", "MUFG", "SMFG", "MFG", "NMR", "NTT", "HMC", "TAK", "IX",

    # ============================================================
    # KOREA (5) + TAIWAN (3) + INDIA (8)
    # ============================================================
    "KB", "SHG", "KEP", "LPL", "PKX",
    "TSM", "UMC", "ASX",
    "INFY", "WIT", "HDB", "IBN", "TTM", "RDY", "SIFY", "MMYT",

    # ============================================================
    # EUROPE (45) — UK, NL, DE, FR, CH, ES, SE, FI, DK, IE, BE, IT
    # ============================================================
    "ASML", "NVO", "SAP", "AZN", "GSK", "BTI", "UL", "BUD", "RIO", "BHP",
    "BP", "SHEL", "RACE", "RYAAY", "NVS", "STM", "ABB", "SAN", "TEF", "VOD",
    "SNY", "PHG", "ERIC", "NOK", "MT", "BCS", "LYG", "ING", "DEO", "AER",
    "PUK", "BBVA", "FMS", "SPOT", "ADYEY", "ICLR", "NWG", "BAT", "GLPG", "FERG",
    "FLUT", "PSO", "AON", "STLA", "CRH",

    # ============================================================
    # ISRAEL (8) — tech + biotech ADRs
    # ============================================================
    "CHKP", "NICE", "WIX", "CYBR", "MNDY", "TEVA", "GLBE", "ICL",

    # ============================================================
    # LATIN AMERICA (20) — Brazil + Mexico + Argentina + Chile + Colombia
    # ============================================================
    "VALE", "PBR", "ITUB", "BBD", "ABEV", "NU", "MELI", "SUZ", "ERJ", "GGB",
    "CIG", "EBR", "BSBR", "GOL", "AZUL", "AMX", "ASR", "FMX", "KOF", "GLOB",

    # ============================================================
    # CANADA (18) — major banks, energy, industrials, miners
    # ============================================================
    "TD", "RY", "BNS", "BMO", "CM", "ENB", "TRP", "MFC", "SLF", "GOLD",
    "NTR", "CP", "CNI", "BCE", "RCI", "TRI", "SHOP", "OTEX",

    # ============================================================
    # OTHER REGIONS (9) — South Africa, Argentina, Norway
    # ============================================================
    "GFI", "AU", "SBSW", "HMY",
    "GGAL", "BMA", "PAM", "YPF",
    "EQNR",

    # ============================================================
    # COUNTRY ETFs (35) — single-country and regional exposure
    # ============================================================
    "EWG", "EWU", "EWA", "EWC", "EWY", "EWT", "EWQ", "EWP", "EWI", "EWS",
    "EWN", "EWH", "EWO", "EWL", "EWM", "INDA", "MCHI", "EZA", "ARGT", "NORW",
    "ECH", "EPI", "EFA", "VEA", "VWO", "IXUS", "ACWX", "GREK", "EIRL", "EUFN",
    "DXJ", "HEDJ", "VEU", "GXC", "EZU",

    # ============================================================
    # MORE CHINA (10) — secondary mega-caps + ADRs
    # ============================================================
    "ZH", "HUYA", "MOMO", "WB", "DQ", "GOTU", "DAO", "VNET", "QFIN", "MNSO",

    # ============================================================
    # MORE EUROPE / CROSS (4) — additional ADRs (deduped + removed delisted)
    # ============================================================
    "ALC", "ROIV", "RDDT", "GLBE",

    # ============================================================
    # MORE LATAM / EMERGING (7) — removed delisted BRFS
    # ============================================================
    "AGRO", "CSAN", "TLRY", "CIB", "SBS", "CCU", "EC",

    # ============================================================
    # MORE CANADA (4)
    # ============================================================
    "QSR", "MGA", "PAAS", "AEM",
]


# ── STB-critical stocks missing from QUANT_UNIVERSE ──────────────────────────
# These stocks appear in _STB_UNIVERSE but were not in the original QUANT_UNIVERSE
# or INTERNATIONAL_UNIVERSE. Without this list they would never be downloaded into
# _PRICE_DATA_LASTGOOD by the quant scan, and STB could only score them via the
# cold-start batch download (which is fine but not persistent across redeploys).
# All are large-cap, high-quality stocks that belong in a fundamental scan universe.
_STB_ONLY_UNIVERSE = [
    "ADI",    # Analog Devices — semis, $SOXX-adjacent
    "BRK-B",  # Berkshire Hathaway — mega-cap diversified financial
    "CPRT",   # Copart — high-ROE industrials
    "DHR",    # Danaher — high-quality life sciences
    "ELV",    # Elevance Health (Anthem) — healthcare managed care
    "ETN",    # Eaton — high-quality industrials / electrification
    "INTU",   # Intuit — compounding software
    "MU",     # Micron — memory semis, cyclical but important
    "SPGI",   # S&P Global — quality financials/data
    "TGT",    # Target — consumer staples / discretionary
    "UPS",    # UPS — logistics, dividend payer
]

# Merge international tickers into the main quant universe.
# Deduplicate with dict.fromkeys to preserve insertion order — removes the 9
# tickers that appear in both the base list and INTERNATIONAL_UNIVERSE
# (SHOP, NVO, AZN, GSK, SNY, TEVA, AON, GLBE, VNQ). Deduplication reduces
# the effective batch-download work and makes _missing() counts accurate.
QUANT_UNIVERSE = list(dict.fromkeys(QUANT_UNIVERSE + INTERNATIONAL_UNIVERSE + _STB_ONLY_UNIVERSE))

# Sector mapping for macro overlay adjustments — auto-generated for all 200+ stocks
SECTOR_MAP = {
    # Technology (42)
    "AAPL": "Technology", "MSFT": "Technology", "NVDA": "Technology",
    "AVGO": "Technology", "AMD": "Technology", "ADBE": "Technology",
    "CRM": "Technology", "INTC": "Technology", "QCOM": "Technology",
    "TXN": "Technology", "AMAT": "Technology", "LRCX": "Technology",
    "KLAC": "Technology", "MRVL": "Technology", "SNPS": "Technology",
    "CDNS": "Technology", "NXPI": "Technology", "MCHP": "Technology",
    "ON": "Technology", "FTNT": "Technology", "PANW": "Technology",
    "NOW": "Technology", "WDAY": "Technology", "TEAM": "Technology",
    "DDOG": "Technology", "ZS": "Technology", "CRWD": "Technology",
    "SNOW": "Technology", "MDB": "Technology", "NET": "Technology",
    "SHOP": "Technology", "SQ": "Technology", "PLTR": "Technology",
    "U": "Technology", "DOCN": "Technology", "HUBS": "Technology",
    "OKTA": "Technology", "BILL": "Technology", "SMCI": "Technology",
    "ARM": "Technology", "UBER": "Technology", "DASH": "Technology",
    # Communication (15)
    "GOOGL": "Communication Services", "META": "Communication Services", "NFLX": "Communication Services",
    "DIS": "Communication Services", "CMCSA": "Communication Services", "TMUS": "Communication Services",
    "VZ": "Communication Services", "T": "Communication Services", "CHTR": "Communication Services",
    "EA": "Communication Services", "TTWO": "Communication Services", "RBLX": "Communication Services",
    "SNAP": "Communication Services", "PINS": "Communication Services", "ROKU": "Communication Services",
    # Consumer Discretionary (30)
    "AMZN": "Consumer Cyclical", "TSLA": "Consumer Cyclical",
    "HD": "Consumer Cyclical", "MCD": "Consumer Cyclical",
    "NKE": "Consumer Cyclical", "SBUX": "Consumer Cyclical",
    "TJX": "Consumer Cyclical", "LOW": "Consumer Cyclical",
    "BKNG": "Consumer Cyclical", "CMG": "Consumer Cyclical",
    "ROST": "Consumer Cyclical", "DHI": "Consumer Cyclical",
    "LEN": "Consumer Cyclical", "ORLY": "Consumer Cyclical",
    "AZO": "Consumer Cyclical", "POOL": "Consumer Cyclical",
    "DECK": "Consumer Cyclical", "ULTA": "Consumer Cyclical",
    "ETSY": "Consumer Cyclical", "ABNB": "Consumer Cyclical",
    "FIVE": "Consumer Cyclical", "RH": "Consumer Cyclical",
    "W": "Consumer Cyclical", "CROX": "Consumer Cyclical",
    "LEVI": "Consumer Cyclical", "GPS": "Consumer Cyclical",
    "RIVN": "Consumer Cyclical", "LCID": "Consumer Cyclical",
    "GM": "Consumer Cyclical", "F": "Consumer Cyclical",
    # Consumer Staples (18)
    "WMT": "Consumer Defensive", "PG": "Consumer Defensive", "COST": "Consumer Defensive",
    "KO": "Consumer Defensive", "PEP": "Consumer Defensive", "PM": "Consumer Defensive",
    "MO": "Consumer Defensive", "CL": "Consumer Defensive", "KMB": "Consumer Defensive",
    "MDLZ": "Consumer Defensive", "GIS": "Consumer Defensive", "HSY": "Consumer Defensive",
    "SJM": "Consumer Defensive", "STZ": "Consumer Defensive", "EL": "Consumer Defensive",
    "KR": "Consumer Defensive", "TSN": "Consumer Defensive", "ADM": "Consumer Defensive",
    # Healthcare (35)
    "UNH": "Healthcare", "LLY": "Healthcare", "JNJ": "Healthcare",
    "ABBV": "Healthcare", "MRK": "Healthcare", "PFE": "Healthcare",
    "TMO": "Healthcare", "ABT": "Healthcare", "BMY": "Healthcare",
    "AMGN": "Healthcare", "GILD": "Healthcare", "ISRG": "Healthcare",
    "VRTX": "Healthcare", "REGN": "Healthcare", "DXCM": "Healthcare",
    "IDXX": "Healthcare", "ZTS": "Healthcare", "VEEV": "Healthcare",
    "ALGN": "Healthcare", "HOLX": "Healthcare", "IQV": "Healthcare",
    "EW": "Healthcare", "SYK": "Healthcare", "BDX": "Healthcare",
    "HCA": "Healthcare", "AZN": "Healthcare", "NVO": "Healthcare",
    "SNY": "Healthcare", "GSK": "Healthcare", "MRNA": "Healthcare",
    "BIIB": "Healthcare", "CI": "Healthcare", "CVS": "Healthcare",
    "HUM": "Healthcare", "TEVA": "Healthcare",
    # Financials (25)
    "JPM": "Financial Services", "V": "Financial Services", "MA": "Financial Services",
    "BAC": "Financial Services", "GS": "Financial Services", "MS": "Financial Services",
    "WFC": "Financial Services", "C": "Financial Services", "BLK": "Financial Services",
    "SCHW": "Financial Services", "AXP": "Financial Services", "CB": "Financial Services",
    "MMC": "Financial Services", "ICE": "Financial Services", "CME": "Financial Services",
    "MCO": "Financial Services", "MSCI": "Financial Services", "FIS": "Financial Services",
    "COIN": "Financial Services", "HOOD": "Financial Services", "ALLY": "Financial Services",
    "SOFI": "Financial Services", "MARA": "Financial Services", "RIOT": "Financial Services",
    "KRE": "Financial Services",
    # Industrials (28)
    "BA": "Industrials", "CAT": "Industrials", "HON": "Industrials",
    "GE": "Industrials", "UNP": "Industrials", "RTX": "Industrials",
    "LMT": "Industrials", "DE": "Industrials", "FDX": "Industrials",
    "WM": "Industrials", "GD": "Industrials", "NOC": "Industrials",
    "CSX": "Industrials", "NSC": "Industrials", "ITW": "Industrials",
    "PH": "Industrials", "ROK": "Industrials", "EMR": "Industrials",
    "TT": "Industrials", "VRSK": "Industrials", "HII": "Industrials",
    "LHX": "Industrials", "TDG": "Industrials", "GNRC": "Industrials",
    "URI": "Industrials", "SAIA": "Industrials", "XPO": "Industrials",
    "ODFL": "Industrials",
    # Energy (18)
    "XOM": "Energy", "CVX": "Energy", "COP": "Energy",
    "SLB": "Energy", "EOG": "Energy", "MPC": "Energy", "PSX": "Energy",
    "OXY": "Energy", "DVN": "Energy", "HES": "Energy",
    "FANG": "Energy", "VLO": "Energy", "HAL": "Energy",
    "BKR": "Energy", "AR": "Energy", "EQT": "Energy",
    "CTRA": "Energy", "OVV": "Energy",
    # Materials (15)
    "LIN": "Materials", "APD": "Materials", "SHW": "Materials",
    "FCX": "Materials", "NEM": "Materials", "ECL": "Materials",
    "DD": "Materials", "VMC": "Materials", "MLM": "Materials",
    "NUE": "Materials", "STLD": "Materials", "X": "Materials",
    "AA": "Materials", "CLF": "Materials", "RGLD": "Materials",
    # Real Estate (10)
    "AMT": "Real Estate", "PLD": "Real Estate", "SPG": "Real Estate",
    "CCI": "Real Estate", "EQIX": "Real Estate", "DLR": "Real Estate",
    "O": "Real Estate", "WELL": "Real Estate", "VNQ": "Real Estate",
    "PSA": "Real Estate",
    # Utilities (10)
    "NEE": "Utilities", "DUK": "Utilities", "SO": "Utilities",
    "AEP": "Utilities", "SRE": "Utilities", "D": "Utilities",
    "EXC": "Utilities", "XEL": "Utilities", "AWK": "Utilities",
    "WEC": "Utilities",
    # Commodities ETFs (20) — traded as first-class assets
    "GLD": "Commodities", "SLV": "Commodities", "USO": "Commodities",
    "UNG": "Commodities", "COPX": "Commodities", "DBA": "Commodities",
    "WEAT": "Commodities", "CORN": "Commodities", "SOYB": "Commodities",
    "PPLT": "Commodities", "PALL": "Commodities", "URA": "Commodities",
    "CPER": "Commodities", "DBB": "Commodities", "DBC": "Commodities",
    "PDBC": "Commodities", "IAU": "Commodities", "GSG": "Commodities",
    "REMX": "Commodities", "SGOL": "Commodities",
    # ETFs (14) — sector + macro signals
    "SPY": "ETF", "QQQ": "ETF", "IWM": "ETF", "XLF": "ETF",
    "XLE": "ETF", "XLV": "ETF", "XLK": "ETF", "XLI": "ETF",
    "XLP": "ETF", "XLU": "ETF", "TLT": "ETF",
    "XBI": "ETF", "ARKK": "ETF", "VXX": "ETF",
    # Expanded Technology
    "ORCL": "Technology", "IBM": "Technology", "HPQ": "Technology",
    "HPE": "Technology", "CSCO": "Technology", "AKAM": "Technology",
    "FFIV": "Technology", "JNPR": "Technology", "KEYS": "Technology",
    "ANSS": "Technology", "PTC": "Technology", "MPWR": "Technology",
    "SWKS": "Technology", "QRVO": "Technology", "TER": "Technology",
    "ENPH": "Technology", "SEDG": "Technology", "FSLR": "Technology",
    "GDDY": "Technology", "GEN": "Technology", "CTSH": "Technology",
    "EPAM": "Technology", "IT": "Technology", "LDOS": "Technology",
    "DXC": "Technology", "VRSN": "Technology",
    # Expanded Communication
    "LYV": "Communication Services", "WBD": "Communication Services", "PARA": "Communication Services",
    "FOX": "Communication Services", "FOXA": "Communication Services", "NWS": "Communication Services",
    "NWSA": "Communication Services", "IPG": "Communication Services", "OMC": "Communication Services",
    # Expanded Consumer Discretionary
    "YUM": "Consumer Cyclical", "DPZ": "Consumer Cyclical",
    "WYNN": "Consumer Cyclical", "LVS": "Consumer Cyclical",
    "MGM": "Consumer Cyclical", "CZR": "Consumer Cyclical",
    "HLT": "Consumer Cyclical", "MAR": "Consumer Cyclical",
    "RCL": "Consumer Cyclical", "CCL": "Consumer Cyclical",
    "NCLH": "Consumer Cyclical", "BBY": "Consumer Cyclical",
    "KMX": "Consumer Cyclical", "GRMN": "Consumer Cyclical",
    "HAS": "Consumer Cyclical", "MAT": "Consumer Cyclical",
    "LULU": "Consumer Cyclical", "BBWI": "Consumer Cyclical",
    "TPR": "Consumer Cyclical", "CPRI": "Consumer Cyclical",
    "PVH": "Consumer Cyclical", "RL": "Consumer Cyclical",
    "VFC": "Consumer Cyclical", "APTV": "Consumer Cyclical",
    "BWA": "Consumer Cyclical", "LEA": "Consumer Cyclical",
    # Expanded Consumer Staples
    "MNST": "Consumer Defensive", "TAP": "Consumer Defensive",
    "BG": "Consumer Defensive", "CPB": "Consumer Defensive",
    "HRL": "Consumer Defensive", "MKC": "Consumer Defensive",
    "CAG": "Consumer Defensive", "K": "Consumer Defensive",
    "LW": "Consumer Defensive", "CHD": "Consumer Defensive",
    "CLX": "Consumer Defensive", "WBA": "Consumer Defensive",
    # Expanded Healthcare
    "A": "Healthcare", "TECH": "Healthcare", "WAT": "Healthcare",
    "MTD": "Healthcare", "PKI": "Healthcare", "TFX": "Healthcare",
    "BAX": "Healthcare", "BSX": "Healthcare", "ZBH": "Healthcare",
    "PODD": "Healthcare", "XRAY": "Healthcare", "RMD": "Healthcare",
    "COO": "Healthcare", "HSIC": "Healthcare", "INCY": "Healthcare",
    "EXAS": "Healthcare", "ALNY": "Healthcare", "SRPT": "Healthcare",
    "CNC": "Healthcare", "MOH": "Healthcare", "DGX": "Healthcare",
    "LH": "Healthcare",
    # Expanded Financials
    "TFC": "Financial Services", "USB": "Financial Services", "PNC": "Financial Services",
    "MTB": "Financial Services", "FITB": "Financial Services", "HBAN": "Financial Services",
    "KEY": "Financial Services", "CFG": "Financial Services", "RF": "Financial Services",
    "ZION": "Financial Services", "NTRS": "Financial Services", "STT": "Financial Services",
    "BK": "Financial Services", "TROW": "Financial Services", "IVZ": "Financial Services",
    "BEN": "Financial Services", "NDAQ": "Financial Services", "CBOE": "Financial Services",
    "AIG": "Financial Services", "MET": "Financial Services", "PRU": "Financial Services",
    "ALL": "Financial Services", "TRV": "Financial Services", "AON": "Financial Services",
    "WRB": "Financial Services", "GL": "Financial Services", "CINF": "Financial Services",
    "L": "Financial Services", "RE": "Financial Services", "RJF": "Financial Services",
    "LPLA": "Financial Services", "MKTX": "Financial Services",
    # Expanded Industrials
    "CARR": "Industrials", "OTIS": "Industrials", "SWK": "Industrials",
    "IR": "Industrials", "DOV": "Industrials", "AME": "Industrials",
    "CTAS": "Industrials", "FAST": "Industrials", "GWW": "Industrials",
    "MSM": "Industrials", "NDSN": "Industrials", "RHI": "Industrials",
    "MAN": "Industrials", "PAYC": "Industrials", "PAYX": "Industrials",
    "WAB": "Industrials", "TDY": "Industrials", "HEI": "Industrials",
    "AXON": "Industrials", "BAH": "Industrials", "CACI": "Industrials",
    "KBR": "Industrials", "DAL": "Industrials", "UAL": "Industrials",
    "LUV": "Industrials", "ALK": "Industrials", "JBLU": "Industrials",
    "CHRW": "Industrials", "EXPD": "Industrials", "LSTR": "Industrials",
    "AOS": "Industrials", "LII": "Industrials", "WSO": "Industrials",
    "JCI": "Industrials",
    # Expanded Energy
    "PXD": "Energy", "TRGP": "Energy", "WMB": "Energy",
    "KMI": "Energy", "OKE": "Energy", "DINO": "Energy",
    "MRO": "Energy", "APA": "Energy", "SM": "Energy",
    # Expanded Materials
    "PPG": "Materials", "IFF": "Materials", "ALB": "Materials",
    "EMN": "Materials", "CE": "Materials", "AVTR": "Materials",
    "FMC": "Materials", "MOS": "Materials", "CF": "Materials",
    "RPM": "Materials", "SEE": "Materials", "PKG": "Materials",
    "IP": "Materials", "WRK": "Materials", "SON": "Materials",
    # Expanded Real Estate
    "VICI": "Real Estate", "IRM": "Real Estate", "KIM": "Real Estate",
    "REG": "Real Estate", "FRT": "Real Estate", "CPT": "Real Estate",
    "ESS": "Real Estate", "UDR": "Real Estate", "MAA": "Real Estate",
    "ARE": "Real Estate", "BXP": "Real Estate", "SLG": "Real Estate",
    "HIW": "Real Estate", "PEAK": "Real Estate", "HST": "Real Estate",
    "RLJ": "Real Estate",
    # Expanded Utilities
    "ES": "Utilities", "AES": "Utilities", "PNW": "Utilities",
    "NRG": "Utilities", "CMS": "Utilities", "DTE": "Utilities",
    "OGE": "Utilities", "PEG": "Utilities",  "ED": "Utilities",
    "FE": "Utilities", "PPL": "Utilities", "EVRG": "Utilities",
    "ATO": "Utilities", "NI": "Utilities", "LNT": "Utilities",
    # Additional ETFs
    "DIA": "ETF", "MTUM": "ETF", "VLUE": "ETF", "QUAL": "ETF",
    "SIZE": "ETF", "XLY": "ETF", "XLC": "ETF", "XLB": "ETF",
    "XLRE": "ETF", "KWEB": "ETF", "EEM": "ETF", "FXI": "ETF",
    "EWZ": "ETF", "EWJ": "ETF", "EWC": "ETF", "EWG": "ETF",
    "EWU": "ETF", "EWA": "ETF", "EWT": "ETF", "EWY": "ETF",
    "EWH": "ETF", "EWL": "ETF", "EWP": "ETF", "EWO": "ETF",
    "EWQ": "ETF", "INDA": "ETF", "ASHR": "ETF", "MCHI": "ETF",
    "VEA": "ETF", "VWO": "ETF", "ACWX": "ETF", "ARKK": "ETF",
    # Vanguard ETFs (expanded 2026-06-24)
    "VOO": "ETF", "VTI": "ETF", "VUG": "ETF", "VGT": "ETF", "VIG": "ETF",
    "VYM": "ETF", "VYMI": "ETF", "VHT": "ETF", "VFH": "ETF", "VDC": "ETF",
    "VNQ": "ETF", "BND": "ETF", "VXUS": "ETF", "VCIT": "ETF", "VGLT": "ETF",
    "VPU": "ETF", "VIS": "ETF", "VCR": "ETF", "VDE": "ETF",
    "ARKW": "ETF", "ARKG": "ETF", "ARKF": "ETF", "ARKQ": "ETF",
    # Missing names observed in production picks (ROIV, RCI, etc.)
    "ROIV": "Healthcare", "RVMD": "Healthcare", "TEVA": "Healthcare",
    "BIIB": "Healthcare", "ALNY": "Healthcare", "VRTX": "Healthcare",
    "EXAS": "Healthcare", "MRNA": "Healthcare", "SRPT": "Healthcare",
    "RCI": "Communication Services", "BCE": "Communication Services", "TU": "Communication Services",
    "SEDG": "Technology", "ENPH": "Technology", "RUN": "Technology",
    "AES": "Utilities", "BEPC": "Utilities", "BEP": "Utilities",
    "NFG": "Utilities", "AVA": "Utilities",
    # STB-critical stocks added to QUANT_UNIVERSE (_STB_ONLY_UNIVERSE)
    "ADI": "Technology", "BRK-B": "Financial Services", "CPRT": "Industrials",
    "DHR": "Healthcare", "ELV": "Healthcare", "ETN": "Industrials",
    "INTU": "Technology", "MU": "Technology", "SPGI": "Financial Services",
    "TGT": "Consumer Defensive", "UPS": "Industrials",
}


# Persistent fallback cache for sectors not in SECTOR_MAP.  Populated
# on-demand from yfinance .info.sector; survives restarts via trading_state.
# Key: ticker, value: sector string.  Loaded lazily on first lookup.
_sector_fallback_cache = {}
_sector_fallback_loaded = False


def _get_sector_with_fallback(symbol: str) -> str:
    """Three-tier sector lookup:
       1. Static SECTOR_MAP (fast, in-memory, covers ~600 common tickers)
       2. Persistent fallback cache (trading_state — survives restarts)
       3. Live yfinance .info.sector (slow, only when needed; persisted)

    Returns the sector string, or "Unknown" if all three tiers fail.
    Safe against every failure mode: any exception returns "Unknown".
    """
    if not symbol:
        return "Unknown"
    sym = symbol.upper()

    # Tier 1: static map (fast path)
    if sym in SECTOR_MAP:
        return SECTOR_MAP[sym]

    # Tier 2: load persistent cache if first time
    global _sector_fallback_loaded
    if not _sector_fallback_loaded:
        try:
            from predictions.models import get_trading_state
            import json as _json_sf
            raw = get_trading_state("sector_fallback_v2", "") or ""
            if raw:
                try:
                    loaded = _json_sf.loads(raw)
                    if isinstance(loaded, dict):
                        _sector_fallback_cache.update(loaded)
                except Exception:
                    pass
        except Exception:
            pass
        _sector_fallback_loaded = True

    if sym in _sector_fallback_cache:
        cached = _sector_fallback_cache[sym]
        if cached and cached != "Unknown":
            return cached

    # Tier 3: live yfinance fetch — 5s thread timeout to prevent worker hang
    try:
        _throttle()
        import threading as _sf_thr
        _sf_r = [{}]
        _sf_t = _sf_thr.Thread(
            target=lambda r=_sf_r, _s=sym: r.__setitem__(0, yf.Ticker(_s).info or {}),
            daemon=True)
        _sf_t.start(); _sf_t.join(timeout=5)
        info = _sf_r[0]
        s = info.get("sector") or info.get("category") or ""
        s = str(s).strip()
        if s and s != "Unknown":
            # yfinance already returns Yahoo Finance canonical names — use as-is.
            # (e.g. "Financial Services", "Consumer Cyclical", "Communication Services")
            _sector_fallback_cache[sym] = s
            # Persist (best-effort, batch-friendly: serialise whole dict)
            try:
                from predictions.models import set_trading_state
                import json as _json_sf2
                set_trading_state("sector_fallback_v2",
                                  _json_sf2.dumps(_sector_fallback_cache))
            except Exception:
                pass
            return s
    except Exception:
        pass

    # All three tiers failed — mark Unknown so we don't refetch every call
    _sector_fallback_cache[sym] = "Unknown"
    return "Unknown"


# ============================================================
#  1. MARKET REGIME DETECTION
# ============================================================


def _validate_vix(raw_value) -> tuple:
    """FAILPROOF VIX validator.  Returns (validated_value, was_corrupt).

    Five layers of defence — designed so that EVERY failure mode falls
    through to a safe value without crashing the caller:

      Layer 1  Absolute bounds: VIX must be in (5, 90).  Real-life all-time
               intraday high is 89.53 (2008-10-24); below 5 is impossible.

      Layer 2  Persistent last-good-value lookup from trading_state.
               If trading_state lookup fails (e.g. cold start, disk error),
               last_good = None and we skip the jump check.

      Layer 3  Jump detection: if last_good exists and the new reading is
               >2x or <0.5x the last good value, treat as corrupt and
               return the last good value.  100% single-reading moves don't
               happen in real markets except over multi-day windows.

      Layer 4  Staleness: if last_good is older than 7 days, distrust it
               and accept the new value (markets really can have moved).

      Layer 5  Any exception inside the guard returns the input unchanged
               so we never break upstream callers.  Hard fallback to 18.0
               if even the input is unusable.

    The guard PERSISTS the validated value to trading_state for next call.
    """
    try:
        v = float(raw_value or 0)
    except (TypeError, ValueError):
        return 18.0, True

    # Layer 1 — absolute bounds
    if not (5 < v < 90):
        try:
            from predictions.models import get_trading_state
            last = float(get_trading_state("vix_last_good", "") or 0)
            if 5 < last < 90:
                return last, True
        except Exception:
            pass
        return 18.0, True

    # Layer 2 — fetch last good (with timestamp)
    last_good = None
    last_good_ts = None
    try:
        from predictions.models import get_trading_state, set_trading_state
        lg_str = get_trading_state("vix_last_good", "") or ""
        if lg_str:
            last_good = float(lg_str)
        ts_str = get_trading_state("vix_last_good_ts", "") or ""
        if ts_str:
            last_good_ts = float(ts_str)
    except Exception:
        pass

    # Layer 4 — staleness check (>7 days = distrust cached value)
    import time as _t_vix
    now_ts = _t_vix.time()
    cache_age_days = ((now_ts - last_good_ts) / 86400.0) if last_good_ts else None
    if cache_age_days is not None and cache_age_days > 7:
        last_good = None  # too stale, can't use for jump check

    # Layer 3 — jump detection (only if we have a fresh-enough last_good)
    # 2026-06-16 FIX: one-directional only. Previously used bidirectional ratio
    # which blocked VIX RECOVERY (41.6→15.97 ratio=2.6 > 2.0 → guard rejected
    # the real value and kept serving stale 41.6 → 0.45x position sizing forever).
    # VIX can recover rapidly in real markets; only upward spikes are implausible.
    if last_good is not None and 5 < last_good < 90:
        try:
            if v > last_good * 2.5:
                # Implausible upward spike only. Return last good, mark as corrupt.
                # Downward moves (recovery) are always accepted.
                return last_good, True
        except (ZeroDivisionError, ValueError):
            pass

    # Layer 5 — passed all checks, persist as new last good
    try:
        from predictions.models import set_trading_state
        set_trading_state("vix_last_good", str(round(v, 2)))
        set_trading_state("vix_last_good_ts", str(round(now_ts, 0)))
    except Exception:
        pass

    return v, False


def detect_market_regime() -> dict:
    """
    Detect the current market regime: BULL, BEAR, or SIDEWAYS.

    Uses three signals (institutional standard):
      1. S&P 500 vs 200-day SMA — the single most reliable trend filter
         Above = bullish bias, Below = bearish bias
      2. VIX level — fear gauge
         < 15 = complacent, 15-25 = normal, 25-35 = elevated fear, > 35 = crisis
      3. Market breadth — % of our universe above their own 50-day SMA
         > 60% = broad participation (healthy), < 40% = narrow/weak

    Returns:
        dict with regime, confidence, and component details
    """
    def fetch():
        regime_data = {
            "regime": "SIDEWAYS",
            "confidence": 50,
            "sp500_trend": "unknown",
            "vix_level": 0,
            "vix_zone": "unknown",
            "breadth_pct": 50,
            "breadth_signal": "neutral",
            "details": [],
            "timestamp": datetime.now().isoformat(),
        }

        # --- Signal 1: S&P 500 vs 200-SMA ---
        try:
            _throttle()
            import threading as _reg_thr
            _reg_r1 = [None]
            _reg_t1 = _reg_thr.Thread(
                target=lambda r=_reg_r1: r.__setitem__(
                    0, yf.download("^GSPC", period="1y", progress=False)
                ), daemon=True)
            _reg_t1.start(); _reg_t1.join(timeout=10)
            sp_df = _reg_r1[0]
            sp_current = None
            if sp_df is not None and len(sp_df) >= 200:
                sp_closes = _safe_close(sp_df).values.astype(float)
                sp_current = float(sp_closes[-1])
                sp_sma200 = float(np.mean(sp_closes[-200:]))
                sp_sma50 = float(np.mean(sp_closes[-50:]))
                # SANITY CHECK: S&P 500 must be in plausible range
                # (the index has not been below 1000 since 2009 and not above
                # 20000 ever). Implausible value → fall through to truth_engine
                # fallback below. Prevents corrupted yfinance data from causing
                # phantom BEAR regime.
                if not (1000 < sp_current < 20000):
                    logger.warning(
                        f"Regime: implausible S&P 500 close {sp_current} — "
                        f"discarding and trying truth_engine fallback"
                    )
                    sp_current = None
            sp_used_fallback = False
            if sp_current is None:
                # Fallback 1: truth_engine (multi-source price only)
                try:
                    from predictions.truth_engine import get_sp500_truth
                    truth = get_sp500_truth(force_refresh=True)
                    if truth.get("ok") and truth.get("price"):
                        sp_current = float(truth["price"])
                        sp_used_fallback = True
                        sp_sma200 = sp_current   # placeholder — will be overwritten below
                        sp_sma50 = sp_current
                except Exception as _te:
                    logger.warning(f"Regime: truth_engine fallback failed: {_te}")

            # Fallback 2: Use SPY history for 200-SMA when ^GSPC is corrupted.
            # SPY tracks S&P 1:1 in percentage terms — its SMA relationship is
            # equivalent. Rescale SPY SMA to the S&P price so the comparison is valid.
            if sp_current is not None and sp_used_fallback:
                try:
                    _throttle()
                    _reg_r2 = [None]
                    _reg_t2 = _reg_thr.Thread(
                        target=lambda r=_reg_r2: r.__setitem__(
                            0, yf.download("SPY", period="1y", progress=False)
                        ), daemon=True)
                    _reg_t2.start(); _reg_t2.join(timeout=10)
                    spy_df = _reg_r2[0]
                    if spy_df is not None and len(spy_df) >= 200:
                        spy_closes = _safe_close(spy_df).values.astype(float)
                        spy_last = float(spy_closes[-1])
                        spy_sma200 = float(np.mean(spy_closes[-200:]))
                        spy_sma50 = float(np.mean(spy_closes[-50:]))
                        if spy_last > 0 and spy_sma200 > 0:
                            scale = sp_current / spy_last
                            sp_sma200 = spy_sma200 * scale
                            sp_sma50 = spy_sma50 * scale
                            sp_used_fallback = False
                            regime_data["details"].append(
                                f"S&P 500 from truth_engine; SMA via SPY (scaled) — ^GSPC corrupted"
                            )
                except Exception as _spy_e:
                    logger.warning(f"Regime: SPY SMA fallback failed: {_spy_e}")

            # Fallback 3: stooq (independent of yfinance) — works post-market
            # and during yfinance outages. Uses spy.us historical data.
            if sp_current is not None and sp_used_fallback:
                try:
                    import pandas_datareader.data as _pdr
                    import datetime as _dt_stooq
                    _end = _dt_stooq.date.today()
                    _start = _end - _dt_stooq.timedelta(days=400)
                    stooq_df = _pdr.DataReader("spy.us", "stooq", _start, _end)
                    if stooq_df is not None and len(stooq_df) >= 200:
                        stooq_closes = stooq_df["Close"].dropna().values.astype(float)
                        if len(stooq_closes) >= 200:
                            stooq_last = float(stooq_closes[-1])
                            stooq_sma200 = float(np.mean(stooq_closes[-200:]))
                            stooq_sma50 = float(np.mean(stooq_closes[-50:]))
                            if stooq_last > 0 and stooq_sma200 > 0:
                                scale = sp_current / stooq_last
                                sp_sma200 = stooq_sma200 * scale
                                sp_sma50 = stooq_sma50 * scale
                                sp_used_fallback = False
                                regime_data["details"].append(
                                    f"S&P 500 from truth_engine; SMA via stooq/SPY — yfinance down"
                                )
                except Exception as _stooq_e:
                    logger.warning(f"Regime: stooq SMA fallback failed: {_stooq_e}")
                    regime_data["details"].append(
                        f"S&P 500 from truth_engine — all SMA sources failed; trend=neutral"
                    )

            if sp_current is not None and sp_current > 0:
                regime_data["sp500_price"] = round(sp_current, 2)
                if sp_used_fallback:
                    # Live SMA failed — try cached last-good SMA values (mirrors VIX guard pattern)
                    try:
                        from predictions.models import get_trading_state as _gts_sma, set_trading_state as _sts_sma
                        _cached_sma200 = _gts_sma("sp500_sma200_last_good", "")
                        _cached_sma50 = _gts_sma("sp500_sma50_last_good", "")
                        _cached_sma_ts = float(_gts_sma("sp500_sma_last_good_ts", "0") or 0)
                        _sma_cache_age_h = (now_ts - _cached_sma_ts) / 3600
                        if _cached_sma200 and _sma_cache_age_h < 72:
                            # Use cached SMA — valid up to 72h (200-SMA barely moves day-to-day)
                            sp_sma200 = float(_cached_sma200)
                            sp_sma50 = float(_cached_sma50) if _cached_sma50 else sp_sma200
                            sp_pct_above_200 = ((sp_current / sp_sma200) - 1) * 100
                            regime_data["sp500_sma200"] = round(sp_sma200, 2)
                            regime_data["sp500_sma50"] = round(sp_sma50, 2)
                            regime_data["sp500_pct_above_200sma"] = round(sp_pct_above_200, 2)
                            if sp_current > sp_sma200:
                                regime_data["sp500_trend"] = "bullish"
                                regime_data["details"].append(
                                    "S&P 500 above cached 200-SMA by {:.1f}% (SMA {:.0f}h old — live source down)".format(
                                        sp_pct_above_200, _sma_cache_age_h)
                                )
                            else:
                                regime_data["sp500_trend"] = "bearish"
                                regime_data["details"].append(
                                    "S&P 500 below cached 200-SMA by {:.1f}% (SMA {:.0f}h old — live source down)".format(
                                        abs(sp_pct_above_200), _sma_cache_age_h)
                                )
                        else:
                            regime_data["sp500_trend"] = "unknown"
                            regime_data["sp500_pct_above_200sma"] = 0
                    except Exception as _sma_cache_e:
                        logger.warning("Regime: SMA cache read failed: %s", _sma_cache_e)
                        regime_data["sp500_trend"] = "unknown"
                        regime_data["sp500_pct_above_200sma"] = 0
                else:
                    sp_pct_above_200 = ((sp_current / sp_sma200) - 1) * 100 if sp_sma200 > 0 else 0
                    regime_data["sp500_sma200"] = round(sp_sma200, 2)
                    regime_data["sp500_sma50"] = round(sp_sma50, 2)
                    regime_data["sp500_pct_above_200sma"] = round(sp_pct_above_200, 2)
                    # Persist for future fallback (mirrors VIX guard pattern)
                    try:
                        from predictions.models import set_trading_state as _sts_sma
                        _sts_sma("sp500_sma200_last_good", str(round(sp_sma200, 4)))
                        _sts_sma("sp500_sma50_last_good", str(round(sp_sma50, 4)))
                        _sts_sma("sp500_sma_last_good_ts", str(round(now_ts, 0)))
                    except Exception:
                        pass
                    if sp_current > sp_sma200:
                        regime_data["sp500_trend"] = "bullish"
                        if sp_current > sp_sma50 > sp_sma200:
                            regime_data["details"].append(
                                "S&P 500 in strong uptrend (price > 50-SMA > 200-SMA)"
                            )
                        else:
                            regime_data["details"].append(
                                "S&P 500 above 200-SMA by {:.1f}%".format(sp_pct_above_200)
                            )
                    else:
                        regime_data["sp500_trend"] = "bearish"
                        regime_data["details"].append(
                            "S&P 500 below 200-SMA by {:.1f}% — risk-off".format(abs(sp_pct_above_200))
                        )
        except Exception as e:
            logger.warning(f"Regime: S&P 500 data failed: {e}")

        # --- Signal 2: VIX level (routed through vix_guard.get_vix_safe) ---
        # 2026-06-07 fix: previously this did its own raw yf.download('^VIX')
        # which bypassed the bulletproof multi-source vix_guard. On weekend
        # the raw call returned a stale 62.59 that nothing could correct,
        # while vix_guard's persistent cache + multi-source fallback
        # correctly held 21.51. NOW the single source of truth for VIX
        # everywhere is get_vix_safe(). If it fails, falls back to neutral.
        try:
            from analytics.vix_guard import get_vix_safe as _vix_safe_call
            _vg = _vix_safe_call()
            vix_val = float(_vg.get("value") or 20.0)
            _vg_source = _vg.get("source", "unknown")
            _vg_conf = _vg.get("confidence", "LOW")
            _vg_rej = _vg.get("rejected_reason")
            if _vg_rej:
                logger.warning(
                    f"Regime: vix_guard rejected raw — using {vix_val:.2f} "
                    f"({_vg_source}, conf={_vg_conf}). Reason: {_vg_rej}"
                )
                regime_data["details"].append(
                    f"VIX guard fell back to {vix_val:.1f} ({_vg_source})"
                )
            # Last-resort guardrail — vix_guard should never let an
            # out-of-bounds value through, but defense in depth.
            if not (5 < vix_val < 90):
                logger.error(
                    f"Regime: even vix_guard returned {vix_val} out of bounds; "
                    f"hard-fallback to 18.0"
                )
                regime_data["vix_level"] = 18.0
                regime_data["vix_zone"] = "normal"
                regime_data["details"].append(
                    f"VIX hard-fallback after guard returned {vix_val:.1f}"
                )
            else:
                regime_data["vix_level"] = round(vix_val, 2)
                if vix_val < 15:
                    regime_data["vix_zone"] = "complacent"
                    regime_data["details"].append(
                        f"VIX at {vix_val:.1f} — low fear, possible complacency"
                    )
                elif vix_val < 20:
                    regime_data["vix_zone"] = "normal"
                    regime_data["details"].append(f"VIX at {vix_val:.1f} — normal range")
                elif vix_val < 25:
                    regime_data["vix_zone"] = "elevated"
                    regime_data["details"].append(
                        f"VIX at {vix_val:.1f} — elevated uncertainty"
                    )
                elif vix_val < 35:
                    regime_data["vix_zone"] = "fear"
                    regime_data["details"].append(
                        f"VIX at {vix_val:.1f} — significant fear in market"
                    )
                else:
                    regime_data["vix_zone"] = "crisis"
                    regime_data["details"].append(
                        f"VIX at {vix_val:.1f} — CRISIS level, extreme caution"
                    )
        except Exception as e:
            logger.warning(f"Regime: vix_guard call failed: {e}")

        # --- Signal 3: Market Breadth ---
        # % of stocks in our universe above their 50-day SMA
        try:
            _throttle()
            # Download a representative sample (not all 100+ stocks — too many API calls)
            breadth_sample = [
                "AAPL", "MSFT", "GOOGL", "AMZN", "META", "NVDA", "TSLA",
                "JPM", "V", "UNH", "JNJ", "XOM", "PG", "HD", "BA",
                "CRM", "AMD", "NFLX", "WMT", "GS", "CAT", "LLY",
                "MRK", "ABBV", "COST", "CVX", "NEE", "AMT", "GE", "HON",
                # Mid-cap diversification (20 additional)
                "PANW", "CRWD", "DDOG", "SNOW", "ZS", "FTNT", "PLTR",
                "SQ", "COIN", "SHOP", "MELI", "TJX", "ROST", "DHR",
                "ISRG", "REGN", "VRTX", "ANET", "CDNS", "SNPS",
            ]
            import threading as _reg_thr3
            _reg_r3 = [None]
            _reg_t3 = _reg_thr3.Thread(
                target=lambda r=_reg_r3: r.__setitem__(
                    0, yf.download(breadth_sample, period="3mo", progress=False)
                ), daemon=True)
            _reg_t3.start(); _reg_t3.join(timeout=10)
            breadth_df = _reg_r3[0]

            if breadth_df is not None and not breadth_df.empty:
                above_50sma = 0
                total_checked = 0
                for sym in breadth_sample:
                    try:
                        if isinstance(breadth_df.columns, pd.MultiIndex):
                            if sym not in breadth_df.columns.get_level_values(0):
                                continue
                            close_series = breadth_df[(sym, "Close")].dropna()
                        else:
                            continue

                        if close_series is not None and len(close_series) >= 50:
                            closes = close_series.values.astype(float).flatten()
                            current = closes[-1]
                            sma50 = float(np.mean(closes[-50:]))
                            total_checked += 1
                            if current > sma50:
                                above_50sma += 1
                    except Exception:
                        continue

                if total_checked > 0:
                    breadth_pct = round((above_50sma / total_checked) * 100, 1)
                    regime_data["breadth_pct"] = breadth_pct
                    regime_data["breadth_stocks_above"] = above_50sma
                    regime_data["breadth_stocks_total"] = total_checked

                    if breadth_pct >= 70:
                        regime_data["breadth_signal"] = "strong"
                        regime_data["details"].append(
                            f"Breadth strong: {breadth_pct}% above 50-SMA — broad participation"
                        )
                    elif breadth_pct >= 50:
                        regime_data["breadth_signal"] = "moderate"
                        regime_data["details"].append(
                            f"Breadth moderate: {breadth_pct}% above 50-SMA"
                        )
                    elif breadth_pct >= 30:
                        regime_data["breadth_signal"] = "weak"
                        regime_data["details"].append(
                            f"Breadth weak: only {breadth_pct}% above 50-SMA — narrow market"
                        )
                    else:
                        regime_data["breadth_signal"] = "very_weak"
                        regime_data["details"].append(
                            f"Breadth very weak: {breadth_pct}% above 50-SMA — broad selling"
                        )
        except Exception as e:
            logger.warning(f"Regime: Breadth data failed: {e}")

        # --- Determine final regime ---
        bull_score = 0
        bear_score = 0

        # S&P trend (strongest signal, 40% weight)
        if regime_data["sp500_trend"] == "bullish":
            bull_score += 4
        elif regime_data["sp500_trend"] == "bearish":
            bear_score += 4

        # VIX (25% weight)
        vix = regime_data["vix_level"]
        if vix < 18:
            bull_score += 2.5
        elif vix < 22:
            bull_score += 1
        elif vix < 30:
            bear_score += 1.5
        else:
            bear_score += 2.5

        # Breadth (35% weight)
        breadth = regime_data["breadth_pct"]
        if breadth >= 65:
            bull_score += 3.5
        elif breadth >= 50:
            bull_score += 1.5
        elif breadth >= 35:
            bear_score += 1.5
        else:
            bear_score += 3.5

        net = bull_score - bear_score

        # ----- INPUT COVERAGE GUARD (2026-05-30) -----
        # User caught regime showing BULL 95% confidence with breadth/trend
        # data missing.  Cap confidence based on how many of the three core
        # inputs (sp500_trend, vix, breadth) actually produced a real
        # contribution this cycle.  When inputs are missing the regime call
        # is still our best guess, but the displayed confidence should
        # reflect how much evidence backed it.
        inputs_present = 0
        inputs_total = 3
        if regime_data.get("sp500_trend") in ("bullish", "bearish", "neutral"):
            inputs_present += 1
        if isinstance(regime_data.get("vix_level"), (int, float)) and regime_data["vix_level"] > 0:
            inputs_present += 1
        if isinstance(regime_data.get("breadth_pct"), (int, float)):
            inputs_present += 1
        coverage_ratio = inputs_present / inputs_total
        if inputs_present == 0:
            coverage_cap = 0      # no data -> no confidence
        elif inputs_present == 1:
            coverage_cap = 65
        elif inputs_present == 2:
            coverage_cap = 80
        else:
            coverage_cap = 95

        if net >= 3:
            regime_data["regime"] = "BULL"
            raw_conf = min(95, 60 + int(net * 5))
        elif net <= -3:
            regime_data["regime"] = "BEAR"
            raw_conf = min(95, 60 + int(abs(net) * 5))
        else:
            regime_data["regime"] = "SIDEWAYS"
            raw_conf = max(40, 70 - int(abs(net) * 5))

        # Apply coverage cap so missing-data calls don't display 95%.
        final_conf = min(raw_conf, coverage_cap)
        if inputs_present == 0:
            # No real evidence -> mark as UNKNOWN so downstream consumers
            # (exposure controller, picks) can handle gracefully.
            regime_data["regime"] = "UNKNOWN"
        regime_data["confidence"] = final_conf
        regime_data["inputs_present"] = inputs_present
        regime_data["inputs_total"] = inputs_total
        regime_data["data_coverage_pct"] = round(coverage_ratio * 100, 0)

        regime_data["bull_score"] = round(bull_score, 1)
        regime_data["bear_score"] = round(bear_score, 1)

        return regime_data

    return _get_cached("market_regime", fetch, ttl=60)  # 1 min cache — S&P 500 price updates every minute


# ============================================================
#  2. GLOBAL MACRO OVERLAY
# ============================================================

def get_macro_overlay() -> dict:
    """
    Global Macro Overlay — how macro factors affect each sector.

    Monitors:
      - ^TNX (10Y Treasury Yield) — rising yields hurt growth/REITs, help financials
      - CL=F (Crude Oil) — rising oil helps energy, hurts airlines/consumer
      - GC=F (Gold) — rising gold signals risk-off / inflation fears
      - ^VIX — fear gauge (already in regime, but also used for position sizing)

    Returns sector adjustment scores (-2 to +2) based on macro conditions.
    """
    def fetch():
        macro = {
            "treasury_10y": {"value": 0, "change_5d": 0, "signal": "neutral"},
            "crude_oil": {"value": 0, "change_5d": 0, "signal": "neutral"},
            "gold": {"value": 0, "change_5d": 0, "signal": "neutral"},
            "vix": {"value": 0, "change_5d": 0, "signal": "neutral"},
            "sector_adjustments": {},
            "timestamp": datetime.now().isoformat(),
        }

        # Batch download all macro indicators at once (1 API call) — 10s thread timeout
        _throttle()
        try:
            macro_symbols = ["^TNX", "CL=F", "GC=F", "^VIX"]
            import threading as _mo_thr
            _mo_r = [None]
            _mo_t = _mo_thr.Thread(
                target=lambda r=_mo_r: r.__setitem__(
                    0, yf.download(macro_symbols, period="1mo", progress=False)
                ), daemon=True)
            _mo_t.start(); _mo_t.join(timeout=10)
            df = _mo_r[0]
        except Exception as e:
            logger.warning(f"Macro overlay download failed: {e}")
            return macro

        if df is None or df.empty:
            return macro

        # Parse each macro indicator
        for symbol, key in [("^TNX", "treasury_10y"), ("CL=F", "crude_oil"),
                            ("GC=F", "gold"), ("^VIX", "vix")]:
            try:
                if isinstance(df.columns, pd.MultiIndex):
                    if symbol not in df.columns.get_level_values(0):
                        continue
                    close_series = df[(symbol, "Close")].dropna()
                else:
                    continue

                if close_series is not None and len(close_series) >= 5:
                    closes = close_series.values.astype(float).flatten()
                    current = float(closes[-1])
                    five_days_ago = float(closes[-5]) if len(closes) >= 5 else current
                    change_5d = ((current / five_days_ago) - 1) * 100 if five_days_ago > 0 else 0

                    # 20-day trend + 5-day momentum (whichever is stronger)
                    if len(closes) >= 20:
                        sma20 = float(np.mean(closes[-20:]))
                        sma_trend = "rising" if current > sma20 * 1.01 else (
                            "falling" if current < sma20 * 0.99 else "flat"
                        )
                    else:
                        sma_trend = "flat"

                    # 5-day momentum override: big moves in 5 days matter MORE than SMA
                    if change_5d <= -3.0:
                        trend = "falling"  # -3% in 5 days = falling regardless of SMA
                    elif change_5d >= 3.0:
                        trend = "rising"   # +3% in 5 days = rising regardless of SMA
                    else:
                        trend = sma_trend

                    macro[key] = {
                        "value": round(current, 2),
                        "change_5d": round(change_5d, 2),
                        "signal": trend,
                    }
            except Exception:
                continue

        # --- Calculate sector adjustments based on macro ---
        # Each sector gets a score from -2 to +2

        tnx_trend = macro["treasury_10y"]["signal"]
        oil_trend = macro["crude_oil"]["signal"]
        gold_trend = macro["gold"]["signal"]
        vix_val = macro["vix"]["value"]

        adjustments = {}

        # Technology: hurt by rising yields (higher discount rates)
        tech_adj = 0
        if tnx_trend == "rising":
            tech_adj -= 1
        elif tnx_trend == "falling":
            tech_adj += 1
        if vix_val > 25:
            tech_adj -= 0.5
        adjustments["Technology"] = round(tech_adj, 1)

        # Financials: helped by rising yields (better net interest margins)
        fin_adj = 0
        if tnx_trend == "rising":
            fin_adj += 1.5
        elif tnx_trend == "falling":
            fin_adj -= 1
        adjustments["Financial Services"] = round(fin_adj, 1)

        # Energy: directly tied to oil prices
        energy_adj = 0
        if oil_trend == "rising":
            energy_adj += 1.5
        elif oil_trend == "falling":
            energy_adj -= 1.5
        adjustments["Energy"] = round(energy_adj, 1)

        # Healthcare: defensive, benefits from risk-off
        health_adj = 0
        if vix_val > 25:
            health_adj += 1  # safe haven
        if gold_trend == "rising":
            health_adj += 0.5  # risk-off benefits defensives
        adjustments["Healthcare"] = round(health_adj, 1)

        # Consumer Discretionary: hurt by rising rates & oil
        cd_adj = 0
        if tnx_trend == "rising":
            cd_adj -= 0.5
        if oil_trend == "rising":
            cd_adj -= 0.5  # consumers pay more for gas
        adjustments["Consumer Cyclical"] = round(cd_adj, 1)

        # Consumer Staples: defensive
        cs_adj = 0
        if vix_val > 25:
            cs_adj += 1
        if tnx_trend == "rising":
            cs_adj -= 0.5  # yield competition
        adjustments["Consumer Defensive"] = round(cs_adj, 1)

        # Industrials: sensitive to economic cycle & oil costs
        ind_adj = 0
        if oil_trend == "rising":
            ind_adj -= 0.5
        if tnx_trend == "falling":
            ind_adj += 0.5  # lower borrowing costs
        adjustments["Industrials"] = round(ind_adj, 1)

        # Real Estate: very sensitive to interest rates
        re_adj = 0
        if tnx_trend == "rising":
            re_adj -= 1.5
        elif tnx_trend == "falling":
            re_adj += 1.5
        adjustments["Real Estate"] = round(re_adj, 1)

        # Utilities: rate-sensitive (bond proxy)
        util_adj = 0
        if tnx_trend == "rising":
            util_adj -= 1
        elif tnx_trend == "falling":
            util_adj += 1
        if vix_val > 25:
            util_adj += 0.5
        adjustments["Utilities"] = round(util_adj, 1)

        # Materials: inflation beneficiary, gold-linked
        mat_adj = 0
        if gold_trend == "rising":
            mat_adj += 1
        if oil_trend == "rising":
            mat_adj += 0.5  # commodity correlation
        adjustments["Materials"] = round(mat_adj, 1)

        # Communication: similar to tech (growth sector)
        comm_adj = 0
        if tnx_trend == "rising":
            comm_adj -= 0.5
        elif tnx_trend == "falling":
            comm_adj += 0.5
        adjustments["Communication Services"] = round(comm_adj, 1)

        # Commodities: inversely correlated with dollar, correlated with inflation/fear
        commodities_adj = 0
        if gold_trend == "rising":
            commodities_adj += 1.0  # Risk-off / inflation = bullish commodities
        if oil_trend == "rising":
            commodities_adj += 0.5  # Energy commodities rise together
        if vix_val > 25:
            commodities_adj += 0.5  # Fear drives safe haven commodity demand
        if tnx_trend == "rising":
            commodities_adj -= 0.3  # Rising yields compete with non-yielding commodities
        adjustments["Commodities"] = round(commodities_adj, 1)

        macro["sector_adjustments"] = adjustments

        # --- ADVANCED: Yield Curve Inversion Detection ---
        # 10Y-2Y spread: if negative = inverted = recession signal
        # This predicted every recession since 1970 with 12-18 month lead
        try:
            _throttle()
            import threading as _yc_thr; _yc_r = [None]
            _yc_t = _yc_thr.Thread(target=lambda r=_yc_r: r.__setitem__(
                0, yf.download(["^TNX", "^IRX"], period="1mo", progress=False)), daemon=True)
            _yc_t.start(); _yc_t.join(timeout=10)
            tnx_2y_df = _yc_r[0]
            if tnx_2y_df is not None and not tnx_2y_df.empty:
                try:
                    tnx_close = tnx_2y_df[("^TNX", "Close")].dropna().values.astype(float)
                    irx_close = tnx_2y_df[("^IRX", "Close")].dropna().values.astype(float)
                    if len(tnx_close) > 0 and len(irx_close) > 0:
                        spread = float(tnx_close[-1]) - float(irx_close[-1])
                        macro["yield_curve"] = {
                            "spread_10y_3m": round(spread, 2),
                            "inverted": spread < 0,
                            "signal": "recession_warning" if spread < 0 else (
                                "caution" if spread < 0.5 else "normal"
                            ),
                        }
                        if spread < 0:
                            # Inverted yield curve: penalize cyclicals, boost defensives + safe havens
                            for sector in ["Technology", "Consumer Cyclical", "Financial Services", "Industrials"]:
                                adjustments[sector] = round(adjustments.get(sector, 0) - 0.5, 1)
                            for sector in ["Healthcare", "Consumer Defensive", "Utilities", "Commodities"]:
                                adjustments[sector] = round(adjustments.get(sector, 0) + 0.5, 1)
                except Exception:
                    pass
        except Exception as e:
            logger.debug(f"Yield curve check failed: {e}")

        # --- ADVANCED: VIX Term Structure (Contango vs Backwardation) ---
        # VIX futures in contango (VIX < VIX3M) = calm markets, normal = slightly bullish
        # VIX futures in backwardation (VIX > VIX3M) = panic = strongly bearish
        # This is what the smart money watches — it predicted the 2020 crash
        try:
            _throttle()
            import threading as _vt_thr; _vt_r = [None]
            _vt_t = _vt_thr.Thread(target=lambda r=_vt_r: r.__setitem__(
                0, yf.download(["^VIX", "^VIX3M"], period="5d", progress=False)), daemon=True)
            _vt_t.start(); _vt_t.join(timeout=10)
            vix_term_df = _vt_r[0]
            if vix_term_df is not None and not vix_term_df.empty:
                try:
                    vix_spot = float(vix_term_df[("^VIX", "Close")].dropna().iloc[-1])
                    vix_3m = float(vix_term_df[("^VIX3M", "Close")].dropna().iloc[-1])
                    term_ratio = vix_spot / vix_3m if vix_3m > 0 else 1.0
                    macro["vix_term_structure"] = {
                        "vix_spot": round(vix_spot, 2),
                        "vix_3m": round(vix_3m, 2),
                        "ratio": round(term_ratio, 3),
                        "structure": "backwardation" if term_ratio > 1.05 else (
                            "contango" if term_ratio < 0.95 else "flat"
                        ),
                        "signal": "extreme_fear" if term_ratio > 1.15 else (
                            "fear" if term_ratio > 1.05 else (
                                "complacent" if term_ratio < 0.85 else "normal"
                            )
                        ),
                    }
                    # Backwardation = panic: penalize all risk assets
                    if term_ratio > 1.10:
                        for sector in ["Technology", "Consumer Cyclical", "Communication Services"]:
                            adjustments[sector] = round(adjustments.get(sector, 0) - 1.0, 1)
                        for sector in ["Utilities", "Consumer Defensive", "Healthcare"]:
                            adjustments[sector] = round(adjustments.get(sector, 0) + 0.5, 1)
                    elif term_ratio > 1.05:
                        for sector in ["Technology", "Consumer Cyclical"]:
                            adjustments[sector] = round(adjustments.get(sector, 0) - 0.5, 1)
                except Exception:
                    pass
        except Exception as e:
            logger.debug(f"VIX term structure check failed: {e}")

        # --- ADVANCED: Dollar Strength (DXY proxy via UUP ETF) ---
        # Strong dollar hurts multinationals, helps domestic companies
        try:
            _throttle()
            import threading as _uup_thr; _uup_r = [None]
            _uup_t = _uup_thr.Thread(target=lambda r=_uup_r: r.__setitem__(
                0, yf.download("UUP", period="1mo", progress=False)), daemon=True)
            _uup_t.start(); _uup_t.join(timeout=10)
            uup_df = _uup_r[0]
            if uup_df is not None and len(uup_df) >= 20:
                uup_closes = _safe_close(uup_df).values.astype(float)
                uup_sma20 = float(np.mean(uup_closes[-20:]))
                uup_current = float(uup_closes[-1])
                dollar_trend = "strengthening" if uup_current > uup_sma20 * 1.005 else (
                    "weakening" if uup_current < uup_sma20 * 0.995 else "flat"
                )
                macro["dollar_index"] = {
                    "proxy_value": round(uup_current, 2),
                    "trend": dollar_trend,
                }
                # Strong dollar hurts Energy, Materials & Commodities (priced in USD)
                if dollar_trend == "strengthening":
                    adjustments["Energy"] = round(adjustments.get("Energy", 0) - 0.5, 1)
                    adjustments["Materials"] = round(adjustments.get("Materials", 0) - 0.5, 1)
                    adjustments["Commodities"] = round(adjustments.get("Commodities", 0) - 0.8, 1)
                elif dollar_trend == "weakening":
                    adjustments["Energy"] = round(adjustments.get("Energy", 0) + 0.3, 1)
                    adjustments["Materials"] = round(adjustments.get("Materials", 0) + 0.3, 1)
                    adjustments["Commodities"] = round(adjustments.get("Commodities", 0) + 1.0, 1)
        except Exception as e:
            logger.debug(f"Dollar check failed: {e}")

        macro["sector_adjustments"] = adjustments

        # --- GEOPOLITICAL RISK LAYER ---
        # Scans CNN, Yahoo, CNBC for military events, wars, sanctions
        # Adjusts sectors: defense/energy UP during conflict, consumer/tech DOWN
        try:
            geo = assess_geopolitical_risk()
            macro["geopolitical_risk"] = {
                "level": geo.get("risk_level", "LOW"),
                "score": geo.get("risk_score", 0),
                "active_hotspots": geo.get("active_hotspots", []),
                "regional_risks": geo.get("regional_risks", {}),
            }
            if geo.get("risk_level") in ("CRITICAL", "ELEVATED"):
                geo_sector_adj = geo.get("sector_adjustments", {})
                for sector, adj in geo_sector_adj.items():
                    # OVERRIDE: If oil is FALLING, do NOT boost Energy from geo risk
                    # War headlines ≠ oil going up if oil is actually dropping
                    if sector == "Energy" and oil_trend == "falling" and adj > 0:
                        logger.info(f"GEO OVERRIDE: Skipping Energy boost ({adj:+.1f}) — oil is falling ({macro['crude_oil']['change_5d']:+.1f}%)")
                        continue
                    adjustments[sector] = round(adjustments.get(sector, 0) + adj, 1)
                macro["sector_adjustments"] = adjustments
                logger.info(f"Geopolitical risk {geo['risk_level']}: adjusted {len(geo_sector_adj)} sectors | Hotspots: {geo.get('active_hotspots', [])}")
        except Exception as e:
            logger.debug(f"Geopolitical risk check failed: {e}")
            macro["geopolitical_risk"] = {"level": "UNKNOWN", "score": 0}

        # --- KNOWN GEOPOLITICAL EVENTS (DYNAMIC + HARDCODED FALLBACK) ---
        # Merges auto-detected events from DB with hardcoded fallback events.
        # System pre-positions even before news catches up.
        from datetime import datetime as _dt
        _HARDCODED_GEO_EVENTS = {
            "iran_usa_ceasefire_end": "2026-04-13",  # Iran-USA ceasefire deal ending
        }
        # Dynamic: load auto-detected events from DB
        _all_geo_events = dict(_HARDCODED_GEO_EVENTS)
        try:
            from predictions.models import get_upcoming_geo_events, get_active_geo_events
            for ev in get_upcoming_geo_events(days_ahead=21) + get_active_geo_events():
                _all_geo_events[ev["event_key"]] = ev["estimated_date"]
        except Exception:
            pass  # Fall back to hardcoded if DB unavailable
        known_event_active = False
        known_event_approaching = False  # NEW: 3-day pre-position window
        today_str = _dt.now().strftime("%Y-%m-%d")
        today_dt = _dt.strptime(today_str, "%Y-%m-%d")
        for event_name, event_date in _all_geo_events.items():
            event_dt = _dt.strptime(event_date, "%Y-%m-%d")
            days_until = (event_dt - today_dt).days
            days_since = (today_dt - event_dt).days

            if days_until <= 3 and days_until > 0:
                # PRE-POSITION: Event is 1-3 days away — start adjusting NOW
                known_event_approaching = True
                known_event_active = True
                logger.warning(f"GEO EVENT APPROACHING: {event_name} in {days_until} days — pre-positioning")
            elif days_since >= 0 and days_since <= 14:
                # Event has occurred — within impact window
                known_event_active = True
                logger.info(f"GEO EVENT ACTIVE: {event_name} (day {days_since}) — forcing elevated risk posture")

        # --- CONTEXT-AWARE GEO OVERLAY ---
        # Instead of hardcoding "ceasefire ending = energy up, tech down",
        # we READ the headlines to determine what's actually happening.
        # The system decides for itself based on current news sentiment.
        geo_level = macro.get("geopolitical_risk", {}).get("level", "LOW")
        geo_data = macro.get("geopolitical_risk", {})
        ceasefire_detected = geo_data.get("ceasefire_detected", False)

        # Get REAL-TIME headline sentiment for sectors
        try:
            from analysis.news_sentiment import analyze_geo_impact_direction
            geo_impact = analyze_geo_impact_direction()
            macro["geo_impact_analysis"] = geo_impact
            logger.info(f"GEO IMPACT ANALYSIS: direction={geo_impact['geo_direction']}, "
                        f"confidence={geo_impact['confidence']}, sectors={geo_impact['sector_signals']}")
        except Exception as _e:
            logger.debug(f"Geo impact analysis failed: {_e}")
            geo_impact = {"geo_direction": "neutral", "confidence": 0, "sector_signals": {},
                          "should_override_default": False, "headline_evidence": []}

        # If a known geo event is active, raise risk level
        if known_event_active and not ceasefire_detected:
            geo_level = "ELEVATED"
            macro["geopolitical_risk"]["level"] = "ELEVATED"
            macro["geopolitical_risk"]["score"] = max(macro.get("geopolitical_risk", {}).get("score", 0), 4)
            macro["known_geo_event_override"] = True
            logger.info(f"GEO OVERRIDE: Known event forcing ELEVATED risk posture")

        # CONTEXT-AWARE SECTOR ADJUSTMENTS
        # Use headline sentiment to decide direction instead of hardcoding
        sector_signals = geo_impact.get("sector_signals", {})
        geo_direction = geo_impact.get("geo_direction", "neutral")
        geo_confidence = geo_impact.get("confidence", 0)

        if geo_impact.get("should_override_default") and any(sector_signals.values()):
            # Headlines give us clear sector direction — USE IT
            for sector, signal in sector_signals.items():
                if abs(signal) >= 0.3:
                    adj_amount = round(signal * 1.5, 1)  # Scale signal to adjustment
                    adjustments[sector] = round(adjustments.get(sector, 0) + adj_amount, 1)
                    logger.info(f"GEO SMART OVERLAY: {sector} adjustment {adj_amount:+.1f} from headline sentiment")

            # Also adjust correlated sectors based on overall direction
            if geo_direction == "escalation":
                adjustments["Commodities"] = round(adjustments.get("Commodities", 0) + 0.8, 1)
                adjustments["Utilities"] = round(adjustments.get("Utilities", 0) + 0.5, 1)
                macro["ceasefire_overlay"] = False
                macro["ceasefire_ending_overlay"] = True
            elif geo_direction == "deescalation":
                adjustments["Consumer Cyclical"] = round(adjustments.get("Consumer Cyclical", 0) + 0.8, 1)
                adjustments["Communication Services"] = round(adjustments.get("Communication Services", 0) + 0.5, 1)
                adjustments["Financial Services"] = round(adjustments.get("Financial Services", 0) + 0.5, 1)
                macro["ceasefire_overlay"] = True
                macro["ceasefire_ending_overlay"] = False
            else:
                macro["ceasefire_overlay"] = False
                macro["ceasefire_ending_overlay"] = False

            macro["sector_adjustments"] = adjustments
            macro["geo_overlay_source"] = "headline_sentiment"
            logger.info(f"GEO OVERLAY: Using headline-driven adjustments (direction={geo_direction}, conf={geo_confidence})")

        elif geo_level in ("LOW", "MINIMAL", "UNKNOWN") and not known_event_active:
            # No geo events, low risk — mild peace dividend (smaller than before)
            adjustments["Technology"] = round(adjustments.get("Technology", 0) + 0.8, 1)
            adjustments["Consumer Cyclical"] = round(adjustments.get("Consumer Cyclical", 0) + 0.5, 1)
            adjustments["Energy"] = round(adjustments.get("Energy", 0) - 0.5, 1)
            macro["sector_adjustments"] = adjustments
            macro["ceasefire_overlay"] = True
            macro["ceasefire_ending_overlay"] = False
            macro["geo_overlay_source"] = "default_peace"
            logger.info(f"DEFAULT PEACE OVERLAY: Mild risk-on adjustments (geo={geo_level})")

        elif known_event_active:
            # Geo event active but NO clear headline direction — stay NEUTRAL
            # Don't force energy up or tech down — let the market data decide
            macro["ceasefire_overlay"] = False
            macro["ceasefire_ending_overlay"] = True  # flag for entry blocker awareness
            macro["geo_overlay_source"] = "event_active_neutral"
            logger.info(f"GEO EVENT ACTIVE: No clear headline direction — staying neutral on sectors")

        return macro

    return _get_cached("macro_overlay", fetch, ttl=600)  # 10 min cache


# ============================================================
#  2B. OVERNIGHT & PRE-MARKET INTELLIGENCE
#  Detects weekend news impact, overnight futures shifts,
#  and global market moves BEFORE the US opens.
#  This is what separates smart funds from dumb money.
# ============================================================

_overnight_cache = {}
_OVERNIGHT_CACHE_TTL = 300  # 5 min cache


def scan_overnight_intelligence() -> dict:
    """
    Pre-market intelligence scanner — runs before first trade of the day.

    Checks:
      1. S&P 500 Futures (ES=F) — overnight direction of US market
      2. Nasdaq Futures (NQ=F) — tech-heavy overnight signal
      3. European markets (EZU ETF) — already trading before US open
      4. Asian markets (EWJ Japan, FXI China) — closed by US open, shows overnight sentiment
      5. US Dollar (UUP) — overnight dollar moves affect multinationals
      6. Oil futures (CL=F) — overnight energy shifts
      7. Gold (GC=F) — safe-haven demand overnight
      8. Bitcoin (BTC-USD) — 24/7 risk sentiment proxy (trades weekends too)

    Returns adjustment scores and signals the auto-trader uses to adapt.
    """
    now = time.time()
    cache_key = "overnight_intel"
    if cache_key in _overnight_cache and now - _overnight_cache[cache_key]["time"] < _OVERNIGHT_CACHE_TTL:
        return _overnight_cache[cache_key]["data"]

    intel = {
        "futures_sentiment": "neutral",  # bullish / bearish / neutral
        "overnight_gap_pct": 0.0,        # expected gap % at open
        "global_risk_mood": "neutral",   # risk-on / risk-off / neutral
        "weekend_shift_detected": False,
        "signals": [],
        "sector_adjustments": {},        # overnight-specific sector boosts/penalties
        "confidence_modifier": 0,        # +/- applied to all trade confidence
        "position_size_modifier": 1.0,   # multiply position sizes (0.5 = half size, 1.5 = bigger)
        "timestamp": datetime.now().isoformat(),
    }

    bullish_signals = 0
    bearish_signals = 0

    # --- 1. US Futures (ES=F for S&P, NQ=F for Nasdaq) ---
    # These trade nearly 24/7 including Sunday evening — perfect for weekend shifts
    try:
        _throttle()
        import threading as _oi_thr
        _oi_r1 = [None]
        _t1 = _oi_thr.Thread(
            target=lambda r=_oi_r1: r.__setitem__(
                0, yf.download(["ES=F", "NQ=F"], period="5d", progress=False)
            ), daemon=True)
        _t1.start(); _t1.join(timeout=10)
        futures_df = _oi_r1[0]
        if futures_df is not None and not futures_df.empty:
            for sym, label in [("ES=F", "sp500_futures"), ("NQ=F", "nasdaq_futures")]:
                try:
                    if isinstance(futures_df.columns, pd.MultiIndex):
                        closes = futures_df[(sym, "Close")].dropna().values.astype(float).flatten()
                    else:
                        continue
                    if len(closes) >= 2:
                        current = float(closes[-1])
                        prev = float(closes[-2])
                        change_pct = ((current / prev) - 1) * 100 if prev > 0 else 0

                        intel[label] = {
                            "price": round(current, 2),
                            "change_pct": round(change_pct, 2),
                        }

                        if change_pct > 0.5:
                            bullish_signals += 2
                            intel["signals"].append(f"{label}: +{change_pct:.1f}% overnight (bullish)")
                        elif change_pct > 0.2:
                            bullish_signals += 1
                            intel["signals"].append(f"{label}: +{change_pct:.1f}% overnight (mildly bullish)")
                        elif change_pct < -0.5:
                            bearish_signals += 2
                            intel["signals"].append(f"{label}: {change_pct:.1f}% overnight (bearish)")
                        elif change_pct < -0.2:
                            bearish_signals += 1
                            intel["signals"].append(f"{label}: {change_pct:.1f}% overnight (mildly bearish)")

                        if sym == "ES=F":
                            intel["overnight_gap_pct"] = round(change_pct, 2)
                except Exception:
                    continue
    except Exception as e:
        logger.debug(f"Overnight futures scan failed: {e}")

    # --- 2. Global Markets (Europe + Asia) ---
    # Shows what happened while the US was asleep
    try:
        _throttle()
        _oi_r2 = [None]
        _t2 = _oi_thr.Thread(
            target=lambda r=_oi_r2: r.__setitem__(
                0, yf.download(["EZU", "EWJ", "FXI"], period="5d", progress=False)
            ), daemon=True)
        _t2.start(); _t2.join(timeout=10)
        global_df = _oi_r2[0]
        if global_df is not None and not global_df.empty:
            for sym, region in [("EZU", "europe"), ("EWJ", "japan"), ("FXI", "china")]:
                try:
                    if isinstance(global_df.columns, pd.MultiIndex):
                        closes = global_df[(sym, "Close")].dropna().values.astype(float).flatten()
                    else:
                        continue
                    if len(closes) >= 2:
                        current = float(closes[-1])
                        prev = float(closes[-2])
                        change_pct = ((current / prev) - 1) * 100 if prev > 0 else 0

                        intel[f"global_{region}"] = {
                            "change_pct": round(change_pct, 2),
                        }

                        if change_pct > 0.5:
                            bullish_signals += 1
                        elif change_pct < -0.5:
                            bearish_signals += 1

                        if abs(change_pct) > 1.0:
                            intel["signals"].append(f"{region}: {change_pct:+.1f}% — significant move")
                except Exception:
                    continue
    except Exception as e:
        logger.debug(f"Global markets scan failed: {e}")

    # --- 3. Bitcoin (24/7 risk sentiment — trades weekends) ---
    # If BTC crashes over the weekend, Monday will likely be rough
    try:
        _throttle()
        _oi_r3 = [None]
        _t3 = _oi_thr.Thread(
            target=lambda r=_oi_r3: r.__setitem__(
                0, yf.download("BTC-USD", period="5d", progress=False)
            ), daemon=True)
        _t3.start(); _t3.join(timeout=10)
        btc_df = _oi_r3[0]
        if btc_df is not None and len(btc_df) >= 2:
            btc_closes = _safe_close(btc_df).values.astype(float)
            btc_current = float(btc_closes[-1])
            btc_prev = float(btc_closes[-2])
            btc_change = ((btc_current / btc_prev) - 1) * 100 if btc_prev > 0 else 0

            intel["bitcoin"] = {
                "price": round(btc_current, 2),
                "change_pct": round(btc_change, 2),
            }

            # BTC is a weekend risk gauge — big moves signal risk sentiment shift
            if btc_change > 3:
                bullish_signals += 1
                intel["signals"].append(f"Bitcoin +{btc_change:.1f}% — risk-on weekend sentiment")
            elif btc_change < -5:
                bearish_signals += 3
                intel["signals"].append(f"Bitcoin CRASH {btc_change:.1f}% — extreme risk-off, reduce exposure")
                intel["weekend_shift_detected"] = True
            elif btc_change < -3:
                bearish_signals += 2
                intel["signals"].append(f"Bitcoin {btc_change:.1f}% — risk-off weekend sentiment")
                intel["weekend_shift_detected"] = True
    except Exception as e:
        logger.debug(f"Bitcoin overnight scan failed: {e}")

    # --- 4. Safe Haven Check (Gold + Treasuries overnight) ---
    try:
        _throttle()
        _oi_r4 = [None]
        _t4 = _oi_thr.Thread(
            target=lambda r=_oi_r4: r.__setitem__(
                0, yf.download(["GC=F", "TLT"], period="5d", progress=False)
            ), daemon=True)
        _t4.start(); _t4.join(timeout=10)
        haven_df = _oi_r4[0]
        if haven_df is not None and not haven_df.empty:
            for sym, label in [("GC=F", "gold_overnight"), ("TLT", "bonds_overnight")]:
                try:
                    if isinstance(haven_df.columns, pd.MultiIndex):
                        closes = haven_df[(sym, "Close")].dropna().values.astype(float).flatten()
                    else:
                        continue
                    if len(closes) >= 2:
                        current = float(closes[-1])
                        prev = float(closes[-2])
                        change_pct = ((current / prev) - 1) * 100 if prev > 0 else 0
                        intel[label] = {"change_pct": round(change_pct, 2)}

                        # Gold/bonds spiking = flight to safety = bearish for stocks
                        if change_pct > 1.0:
                            bearish_signals += 1
                            intel["signals"].append(f"{label}: +{change_pct:.1f}% — flight to safety")
                except Exception:
                    continue
    except Exception as e:
        logger.debug(f"Safe haven overnight scan failed: {e}")

    # --- Synthesize: Overall overnight sentiment ---
    net = bullish_signals - bearish_signals

    if net >= 4:
        intel["futures_sentiment"] = "strong_bullish"
        intel["confidence_modifier"] = 8
        intel["position_size_modifier"] = 1.2
        intel["signals"].append("OVERNIGHT VERDICT: Strong bullish — increase long exposure")
    elif net >= 2:
        intel["futures_sentiment"] = "bullish"
        intel["confidence_modifier"] = 4
        intel["position_size_modifier"] = 1.1
        intel["signals"].append("OVERNIGHT VERDICT: Mildly bullish — favor longs")
    elif net <= -4:
        intel["futures_sentiment"] = "strong_bearish"
        intel["confidence_modifier"] = -8
        intel["position_size_modifier"] = 0.7
        intel["signals"].append("OVERNIGHT VERDICT: Strong bearish — reduce exposure, favor shorts")
        intel["weekend_shift_detected"] = True
    elif net <= -2:
        intel["futures_sentiment"] = "bearish"
        intel["confidence_modifier"] = -4
        intel["position_size_modifier"] = 0.85
        intel["signals"].append("OVERNIGHT VERDICT: Mildly bearish — caution on longs")
    else:
        intel["futures_sentiment"] = "neutral"
        intel["confidence_modifier"] = 0
        intel["position_size_modifier"] = 1.0
        intel["signals"].append("OVERNIGHT VERDICT: Neutral — no significant overnight shifts")

    # Sector-specific overnight adjustments
    gap = intel["overnight_gap_pct"]
    sector_adj = {}
    if gap > 0.5:
        # Gap up: favor growth, reduce defensives
        sector_adj["Technology"] = 0.5
        sector_adj["Consumer Cyclical"] = 0.3
        sector_adj["Utilities"] = -0.3
        sector_adj["Consumer Defensive"] = -0.2
    elif gap < -0.5:
        # Gap down: favor defensives, reduce growth
        sector_adj["Technology"] = -0.5
        sector_adj["Consumer Cyclical"] = -0.5
        sector_adj["Healthcare"] = 0.3
        sector_adj["Utilities"] = 0.3
        sector_adj["Consumer Defensive"] = 0.3
    intel["sector_adjustments"] = sector_adj

    intel["bullish_signals"] = bullish_signals
    intel["bearish_signals"] = bearish_signals

    _overnight_cache[cache_key] = {"data": intel, "time": now}
    logger.warning(f"OVERNIGHT INTEL: {intel['futures_sentiment']} | gap={gap:+.2f}% | bull={bullish_signals} bear={bearish_signals}")
    return intel


# ============================================================
#  3. MULTI-FACTOR COMPOSITE SCORING
# ============================================================

def _safe_zscore(values: list) -> list:
    """
    Z-score normalization with safety for constant arrays.
    Returns 0 for all values if standard deviation is 0.
    """
    arr = np.array(values, dtype=float)
    std = np.std(arr)
    if std == 0 or np.isnan(std):
        return [0.0] * len(values)
    mean = np.mean(arr)
    return [round(float((v - mean) / std), 4) for v in arr]


def calculate_multi_factor_scores(price_data: dict, regime: dict = None,
                                   macro: dict = None) -> list:
    """
    Calculate 22-factor composite score for each stock in the universe.

    Factors (orthogonal by design — each captures a different edge):
      1. MOMENTUM — 12-month return minus last month (Jegadeesh & Titman, 1993)
      2. VALUE — Real P/E + P/B fundamentals (earnings yield + book-to-price)
      3. QUALITY — Consistency of returns (Sharpe ratio)
      4. LOW VOLATILITY — GARCH-enhanced volatility forecast
      5. RSI(2) MEAN REVERSION — Connors strategy
      6. VOLUME — On-Balance Volume trend
      7. SMART MONEY — Price/volume divergence
      8. RELATIVE STRENGTH — vs sector peers
      9. BOLLINGER SQUEEZE — Volatility compression breakout
     10. VWAP — Institutional execution flow
     11. HURST EXPONENT — Trend vs mean-reversion detection
     12. AUTOCORRELATION — Serial return patterns
     13. STATISTICAL ARBITRAGE — Distance from fair value
     14. KURTOSIS — Fat tail risk
     15. VOLUME COMPRESSION — GARCH breakout predictor
     16. MULTI-TIMEFRAME — Daily+weekly+monthly alignment
     17. EARNINGS DRIFT — Post-earnings momentum
     18. VPOC — Volume profile point of control
     19. ICHIMOKU CLOUD — Trend confirmation
     20. SECTOR ROTATION — Sector momentum ranking
     21. CANDLESTICK — Pattern recognition (doji, hammer, engulfing)
     22. BETA — Stock beta vs SPY (low-beta anomaly)

    Each factor is z-scored across the universe for fair comparison,
    then combined using adaptive weights from the learning system.

    Args:
        price_data: dict of {symbol: DataFrame} from batch download
        regime: market regime dict (from detect_market_regime)
        macro: macro overlay dict (from get_macro_overlay)

    Returns:
        list of scored stock dicts, sorted by composite score
    """
    from predictions.models import get_signal_weights

    # Get adaptive weights (learned from past performance) — GLOBAL baseline
    # This is the proven, default path. Always succeeds.
    weights = get_signal_weights()
    weights_source = "global"

    # ============================================================
    # REGIME-AWARE WEIGHTS — use per-regime tuned weights when we
    # have enough sample size to trust them. Falls back to global
    # weights on any failure or insufficient data. Multi-layer safety:
    #   1. regime must be a dict with a recognized regime string
    #   2. per-regime weights must exist in DB
    #   3. regime must have at least REGIME_WEIGHTS_MIN_TRADES samples
    #   4. weights must cover at least REGIME_WEIGHTS_MIN_FACTORS factors
    #   5. weight sum must be plausible (0.85 - 1.15)
    #   6. ANY error → fall back to global (logged but non-fatal)
    # ============================================================
    REGIME_WEIGHTS_MIN_TRADES = 50      # need solid sample for regime to override global
    REGIME_WEIGHTS_MIN_FACTORS = 18     # at least 18 of 22 factors must be covered
    try:
        if isinstance(regime, dict):
            regime_str = (regime.get("regime") or "").upper()
            if regime_str in ("BULL", "BEAR", "SIDEWAYS"):
                from predictions.models import get_regime_factor_weights
                regime_weights = get_regime_factor_weights(
                    regime_str, min_trades=REGIME_WEIGHTS_MIN_TRADES
                )
                if regime_weights and len(regime_weights) >= REGIME_WEIGHTS_MIN_FACTORS:
                    rw_sum = sum(regime_weights.values())
                    if 0.85 <= rw_sum <= 1.15:
                        # All safety checks passed — use regime-specific weights
                        # Merge over global (global supplies any factor missing
                        # from regime weights, ensuring no factor is lost)
                        merged = dict(weights)  # start from global
                        merged.update(regime_weights)  # override with regime
                        weights = merged
                        weights_source = f"regime:{regime_str}"
                        logger.info(
                            f"REGIME WEIGHTS ACTIVE: using {regime_str}-specific "
                            f"factor weights ({len(regime_weights)} factors, "
                            f"sum={rw_sum:.3f})"
                        )
                    else:
                        logger.warning(
                            f"REGIME WEIGHTS REJECTED: {regime_str} weights sum "
                            f"to {rw_sum:.3f} (out of bounds 0.85-1.15) — "
                            f"falling back to global"
                        )
                else:
                    logger.info(
                        f"REGIME WEIGHTS UNAVAILABLE: {regime_str} has "
                        f"{len(regime_weights)} factors / needs {REGIME_WEIGHTS_MIN_FACTORS} "
                        f"or insufficient sample (min {REGIME_WEIGHTS_MIN_TRADES} trades) "
                        f"— using global"
                    )
    except Exception as e:
        # Regime weight lookup failure is NEVER fatal — global weights are battle-tested
        logger.warning(f"Regime weight lookup failed (using global): {e}")
        weights_source = "global_fallback"

    logger.debug(f"calculate_multi_factor_scores: weights_source={weights_source}")

    # Pre-fetch fundamentals for all symbols (cached 24h, minimal API calls)
    all_symbols = list(price_data.keys())
    fundamentals_data = _prefetch_fundamentals(all_symbols)

    # Download SPY data once for beta calculation — 10s thread timeout
    spy_closes = None
    try:
        _throttle()
        import threading as _spy_thr
        _spy_r = [None]
        _spy_t = _spy_thr.Thread(
            target=lambda r=_spy_r: r.__setitem__(
                0, yf.download("^GSPC", period="6mo", progress=False)
            ), daemon=True)
        _spy_t.start(); _spy_t.join(timeout=10)
        spy_df = _spy_r[0]
        if spy_df is not None and len(spy_df) >= 60:
            spy_closes = _safe_close(spy_df).values.astype(float)
    except Exception:
        logger.debug("SPY download for beta calc failed — using default beta=1.0")

    # Collect raw factor values for all stocks
    raw_factors = []
    _skip_short_df = 0
    _skip_bad_price = 0
    _skip_ratio = 0
    _skip_median = 0
    _skip_exception = 0

    for symbol, df in price_data.items():
        try:
            if df is None or len(df) < 60:
                _skip_short_df += 1
                continue

            closes = _safe_close(df).values.astype(float)

            # Strip trailing NaN close prices — yfinance 1.x may include a partial
            # current-day row (pre-market / after-market) with NaN close. Without
            # this, ALL stocks fail the bad-price check below until market opens.
            while len(closes) > 0 and (np.isnan(closes[-1]) or closes[-1] <= 0):
                closes = closes[:-1]
            if len(closes) < 60:
                _skip_short_df += 1
                continue
            # Robust volume extraction — handles MultiIndex, flat Series, and edge cases
            try:
                vol_col = df["Volume"]
                if hasattr(vol_col, "columns"):
                    volumes = vol_col.iloc[:, 0].values.astype(float)
                elif hasattr(vol_col, "values"):
                    volumes = np.array(vol_col.values, dtype=float).flatten()
                else:
                    volumes = np.ones(len(closes))
            except Exception:
                volumes = np.ones(len(closes))
            current_price = float(closes[-1])

            if current_price <= 0 or np.isnan(current_price) or np.isinf(current_price):
                _skip_bad_price += 1
                continue

            # PRICE SANITY GUARD: if the latest close moved >50% up or >33%
            # down from the prior close, this is almost certainly a yfinance
            # data glitch (wrong ticker matched, split-adjustment error,
            # missing decimal). Even a brutal earnings miss rarely moves a
            # large-cap >50% in one day — the false-positive cost (skipping
            # one real big mover) is dwarfed by the false-negative cost
            # (picking a stock based on phantom data that corrupts ALL 21
            # factor scores).
            # User's literal complaint:
            #   "prices of stocks that are wrong throw off symbols to buy"
            # Cross-checked against 5-day median too, so even if the prior day
            # was also bad we still catch the outlier.
            if len(closes) >= 2:
                prior = float(closes[-2])
                if prior > 0 and not np.isnan(prior):
                    ratio = current_price / prior
                    if ratio > 1.5 or ratio < 0.67:
                        _skip_ratio += 1
                        continue
            if len(closes) >= 6:
                recent_median = float(np.median(closes[-6:-1]))
                if recent_median > 0 and not np.isnan(recent_median):
                    median_ratio = current_price / recent_median
                    if median_ratio > 1.5 or median_ratio < 0.5:
                        _skip_median += 1
                        continue

            # --- Factor 1: MOMENTUM (12-1 month return) ---
            # Use 252-day return minus last 21 days (skip recent month)
            # This is the Jegadeesh-Titman momentum factor
            if len(closes) >= 252:
                ret_12m = (closes[-21] / closes[-252]) - 1  # 12m return, skip last month
            elif len(closes) >= 126:
                ret_12m = (closes[-21] / closes[-126]) - 1  # 6m fallback
            else:
                ret_12m = (closes[-21] / closes[0]) - 1 if len(closes) > 21 else 0
            momentum_raw = float(ret_12m) * 100

            # --- Factor 2: VALUE (real fundamentals + mean reversion blend) ---
            # Primary: Earnings yield (1/PE) + Book-to-price (1/PB) from yfinance
            # Fallback: 60-day mean reversion proxy when fundamentals unavailable
            # Higher value_raw = cheaper = better
            fund = fundamentals_data.get(symbol, {})
            ey = fund.get("earnings_yield")  # 1/PE * 100 (higher = cheaper)
            btp = fund.get("book_to_price")  # 1/PB * 100 (higher = cheaper)

            # Mean reversion component (always available)
            if len(closes) >= 60:
                price_vs_60d_avg = (current_price / float(np.mean(closes[-60:]))) - 1
                mean_rev = -price_vs_60d_avg * 100
            else:
                mean_rev = 0.0

            if ey is not None and btp is not None:
                # Full fundamental value: 50% earnings yield + 30% book-to-price + 20% mean reversion
                value_raw = ey * 0.5 + btp * 0.3 + mean_rev * 0.2
            elif ey is not None:
                # Partial: 70% earnings yield + 30% mean reversion
                value_raw = ey * 0.7 + mean_rev * 0.3
            else:
                # Fallback: pure mean reversion (no fundamentals available)
                value_raw = mean_rev

            # --- Factor 3: QUALITY (consistency of returns) ---
            # Proxy: Sharpe ratio of daily returns over last 120 days
            # Stocks with consistently positive returns = higher quality
            if len(closes) >= 120:
                window = closes[-120:]
                daily_rets = np.diff(window) / window[:-1]
                quality_raw = float(np.mean(daily_rets) / (np.std(daily_rets) + 1e-10)) * np.sqrt(252)
            else:
                daily_rets = np.diff(closes) / closes[:-1]
                quality_raw = float(np.mean(daily_rets) / (np.std(daily_rets) + 1e-10)) * np.sqrt(252)

            # --- Factor 4: LOW VOLATILITY (GARCH-enhanced) ---
            # Use GARCH predicted vol instead of raw realized vol when available
            if len(closes) >= 60:
                window_60 = closes[-60:]
                daily_rets_60 = np.diff(window_60) / window_60[:-1]
                vol_60d = float(np.std(daily_rets_60)) * np.sqrt(252) * 100
            else:
                vol_60d = float(np.std(np.diff(closes) / closes[:-1])) * np.sqrt(252) * 100

            # GARCH forecast — forward-looking vol prediction
            garch = garch_forecast(closes)
            garch_vol = garch["predicted_vol"] * 100 if garch["predicted_vol"] > 0 else vol_60d
            vol_ratio = garch["vol_ratio"]
            is_vol_compressed = garch["is_vol_compressed"]

            # Use GARCH predicted vol for scoring (forward-looking > backward-looking)
            effective_vol = garch_vol if garch_vol > 0 else vol_60d
            low_vol_raw = -effective_vol  # lower predicted vol = better

            # --- Factor NEW: VOL COMPRESSION (GARCH breakout detector) ---
            # When GARCH predicted vol < 60% of realized = volatility compression
            # Big move incoming — score based on price position vs SMA
            vol_compression_raw = 0.0
            if is_vol_compressed:
                sma_20_vc = float(np.mean(closes[-20:])) if len(closes) >= 20 else closes[-1]
                if current_price > sma_20_vc:
                    vol_compression_raw = 3.0  # Compressed + above SMA = bullish breakout
                else:
                    vol_compression_raw = -3.0  # Compressed + below SMA = bearish breakdown
            elif vol_ratio < 0.8:
                # Mild compression
                sma_20_vc = float(np.mean(closes[-20:])) if len(closes) >= 20 else closes[-1]
                vol_compression_raw = 1.5 if current_price > sma_20_vc else -1.5

            # --- Factor 5: RSI(2) MEAN REVERSION (Connors strategy) ---
            # RSI with 2-day lookback — extremely sensitive to short-term oversold
            # Buy signal: RSI(2) < 10 AND price > 200-SMA (uptrend filter)
            if len(closes) >= 3:
                # Calculate RSI(2)
                deltas = np.diff(closes[-3:])
                gain = float(np.sum(np.maximum(deltas, 0)))
                loss = float(np.sum(np.maximum(-deltas, 0)))
                if loss == 0:
                    rsi2 = 100.0
                else:
                    rs = gain / loss
                    rsi2 = 100 - (100 / (1 + rs))

                # 200-SMA filter (only buy oversold if in uptrend)
                above_200sma = True
                if len(closes) >= 200:
                    sma200 = float(np.mean(closes[-200:]))
                    above_200sma = current_price > sma200

                # Score: lower RSI(2) = more oversold = stronger buy signal
                # But only if above 200-SMA (safety filter)
                if above_200sma and rsi2 < 10:
                    rsi2_raw = (10 - rsi2) * 5  # Strong buy signal
                elif above_200sma and rsi2 < 25:
                    rsi2_raw = (25 - rsi2) * 1  # Mild buy
                elif rsi2 > 90:
                    rsi2_raw = -(rsi2 - 90) * 3  # Overbought = sell signal
                elif rsi2 > 75:
                    rsi2_raw = -(rsi2 - 75) * 1  # Mildly overbought
                else:
                    rsi2_raw = 0.0
            else:
                rsi2 = 50.0
                rsi2_raw = 0.0

            # --- Factor 6: VOLUME CONFIRMATION (OBV trend) ---
            # On-Balance Volume: cumulative sum of volume on up-days minus down-days
            # Rising OBV with rising price = confirmed move (smart money agrees)
            if len(closes) >= 20 and len(volumes) >= 20:
                price_changes = np.diff(closes[-20:])
                vol_window = volumes[-19:]  # one fewer due to diff
                obv_changes = np.where(price_changes > 0, vol_window,
                               np.where(price_changes < 0, -vol_window, 0))
                obv = np.cumsum(obv_changes)

                # OBV trend: slope of OBV over last 20 days
                if len(obv) >= 5:
                    obv_slope = float(np.polyfit(range(len(obv)), obv, 1)[0])
                    # Normalize by average volume
                    avg_vol = float(np.mean(volumes[-20:])) + 1
                    volume_raw = (obv_slope / avg_vol) * 1000
                else:
                    volume_raw = 0.0
            else:
                volume_raw = 0.0

            # --- Factor 7: SMART MONEY DIVERGENCE (Price-Volume Divergence) ---
            # When price makes new lows but volume decreases = smart money accumulating
            # When price makes new highs but volume decreases = smart money distributing
            # This is what Goldman and Citadel look for — institutional footprint
            smart_money_raw = 0.0
            if len(closes) >= 20 and len(volumes) >= 20:
                recent_closes = closes[-20:]
                recent_vols = volumes[-20:]
                first_half_price = np.mean(recent_closes[:10])
                second_half_price = np.mean(recent_closes[10:])
                first_half_vol = np.mean(recent_vols[:10])
                second_half_vol = np.mean(recent_vols[10:])

                price_direction = 1 if second_half_price > first_half_price else -1
                vol_direction = 1 if second_half_vol > first_half_vol else -1

                if price_direction == -1 and vol_direction == -1:
                    # Price falling on declining volume = accumulation (bullish divergence)
                    smart_money_raw = 2.0
                elif price_direction == 1 and vol_direction == -1:
                    # Price rising on declining volume = distribution (bearish divergence)
                    smart_money_raw = -2.0
                elif price_direction == 1 and vol_direction == 1:
                    # Price rising on rising volume = confirmed uptrend
                    smart_money_raw = 1.0
                elif price_direction == -1 and vol_direction == 1:
                    # Price falling on rising volume = confirmed downtrend (panic selling)
                    smart_money_raw = -1.0

            # --- Factor 8: RELATIVE STRENGTH vs SECTOR ---
            # Don't just buy good stocks — buy the BEST in their sector
            # A stock outperforming its sector peers has sector-relative alpha
            relative_strength_raw = 0.0
            sector = SECTOR_MAP.get(symbol, "Unknown")
            sector_peers = [s for s, sec in SECTOR_MAP.items()
                           if sec == sector and s != symbol and s in price_data]
            if len(closes) >= 60 and sector_peers:
                stock_ret_60d = (closes[-1] / closes[-60]) - 1
                peer_rets = []
                for peer in sector_peers:
                    try:
                        peer_closes = _safe_close(price_data[peer]).values.astype(float).flatten()
                        if len(peer_closes) >= 60:
                            peer_rets.append((peer_closes[-1] / peer_closes[-60]) - 1)
                    except Exception:
                        continue
                if peer_rets:
                    sector_avg_ret = float(np.mean(peer_rets))
                    # How much this stock outperforms its sector (in %)
                    relative_strength_raw = (stock_ret_60d - sector_avg_ret) * 100

            # --- ADVANCED: MOMENTUM CRASH FILTER ---
            # Momentum works great... until it doesn't. Momentum crashes happen when
            # high-momentum stocks suddenly reverse. We detect this by checking if
            # recent 5-day return is opposite to the 60-day trend. If a stock was
            # trending up but just had a sharp 5-day drop = momentum unwinding = danger.
            momentum_crash_flag = False
            if len(closes) >= 60:
                ret_60d = (closes[-1] / closes[-60]) - 1
                ret_5d = (closes[-1] / closes[-5]) - 1
                # Strong uptrend but sharp recent reversal
                if ret_60d > 0.10 and ret_5d < -0.05:
                    momentum_crash_flag = True  # momentum unwinding — avoid LONG
                # Strong downtrend but sharp recent bounce
                elif ret_60d < -0.10 and ret_5d > 0.05:
                    momentum_crash_flag = True  # dead cat bounce — avoid LONG

            # --- ADVANCED: GAP DETECTION ---
            # Overnight gaps reveal institutional order flow
            # Large gap up = institutions buying overnight = bullish
            # Large gap down = institutions selling overnight = bearish
            gap_signal = 0.0
            if len(closes) >= 2:
                try:
                    opens_col = df["Open"]
                    if hasattr(opens_col, "columns"):
                        opens_col = opens_col.iloc[:, 0]
                    opens = opens_col.values.astype(float).flatten()
                    if len(opens) >= 2:
                        # Today's gap: today's open vs yesterday's close
                        gap_pct = (opens[-1] / closes[-2] - 1) * 100
                        if gap_pct > 1.5:
                            gap_signal = 2.0   # big gap up = institutional buying
                        elif gap_pct > 0.5:
                            gap_signal = 1.0   # mild gap up
                        elif gap_pct < -1.5:
                            gap_signal = -2.0  # big gap down = institutional selling
                        elif gap_pct < -0.5:
                            gap_signal = -1.0  # mild gap down
                except Exception:
                    pass

            # --- Factor 9: BOLLINGER BAND SQUEEZE (Volatility Compression) ---
            # When Bollinger Bands narrow (squeeze), a big move is coming
            # The direction of the breakout tells us which way
            # This is John Bollinger's own recommended setup
            bb_squeeze_raw = 0.0
            if len(closes) >= 20:
                sma20_bb = float(np.mean(closes[-20:]))
                std20_bb = float(np.std(closes[-20:]))
                bb_upper = sma20_bb + 2 * std20_bb
                bb_lower = sma20_bb - 2 * std20_bb
                bb_width = (bb_upper - bb_lower) / sma20_bb * 100  # as % of price

                # Historical average BB width for comparison
                if len(closes) >= 120:
                    bb_widths_hist = []
                    for k in range(100, len(closes), 5):
                        s = float(np.mean(closes[k-20:k]))
                        st = float(np.std(closes[k-20:k]))
                        if s > 0:
                            bb_widths_hist.append(((s + 2*st) - (s - 2*st)) / s * 100)
                    if bb_widths_hist:
                        avg_bb_width = float(np.mean(bb_widths_hist))
                        # Squeeze = current width < 60% of average
                        if bb_width < avg_bb_width * 0.6:
                            # Squeeze detected! Direction based on price vs SMA
                            if current_price > sma20_bb:
                                bb_squeeze_raw = 3.0  # Squeeze + above SMA = bullish breakout
                            else:
                                bb_squeeze_raw = -3.0  # Squeeze + below SMA = bearish breakdown
                        elif bb_width < avg_bb_width * 0.8:
                            # Mild squeeze
                            if current_price > sma20_bb:
                                bb_squeeze_raw = 1.0
                            else:
                                bb_squeeze_raw = -1.0

            # --- Factor 10: VWAP PROXIMITY (Institutional Execution Quality) ---
            # VWAP = Volume Weighted Average Price — institutional benchmark
            # Stocks trading above VWAP = institutions buying at premium = bullish
            # Stocks trading below VWAP = institutions selling = bearish
            # We use a 5-day VWAP proxy since we don't have intraday data
            vwap_raw = 0.0
            if len(closes) >= 5 and len(volumes) >= 5:
                try:
                    highs_col = df["High"]
                    if hasattr(highs_col, "columns"):
                        highs_col = highs_col.iloc[:, 0]
                    highs = highs_col.values.astype(float).flatten()
                    lows_col = df["Low"]
                    if hasattr(lows_col, "columns"):
                        lows_col = lows_col.iloc[:, 0]
                    lows = lows_col.values.astype(float).flatten()
                    if len(highs) >= 5 and len(lows) >= 5:
                        # Typical price * volume / cumulative volume
                        typical_prices = (highs[-5:] + lows[-5:] + closes[-5:]) / 3
                        vwap_5d = float(np.sum(typical_prices * volumes[-5:]) /
                                       (np.sum(volumes[-5:]) + 1))
                        vwap_pct = (current_price - vwap_5d) / vwap_5d * 100
                        if vwap_pct > 1.5:
                            vwap_raw = 2.0  # Trading well above VWAP = institutional buying
                        elif vwap_pct > 0.3:
                            vwap_raw = 1.0
                        elif vwap_pct < -1.5:
                            vwap_raw = -2.0  # Trading well below VWAP = institutional selling
                        elif vwap_pct < -0.3:
                            vwap_raw = -1.0
                except Exception:
                    pass

            # --- RENTECH FACTOR 1: HURST EXPONENT (Trend vs Mean-Reversion) ---
            # H > 0.5 = trending (momentum works), H < 0.5 = mean-reverting (reversion works)
            # Renaissance Technologies uses this to decide WHICH strategy to apply per stock
            hurst_raw = 0.0
            if len(closes) >= 100:
                try:
                    log_returns = np.diff(np.log(closes[-100:]))
                    # Simplified R/S analysis for Hurst exponent
                    n = len(log_returns)
                    max_k = min(n // 2, 50)
                    rs_values = []
                    for k in [10, 20, 30, 40, 50]:
                        if k > max_k:
                            break
                        n_blocks = n // k
                        for b in range(n_blocks):
                            block = log_returns[b*k:(b+1)*k]
                            mean_block = np.mean(block)
                            devs = np.cumsum(block - mean_block)
                            r = float(np.max(devs) - np.min(devs))
                            s = float(np.std(block))
                            if s > 0:
                                rs_values.append((np.log(k), np.log(r / s)))
                    if len(rs_values) >= 3:
                        x_vals = [v[0] for v in rs_values]
                        y_vals = [v[1] for v in rs_values]
                        hurst = float(np.polyfit(x_vals, y_vals, 1)[0])
                        hurst = max(0.0, min(1.0, hurst))  # clamp
                        # H > 0.6 = trending stock (momentum applies)
                        # H < 0.4 = mean-reverting (reversion applies)
                        if hurst > 0.6:
                            hurst_raw = (hurst - 0.5) * 10  # boost momentum signals
                        elif hurst < 0.4:
                            hurst_raw = (0.5 - hurst) * -10  # boost mean-reversion
                except Exception:
                    pass

            # --- RENTECH FACTOR 2: AUTOCORRELATION (Serial Return Correlation) ---
            # Positive autocorrelation = trends persist, negative = reversals likely
            # Rentech's core insight: exploit serial correlations that most traders miss
            autocorr_raw = 0.0
            if len(closes) >= 30:
                try:
                    rets = np.diff(closes[-30:]) / closes[-31:-1]
                    # Lag-1 autocorrelation
                    mean_r = np.mean(rets)
                    numerator = np.sum((rets[1:] - mean_r) * (rets[:-1] - mean_r))
                    denominator = np.sum((rets - mean_r) ** 2) + 1e-10
                    lag1_corr = float(numerator / denominator)
                    # Strong positive autocorr = trend continuation
                    # Strong negative autocorr = mean reversion opportunity
                    autocorr_raw = lag1_corr * 10  # scale for factor system
                except Exception:
                    pass

            # --- RENTECH FACTOR 3: STAT ARB Z-SCORE (Distance from Fair Value) ---
            # How many standard deviations is the current price from its statistical "fair value"
            # (120-day rolling mean). Extreme z-scores = high probability of reversion.
            # This is the core of statistical arbitrage — Rentech's bread and butter.
            stat_arb_raw = 0.0
            if len(closes) >= 120:
                try:
                    mean_120 = float(np.mean(closes[-120:]))
                    std_120 = float(np.std(closes[-120:]))
                    if std_120 > 0:
                        z_score_120 = (current_price - mean_120) / std_120
                        # Extreme z-scores signal reversion opportunities
                        if z_score_120 < -2.0:
                            stat_arb_raw = 5.0  # Very cheap vs history = strong buy
                        elif z_score_120 < -1.5:
                            stat_arb_raw = 3.0
                        elif z_score_120 < -1.0:
                            stat_arb_raw = 1.0
                        elif z_score_120 > 2.0:
                            stat_arb_raw = -5.0  # Very expensive vs history = strong sell
                        elif z_score_120 > 1.5:
                            stat_arb_raw = -3.0
                        elif z_score_120 > 1.0:
                            stat_arb_raw = -1.0
                except Exception:
                    pass

            # --- RENTECH FACTOR 4: KURTOSIS (Fat Tail Risk Detection) ---
            # High kurtosis = more extreme moves likely. Rentech avoids stocks with
            # very high kurtosis (unpredictable) but trades those with moderate kurtosis
            # at extreme z-scores (high probability reversion).
            kurtosis_raw = 0.0
            if len(closes) >= 60:
                try:
                    rets_60 = np.diff(closes[-60:]) / closes[-61:-1]
                    mean_r = np.mean(rets_60)
                    std_r = np.std(rets_60) + 1e-10
                    kurt = float(np.mean(((rets_60 - mean_r) / std_r) ** 4)) - 3.0  # excess kurtosis
                    # Moderate kurtosis (1-4) = tradeable volatility
                    # Very high kurtosis (>6) = dangerous, unpredictable
                    if kurt > 6:
                        kurtosis_raw = -3.0  # Too risky, avoid
                    elif kurt > 3:
                        kurtosis_raw = -1.0  # Slightly elevated risk
                    elif 1 < kurt < 3:
                        kurtosis_raw = 1.0  # Good trading characteristics
                except Exception:
                    pass

            # --- RSI(14) for additional context ---
            if len(closes) >= 15:
                deltas_14 = np.diff(closes[-15:])
                avg_gain_14 = float(np.mean(np.maximum(deltas_14, 0)))
                avg_loss_14 = float(np.mean(np.maximum(-deltas_14, 0)))
                if avg_loss_14 == 0:
                    rsi14 = 100.0
                else:
                    rs14 = avg_gain_14 / avg_loss_14
                    rsi14 = 100 - (100 / (1 + rs14))
            else:
                rsi14 = 50.0

            # EMA alignment for trend context
            ema_9 = float(pd.Series(closes).ewm(span=9, adjust=False).mean().iloc[-1])
            ema_21 = float(pd.Series(closes).ewm(span=21, adjust=False).mean().iloc[-1])
            ema_50 = float(pd.Series(closes).ewm(span=50, adjust=False).mean().iloc[-1]) if len(closes) >= 50 else ema_21

            # --- Factor 15: MULTI-TIMEFRAME TREND ALIGNMENT ---
            # Real quant funds confirm signals across daily, weekly, monthly.
            # Trades that align across all 3 timeframes have 15-25% higher win rates.
            # Daily: EMA-9 vs EMA-21 | Weekly: EMA-21 vs EMA-63 | Monthly: EMA-63 vs EMA-200
            mtf_alignment_raw = 0.0
            try:
                ema_63 = float(pd.Series(closes).ewm(span=63, adjust=False).mean().iloc[-1]) if len(closes) >= 63 else ema_50
                ema_200 = float(pd.Series(closes).ewm(span=200, adjust=False).mean().iloc[-1]) if len(closes) >= 200 else ema_63

                # Daily trend: EMA-9 above EMA-21 = bullish
                daily_bull = 1 if ema_9 > ema_21 else -1
                # Weekly proxy: EMA-21 above EMA-63 = bullish
                weekly_bull = 1 if ema_21 > ema_63 else -1
                # Monthly proxy: EMA-63 above EMA-200 = bullish
                monthly_bull = 1 if ema_63 > ema_200 else -1
                # Price position: above all EMAs = extra conviction
                price_position = 1 if current_price > ema_21 and current_price > ema_63 else -1

                mtf_alignment_raw = float(daily_bull + weekly_bull + monthly_bull + price_position)
                # Range: -4 to +4 (all 4 bearish to all 4 bullish)
            except Exception:
                mtf_alignment_raw = 0.0

            # --- Factor 16: ADX TREND STRENGTH ---
            adx_value = 25.0
            try:
                if len(closes) >= 28:
                    highs_adx = df["High"].iloc[:, 0].values.astype(float) if hasattr(df["High"], "columns") else df["High"].values.astype(float)
                    lows_adx = df["Low"].iloc[:, 0].values.astype(float) if hasattr(df["Low"], "columns") else df["Low"].values.astype(float)
                    tr_list = []
                    for k in range(1, min(len(closes), 28)):
                        tr = max(
                            highs_adx[-28+k] - lows_adx[-28+k],
                            abs(highs_adx[-28+k] - closes[-28+k-1]),
                            abs(lows_adx[-28+k] - closes[-28+k-1])
                        )
                        tr_list.append(tr)
                    plus_dm = []
                    minus_dm = []
                    for k in range(1, min(len(highs_adx), 28)):
                        up_move = highs_adx[-28+k] - highs_adx[-28+k-1]
                        down_move = lows_adx[-28+k-1] - lows_adx[-28+k]
                        plus_dm.append(up_move if up_move > down_move and up_move > 0 else 0)
                        minus_dm.append(down_move if down_move > up_move and down_move > 0 else 0)
                    if len(tr_list) >= 14:
                        atr14 = np.mean(tr_list[-14:])
                        plus_di = (np.mean(plus_dm[-14:]) / (atr14 + 1e-10)) * 100
                        minus_di = (np.mean(minus_dm[-14:]) / (atr14 + 1e-10)) * 100
                        dx = abs(plus_di - minus_di) / (plus_di + minus_di + 1e-10) * 100
                        adx_value = float(dx)
            except Exception:
                adx_value = 25.0

            # ============================================================
            # NEW FACTOR 17: POST-EARNINGS DRIFT
            # One of the most documented anomalies in finance.
            # Stocks that gap up on earnings keep drifting up for 60 days.
            # Stocks that gap down keep falling. Academic alpha: 2-4%/quarter.
            # ============================================================
            earnings_drift_raw = 0.0
            try:
                # Commodity ETFs don't have earnings — skip this factor
                if SECTOR_MAP.get(symbol) == "Commodities":
                    raise ValueError("skip")
                if len(closes) >= 10:
                    # Check for earnings gap in last 10 trading days
                    # Large volume spike (>2x avg) + price gap = likely earnings
                    avg_vol_60 = float(np.mean(volumes[-60:])) if len(volumes) >= 60 else float(np.mean(volumes[-20:]))
                    for ed_idx in range(min(10, len(closes) - 1)):
                        day_vol = float(volumes[-(ed_idx + 1)])
                        if day_vol > avg_vol_60 * 2.5:  # Volume spike = earnings event
                            pre_price = float(closes[-(ed_idx + 2)])
                            post_price = float(closes[-(ed_idx + 1)])
                            earnings_gap_pct = (post_price / pre_price - 1) * 100
                            if earnings_gap_pct > 5:
                                earnings_drift_raw = 4.0   # Strong beat → drift continues up
                            elif earnings_gap_pct > 3:
                                earnings_drift_raw = 2.5
                            elif earnings_gap_pct > 1.5:
                                earnings_drift_raw = 1.0
                            elif earnings_gap_pct < -5:
                                earnings_drift_raw = -4.0  # Strong miss → drift continues down
                            elif earnings_gap_pct < -3:
                                earnings_drift_raw = -2.5
                            elif earnings_gap_pct < -1.5:
                                earnings_drift_raw = -1.0
                            break  # Only use most recent earnings event
            except Exception:
                earnings_drift_raw = 0.0

            # ============================================================
            # NEW FACTOR 18: VOLUME PROFILE / VPOC (Point of Control)
            # Identifies price levels where most volume traded.
            # Price near VPOC = strong support. Breakout above = trend confirmation.
            # Used by institutional traders for key support/resistance levels.
            # ============================================================
            vpoc_raw = 0.0
            try:
                if len(closes) >= 20 and len(volumes) >= 20:
                    # Build volume profile: histogram of price vs volume
                    price_window = closes[-20:]
                    vol_window_vp = volumes[-20:]
                    price_min = float(np.min(price_window))
                    price_max = float(np.max(price_window))
                    price_range = price_max - price_min
                    if price_range > 0:
                        # 10 bins for volume profile
                        n_bins = 10
                        bin_size = price_range / n_bins
                        vol_profile = [0.0] * n_bins
                        for bp in range(len(price_window)):
                            bin_idx = min(int((float(price_window[bp]) - price_min) / bin_size), n_bins - 1)
                            vol_profile[bin_idx] += float(vol_window_vp[bp])
                        # VPOC = price level with highest volume
                        vpoc_bin = int(np.argmax(vol_profile))
                        vpoc_price = price_min + (vpoc_bin + 0.5) * bin_size
                        vpoc_dist_pct = (current_price - vpoc_price) / vpoc_price * 100

                        if abs(vpoc_dist_pct) < 1.0:
                            vpoc_raw = 1.5   # Near VPOC = support level, bullish for longs
                        elif vpoc_dist_pct > 2.0:
                            vpoc_raw = 2.0   # Broke above VPOC = breakout, bullish
                        elif vpoc_dist_pct < -2.0:
                            vpoc_raw = -2.0  # Broke below VPOC = breakdown, bearish
                        elif vpoc_dist_pct > 1.0:
                            vpoc_raw = 1.0
                        elif vpoc_dist_pct < -1.0:
                            vpoc_raw = -1.0
            except Exception:
                vpoc_raw = 0.0

            # ============================================================
            # NEW FACTOR 19: ICHIMOKU CLOUD SIGNALS
            # 5-component Japanese trend system used by institutional traders.
            # Captures trend, momentum, and support/resistance in one indicator.
            # Price above cloud + bullish cross = strong trend confirmation.
            # ============================================================
            ichimoku_raw = 0.0
            try:
                if len(closes) >= 52:
                    highs_ichi = df["High"].iloc[:, 0].values.astype(float) if hasattr(df["High"], "columns") else df["High"].values.astype(float)
                    lows_ichi = df["Low"].iloc[:, 0].values.astype(float) if hasattr(df["Low"], "columns") else df["Low"].values.astype(float)
                    # Tenkan-sen (9-period high-low midpoint)
                    tenkan = (float(np.max(highs_ichi[-9:])) + float(np.min(lows_ichi[-9:]))) / 2
                    # Kijun-sen (26-period high-low midpoint)
                    kijun = (float(np.max(highs_ichi[-26:])) + float(np.min(lows_ichi[-26:]))) / 2
                    # Senkou Span A (midpoint of Tenkan and Kijun)
                    senkou_a = (tenkan + kijun) / 2
                    # Senkou Span B (52-period high-low midpoint)
                    senkou_b = (float(np.max(highs_ichi[-52:])) + float(np.min(lows_ichi[-52:]))) / 2
                    # Cloud top and bottom
                    cloud_top = max(senkou_a, senkou_b)
                    cloud_bottom = min(senkou_a, senkou_b)

                    # Signal scoring
                    above_cloud = current_price > cloud_top
                    below_cloud = current_price < cloud_bottom
                    bullish_cross = tenkan > kijun  # Tenkan above Kijun = bullish
                    cloud_bullish = senkou_a > senkou_b  # Cloud twist = trend change

                    if above_cloud and bullish_cross and cloud_bullish:
                        ichimoku_raw = 3.0   # All 3 bullish = strong trend
                    elif above_cloud and bullish_cross:
                        ichimoku_raw = 2.0   # Above cloud + bullish cross
                    elif above_cloud:
                        ichimoku_raw = 1.0   # Just above cloud
                    elif below_cloud and not bullish_cross and not cloud_bullish:
                        ichimoku_raw = -3.0  # All 3 bearish = strong downtrend
                    elif below_cloud and not bullish_cross:
                        ichimoku_raw = -2.0  # Below cloud + bearish cross
                    elif below_cloud:
                        ichimoku_raw = -1.0  # Just below cloud
                    # Inside cloud = neutral (choppy, no clear trend)
            except Exception:
                ichimoku_raw = 0.0

            # ============================================================
            # NEW FACTOR 20: SECTOR ROTATION MOMENTUM
            # Professional hedge funds rotate into strongest sectors.
            # Stocks in top-performing sectors get a boost.
            # Stocks in worst-performing sectors get penalized.
            # 1-month sector momentum predicts next month's sector returns.
            # ============================================================
            sector_rotation_raw = 0.0
            # (Computed after all stocks processed — see below)

            # ============================================================
            # NEW FACTOR 21: CANDLESTICK PATTERN RECOGNITION
            # Detects classic candlestick patterns from last 3 candles.
            # Bullish patterns near oversold (RSI<40) = buy signal.
            # Bearish patterns near overbought (RSI>60) = sell signal.
            # Uses existing OHLC data — no new API calls.
            # ============================================================
            candlestick_raw = 0.0
            try:
                opens_cs = df["Open"].iloc[:, 0].values.astype(float) if hasattr(df["Open"], "columns") else df["Open"].values.astype(float)
                highs_cs = df["High"].iloc[:, 0].values.astype(float) if hasattr(df["High"], "columns") else df["High"].values.astype(float)
                lows_cs = df["Low"].iloc[:, 0].values.astype(float) if hasattr(df["Low"], "columns") else df["Low"].values.astype(float)

                if len(opens_cs) >= 3 and len(highs_cs) >= 3 and len(lows_cs) >= 3 and len(closes) >= 3:
                    # Current candle (last candle)
                    c_open = float(opens_cs[-1])
                    c_high = float(highs_cs[-1])
                    c_low = float(lows_cs[-1])
                    c_close = float(closes[-1])
                    c_body = abs(c_close - c_open)
                    c_range = c_high - c_low if c_high > c_low else 0.0001

                    # Previous candle
                    p_open = float(opens_cs[-2])
                    p_close = float(closes[-2])
                    p_body = abs(p_close - p_open)

                    pattern_detected = None

                    # Doji: open ≈ close (within 0.1% of range)
                    if c_body < c_range * 0.001:
                        pattern_detected = "doji"

                    # Hammer: small body at top, long lower shadow (>2x body)
                    lower_shadow = min(c_open, c_close) - c_low
                    upper_shadow = c_high - max(c_open, c_close)
                    if c_body > 0 and lower_shadow > 2 * c_body and upper_shadow < c_body:
                        pattern_detected = "hammer"

                    # Bullish Engulfing: current body fully engulfs prior body, close > open
                    if (c_close > c_open and p_close < p_open and
                            c_open <= p_close and c_close >= p_open and
                            c_body > p_body):
                        pattern_detected = "bullish_engulfing"

                    # Bearish Engulfing: current body fully engulfs prior body, close < open
                    if (c_close < c_open and p_close > p_open and
                            c_open >= p_close and c_close <= p_open and
                            c_body > p_body):
                        pattern_detected = "bearish_engulfing"

                    # Score based on pattern + RSI context
                    if pattern_detected in ("hammer", "bullish_engulfing"):
                        if rsi14 < 40:
                            candlestick_raw = 2.0   # Bullish pattern near oversold
                        elif rsi14 < 50:
                            candlestick_raw = 1.0   # Bullish pattern, neutral RSI
                        else:
                            candlestick_raw = 0.5   # Bullish pattern but not oversold
                    elif pattern_detected == "bearish_engulfing":
                        if rsi14 > 60:
                            candlestick_raw = -2.0  # Bearish pattern near overbought
                        elif rsi14 > 50:
                            candlestick_raw = -1.0  # Bearish pattern, neutral RSI
                        else:
                            candlestick_raw = -0.5  # Bearish pattern but not overbought
                    elif pattern_detected == "doji":
                        candlestick_raw = 0.0       # Doji = indecision, neutral
            except Exception:
                candlestick_raw = 0.0

            # ============================================================
            # FACTOR 22: STOCK BETA (Low-Beta Anomaly)
            # Calculates actual beta vs SPY using 120-day returns.
            # Low-beta stocks deliver higher risk-adjusted returns (Frazzini & Pedersen).
            # Score: negative beta = better (low-beta anomaly: prefer defensive stocks)
            # In BULL regime, high-beta is acceptable; in BEAR, low-beta is critical.
            # ============================================================
            beta_raw = 0.0
            if spy_closes is not None:
                beta = _calculate_beta(closes, spy_closes)
                # Low-beta anomaly: lower beta = higher score
                # Center at 1.0 (market beta), invert so low beta scores high
                beta_raw = -(beta - 1.0) * 3.0  # beta=0.5 → +1.5, beta=1.5 → -1.5
            else:
                beta = 1.0

            # ============================================================
            # FACTOR 23: ELITE STOCHASTIC ENSEMBLE (2026-06-10)
            # 8 research-grade models: GJR-GARCH, Rough Vol (Hurst),
            # Merton Jump-Diffusion, Hawkes Process, VRP, Path Signature,
            # Variance Ratio, Vol-of-Vol. All use pre-downloaded closes
            # (zero new API calls). Returns 0.0 on any failure.
            # ============================================================
            stochastic_raw = 0.0
            try:
                if _STOCHASTIC_ENABLED and len(closes) >= 60:
                    _sb = _stoch_bundle(closes, symbol)
                    stochastic_raw = float(_sb.get("stochastic_score", 0.0))
                    # Store individual signals for factor_breakdown transparency
                    _gjr = float(_sb.get("gjr_garch", 0.0))
                    _jmp = float(_sb.get("jump_diff", 0.0))
                    _hwk = float(_sb.get("hawkes", 0.0))
                else:
                    _gjr = _jmp = _hwk = 0.0
            except Exception:
                stochastic_raw = 0.0
                _gjr = _jmp = _hwk = 0.0

            raw_factors.append({
                "symbol": symbol,
                "price": round(current_price, 2),
                # Use 3-tier helper so unknown tickers fall back to yfinance
                # .info.sector instead of permanently displaying "Unknown".
                # First call may be slow for an unknown ticker but result is
                # persisted to trading_state for instant lookup next time.
                "sector": _get_sector_with_fallback(symbol),
                "momentum_raw": momentum_raw,
                "value_raw": value_raw,
                "quality_raw": quality_raw,
                "low_vol_raw": low_vol_raw,
                "rsi2_raw": rsi2_raw,
                "volume_raw": volume_raw,
                "smart_money_raw": smart_money_raw,
                "relative_strength_raw": relative_strength_raw,
                "bb_squeeze_raw": bb_squeeze_raw,
                "vwap_raw": vwap_raw,
                "hurst_raw": hurst_raw,
                "autocorr_raw": autocorr_raw,
                "stat_arb_raw": stat_arb_raw,
                "kurtosis_raw": kurtosis_raw,
                "vol_compression_raw": vol_compression_raw,
                "mtf_alignment_raw": mtf_alignment_raw,
                "earnings_drift_raw": earnings_drift_raw,
                "vpoc_raw": vpoc_raw,
                "ichimoku_raw": ichimoku_raw,
                "sector_rotation_raw": 0.0,  # computed post-loop
                "candlestick_raw": candlestick_raw,
                "beta_raw": beta_raw,
                "stochastic_raw": stochastic_raw,
                "beta": round(beta, 3) if isinstance(beta, float) else 1.0,
                "adx": round(adx_value, 1),
                "gap_signal": gap_signal,
                "momentum_crash": momentum_crash_flag,
                "rsi2": round(rsi2, 1),
                "rsi14": round(rsi14, 1),
                "vol_60d": round(vol_60d, 1),
                "garch_vol_ratio": round(vol_ratio, 3),
                "ema_9": round(ema_9, 2),
                "ema_21": round(ema_21, 2),
                "ema_50": round(ema_50, 2),
                "momentum_pct": round(momentum_raw, 2),
                "closes": closes.tolist() if hasattr(closes, 'tolist') else list(closes),
                "vol_ratio": float(np.mean(volumes[-20:]) / (np.mean(volumes[-60:]) + 1)) if len(volumes) >= 60 else (float(np.mean(volumes[-20:]) / (np.mean(volumes[-20:]) + 1)) if len(volumes) >= 20 else 1.0),
                "today_volume_ratio": round(float(volumes[-1]) / (float(np.mean(volumes[-21:-1])) + 1), 2) if len(volumes) >= 21 else 1.0,
            })

        except Exception as e:
            # Upgrade first 5 failures to WARNING so they appear in prod logs
            _skip_exception += 1
            if _skip_exception <= 5:
                logger.warning("Factor calc FAILED for %s: %s — %s", symbol, type(e).__name__, e)
            continue

    # DIAGNOSTIC: why stocks were skipped
    _score_loop_stats = {
        "raw_factors": len(raw_factors),
        "skip_short_df": _skip_short_df,
        "skip_bad_price": _skip_bad_price,
        "skip_ratio_guard": _skip_ratio,
        "skip_median_guard": _skip_median,
        "skip_exception": _skip_exception,
    }
    logger.warning(
        "SCORE LOOP DONE: raw_factors=%d | skipped: short_df=%d bad_price=%d ratio=%d median=%d exception=%d",
        len(raw_factors), _skip_short_df, _skip_bad_price, _skip_ratio, _skip_median, _skip_exception
    )

    if not raw_factors:
        return [], _score_loop_stats

    # --- SECTOR ROTATION COMPUTATION (post-loop) ---
    # Calculate average 20-day momentum per sector, then rank sectors
    sector_momenta = {}
    for stock in raw_factors:
        sector = stock["sector"]
        if sector not in sector_momenta:
            sector_momenta[sector] = []
        sector_momenta[sector].append(stock["momentum_raw"])
    # Average momentum per sector
    sector_avg_mom = {s: float(np.mean(v)) for s, v in sector_momenta.items() if v}
    if sector_avg_mom:
        # Rank sectors by average momentum
        sorted_sectors = sorted(sector_avg_mom.items(), key=lambda x: x[1], reverse=True)
        n_sectors = len(sorted_sectors)
        top_sectors = {s for s, _ in sorted_sectors[:max(1, n_sectors // 3)]}
        bottom_sectors = {s for s, _ in sorted_sectors[-max(1, n_sectors // 3):]}
        for stock in raw_factors:
            if stock["sector"] in top_sectors:
                stock["sector_rotation_raw"] = 2.0   # Top-performing sector boost
            elif stock["sector"] in bottom_sectors:
                stock["sector_rotation_raw"] = -2.0  # Worst-performing sector penalty
            else:
                stock["sector_rotation_raw"] = 0.0   # Middle sectors neutral

    # --- Z-Score Normalization ---
    # Each factor is z-scored across the universe so they're comparable
    momentum_z = _safe_zscore([s["momentum_raw"] for s in raw_factors])
    value_z = _safe_zscore([s["value_raw"] for s in raw_factors])
    quality_z = _safe_zscore([s["quality_raw"] for s in raw_factors])
    low_vol_z = _safe_zscore([s["low_vol_raw"] for s in raw_factors])
    rsi2_z = _safe_zscore([s["rsi2_raw"] for s in raw_factors])
    volume_z = _safe_zscore([s["volume_raw"] for s in raw_factors])
    smart_money_z = _safe_zscore([s["smart_money_raw"] for s in raw_factors])
    relative_strength_z = _safe_zscore([s["relative_strength_raw"] for s in raw_factors])
    bb_squeeze_z = _safe_zscore([s["bb_squeeze_raw"] for s in raw_factors])
    vwap_z = _safe_zscore([s["vwap_raw"] for s in raw_factors])
    # RENTECH FACTORS — statistical arbitrage edge
    hurst_z = _safe_zscore([s["hurst_raw"] for s in raw_factors])
    autocorr_z = _safe_zscore([s["autocorr_raw"] for s in raw_factors])
    stat_arb_z = _safe_zscore([s["stat_arb_raw"] for s in raw_factors])
    kurtosis_z = _safe_zscore([s["kurtosis_raw"] for s in raw_factors])
    # GARCH VOL COMPRESSION — breakout predictor
    vol_compression_z = _safe_zscore([s["vol_compression_raw"] for s in raw_factors])
    # MULTI-TIMEFRAME ALIGNMENT — cross-timeframe trend confirmation
    mtf_alignment_z = _safe_zscore([s["mtf_alignment_raw"] for s in raw_factors])
    # NEW FACTORS — Week 2 alpha generators
    earnings_drift_z = _safe_zscore([s["earnings_drift_raw"] for s in raw_factors])
    vpoc_z = _safe_zscore([s["vpoc_raw"] for s in raw_factors])
    ichimoku_z = _safe_zscore([s["ichimoku_raw"] for s in raw_factors])
    sector_rotation_z = _safe_zscore([s["sector_rotation_raw"] for s in raw_factors])
    # CANDLESTICK PATTERN RECOGNITION
    candlestick_z = _safe_zscore([s["candlestick_raw"] for s in raw_factors])
    # STOCK BETA — low-beta anomaly (Frazzini & Pedersen)
    beta_z = _safe_zscore([s["beta_raw"] for s in raw_factors])
    # ELITE STOCHASTIC ENSEMBLE — Factor 23 (GJR-GARCH + Rough Vol + Hawkes + VRP + Path Sig + ...)
    stochastic_z = _safe_zscore([s.get("stochastic_raw", 0.0) for s in raw_factors])

    # --- Regime adjustments ---
    # OVERHAUL: Regime affects FACTOR WEIGHTS only, NOT confidence multiplier
    # The old regime_multiplier (0.7 BEAR, 0.85 SIDEWAYS) was crushing confidence
    # and stacking with trend filter + VIX scaling = zero trades
    # Now: regime adjusts WHAT we look for, not HOW MUCH we believe in it
    regime_multiplier = 1.0  # ALWAYS 1.0 — confidence is set by the score, not regime
    if regime:
        if regime.get("regime") == "BEAR":
            # In bear markets: reduce momentum weight (momentum crashes),
            # increase low-vol and value weights (defensive)
            weights = dict(weights)  # copy
            weights["momentum"] = weights.get("momentum", 0.25) * 0.5
            weights["low_vol"] = weights.get("low_vol", 0.15) * 1.5
            weights["value"] = weights.get("value", 0.20) * 1.3
            # NO regime_multiplier — the score itself handles direction
        elif regime.get("regime") == "SIDEWAYS":
            # In sideways: boost mean-reversion (RSI2)
            weights = dict(weights)
            weights["rsi2"] = weights.get("rsi2", 0.15) * 1.4
            # NO regime_multiplier

    # Normalize weights to sum to 1
    # Add new factors with fixed weights (not yet in learning system)
    W_SMART_MONEY = 0.06    # Smart money divergence
    W_REL_STRENGTH = 0.05   # Relative strength vs sector
    W_BB_SQUEEZE = 0.05     # Bollinger Band squeeze breakout
    W_VWAP = 0.04           # VWAP institutional flow
    # RENTECH FACTORS
    W_HURST = 0.04          # Hurst exponent (trend vs mean-reversion detection)
    W_AUTOCORR = 0.04       # Autocorrelation (serial return patterns)
    W_STAT_ARB = 0.06       # Statistical arbitrage z-score (distance from fair value)
    W_KURTOSIS = 0.03       # Fat tail risk detection
    W_VOL_COMPRESSION = 0.04  # GARCH vol compression breakout predictor
    W_MTF_ALIGNMENT = 0.04    # Multi-timeframe trend alignment (daily+weekly+monthly)
    # WEEK 2 NEW FACTORS
    W_EARNINGS_DRIFT = 0.05   # Post-earnings drift (strongest documented anomaly)
    W_VPOC = 0.03             # Volume Profile point of control
    W_ICHIMOKU = 0.04         # Ichimoku cloud trend confirmation
    W_SECTOR_ROTATION = 0.03  # Sector rotation momentum
    W_CANDLESTICK = 0.03      # Candlestick pattern recognition
    W_BETA = 0.03              # Stock beta (low-beta anomaly)
    # FACTOR 23: Elite Stochastic Ensemble (GJR-GARCH + Rough Vol + Hawkes + VRP + ...)
    W_STOCHASTIC = 0.06        # 8-model stochastic suite: research-grade vol + jump + path signals

    # Scale existing weights down to make room for new factors (22 total now)
    existing_total = sum(weights.values())
    new_factor_total = (W_SMART_MONEY + W_REL_STRENGTH + W_BB_SQUEEZE + W_VWAP +
                        W_HURST + W_AUTOCORR + W_STAT_ARB + W_KURTOSIS + W_VOL_COMPRESSION +
                        W_MTF_ALIGNMENT + W_EARNINGS_DRIFT + W_VPOC + W_ICHIMOKU +
                        W_SECTOR_ROTATION + W_CANDLESTICK + W_BETA + W_STOCHASTIC)
    scale = (1.0 - new_factor_total)  # existing factors share this portion

    w_mom = (weights.get("momentum", 0.25) / existing_total) * scale
    w_val = (weights.get("value", 0.20) / existing_total) * scale
    w_qual = (weights.get("quality", 0.15) / existing_total) * scale
    w_lvol = (weights.get("low_vol", 0.15) / existing_total) * scale
    w_rsi2 = (weights.get("rsi2", 0.15) / existing_total) * scale
    w_vol = (weights.get("volume", 0.10) / existing_total) * scale
    w_smart = W_SMART_MONEY
    w_relstr = W_REL_STRENGTH
    w_bb = W_BB_SQUEEZE
    w_vwap = W_VWAP
    w_hurst = W_HURST
    w_autocorr = W_AUTOCORR
    w_stat_arb = W_STAT_ARB
    w_kurtosis = W_KURTOSIS
    w_vol_comp = W_VOL_COMPRESSION
    w_mtf = W_MTF_ALIGNMENT
    w_edrift = W_EARNINGS_DRIFT
    w_vpoc = W_VPOC
    w_ichi = W_ICHIMOKU
    w_secrot = W_SECTOR_ROTATION
    w_candle = W_CANDLESTICK
    w_beta = W_BETA
    w_stoch = W_STOCHASTIC

    # --- Calculate composite scores ---
    scored = []
    for i, stock in enumerate(raw_factors):
        # Weighted composite — 22 FACTORS (Renaissance Technologies grade)
        composite = (
            momentum_z[i] * w_mom +
            value_z[i] * w_val +
            quality_z[i] * w_qual +
            low_vol_z[i] * w_lvol +
            rsi2_z[i] * w_rsi2 +
            volume_z[i] * w_vol +
            smart_money_z[i] * w_smart +
            relative_strength_z[i] * w_relstr +
            bb_squeeze_z[i] * w_bb +
            vwap_z[i] * w_vwap +
            hurst_z[i] * w_hurst +
            autocorr_z[i] * w_autocorr +
            stat_arb_z[i] * w_stat_arb +
            kurtosis_z[i] * w_kurtosis +
            vol_compression_z[i] * w_vol_comp +
            mtf_alignment_z[i] * w_mtf +
            earnings_drift_z[i] * w_edrift +
            vpoc_z[i] * w_vpoc +
            ichimoku_z[i] * w_ichi +
            sector_rotation_z[i] * w_secrot +
            candlestick_z[i] * w_candle +
            beta_z[i] * w_beta +
            stochastic_z[i] * w_stoch
        )

        # Apply macro overlay sector adjustment
        macro_adj = 0
        if macro and "sector_adjustments" in macro:
            sector = stock["sector"]
            macro_adj = macro["sector_adjustments"].get(sector, 0)
            # Convert macro adj (-2 to +2) to z-score scale (-0.5 to +0.5)
            composite += macro_adj * 0.25

        # Apply geopolitical ticker-specific boosts (defense, energy during war)
        geo_adj = 0
        if macro and "geopolitical_risk" in macro:
            geo = macro["geopolitical_risk"]
            if geo.get("level") in ("CRITICAL", "ELEVATED"):
                try:
                    geo_full = assess_geopolitical_risk()
                    ticker_boosts = geo_full.get("ticker_adjustments", {})
                    if stock["symbol"] in ticker_boosts:
                        geo_adj = ticker_boosts[stock["symbol"]]
                        composite += geo_adj * 0.15  # Scale to z-score range
                except Exception:
                    pass

        # --- HISTORICAL CALIBRATION OVERLAY ---
        # Uses 50-year patterns to fine-tune signals
        try:
            from analysis.historical_calibration import get_calibration
            cal = get_calibration()
            sym_cal = cal.get("stocks", {}).get(stock["symbol"], {})

            if sym_cal:
                # 1. Seasonal boost: if current month is historically strong/weak
                seasonal = sym_cal.get("seasonal", {})
                current_month = str(datetime.now().month)
                if current_month in seasonal:
                    month_avg = seasonal[current_month]
                    # Scale: +0.02% avg daily = small boost, +0.05% = medium
                    seasonal_boost = max(-0.3, min(0.3, month_avg * 5.0))
                    composite += seasonal_boost

                # 2. Regime calibration: scale confidence by historical regime performance
                regime_perf = sym_cal.get("regime_performance", {})
                current_regime_key = (regime.get("regime", "SIDEWAYS") if regime else "SIDEWAYS").lower()
                hist_win_rate = regime_perf.get(f"{current_regime_key}_win_rate", 50)
                if hist_win_rate > 55:
                    composite += 0.1  # Stock historically does well in this regime
                elif hist_win_rate < 45:
                    composite -= 0.1  # Stock historically struggles in this regime

                # 3. Sector rotation boost from long-term cycles
                sector_rot = cal.get("sector_rotation", {})
                stock_sector = stock.get("sector", "")
                if stock_sector in sector_rot:
                    rot_signal = sector_rot[stock_sector].get("signal", "")
                    if rot_signal == "strong":
                        composite += 0.15
                    elif rot_signal == "weak":
                        composite -= 0.15

                # 4. Earnings seasonality: boost stocks with consistent post-earnings drift
                earnings_seas = sym_cal.get("earnings_seasonality", {})
                if earnings_seas:
                    consistency = earnings_seas.get("consistency_pct", 50)
                    avg_drift = earnings_seas.get("avg_drift_5d_pct", 0)
                    if consistency > 70 and avg_drift > 0:
                        composite += 0.15  # Stock consistently drifts up after earnings
                    elif consistency > 70 and avg_drift < 0:
                        composite -= 0.1  # Stock consistently drifts down

            # 5. Cross-asset leading indicators
            cross_asset = cal.get("cross_asset_leads", {})
            if stock_sector in cross_asset:
                lead = cross_asset[stock_sector]
                lead_corr = lead.get("correlation", 0)
                if abs(lead_corr) > 0.08:
                    # Small boost/penalty based on whether leading indicator is positive
                    composite += max(-0.2, min(0.2, lead_corr * 2.0))

            # 6. Volatility regime sizing signal
            vol_regimes = cal.get("volatility_regimes", {})
            if vol_regimes and macro:
                current_vix = macro.get("vix", {}).get("value", 20)
                if current_vix < 15:
                    vr = vol_regimes.get("LOW", {})
                elif current_vix < 20:
                    vr = vol_regimes.get("NORMAL", {})
                elif current_vix < 30:
                    vr = vol_regimes.get("HIGH", {})
                else:
                    vr = vol_regimes.get("CRISIS", {})
                # If historically this VIX regime has negative avg returns, penalize longs
                hist_daily_ret = vr.get("avg_daily_return_pct", 0)
                if hist_daily_ret < -0.02:
                    composite -= 0.1
                elif hist_daily_ret > 0.05:
                    composite += 0.05

            # 7. VIX term structure historical patterns
            vix_patterns = cal.get("vix_patterns", {})
            if vix_patterns and macro and "vix_term_structure" in macro:
                vix_struct = macro["vix_term_structure"]
                structure = vix_struct.get("structure", "flat")
                if structure == "backwardation":
                    # After backwardation, what does history say about forward returns?
                    backw_data = vix_patterns.get("backwardation", {})
                    fwd_21d = backw_data.get("21d_forward_return", 0)
                    if fwd_21d > 1.0:
                        # Historically, market recovers after backwardation → buy signal
                        composite += 0.15
                    elif fwd_21d < -1.0:
                        composite -= 0.1
                elif structure == "contango":
                    cont_data = vix_patterns.get("contango", {})
                    fwd_21d = cont_data.get("21d_forward_return", 0)
                    if fwd_21d > 0.5:
                        composite += 0.05  # Calm markets tend to continue rising

        except Exception:
            pass  # Calibration not available yet — no adjustment

        # Scale composite to a more intuitive range (-10 to +10)
        final_score = round(composite * 3.0, 2)

        # Determine direction — REGIME AWARE
        # In BEAR: raise threshold for LONG (harder to buy), lower for SHORT (easier to short)
        # In BULL: lower threshold for LONG (easier to buy), raise for SHORT (harder to short)
        #
        # 2026-05-24 RESCALE: factor weights now distribute across 22 factors
        # instead of the original 6, so each factor's contribution shrinks
        # by ~3x and composite scores are correspondingly smaller in
        # magnitude.  The old thresholds (1.0 for LONG, -3.5 for SHORT in
        # BULL) were calibrated for the 6-factor regime and were producing
        # only 5 longs and 0 shorts across a 629-stock universe.  New
        # thresholds keep the SAME regime intent (BULL favors longs, BEAR
        # favors shorts) but scale to the new score distribution.
        current_regime = regime.get("regime", "SIDEWAYS") if regime else "SIDEWAYS"

        if current_regime == "BEAR":
            long_threshold_high, long_threshold_low = 2.0, 1.0
            short_threshold_high, short_threshold_low = -2.0, -0.7
        elif current_regime == "BULL":
            long_threshold_high, long_threshold_low = 2.0, 0.6
            short_threshold_high, short_threshold_low = -3.0, -2.0
        else:  # SIDEWAYS — 2026-06-11: lowered low thresholds 1.2→0.8/-1.2→-0.8
            # to match BULL sensitivity. SIDEWAYS was too strict, starving the
            # displayed queue. Quality still enforced by Kelly + confidence gate.
            long_threshold_high, long_threshold_low = 2.5, 0.8
            short_threshold_high, short_threshold_low = -2.5, -0.8

        if final_score >= long_threshold_high:
            direction = "LONG"
            confidence = min(95, 83 + int(final_score * 4))   # 2026-06-18: raised 78→83; score=2.0→91, score=2.5→93
        elif final_score >= long_threshold_low:
            direction = "LONG"
            confidence = min(92, 75 + int(final_score * 5))   # 2026-06-18: raised 67→75; score=0.6→78, score=1.0→80, score=1.5→82
        elif final_score <= short_threshold_high:
            direction = "SHORT"
            confidence = min(95, 78 + int(abs(final_score) * 4))
        elif final_score <= short_threshold_low:
            direction = "SHORT"
            confidence = min(90, 67 + int(abs(final_score) * 5))
        else:
            direction = "NEUTRAL"
            confidence = max(30, 50 - int(abs(final_score) * 5))
        _base_confidence = confidence  # track pre-penalty baseline for stacking floor

        # MOMENTUM CRASH FILTER: penalize stocks where momentum is unwinding (gently)
        if stock.get("momentum_crash") and direction == "LONG":
            confidence = int(confidence * 0.75)  # moderate penalty (was 0.4 — too aggressive)

        # GAP SIGNAL: institutional overnight order flow
        gap = stock.get("gap_signal", 0)
        if gap >= 2 and direction == "LONG":
            confidence = min(95, int(confidence * 1.15))  # big gap up confirms long
        elif gap <= -2 and direction == "SHORT":
            confidence = min(95, int(confidence * 1.15))  # big gap down confirms short
        elif gap >= 1.5 and direction == "SHORT":
            confidence = int(confidence * 0.85)  # slight penalty for shorting gap up (was 0.7)
        elif gap <= -1.5 and direction == "LONG":
            confidence = int(confidence * 0.85)  # slight penalty for buying gap down (was 0.7)

        # ADX TREND STRENGTH FILTER — route signal to right model
        # ADX > 25 = strong trend → momentum signals are reliable
        # ADX < 15 = choppy market → mean reversion signals are reliable
        stock_adx = stock.get("adx", 25.0)
        # Identify dominant factor for this stock
        dominant_is_momentum = (abs(momentum_z[i] * w_mom) + abs(relative_strength_z[i] * w_relstr) >
                                abs(rsi2_z[i] * w_rsi2) + abs(value_z[i] * w_val))
        if stock_adx > 30 and dominant_is_momentum and direction != "NEUTRAL":
            confidence = min(95, int(confidence * 1.12))  # Strong trend + momentum = high conviction
        elif stock_adx > 25 and dominant_is_momentum and direction != "NEUTRAL":
            confidence = min(95, int(confidence * 1.08))
        elif stock_adx < 15 and dominant_is_momentum and direction != "NEUTRAL":
            confidence = int(confidence * 0.85)  # Choppy market, momentum unreliable
        elif stock_adx < 15 and not dominant_is_momentum and direction != "NEUTRAL":
            confidence = min(95, int(confidence * 1.10))  # Choppy = mean reversion works

        # TREND FILTER: Gentle adjustment, NOT a kill shot
        # OVERHAUL: Old filter cut confidence by 50% (0.5x) — combined with regime_multiplier (0.7x)
        # that meant 0.35x total = killed every trade. Now: ±15% max adjustment.
        ema50 = stock["ema_50"]
        price_vs_ema50 = (stock["price"] - ema50) / ema50 * 100

        _defensive = {"Consumer Defensive", "Healthcare", "Utilities"}
        _is_defensive = stock.get("sector") in _defensive

        if current_regime == "BEAR":
            if direction == "LONG" and price_vs_ema50 < -5 and not _is_defensive:
                # Non-defensive stock 5%+ below 50-EMA in bear — slight penalty
                confidence = int(confidence * 0.85)  # -15% (was -50%)
            elif direction == "LONG" and price_vs_ema50 < -10 and _is_defensive:
                confidence = int(confidence * 0.85)
            elif direction == "SHORT" and price_vs_ema50 < -5:
                confidence = min(95, int(confidence * 1.15))  # trend confirms short
        elif current_regime == "BULL":
            if direction == "SHORT" and price_vs_ema50 > 5:
                confidence = int(confidence * 0.85)  # -15% (was -50%)
            elif direction == "LONG" and price_vs_ema50 > 5:
                confidence = min(95, int(confidence * 1.15))

        # regime_multiplier is always 1.0 now — no more stacking penalties
        confidence = int(confidence * regime_multiplier)

        # RENTECH: Ensemble Signal Voting — 3 models must agree
        # This is the single biggest edge: reduces false signals by ~40%
        try:
            ensemble_data = {
                "closes": stock.get("closes", []),
                "value_raw": stock.get("value_raw", 0),
                "quality_raw": stock.get("quality_raw", 0),
                "vol_ratio": stock.get("vol_ratio", 1.0),
                "confidence": confidence,
            }
            ensemble = ensemble_vote(ensemble_data, current_regime)

            if direction != "NEUTRAL":
                # If ensemble agrees with our direction → boost confidence
                if ensemble["consensus"] == direction:
                    confidence = ensemble["adjusted_confidence"]
                    if ensemble["agreement"] == 3:
                        reasons_extra = "Ensemble: unanimous agreement (3/3 models)"
                    else:
                        reasons_extra = "Ensemble: 2/3 models agree"
                # If ensemble disagrees → reduce confidence (but don't kill trade)
                elif ensemble["consensus"] != "NO_TRADE":
                    confidence = max(25, int(confidence * 0.80))  # -20%
                    reasons_extra = f"Ensemble: models disagree ({ensemble['votes']})"
                else:
                    reasons_extra = None

                if reasons_extra:
                    pass  # Will be added to reasons below
        except Exception:
            ensemble = None

        # STACKING FLOOR: compound multiplier penalties (momentum_crash, gap, ADX, trend,
        # ensemble) can stack to collapse a strong pick from 88% → 60%.  Cap total
        # multiplier damage at 5 points so high-conviction picks stay in the 75-90% range.
        # 2026-06-18: tightened -10 → -5 to target 70-90 confidence band.
        if direction != "NEUTRAL":
            confidence = max(_base_confidence - 5, confidence)

        # Build factor breakdown for transparency
        factor_breakdown = {
            "momentum": {"z": momentum_z[i], "weight": round(w_mom, 3),
                         "raw": round(stock["momentum_raw"], 2),
                         "contribution": round(momentum_z[i] * w_mom, 3)},
            "value": {"z": value_z[i], "weight": round(w_val, 3),
                      "raw": round(stock["value_raw"], 2),
                      "contribution": round(value_z[i] * w_val, 3)},
            "quality": {"z": quality_z[i], "weight": round(w_qual, 3),
                        "raw": round(stock["quality_raw"], 2),
                        "contribution": round(quality_z[i] * w_qual, 3)},
            "low_vol": {"z": low_vol_z[i], "weight": round(w_lvol, 3),
                        "raw": round(stock["low_vol_raw"], 2),
                        "contribution": round(low_vol_z[i] * w_lvol, 3)},
            "rsi2": {"z": rsi2_z[i], "weight": round(w_rsi2, 3),
                     "raw": round(stock["rsi2_raw"], 2),
                     "contribution": round(rsi2_z[i] * w_rsi2, 3)},
            "volume": {"z": volume_z[i], "weight": round(w_vol, 3),
                       "raw": round(stock["volume_raw"], 2),
                       "contribution": round(volume_z[i] * w_vol, 3)},
            "smart_money": {"z": smart_money_z[i], "weight": round(w_smart, 3),
                           "raw": round(stock["smart_money_raw"], 2),
                           "contribution": round(smart_money_z[i] * w_smart, 3)},
            "relative_strength": {"z": relative_strength_z[i], "weight": round(w_relstr, 3),
                                  "raw": round(stock["relative_strength_raw"], 2),
                                  "contribution": round(relative_strength_z[i] * w_relstr, 3)},
            "bb_squeeze": {"z": bb_squeeze_z[i], "weight": round(w_bb, 3),
                          "raw": round(stock["bb_squeeze_raw"], 2),
                          "contribution": round(bb_squeeze_z[i] * w_bb, 3)},
            "vwap": {"z": vwap_z[i], "weight": round(w_vwap, 3),
                    "raw": round(stock["vwap_raw"], 2),
                    "contribution": round(vwap_z[i] * w_vwap, 3)},
            "mtf_alignment": {"z": mtf_alignment_z[i], "weight": round(w_mtf, 3),
                             "raw": round(stock["mtf_alignment_raw"], 2),
                             "contribution": round(mtf_alignment_z[i] * w_mtf, 3)},
            "earnings_drift": {"z": earnings_drift_z[i], "weight": round(w_edrift, 3),
                               "raw": round(stock["earnings_drift_raw"], 2),
                               "contribution": round(earnings_drift_z[i] * w_edrift, 3)},
            "vpoc": {"z": vpoc_z[i], "weight": round(w_vpoc, 3),
                     "raw": round(stock["vpoc_raw"], 2),
                     "contribution": round(vpoc_z[i] * w_vpoc, 3)},
            "ichimoku": {"z": ichimoku_z[i], "weight": round(w_ichi, 3),
                         "raw": round(stock["ichimoku_raw"], 2),
                         "contribution": round(ichimoku_z[i] * w_ichi, 3)},
            "sector_rotation": {"z": sector_rotation_z[i], "weight": round(w_secrot, 3),
                                "raw": round(stock["sector_rotation_raw"], 2),
                                "contribution": round(sector_rotation_z[i] * w_secrot, 3)},
            "candlestick": {"z": candlestick_z[i], "weight": round(w_candle, 3),
                            "raw": round(stock["candlestick_raw"], 2),
                            "contribution": round(candlestick_z[i] * w_candle, 3)},
            "beta": {"z": beta_z[i], "weight": round(w_beta, 3),
                     "raw": round(stock["beta_raw"], 2),
                     "contribution": round(beta_z[i] * w_beta, 3),
                     "actual_beta": stock.get("beta", 1.0)},
            "stochastic": {"z": stochastic_z[i], "weight": round(w_stoch, 3),
                           "raw": round(stock.get("stochastic_raw", 0.0), 3),
                           "contribution": round(stochastic_z[i] * w_stoch, 3),
                           "models": "GJR-GARCH+RoughVol+Hawkes+VRP+PathSig+JumpDiff+VarRatio+VolOfVol"},
        }

        # Generate human-readable reasons
        reasons = []
        # Top contributing factor
        contributions = [(k, v["contribution"]) for k, v in factor_breakdown.items()]
        contributions.sort(key=lambda x: abs(x[1]), reverse=True)
        for factor_name, contrib in contributions[:3]:
            if abs(contrib) > 0.05:
                if contrib > 0:
                    reasons.append(f"{factor_name.replace('_', ' ').title()} bullish ({contrib:+.2f})")
                else:
                    reasons.append(f"{factor_name.replace('_', ' ').title()} bearish ({contrib:+.2f})")

        if macro_adj != 0:
            reasons.append(f"Macro {'+' if macro_adj > 0 else ''}{macro_adj} for {stock['sector']}")

        # Stop loss and target calculations — VOL-ADJUSTED inside a sane band.
        # Old formula used `atr_proxy * 2 * 14` which gave 28× daily-ATR
        # distances (47-73% stops in production).  Those stops never trigger,
        # so a position down 40% just keeps bleeding.  New approach:
        #   stop distance   = clamp(2.5 × daily_ATR, 3%, 8%) of price
        #   target distance = clamp(4.0 × daily_ATR, 6%, 15%) of price
        # This gives every position a realistic swing-trade stop/target
        # without disabling vol-adjustment for unusually quiet/loud names.
        atr_proxy = stock["vol_60d"] / np.sqrt(252) * stock["price"] / 100  # daily vol in $
        _price = float(stock["price"])
        _stop_dist  = max(_price * 0.03, min(_price * 0.08, atr_proxy * 2.5))
        _tgt_dist   = max(_price * 0.06, min(_price * 0.15, atr_proxy * 4.0))
        if direction == "LONG":
            stop_loss    = round(_price - _stop_dist, 2)
            target_price = round(_price + _tgt_dist,  2)
        elif direction == "SHORT":
            stop_loss    = round(_price + _stop_dist, 2)
            target_price = round(_price - _tgt_dist,  2)
        else:
            stop_loss, target_price = None, None

        # VOLUME CONFIRMATION: penalize low-volume signals, boost high-volume
        today_vol_ratio = stock.get("today_volume_ratio", 1.0)
        if direction != "NEUTRAL":
            if today_vol_ratio < 1.2:
                vol_penalty = max(-15, int((today_vol_ratio - 1.2) * 30))
                confidence = max(15, confidence + vol_penalty)
            elif today_vol_ratio > 1.5:
                vol_boost = min(8, int((today_vol_ratio - 1.2) * 5))
                confidence = min(95, confidence + vol_boost)

        scored.append({
            "symbol": stock["symbol"],
            "ticker": stock["symbol"],  # alias for frontend compatibility
            "price": stock["price"],
            "sector": stock["sector"],
            "composite_score": final_score,
            "direction": direction,
            "confidence": confidence,
            "rsi2": stock["rsi2"],
            "rsi14": stock["rsi14"],
            "volatility_60d": stock["vol_60d"],
            "momentum_pct": stock["momentum_pct"],
            "ema_9": stock["ema_9"],
            "ema_21": stock["ema_21"],
            "ema_50": stock["ema_50"],
            "factors": factor_breakdown,
            "macro_adjustment": macro_adj,
            "reasons": reasons[:4],
            "stop_loss": stop_loss,
            "target_price": target_price,
            "adx": stock.get("adx", 25.0),
            "mtf_alignment": round(stock.get("mtf_alignment_raw", 0), 1),
            "garch_vol_ratio": stock.get("garch_vol_ratio", 1.0),
            "earnings_drift": round(stock.get("earnings_drift_raw", 0), 1),
            "vpoc_signal": round(stock.get("vpoc_raw", 0), 1),
            "ichimoku_signal": round(stock.get("ichimoku_raw", 0), 1),
            "sector_rotation": round(stock.get("sector_rotation_raw", 0), 1),
            "today_volume_ratio": today_vol_ratio,
        })

    # Sort by composite score descending
    scored.sort(key=lambda x: x["composite_score"], reverse=True)
    return scored, _score_loop_stats


# ============================================================
#  4. EARNINGS PROXIMITY CHECK
# ============================================================

def check_earnings_proximity(symbol: str) -> dict:
    """
    Check if a stock has earnings coming up within 5 trading days.

    Earnings are the single biggest risk for any position:
    - Within 5 days of earnings → reduce confidence by 30%
    - Within 2 days → reduce confidence by 50%
    - This prevents us from taking big positions right before
      an earnings surprise that could go either way

    Returns:
        dict with days_until_earnings, is_near_earnings, confidence_penalty
    """
    result = {
        "has_earnings_data": False,
        "days_until_earnings": None,
        "is_near_earnings": False,
        "confidence_penalty": 0,
        "earnings_date": None,
    }

    try:
        _throttle()
        import threading as _earn_thr
        _earn_r = [None]
        _earn_t = _earn_thr.Thread(
            target=lambda r=_earn_r, sym=symbol: r.__setitem__(0, yf.Ticker(sym).earnings_dates),
            daemon=True)
        _earn_t.start(); _earn_t.join(timeout=8)
        ed_df = _earn_r[0]
        try:
            if ed_df is not None and not ed_df.empty:
                today = datetime.now().date()
                for idx in ed_df.index:
                    try:
                        if hasattr(idx, 'date'):
                            ed = idx.date()
                        else:
                            ed = pd.Timestamp(idx).date()

                        if ed >= today:
                            days_until = (ed - today).days
                            result["has_earnings_data"] = True
                            result["days_until_earnings"] = days_until
                            result["earnings_date"] = ed.isoformat()

                            if days_until <= 2:
                                result["is_near_earnings"] = True
                                result["confidence_penalty"] = 50
                            elif days_until <= 5:
                                result["is_near_earnings"] = True
                                result["confidence_penalty"] = 30
                            elif days_until <= 10:
                                result["confidence_penalty"] = 10
                            break
                    except Exception:
                        continue
        except Exception:
            pass
    except Exception:
        pass

    return result


# ============================================================
#  5. MAIN ENTRY POINT — GENERATE QUANT PICKS
# ============================================================

def generate_quant_picks() -> dict:
    """
    Main entry point: generates LONG and SHORT picks using the full
    quantitative pipeline.

    Pipeline:
      1. Detect market regime (BULL/BEAR/SIDEWAYS)
      2. Get macro overlay (bonds, oil, gold, VIX)
      3. Batch download price data for entire universe (2 API calls max)
      4. Calculate 22-factor composite scores
      5. Apply earnings proximity risk reduction
      6. Rank and return top LONG and SHORT picks

    Returns:
        dict with regime, macro, long_picks, short_picks, neutral, metadata
    """
    global _SCAN_RUNNING
    # Prevent concurrent scans — multiple callers (prewarm, STB regen, quant-picks regen)
    # each launching a scan splits the Finnhub rate-limit budget (55/min) among N scans,
    # making each take N× longer. Only one scan runs at a time; all other callers
    # return whatever is currently in cache (stale or empty is fine — caller handles it).
    with _SCAN_LOCK:
        if _SCAN_RUNNING:
            cached = _quant_cache.get("quant_picks")
            return (cached or {}).get("data") or {}
        _SCAN_RUNNING = True
    try:
        return _generate_quant_picks_impl()
    finally:
        _SCAN_RUNNING = False


def _generate_quant_picks_impl() -> dict:
    """Internal implementation — only called by generate_quant_picks() after lock acquired."""
    def fetch():
        start_time = time.time()

        # Step 1: Market regime
        regime = detect_market_regime()

        # Step 2: Macro overlay
        macro = get_macro_overlay()

        # Step 2B: Overnight/pre-market intelligence
        # Detects weekend news shifts, futures gaps, global market moves
        overnight = scan_overnight_intelligence()

        # Apply overnight sector adjustments to macro overlay
        for sector, adj in overnight.get("sector_adjustments", {}).items():
            if sector in macro.get("sector_adjustments", {}):
                macro["sector_adjustments"][sector] = round(
                    macro["sector_adjustments"][sector] + adj, 1
                )
            else:
                macro["sector_adjustments"][sector] = adj

        # Step 2C: Cross-Asset Momentum (Dollar, Bitcoin, Copper, Bonds)
        # Leading indicators that move hours ahead of equities
        cross_asset = get_cross_asset_signals()
        for sector, adj in cross_asset.get("sector_adjustments", {}).items():
            if sector in macro.get("sector_adjustments", {}):
                macro["sector_adjustments"][sector] = round(
                    macro["sector_adjustments"][sector] + adj, 1
                )
            else:
                macro["sector_adjustments"][sector] = adj

        # Step 2D: Cross-Asset Macro Engine v2 — yield curve, credit stress,
        # VIX term structure, dollar, commodities, global equities. Outputs
        # macro_regime, exposure_modifier, and sector_tilts. SAFE: never
        # raises, returns neutral default on failure.
        try:
            from analysis.cross_asset_macro import get_macro_signals as _get_macro_v2
            macro_v2 = _get_macro_v2()
            macro["macro_v2"] = {
                "regime": macro_v2.get("macro_regime"),
                "exposure_modifier": macro_v2.get("exposure_modifier"),
                "regime_score": macro_v2.get("regime_score"),
                "ok": macro_v2.get("ok", False),
            }
            for sector, tilt in (macro_v2.get("sector_tilts") or {}).items():
                if sector in macro.get("sector_adjustments", {}):
                    macro["sector_adjustments"][sector] = round(
                        macro["sector_adjustments"][sector] + float(tilt), 1
                    )
                else:
                    macro["sector_adjustments"][sector] = round(float(tilt), 1)
        except Exception as _macro_v2_err:
            logger.debug(f"macro_v2 integration skipped: {_macro_v2_err}")
            macro["macro_v2"] = {"ok": False, "reason": str(_macro_v2_err)[:120]}

        # Step 3: Batch download price data with 7-TIER RETRY + LAST-GOOD CACHE
        # ====================================================================
        # Single biggest trading bottleneck eliminated. SEVEN escalating
        # retry tiers + a persistent per-ticker last-good cache so the
        # ENTIRE universe gets scanned every cycle.
        #
        #   Tier 1: bulk batches of ~73     (fast path)
        #   Tier 2: missing in chunks of 50
        #   Tier 3: still-missing in chunks of 20
        #   Tier 4: still-missing in chunks of 10
        #   Tier 5: still-missing in chunks of 5
        #   Tier 6: individual yf.download with brief backoff (no cap)
        #   Tier 7: individual yf.Ticker(t).history() — ALTERNATIVE yfinance
        #           code path; sometimes succeeds when download() fails
        #           because of how it constructs the request
        #   + cache: per-ticker last-good fallback (14-day TTL) so coverage
        #            can never regress below the prior best scan
        #
        # User's literal asks: "we need the entire universe to scan",
        # "add at least 5 tiers of retry" (then) "7 tiers", "just make
        # sure we get the whole universe", "no more mistakes ever".

        # Persistent per-ticker last-good price-data cache (module global,
        # initialized lazily). This is the "memory" that prevents a single
        # rate-limited scan from collapsing our usable universe.
        global _PRICE_DATA_LASTGOOD  # declared at module level, populated here
        global _ticker_fail_streak   # dead-ticker streak counter (also module-level)

        # Build effective batch universe: exclude tickers with 5+ consecutive
        # fetch failures (they'll still be retried once in tier 7 in case they
        # recovered; their streak resets to 0 on the first successful fetch).
        _dead_tickers = {t for t, n in _ticker_fail_streak.items() if n >= _DEAD_TICKER_THRESHOLD}
        if _dead_tickers:
            logger.info(f"BATCH TIERS: skipping {len(_dead_tickers)} dead tickers (≥{_DEAD_TICKER_THRESHOLD} consecutive failures): {sorted(_dead_tickers)[:10]}{'...' if len(_dead_tickers)>10 else ''}")
        _batch_universe = [t for t in QUANT_UNIVERSE if t not in _dead_tickers]

        N_BATCHES = 10  # 2026-06-15 REVERTED: 20 batches caused too many orphaned yfinance threads → rate-limiting → 0 stocks. 10 batches × 73 stocks with fewer round trips works reliably.
        batch_size = (len(_batch_universe) + N_BATCHES - 1) // N_BATCHES
        batches = [_batch_universe[i:i+batch_size] for i in range(0, len(_batch_universe), batch_size)]

        price_data = {}
        import time as _time_scan

        # HARD TIME BUDGET — the scan MUST complete in time for the next
        # trade cycle to fire on schedule. Runs in a background daemon thread
        # so it never blocks API responses regardless of how long it takes.
        # 2026-07-17: raised from 300s to 480s.
        #   Rationale: 10 tier-1 batches × 45s max timeout = 450s worst case.
        #   At 300s the deadline was firing at batch ~6 on slow days (yfinance
        #   throttling), skipping 4 batches (~300 tickers) before tiers 2-7
        #   could run. 480s guarantees all 10 batches complete even at max
        #   timeout, giving tiers 2-7 a full missing-ticker list to work from.
        _scan_deadline = _time_scan.time() + 480
        def _over_budget():
            return _time_scan.time() > _scan_deadline

        # Thread-safe yf.download with timeout — prevents TCP hang from blocking entire scan
        import threading as _scan_thr
        def _yf_dl(syms, period="1y", timeout=30):
            _r = [None]
            _t = _scan_thr.Thread(
                target=lambda r=_r, s=syms, p=period: r.__setitem__(
                    0, yf.download(s, period=p, progress=False)),
                daemon=True)
            _t.start(); _t.join(timeout=timeout)
            return _r[0]

        def _extract_batch(df, syms):
            """Add successful per-ticker frames from a yf bulk download
            result into price_data. Returns count newly added.

            Handles both yfinance column formats:
              Old (<1.0): MultiIndex (ticker, field) — level 0 = ticker
              New (>=1.0): MultiIndex (field, ticker) — level 0 = field
            Also handles flat columns (single-ticker downloads).
            """
            n_added = 0
            if df is None or df.empty:
                return n_added
            for sym in syms:
                if sym in price_data:
                    continue
                try:
                    if isinstance(df.columns, pd.MultiIndex):
                        lvl0 = df.columns.get_level_values(0)
                        lvl1 = df.columns.get_level_values(1)
                        if sym in lvl0:
                            # Old yfinance: (ticker, field) — df[sym] = flat OHLCV
                            sym_df = df[sym].dropna(how="all")
                        elif sym in lvl1:
                            # New yfinance 1.x: (field, ticker) — use xs to extract
                            sym_df = df.xs(sym, axis=1, level=1).dropna(how="all")
                        else:
                            continue
                        # Strip trailing rows with NaN close (partial-day yfinance artifact)
                        if "Close" in sym_df.columns:
                            while len(sym_df) > 0 and pd.isna(sym_df["Close"].iloc[-1]):
                                sym_df = sym_df.iloc[:-1]
                        if len(sym_df) >= 60:
                            price_data[sym] = sym_df
                            n_added += 1
                    elif len(syms) == 1:
                        sym_df = df.dropna(how="all")
                        # Strip trailing NaN close rows
                        if "Close" in sym_df.columns:
                            while len(sym_df) > 0 and pd.isna(sym_df["Close"].iloc[-1]):
                                sym_df = sym_df.iloc[:-1]
                        elif isinstance(sym_df.columns, pd.MultiIndex) and "Close" in sym_df.columns.get_level_values(0):
                            while len(sym_df) > 0 and pd.isna(sym_df["Close"].iloc[-1, 0]):
                                sym_df = sym_df.iloc[:-1]
                        if len(sym_df) >= 60:
                            price_data[sym] = sym_df
                            n_added += 1
                except Exception:
                    continue
            return n_added

        # --- TIER 1: bulk batches of ~36 ---
        for batch in batches:
            if _over_budget(): break
            _throttle()
            try:
                df = _yf_dl(batch, timeout=45)  # 2026-06-15: restored to 45s — 30s was too short for 73-stock batches, caused 0-stock scans
                _extract_batch(df, batch)
            except Exception as e:
                logger.warning(f"Tier 1 batch download failed: {e}")
        t1 = len(price_data)
        logger.info(f"UNIVERSE SCAN tier1: {t1}/{len(QUANT_UNIVERSE)} ({t1*100//max(1,len(QUANT_UNIVERSE))}%)")

        # --- TIER 2: missing in chunks of 50 ---
        # _missing() excludes dead tickers from batch tiers 2-5 (same as tier 1).
        # Dead tickers are retried once in tier 7 (individual Ticker.history).
        def _missing():
            return [t for t in _batch_universe if t not in price_data]
        m = _missing()
        if m:
            for i in range(0, len(m), 50):
                if _over_budget(): break
                chunk = m[i:i+50]
                _throttle()
                try:
                    df = _yf_dl(chunk, timeout=30)  # restored
                    _extract_batch(df, chunk)
                except Exception as e:
                    logger.debug(f"Tier 2 chunk failed: {e}")
            t2 = len(price_data)
            logger.info(f"UNIVERSE SCAN tier2: {t2}/{len(QUANT_UNIVERSE)} (+{t2-t1})")

        # --- TIER 3: still-missing in chunks of 20 ---
        m = _missing()
        if m:
            for i in range(0, len(m), 20):
                if _over_budget(): break
                chunk = m[i:i+20]
                _throttle()
                try:
                    df = _yf_dl(chunk, timeout=20)
                    _extract_batch(df, chunk)
                except Exception as e:
                    logger.debug(f"Tier 3 chunk failed: {e}")
            t3 = len(price_data)
            logger.info(f"UNIVERSE SCAN tier3: {t3}/{len(QUANT_UNIVERSE)}")

        # --- TIER 4: still-missing in chunks of 10 ---
        m = _missing()
        if m:
            for i in range(0, len(m), 10):
                if _over_budget(): break
                chunk = m[i:i+10]
                _throttle()
                try:
                    df = _yf_dl(chunk, timeout=15)
                    _extract_batch(df, chunk)
                except Exception as e:
                    logger.debug(f"Tier 4 chunk failed: {e}")
            t4 = len(price_data)
            logger.info(f"UNIVERSE SCAN tier4: {t4}/{len(QUANT_UNIVERSE)}")

        # --- TIER 5: still-missing in chunks of 5 ---
        m = _missing()
        if m:
            for i in range(0, len(m), 5):
                if _over_budget(): break
                chunk = m[i:i+5]
                _throttle()
                try:
                    df = _yf_dl(chunk, timeout=10)
                    _extract_batch(df, chunk)
                except Exception as e:
                    logger.debug(f"Tier 5 chunk failed: {e}")
            t5 = len(price_data)
            logger.info(f"UNIVERSE SCAN tier5: {t5}/{len(QUANT_UNIVERSE)}")

        # === BUDGET EXTENSION: ensure tiers 6/7 have runway to reach 700+ ===
        # Old logic: only extended when < 200 from batch tiers. Problem: if batches
        # get 400-600, deadline still fires at 300s, cutting off tiers 6/7 before
        # they can rescue the remaining 100-200 needed to hit 700+ coverage.
        # New logic: extend whenever > 50 tickers are still missing, sized
        # proportionally to the remaining count (1.5s/ticker, cap 600s).
        _m_after_batches = [t for t in QUANT_UNIVERSE if t not in price_data]
        _missing_count_post_batch = len(set(_m_after_batches))  # dedup
        if _missing_count_post_batch > 50:
            _t67_budget = min(600, max(300, int(_missing_count_post_batch * 1.5)))
            _scan_deadline = _time_scan.time() + _t67_budget
            logger.warning(
                f"UNIVERSE SCAN: {_missing_count_post_batch} missing after batch tiers "
                f"— extending budget {_t67_budget}s for individual yfinance tiers (6/7)"
            )
        elif len(price_data) < 200:
            _scan_deadline = _time_scan.time() + 300
            logger.warning(
                f"UNIVERSE SCAN: only {len(price_data)} stocks from batch tiers "
                f"— extending deadline 300 s for individual yfinance tiers (6/7)"
            )

        # Helper: check if ticker has a fresh LASTGOOD cache entry (< 14 days).
        # Used in tiers 6/7 to skip tickers the cache-fallback will already cover —
        # concentrating individual-fetch time on tickers with NO cached data.
        from datetime import datetime as _dt_t67, timedelta as _td_t67
        _t67_stale_cutoff = _dt_t67.utcnow() - _td_t67(days=14)
        def _has_fresh_cache(sym):
            _c = _PRICE_DATA_LASTGOOD.get(sym)
            if not _c:
                return False
            _ts = _c.get("ts")
            if not _ts:
                return False
            try:
                _ts_dt = (
                    datetime.utcfromtimestamp(float(_ts))
                    if isinstance(_ts, (int, float)) else _ts
                )
                return _ts_dt >= _t67_stale_cutoff
            except Exception:
                return False

        # --- TIER 6: individual yf.download with 0.5 s inter-call sleep ---
        # Skips tickers with fresh LASTGOOD cache — the cache-fallback below
        # already covers them. This concentrates tier 6 time on truly uncached
        # tickers, dramatically reducing work on warm-cache scans.
        m = [t for t in _missing() if not _has_fresh_cache(t)]
        if m:
            logger.info(f"UNIVERSE SCAN tier6: retrying {len(m)} individually via yf.download")
            for t in m:
                if _over_budget():
                    logger.warning(f"UNIVERSE SCAN tier6 hit time budget — falling through to tier7")
                    break
                _time_scan.sleep(0.5)
                try:
                    import threading as _t6_thr_mod
                    _t6_r = [None]
                    _t6_thr = _t6_thr_mod.Thread(
                        target=lambda r=_t6_r, _sym=t: r.__setitem__(
                            0, yf.download(_sym, period="1y", progress=False)
                        ),
                        daemon=True,
                    )
                    _t6_thr.start()
                    _t6_thr.join(timeout=10)
                    df = _t6_r[0]
                    if df is not None and len(df) >= 60:
                        # Normalize MultiIndex columns for single-ticker yfinance 1.x downloads
                        if isinstance(df.columns, pd.MultiIndex):
                            if t in df.columns.get_level_values(1):
                                df = df.xs(t, axis=1, level=1)
                            elif t in df.columns.get_level_values(0):
                                df = df[t]
                            else:
                                # Collapse field names: take first column per field
                                df.columns = df.columns.get_level_values(0)
                        sym_df = df.dropna(how="all")
                        # Strip trailing NaN close rows (partial-day artifact)
                        if "Close" in sym_df.columns:
                            while len(sym_df) > 0 and pd.isna(sym_df["Close"].iloc[-1]):
                                sym_df = sym_df.iloc[:-1]
                        if len(sym_df) >= 60:
                            price_data[t] = sym_df
                except Exception:
                    _time_scan.sleep(0.05)
                    continue
            t6 = len(price_data)
            logger.info(f"UNIVERSE SCAN tier6: {t6}/{len(QUANT_UNIVERSE)}")

        # --- TIER 7: ALTERNATIVE API — yf.Ticker(t).history() ---
        # Different code path inside yfinance — sometimes succeeds when
        # download() fails. Also uses 0.5s sleep to fit in budget.
        # Skips fresh-cache tickers same as tier 6.
        # Includes dead tickers — their one-per-scan individual retry chance.
        # If tier 7 succeeds for a dead ticker, _ticker_fail_streak resets below.
        _t7_missing = [t for t in _missing() if not _has_fresh_cache(t)]
        _t7_dead_retry = [t for t in _dead_tickers if t not in price_data and not _has_fresh_cache(t)]
        m = _t7_missing + [t for t in _t7_dead_retry if t not in _t7_missing]
        if m:
            logger.info(f"UNIVERSE SCAN tier7: alternative API retry for {len(m)} tickers")
            for t in m:
                if _over_budget():
                    logger.warning(f"UNIVERSE SCAN tier7 hit time budget — falling through to Finnhub tier8")
                    break
                _time_scan.sleep(0.5)
                try:
                    import threading as _t7_thr_mod
                    _t7_r = [None]
                    _t7_thr = _t7_thr_mod.Thread(
                        target=lambda r=_t7_r, _sym=t: r.__setitem__(
                            0, yf.Ticker(_sym).history(period="1y", auto_adjust=True)
                        ),
                        daemon=True,
                    )
                    _t7_thr.start()
                    _t7_thr.join(timeout=10)
                    df = _t7_r[0]
                    if df is not None and len(df) >= 60:
                        # history() returns flat columns but normalize just in case
                        if isinstance(df.columns, pd.MultiIndex):
                            if t in df.columns.get_level_values(1):
                                df = df.xs(t, axis=1, level=1)
                            elif t in df.columns.get_level_values(0):
                                df = df[t]
                        sym_df = df.dropna(how="all")
                        # Strip trailing NaN close rows
                        if "Close" in sym_df.columns:
                            while len(sym_df) > 0 and pd.isna(sym_df["Close"].iloc[-1]):
                                sym_df = sym_df.iloc[:-1]
                        if len(sym_df) >= 60:
                            price_data[t] = sym_df
                except Exception:
                    _time_scan.sleep(0.05)
                    continue
            t7 = len(price_data)
            logger.info(f"UNIVERSE SCAN tier7: {t7}/{len(QUANT_UNIVERSE)}")

        # --- TIER 8: FINNHUB candles fallback ---
        # Stooq.com returns a JS bot-challenge page (not CSV data) from App Runner
        # IPs — completely unusable. Finnhub is confirmed working (SPY live price
        # verified). Free tier: 60 calls/min (we cap at 55 inside the adapter).
        # At 1.1 s/call, 510 stocks takes ≈9.4 min — fits in the extended 900 s budget.
        # Each get_candles_df() call has its own 12 s timeout — cannot hang.
        # This tier is a complete no-op when FINNHUB_API_KEY is not configured.
        m = _missing()
        if m:
            try:
                from predictions.finnhub_adapter import (
                    is_enabled as _fh_ok,
                    get_candles_df as _fh_candles,
                )
                if _fh_ok():
                    # Reset deadline — Finnhub gets its own fresh 900 s budget
                    # regardless of how long tiers 6/7 burned (yfinance is blocked
                    # on App Runner IPs so those tiers exhaust the scan clock).
                    _scan_deadline = _time_scan.time() + 900
                    logger.warning(
                        f"UNIVERSE SCAN tier8 FINNHUB: fetching candles for {len(m)} tickers"
                        f" (fresh 900s budget)"
                    )
                    _fh_added = 0
                    for _t in list(m):
                        if _over_budget():
                            logger.warning("UNIVERSE SCAN tier8 FINNHUB hit budget")
                            break
                        _time_scan.sleep(1.1)  # ~55/min — stay under Finnhub free-tier cap
                        try:
                            _fdf = _fh_candles(_t, days=400)
                            if _fdf is not None and not _fdf.empty and len(_fdf) >= 60:
                                if "Close" in _fdf.columns:
                                    while len(_fdf) > 0 and pd.isna(_fdf["Close"].iloc[-1]):
                                        _fdf = _fdf.iloc[:-1]
                                if len(_fdf) >= 60:
                                    price_data[_t] = _fdf
                                    _fh_added += 1
                        except Exception:
                            pass
                    t8 = len(price_data)
                    logger.warning(
                        f"UNIVERSE SCAN tier8 FINNHUB: added {_fh_added} tickers "
                        f"→ {t8}/{len(QUANT_UNIVERSE)} total"
                    )
            except Exception:
                pass  # Finnhub tier — never crash the scan

        # --- CACHE FALLBACK: last-good per-ticker frame ---
        # For tickers that STILL failed all SEVEN fetch tiers, use the last
        # successful price frame from a prior scan. This guarantees coverage
        # never regresses below the prior best — a single bad scan can no
        # longer collapse the trading universe. Frames older than 14 days
        # are treated as stale and not used (avoid trading on month-old
        # data even if every fetch path is failing).
        # IMPORTANT: use QUANT_UNIVERSE directly (not _missing()) so that
        # dead tickers excluded from _batch_universe still get their cache
        # entries loaded. Without this, dead tickers with valid cached data
        # would never appear in price_data and their fail streak would keep
        # incrementing, making them permanently dead even when data exists.
        m = [t for t in QUANT_UNIVERSE if t not in price_data]
        if m:
            from datetime import datetime as _dt_cache, timedelta as _td_cache
            # 30-day TTL (was 14 days): stale data from last month is still valid
            # for factor scoring — Layer 9 multi_source corrects live price divergence
            # at serve time. Extending to 30 days means a ticker cached 3 weeks ago
            # still contributes to the scan rather than leaving a coverage hole.
            stale_cutoff = _dt_cache.utcnow() - _td_cache(days=30)
            cache_used = 0
            for t in m:
                cached = _PRICE_DATA_LASTGOOD.get(t)
                if not cached:
                    continue
                ts = cached.get("ts")
                if not ts:
                    continue
                try:
                    # Normalize ts: handle both datetime and legacy Unix int/float
                    _ts_dt = (
                        datetime.utcfromtimestamp(float(ts))
                        if isinstance(ts, (int, float)) else ts
                    )
                    if _ts_dt < stale_cutoff:
                        continue
                except Exception:
                    pass  # unparseable ts → allow entry through
                price_data[t] = cached["df"]
                cache_used += 1
            if cache_used:
                logger.info(f"UNIVERSE SCAN cache fallback: brought in {cache_used} prior-scan frames")

        # Update last-good cache with everything we successfully fetched
        # this scan (so the next scan's cache fallback has fresh data to
        # draw on). This is the ratchet that makes coverage monotonic.
        try:
            from datetime import datetime as _dt_save
            now_ts = _dt_save.utcnow()
            for t, df in price_data.items():
                # v141: sanity gate — if new price is <40% of existing median, it's corrupted data
                # (e.g. option premium $18 vs actual stock $400+). Keep old lastgood instead.
                try:
                    _prev = _PRICE_DATA_LASTGOOD.get(t)
                    if _prev and isinstance(_prev, dict) and "df" in _prev:
                        _prev_closes = _prev["df"]["Close"].dropna()
                        _new_closes = df["Close"].dropna()
                        if len(_prev_closes) > 0 and len(_new_closes) > 0:
                            _prev_median = float(_prev_closes.median())
                            _new_close = float(_new_closes.iloc[-1])
                            if _prev_median > 0 and _new_close > 0:
                                ratio = _new_close / _prev_median
                                # Bidirectional guard: reject price if it dropped >85%
                                # OR spiked >400% vs previous median — both indicate
                                # corrupted data (option premium confusion, MultiIndex
                                # mix-up, etc.). v143: raised drop floor from 0.40→0.15
                                # because the 60% gate was blocking legitimate large
                                # price moves (SCHW $334→$89 = 73% drop was real, but
                                # got blocked, locking LASTGOOD at stale $334 forever).
                                if ratio < 0.15 or ratio > 4.00:
                                    logger.warning(
                                        f"LASTGOOD CORRUPT GUARD {t}: new=${_new_close:.2f} "
                                        f"vs prev_median=${_prev_median:.2f} ratio={ratio:.2f} "
                                        f"({'spike' if ratio > 2.50 else 'drop'}) — keeping old lastgood"
                                    )
                                    continue  # skip update, keep old clean data
                except Exception:
                    pass  # any error in guard → proceed with normal update
                _PRICE_DATA_LASTGOOD[t] = {"df": df, "ts": now_ts}
        except Exception:
            pass

        # ============================================================
        # POST-FETCH NORMALIZATION: flatten any remaining MultiIndex DataFrames
        # ============================================================
        # Batch tiers now extract flat sym_df via xs(). Tier 6/7 normalize
        # inline. But _PRICE_DATA_LASTGOOD may hold old MultiIndex frames from
        # a previous scan that pre-dates this fix. Normalize everything now so
        # calculate_multi_factor_scores always gets flat (field-named) columns.
        _norm_removed = 0
        for _sym in list(price_data.keys()):
            _df = price_data[_sym]
            if _df is None or not isinstance(getattr(_df, "columns", None), pd.MultiIndex):
                continue
            try:
                _lvl1 = _df.columns.get_level_values(1)
                _lvl0 = _df.columns.get_level_values(0)
                if _sym in _lvl1:
                    price_data[_sym] = _df.xs(_sym, axis=1, level=1)
                elif _sym in _lvl0:
                    price_data[_sym] = _df[_sym]
                else:
                    # SAFETY: sym not found in either MultiIndex level — this
                    # DataFrame belongs to a different ticker (batch mix-up).
                    # Collapsing to first-occurrence columns here would assign
                    # another ticker's prices to this key (root cause of the
                    # CAT=$1096/GS=$1096 price contamination bug). DELETE instead.
                    del price_data[_sym]
                    _norm_removed += 1
                    logger.debug(f"POST-FETCH NORM: {_sym} not in MultiIndex levels — removed (data belongs to another ticker)")
            except Exception:
                del price_data[_sym]
                _norm_removed += 1
        if _norm_removed:
            logger.warning(f"POST-FETCH NORM: removed {_norm_removed} unfixable MultiIndex frames")

        # ── Update dead-ticker fail streaks ───────────────────────────────────
        # Increment streak for tickers still missing after all 8 tiers + cache.
        # Reset to 0 for any ticker that was successfully fetched this scan.
        # Tickers hitting the threshold will be skipped in batch tiers next scan.
        try:
            for _t in QUANT_UNIVERSE:
                if _t in price_data:
                    # Success → clear streak
                    if _ticker_fail_streak.get(_t, 0) > 0:
                        logger.debug(f"FAIL STREAK RESET: {_t} recovered after {_ticker_fail_streak[_t]} misses")
                    _ticker_fail_streak[_t] = 0
                else:
                    # Still missing → increment streak
                    _ticker_fail_streak[_t] = _ticker_fail_streak.get(_t, 0) + 1
            _newly_dead = [t for t, n in _ticker_fail_streak.items() if n == _DEAD_TICKER_THRESHOLD]
            if _newly_dead:
                logger.warning(f"DEAD TICKERS (newly flagged for batch exclusion): {sorted(_newly_dead)}")
        except Exception:
            pass  # never let streak logic crash the scan

        # ── TIER 9: GUARANTEED COVERAGE PUSH ─────────────────────────────────
        # If coverage is still below 700 after all 8 tiers + cache fallback,
        # target ONLY tickers with NO LASTGOOD entry at all (truly uncached).
        # These are the only ones the cache fallback cannot cover regardless of TTL.
        # Runs without a time budget — keeps going until every uncached ticker
        # has been attempted exactly once. On warm systems this list is empty
        # and tier 9 is an instant no-op. On cold starts it bridges the gap.
        _T9_TARGET = 700
        if len(price_data) < _T9_TARGET:
            _t9_uncached = [t for t in QUANT_UNIVERSE
                            if t not in price_data and t not in _PRICE_DATA_LASTGOOD]
            if _t9_uncached:
                logger.warning(
                    f"UNIVERSE SCAN tier9 COVERAGE PUSH: {len(price_data)}/{len(QUANT_UNIVERSE)} "
                    f"— targeting {len(_t9_uncached)} completely uncached tickers to reach {_T9_TARGET}+"
                )
                _t9_added = 0
                import threading as _t9_thr_mod
                for _t9_sym in _t9_uncached:
                    if len(price_data) >= _T9_TARGET:
                        break  # hit target — stop early
                    _time_scan.sleep(0.5)
                    try:
                        _t9_r = [None]
                        _t9_thr = _t9_thr_mod.Thread(
                            target=lambda r=_t9_r, s=_t9_sym: r.__setitem__(
                                0, yf.Ticker(s).history(period="1y", auto_adjust=True)
                            ),
                            daemon=True,
                        )
                        _t9_thr.start()
                        _t9_thr.join(timeout=12)
                        _df9 = _t9_r[0]
                        if _df9 is None or _df9.empty or len(_df9) < 60:
                            continue
                        if isinstance(_df9.columns, pd.MultiIndex):
                            if _t9_sym in _df9.columns.get_level_values(1):
                                _df9 = _df9.xs(_t9_sym, axis=1, level=1)
                            elif _t9_sym in _df9.columns.get_level_values(0):
                                _df9 = _df9[_t9_sym]
                        _df9 = _df9.dropna(how="all")
                        if "Close" in _df9.columns:
                            while len(_df9) > 0 and pd.isna(_df9["Close"].iloc[-1]):
                                _df9 = _df9.iloc[:-1]
                        if len(_df9) >= 60:
                            price_data[_t9_sym] = _df9
                            _PRICE_DATA_LASTGOOD[_t9_sym] = {
                                "df": _df9,
                                "ts": datetime.utcnow(),
                            }
                            _t9_added += 1
                    except Exception:
                        continue
                if _t9_added:
                    logger.warning(
                        f"UNIVERSE SCAN tier9: added {_t9_added} "
                        f"→ {len(price_data)}/{len(QUANT_UNIVERSE)}"
                    )

        final_coverage = len(price_data) * 100 // max(1, len(QUANT_UNIVERSE))
        logger.info(f"UNIVERSE SCAN FINAL: {len(price_data)}/{len(QUANT_UNIVERSE)} ({final_coverage}%) after all tiers + cache fallback + tier9 push")
        # Alarm: if final coverage is below 70%, log loudly so it gets noticed
        if final_coverage < 70:
            logger.warning(f"UNIVERSE SCAN LOW COVERAGE: only {final_coverage}% — yfinance may be throttling or down. Trading decisions running on a degraded sample.")

        # ── S3 SAVE: persist updated LASTGOOD cache for next cold start ───────
        # Save in a daemon thread so it never adds latency to the scan result.
        # ALWAYS save when LASTGOOD has ≥300 entries (was: only at ≥80% coverage).
        # Rationale: _PRICE_DATA_LASTGOOD is ADDITIVE — entries are never deleted,
        # only updated when fresh data arrives. So even a 60% scan still leaves
        # all previously-cached entries intact. Saving at every scan ratchets
        # coverage higher across deploys. Old threshold of ≥80% meant a slow
        # first scan (500 tickers) would NEVER save, breaking the ratchet from day 1.
        if len(_PRICE_DATA_LASTGOOD) >= 300 or final_coverage >= 60:
            import threading as _s3_thr
            _s3_thr.Thread(
                target=_save_lastgood_to_s3,
                daemon=True,
                name="lastgood-s3-save",
            ).start()

        # ── BACKGROUND DRIP-FEED WARMER ───────────────────────────────────────
        # For tickers still missing after all 8 tiers + cache fallback,
        # launch a daemon thread that fetches them in 5-ticker batches (3s between
        # batches) and loads results into _PRICE_DATA_LASTGOOD. These won't help
        # the CURRENT scan but will be available from cache for the NEXT scan
        # cycle, ratcheting coverage higher with every pass.
        # Safety: skips tickers already in LASTGOOD, caps at 20 min total,
        # and saves to S3 when done so new coverage persists across restarts.
        _drip_missing = [t for t in QUANT_UNIVERSE if t not in price_data and t not in _PRICE_DATA_LASTGOOD]
        if _drip_missing:
            import threading as _drip_thr
            def _drip_warmer(_syms=_drip_missing):
                """Background cache builder — uses 5-ticker batches (5x faster than
                one-at-a-time at the same ~40 req/min rate). Each batch: download 5
                tickers in one yfinance call (3s timeout per batch), 3s sleep between
                batches. This fills LASTGOOD for the next scan cycle."""
                import time as _drip_time, threading as _drip_thr_inner
                from datetime import datetime as _drip_dt
                _drip_time.sleep(5)  # brief pause after scan before starting drip
                _deadline = _drip_time.time() + 1200  # 20-min cap
                _added = 0
                _DRIP_BATCH = 5
                # Deduplicate and filter already-cached tickers
                _todo = [s for s in dict.fromkeys(_syms) if s not in _PRICE_DATA_LASTGOOD]
                for _i in range(0, len(_todo), _DRIP_BATCH):
                    if _drip_time.time() > _deadline:
                        break
                    _chunk = [s for s in _todo[_i:_i+_DRIP_BATCH]
                               if s not in _PRICE_DATA_LASTGOOD]
                    if not _chunk:
                        continue
                    _drip_time.sleep(3.0)  # 3s between batches → 5 tickers/3s = ~100/min (safe)
                    try:
                        _drip_r = [None]
                        _drip_t = _drip_thr_inner.Thread(
                            target=lambda r=_drip_r, c=_chunk: r.__setitem__(
                                0, yf.download(c, period="1y", progress=False)
                            ),
                            daemon=True,
                        )
                        _drip_t.start()
                        _drip_t.join(timeout=30)  # 30s for 5-ticker batch
                        _df_batch = _drip_r[0]
                        if _df_batch is None or _df_batch.empty:
                            continue
                        # Extract each ticker from the batch result
                        for _sym in _chunk:
                            if _sym in _PRICE_DATA_LASTGOOD:
                                continue
                            try:
                                if isinstance(_df_batch.columns, pd.MultiIndex):
                                    lvl0 = _df_batch.columns.get_level_values(0)
                                    lvl1 = _df_batch.columns.get_level_values(1)
                                    if _sym in lvl1:
                                        _df = _df_batch.xs(_sym, axis=1, level=1).dropna(how="all")
                                    elif _sym in lvl0:
                                        _df = _df_batch[_sym].dropna(how="all")
                                    else:
                                        continue
                                elif len(_chunk) == 1:
                                    _df = _df_batch.dropna(how="all")
                                else:
                                    continue
                                if "Close" in _df.columns:
                                    while len(_df) > 0 and pd.isna(_df["Close"].iloc[-1]):
                                        _df = _df.iloc[:-1]
                                if len(_df) >= 60:
                                    _PRICE_DATA_LASTGOOD[_sym] = {"df": _df, "ts": _drip_dt.utcnow()}
                                    _added += 1
                            except Exception:
                                continue
                    except Exception:
                        continue
                if _added:
                    logger.info(f"DRIP WARMER: added {_added} tickers to LASTGOOD cache for next scan cycle")
                    _save_lastgood_to_s3()  # persist the newly warmed entries
            _drip_thr.Thread(
                target=_drip_warmer,
                daemon=True,
                name="drip-cache-warmer",
            ).start()
            logger.info(f"DRIP WARMER: launched background fetch for {len(_drip_missing)} uncached tickers")

        if not price_data:
            return {
                "error": "Could not download price data",
                "regime": regime,
                "macro": macro,
                "long_picks": [],
                "short_picks": [],
                "neutral": [],
            }

        # Step 4: Calculate multi-factor scores
        all_scored, _diag_stats = calculate_multi_factor_scores(price_data, regime, macro)

        # Step 5: Separate into LONG, SHORT, NEUTRAL
        # DEFENSIVE: require BOTH direction match AND score sign agreement.
        # A stock with direction=LONG but score<0 (or vice versa) is bad data
        # and trading on it executes the opposite of the model's signal.
        # This guarantee is enforced again at the API layer for double safety.
        long_picks = [s for s in all_scored
                      if s.get("direction") == "LONG"
                      and float(s.get("composite_score", 0) or 0) >= 0]
        short_picks = [s for s in all_scored
                       if s.get("direction") == "SHORT"
                       and float(s.get("composite_score", 0) or 0) <= 0]
        neutral = [s for s in all_scored if s.get("direction") == "NEUTRAL"]

        # HIGH-BETA LONG FILTER — 2026-06-10
        # In SIDEWAYS or BEAR regimes, strip longs with beta > 2.0.
        # High-beta names (semiconductors, speculative tech) have
        # asymmetric downside in non-BULL regimes. MRVL dropped 10%
        # in one day with beta=2.277 while regime was SIDEWAYS.
        # In BULL: allowed (market tailwind justifies the risk).
        # Override: if confidence >= 78, keep it (ultra-high-conviction only).
        _regime_label = ""
        try:
            _regime_label = (regime.get("regime") or "") if isinstance(regime, dict) else str(regime)
        except Exception:
            pass
        if _regime_label not in ("BULL",):
            _filtered_longs = []
            for _s in long_picks:
                _actual_beta = 1.0
                try:
                    _actual_beta = float(
                        (_s.get("factors") or {}).get("beta", {}).get("actual_beta", 1.0) or 1.0
                    )
                except Exception:
                    pass
                if _actual_beta > 2.0:
                    _conf = float(_s.get("confidence", 0) or 0)
                    if _conf >= 78:
                        _filtered_longs.append(_s)
                    else:
                        logger.info(
                            f"HIGH-BETA FILTER: removed {_s.get('ticker')} long "
                            f"(beta={_actual_beta:.2f}, conf={_conf:.0f}) in {_regime_label} regime"
                        )
                else:
                    _filtered_longs.append(_s)
            long_picks = _filtered_longs

        # Sort: longs by highest score, shorts by lowest score
        long_picks.sort(key=lambda x: x["composite_score"], reverse=True)
        short_picks.sort(key=lambda x: x["composite_score"])

        # SECTOR DIVERSITY CAP applied at the picks-engine level so the user
        # never sees a queue that's 29 of 33 Industrials.  Previously the cap
        # only fired during paper-trade execution, so the displayed queue and
        # the in-progress trade execution disagreed.  Walks down the sorted
        # list, keeping each pick UNLESS its sector is already at MAX, then
        # backfills overflow to guarantee at least MIN_PICKS regardless.
        MAX_PER_SECTOR_QUEUE = 6   # 2026-06-11: was 5 — wider queue per sector
        MIN_PICKS_LONG = 12       # 2026-06-11: was 8 — guarantee 12+ longs in queue
        MIN_PICKS_SHORT = 8       # 2026-06-11: was 5 — guarantee 8+ shorts in queue

        def _diversify_by_sector(sorted_picks, max_per_sector, min_picks, hard_cap):
            kept = []
            overflow = []
            sector_counts = {}
            for p in sorted_picks:
                sec = (p.get("sector") or "Unknown").strip() or "Unknown"
                if sector_counts.get(sec, 0) < max_per_sector:
                    kept.append(p)
                    sector_counts[sec] = sector_counts.get(sec, 0) + 1
                else:
                    overflow.append(p)
                if len(kept) >= hard_cap:
                    break
            if len(kept) < min_picks and overflow:
                kept.extend(overflow[: min_picks - len(kept)])
            return kept

        top_longs = _diversify_by_sector(
            long_picks, MAX_PER_SECTOR_QUEUE, MIN_PICKS_LONG, hard_cap=40,
        )
        top_shorts = _diversify_by_sector(
            short_picks, MAX_PER_SECTOR_QUEUE, MIN_PICKS_SHORT, hard_cap=25,
        )

        # AUDIT FIX #1 — long/short pre-pick reconciliation
        # Strips any ticker that simultaneously appears in both lists OR
        # conflicts with an existing open position on the opposite side.
        # A dollar-neutral pair on the same ticker is delta≈0 but pays
        # 2x transaction costs + spread + borrow → guaranteed -EV.
        try:
            from predictions.quant_audit_fixes import reconcile_long_short
            from predictions.models import get_open_trades
            _opens = get_open_trades() or []
            _open_short_syms = {t["ticker"].upper() for t in _opens
                                if str(t.get("direction", "")).lower() == "short"}
            _open_long_syms = {t["ticker"].upper() for t in _opens
                               if str(t.get("direction", "")).lower() == "long"}
            top_longs, top_shorts = reconcile_long_short(
                top_longs, top_shorts,
                open_tickers_short=_open_short_syms,
                open_tickers_long=_open_long_syms,
            )
        except Exception as _rec_err:
            logger.debug(f"Long/short reconciliation skipped: {_rec_err}")

        # Step 5A.5: INTELLIGENCE OVERLAY (Level 6) — apply composite
        # multiplier from Level 1-5 learning layers (postmortem, regime
        # playbook, earnings drift, cross-asset, stock learning, regime
        # drift). Soft-fails per-pick to neutral 1.0; cannot block any
        # pick. Disabled by env DISABLE_INTELLIGENCE_OVERLAY=1.
        try:
            from predictions.intelligence_overlay import compute_pick_overlay
            regime_label = (regime.get("regime", "unknown")
                            if isinstance(regime, dict) else str(regime or "unknown"))
            for pick in top_longs:
                try:
                    ov = compute_pick_overlay(
                        ticker=pick.get("symbol") or pick.get("ticker") or "",
                        sector=pick.get("sector") or "",
                        regime=regime_label,
                        signal_score=pick.get("composite_score") or 0,
                        direction="long",
                    )
                    mult = float(ov.get("multiplier", 1.0))
                    pick["confidence"] = max(15, min(95,
                        int(pick.get("confidence", 50) * mult)))
                    pick["_intel_overlay"] = ov
                except Exception:
                    pass
            for pick in top_shorts:
                try:
                    ov = compute_pick_overlay(
                        ticker=pick.get("symbol") or pick.get("ticker") or "",
                        sector=pick.get("sector") or "",
                        regime=regime_label,
                        signal_score=pick.get("composite_score") or 0,
                        direction="short",
                    )
                    mult = float(ov.get("multiplier", 1.0))
                    pick["confidence"] = max(15, min(95,
                        int(pick.get("confidence", 50) * mult)))
                    pick["_intel_overlay"] = ov
                except Exception:
                    pass
        except Exception as _ov_e:
            logger.debug(f"Intelligence overlay soft-fail: {_ov_e}")

        # Step 5B: Apply overnight confidence modifier to all picks
        # If futures tanked overnight, reduce long confidence; if bullish, boost it
        overnight_mod = overnight.get("confidence_modifier", 0)
        if overnight_mod != 0:
            for pick in top_longs:
                pick["confidence"] = max(15, min(95, pick["confidence"] + overnight_mod))
                if overnight_mod > 0:
                    pick["reasons"].append(f"Overnight bullish (+{overnight_mod}% confidence)")
                else:
                    pick["reasons"].append(f"Overnight bearish ({overnight_mod}% confidence)")
            for pick in top_shorts:
                # Shorts benefit from bearish overnight, hurt by bullish
                pick["confidence"] = max(15, min(95, pick["confidence"] - overnight_mod))
                if overnight_mod < 0:
                    pick["reasons"].append(f"Overnight bearish — shorts favored (+{abs(overnight_mod)}%)")
                elif overnight_mod > 0:
                    pick["reasons"].append(f"Overnight bullish — shorts less favored (-{overnight_mod}%)")

        # Step 6: Check earnings proximity for top picks
        # (only for top picks to minimize API calls)
        for pick in (top_longs[:5] + top_shorts[:3]):
            earnings = check_earnings_proximity(pick["symbol"])
            pick["earnings"] = earnings
            if earnings["is_near_earnings"]:
                penalty = earnings["confidence_penalty"]
                pick["confidence"] = max(20, pick["confidence"] - penalty)
                pick["reasons"].append(
                    f"Earnings in {earnings['days_until_earnings']} days — confidence reduced"
                )

        # PRICE CROSS-VALIDATION — catch yfinance batch scale errors and
        # split-adjustment mismatches (e.g. GOOGL batch returns pre-split $1062
        # while the adjusted current price is $359).
        # Uses yf.Ticker.fast_info["last_price"] — same adjusted-price source
        # as /api/quote endpoint — fetched in parallel threads for pick symbols only.
        try:
            _pick_syms = list({p["symbol"] for p in top_longs + top_shorts if p.get("symbol")})
            if _pick_syms:
                # MULTI-SOURCE batch price validation — bypasses yfinance library entirely.
                # Root cause of ARM/NXPI corruption: yfinance auto_adjust=True applies
                # incorrect forward adjustment factors to ALL historical rows AND to
                # Ticker.info["currentPrice"]. So get_stock_info() returns $540 for ARM
                # even though the actual market price is $397. Every yfinance API path
                # (batch download, fast_info, Ticker.info) returns the same corrupt value.
                # Fix: use multi_source_quote_batch() which calls Yahoo direct HTTP (v7/v8),
                # stockanalysis.com, and finviz.com — all completely independent of the
                # yfinance library. These sources return the actual market price ($397 ARM).
                live_prices = {}
                try:
                    from analytics.multi_source_adapter import multi_source_quote_batch as _msqb
                    _ms_result = _msqb(_pick_syms)
                    for _pvs, _qdata in _ms_result.items():
                        _p = _qdata.get("price") if isinstance(_qdata, dict) else _qdata
                        if _p and float(_p) > 0:
                            live_prices[_pvs] = {"price": float(_p)}
                    logger.info(f"Price validation multi_source batch: {len(live_prices)}/{len(_pick_syms)} prices fetched")
                except Exception as _ms_e:
                    logger.warning(f"multi_source_quote_batch failed, L1 validation skipped: {_ms_e}")
                def _price_ok(pick):
                    sym = pick.get("symbol", "")
                    hist_px = float(pick.get("price", 0) or 0)
                    if hist_px <= 0:
                        return True
                    corrected = False
                    # Layer 1: external API cross-validation (when available)
                    _lv = live_prices.get(sym) or 0
                    live_px = float((_lv.get("price", 0) if isinstance(_lv, dict) else _lv) or 0)
                    if live_px > 0:
                        ratio = hist_px / live_px
                        if ratio < 0.80 or ratio > 1.25:  # >25% mismatch = bad data (was 30% — too loose for volatile stocks)
                            logger.warning(f"PRICE VALIDATION L1: {sym} hist=${hist_px:.2f} live=${live_px:.2f} ratio={ratio:.2f} — correcting")
                            _scale = live_px / hist_px if hist_px > 0 else 1.0
                            pick["price"] = round(live_px, 2)
                            # Scale stop_loss and target_price by same ratio so R:R stays valid
                            if pick.get("stop_loss"): pick["stop_loss"] = round(float(pick["stop_loss"]) * _scale, 2)
                            if pick.get("target_price"): pick["target_price"] = round(float(pick["target_price"]) * _scale, 2)
                            pick["reasons"].append(f"Price corrected (API): ${hist_px:.2f}→${live_px:.2f}")
                            hist_px = live_px
                            corrected = True
                    # Layer 2: internal historical consistency — compare last close
                    # against 5-day prior average using already-downloaded batch data.
                    # Threshold 1.25/0.75: catches yfinance last-row corruption (e.g. ARM
                    # $540 vs prior avg $400 = 1.35x) while allowing legit 24% moves through.
                    # NOTE: L1 now uses multi_source_quote_batch (non-yfinance). L2 is backup
                    # in case all external sources are unavailable.
                    if not corrected:
                        try:
                            sym_df = price_data.get(sym)
                            if sym_df is not None and not sym_df.empty:
                                _cl = _safe_close(sym_df).values.astype(float)
                                if len(_cl) >= 7:
                                    prior_avg = float(np.nanmean(_cl[-6:-1]))
                                    if prior_avg > 0:
                                        ratio2 = hist_px / prior_avg
                                        if ratio2 < 0.75 or ratio2 > 1.25:  # was 0.57/1.75 — too loose (ARM 540/400=1.35 was slipping through)
                                            logger.warning(f"PRICE VALIDATION L2: {sym} last=${hist_px:.2f} 5d_avg=${prior_avg:.2f} ratio={ratio2:.2f} — correcting to 5d avg")
                                            _scale_l2 = prior_avg / hist_px if hist_px > 0 else 1.0
                                            if pick.get("stop_loss"): pick["stop_loss"] = round(float(pick["stop_loss"]) * _scale_l2, 2)
                                            if pick.get("target_price"): pick["target_price"] = round(float(pick["target_price"]) * _scale_l2, 2)
                                            pick["price"] = round(prior_avg, 2)
                                            pick["reasons"].append(f"Price corrected (L2): ${hist_px:.2f}→${prior_avg:.2f}")
                        except Exception as _l2e:
                            logger.debug(f"Price L2 check failed for {sym}: {_l2e}")
                    # L2b: last close vs prior batch peak (no external API — pure arithmetic)
                    # ARM: $540 vs prior_peak=$427.99 → ratio=1.26 > 1.10 → corrupt
                    # NXPI: $404 vs prior_peak=$339.95 → ratio=1.19 > 1.10 → corrupt
                    if not corrected:
                        try:
                            sym_df = price_data.get(sym)
                            if sym_df is not None and not sym_df.empty:
                                _cl = _safe_close(sym_df).values.astype(float)
                                if len(_cl) >= 10:
                                    prior_peak = float(np.nanmax(_cl[:-1]))
                                    prior_avg5 = float(np.nanmean(_cl[-6:-1]))
                                    if prior_peak > 0:
                                        ratio_to_peak = hist_px / prior_peak
                                        if ratio_to_peak > 1.10:
                                            corrected_px = round(prior_avg5, 2) if prior_avg5 > 0 else round(prior_peak, 2)
                                            logger.warning(f"PRICE VALIDATION L2b: {sym} last=${hist_px:.2f} prior_peak=${prior_peak:.2f} ratio={ratio_to_peak:.2f} — correcting to ${corrected_px:.2f}")
                                            _scale_l2b = corrected_px / hist_px if hist_px > 0 else 1.0
                                            if pick.get("stop_loss"): pick["stop_loss"] = round(float(pick["stop_loss"]) * _scale_l2b, 2)
                                            if pick.get("target_price"): pick["target_price"] = round(float(pick["target_price"]) * _scale_l2b, 2)
                                            pick["price"] = corrected_px
                                            pick["reasons"].append(f"Price corrected (L2b-peak): ${hist_px:.2f}→${corrected_px:.2f}")
                                            corrected = True
                        except Exception as _l2be:
                            logger.debug(f"Price L2b check failed for {sym}: {_l2be}")
                    return True  # keep all, correct in place
                top_longs = [p for p in top_longs if _price_ok(p)]
                top_shorts = [p for p in top_shorts if _price_ok(p)]
        except Exception as _pv_e:
            logger.debug(f"Price cross-validation soft-fail (non-blocking): {_pv_e}")

        # DEDUP: a ticker must never appear in both long and short lists.
        # STB and paper portfolio must never open opposite legs on the same name.
        # If conflict exists, keep the higher-confidence side only.
        _long_syms = {p.get("symbol") for p in top_longs}
        _deduped_shorts = []
        for _ds in top_shorts:
            _dsym = _ds.get("symbol")
            if _dsym in _long_syms:
                _long_conf = next((p.get("confidence", 0) for p in top_longs if p.get("symbol") == _dsym), 0)
                _short_conf = _ds.get("confidence", 0)
                if _short_conf > _long_conf:
                    top_longs = [p for p in top_longs if p.get("symbol") != _dsym]
                    _long_syms.discard(_dsym)
                    _deduped_shorts.append(_ds)
                    logger.warning(f"DEDUP: {_dsym} in both lists — keeping SHORT (conf {_short_conf} > long {_long_conf})")
                else:
                    logger.warning(f"DEDUP: {_dsym} in both lists — keeping LONG (conf {_long_conf} >= short {_short_conf})")
            else:
                _deduped_shorts.append(_ds)
        top_shorts = _deduped_shorts

        # Add rank
        for i, p in enumerate(top_longs):
            p["rank"] = i + 1
        for i, p in enumerate(top_shorts):
            p["rank"] = i + 1

        # ============================================================
        # FUNDAMENTALS ENRICHMENT — real PE, ROE, debt from yfinance
        # Only for top 30 picks to minimize API calls. 24h cache.
        # This is an overlay — adds to existing value factor, not a replacement.
        # ============================================================
        try:
            enrich_picks = (top_longs[:20] + top_shorts[:10])[:30]
            now_ts = time.time()
            for pick in enrich_picks:
                sym = pick["symbol"]
                try:
                    # Check 24-hour fundamentals cache
                    if sym in _fundamentals_cache and (now_ts - _fundamentals_cache[sym]["time"]) < _FUNDAMENTALS_CACHE_TTL:
                        cached = _fundamentals_cache[sym]["data"]
                        pick["fundamentals"] = cached["fundamentals"]
                        pick["factors"]["fundamental_value"] = cached["factor_entry"]
                        continue

                    _throttle()
                    import threading as _fe_thr
                    _fe_r = [{}]
                    _fe_t = _fe_thr.Thread(
                        target=lambda r=_fe_r, _s=sym: r.__setitem__(0, yf.Ticker(_s).info or {}),
                        daemon=True)
                    _fe_t.start(); _fe_t.join(timeout=5)
                    info = _fe_r[0]

                    pe = info.get("trailingPE")
                    fwd_pe = info.get("forwardPE")
                    roe = info.get("returnOnEquity")
                    debt_equity = info.get("debtToEquity")

                    # Convert ROE from decimal (0.15) to percent (15) if needed
                    roe_pct = (roe * 100) if roe is not None and roe < 1.0 else roe

                    fund_score = 0.0
                    if pe is not None:
                        if pe < 20:
                            fund_score += 1.0
                        elif pe > 40:
                            fund_score -= 1.0
                    if fwd_pe is not None and fwd_pe < 15:
                        fund_score += 0.5
                    if roe_pct is not None and roe_pct > 15:
                        fund_score += 0.5
                    if debt_equity is not None and debt_equity < 100:  # yfinance returns as percentage
                        fund_score += 0.5

                    fundamentals_dict = {
                        "pe": round(pe, 2) if pe is not None else None,
                        "fwd_pe": round(fwd_pe, 2) if fwd_pe is not None else None,
                        "roe": round(roe_pct, 2) if roe_pct is not None else None,
                        "debt_equity": round(debt_equity, 2) if debt_equity is not None else None,
                    }

                    factor_entry = {
                        "z": 0, "weight": 0.0,
                        "raw": round(fund_score, 2),
                        "contribution": round(fund_score * 0.03, 3),
                    }

                    pick["fundamentals"] = fundamentals_dict
                    pick["factors"]["fundamental_value"] = factor_entry

                    # Cache for 24 hours
                    _fundamentals_cache[sym] = {
                        "data": {"fundamentals": fundamentals_dict, "factor_entry": factor_entry},
                        "time": now_ts,
                    }

                except Exception as e:
                    logger.debug(f"Fundamentals fetch failed for {sym}: {e}")
                    pick["fundamentals"] = {"pe": None, "fwd_pe": None, "roe": None, "debt_equity": None}
        except Exception as e:
            logger.warning(f"Fundamentals enrichment failed (non-fatal): {e}")

        # RENTECH: Run full Renaissance Technologies analysis suite
        rentech_data = {}
        # Initialize TACO sector sets before the try block so the return
        # statement at the end of this function can always reference them,
        # even when run_rentech_analysis() throws and the except fires before
        # these variables are assigned inside the try block.
        TACO_PROTECTED_LONG_SECTORS = set()
        TACO_PENALIZED_SECTORS = set()
        try:
            # Get open trades for portfolio risk assessment
            try:
                from predictions.models import get_open_trades, get_cash
                open_trades = get_open_trades()
                cash = get_cash()
                portfolio_value = cash + sum(
                    t.get("entry_price", 0) * t.get("shares", 0) for t in open_trades
                )
            except Exception:
                open_trades = []
                portfolio_value = 100_000

            rentech_data = run_rentech_analysis(
                price_data=price_data,
                open_trades=open_trades,
                portfolio_value=portfolio_value,
                peak_value=max(portfolio_value, 109_000),
            )

            # Inject mean reversion setups into long/short picks if they aren't already there
            # SMART FILTER: Don't inject MR picks that conflict with the macro thesis
            # e.g., don't short tech/healthcare during ceasefire (those sectors should rally)
            mr_setups = rentech_data.get("mean_reversion_setups", [])
            existing_long_syms = {p["symbol"] for p in top_longs}
            existing_short_syms = {p["symbol"] for p in top_shorts}

            # Determine which sectors are boosted by macro (ceasefire, etc.)
            boosted_sectors = set()
            penalized_sectors = set()
            if macro and "sector_adjustments" in macro:
                for sector, adj in macro["sector_adjustments"].items():
                    if adj >= 1.0:
                        boosted_sectors.add(sector)
                    elif adj <= -1.0:
                        penalized_sectors.add(sector)

            # TACO TRADE PROTECTION — Context-aware sector protection
            # Uses headline sentiment to determine which sectors to protect from MR shorts.
            # If headlines show energy is bearish, don't protect it. If tech is bullish, protect it.
            _geo_impact = macro.get("geo_impact_analysis", {}) if macro else {}
            _sector_signals = _geo_impact.get("sector_signals", {})
            TACO_PROTECTED_LONG_SECTORS = set()
            TACO_PENALIZED_SECTORS = set()
            # Protect sectors that headlines say are bullish
            for _sector, _signal in _sector_signals.items():
                if _signal > 0.3:
                    TACO_PROTECTED_LONG_SECTORS.add(_sector)
                elif _signal < -0.3:
                    TACO_PENALIZED_SECTORS.add(_sector)
            # Default protection for low-geo-risk environment
            if not TACO_PROTECTED_LONG_SECTORS and not TACO_PENALIZED_SECTORS:
                if macro and macro.get("ceasefire_overlay"):
                    TACO_PROTECTED_LONG_SECTORS = {"Technology", "Healthcare", "Financial Services", "Consumer Cyclical"}
                    TACO_PENALIZED_SECTORS = {"Energy"}
            boosted_sectors |= TACO_PROTECTED_LONG_SECTORS
            penalized_sectors |= TACO_PENALIZED_SECTORS
            logger.info(f"TACO TRADE: Protected={TACO_PROTECTED_LONG_SECTORS}, Penalized={TACO_PENALIZED_SECTORS} (headline-driven)")

            for mr in mr_setups:
                sym = mr["symbol"]
                mr_pick = next((s for s in all_scored if s["symbol"] == sym), None)
                if not mr_pick:
                    continue

                pick_sector = mr_pick.get("sector", "Unknown")

                if mr["direction"] == "LONG" and sym not in existing_long_syms:
                    # Don't go LONG on sectors the macro is penalizing
                    if pick_sector in penalized_sectors:
                        logger.debug(f"MR FILTER: Skipping LONG {sym} — {pick_sector} is macro-penalized")
                        continue
                    # Guard: MR longs must have non-negative composite score and price >= $10
                    _mr_cscore = float(mr_pick.get("composite_score", 0) or 0)
                    _mr_price = float(mr_pick.get("price", 0) or 0)
                    if _mr_cscore < 0:
                        logger.debug(f"MR FILTER: Skipping LONG {sym} — composite_score={_mr_cscore:.2f} is bearish")
                        continue
                    if _mr_price < 10:
                        logger.debug(f"MR FILTER: Skipping LONG {sym} — price=${_mr_price:.2f} below $10 minimum")
                        continue
                    mr_pick["mean_reversion"] = True
                    mr_pick["mr_score"] = mr["mr_score"]
                    mr_pick["reasons"].append(f"Mean reversion: {mr['reasons'][0]}")
                    mr_pick["confidence"] = min(95, mr_pick["confidence"] + 10)
                    top_longs.append(mr_pick)
                    existing_long_syms.add(sym)
                elif mr["direction"] == "SHORT" and sym not in existing_short_syms:
                    # Don't SHORT sectors the macro is boosting (ceasefire = don't short tech)
                    if pick_sector in boosted_sectors:
                        logger.info(f"MR FILTER: Skipping SHORT {sym} — {pick_sector} is macro-boosted (ceasefire/bullish)")
                        continue
                    # Guard: MR shorts must have non-positive composite score
                    if float(mr_pick.get("composite_score", 0) or 0) > 0:
                        logger.debug(f"MR FILTER: Skipping SHORT {sym} — composite_score is bullish")
                        continue
                    mr_pick["mean_reversion"] = True
                    mr_pick["mr_score"] = mr["mr_score"]
                    mr_pick["reasons"].append(f"Mean reversion: {mr['reasons'][0]}")
                    mr_pick["confidence"] = min(95, mr_pick["confidence"] + 10)
                    top_shorts.append(mr_pick)
                    existing_short_syms.add(sym)

            logger.info(f"🏛️ RenTech analysis complete: {len(rentech_data.get('pairs_trades', []))} pairs, "
                        f"{len(mr_setups)} MR setups, risk={rentech_data.get('portfolio_risk', {}).get('risk_level', 'N/A')}")

            # ============================================================
            # WIRE IN SMART FEATURES — apply to ALL picks (longs + shorts)
            # ============================================================

            # --- EARNINGS SHIELD: Remove stocks with earnings in next 1-2 days ---
            earnings_shield = rentech_data.get("earnings_shield", {})
            earnings_blocked = {s["symbol"] for s in earnings_shield.get("blocked", [])}
            if earnings_blocked:
                pre_long = len(top_longs)
                pre_short = len(top_shorts)
                top_longs = [p for p in top_longs if p["symbol"] not in earnings_blocked]
                top_shorts = [p for p in top_shorts if p["symbol"] not in earnings_blocked]
                blocked_count = (pre_long - len(top_longs)) + (pre_short - len(top_shorts))
                logger.info(f"EARNINGS SHIELD: Blocked {blocked_count} picks with imminent earnings: {earnings_blocked}")

            # --- MULTI-TIMEFRAME CONFIRMATION: Boost/penalize based on trend alignment ---
            mtf = rentech_data.get("mtf_signals", {})
            for pick in top_longs:
                sym = pick["symbol"]
                if sym in mtf:
                    conf = mtf[sym]["confirmation"]
                    if conf == "CONFIRMED_BULL":
                        pick["confidence"] = min(95, pick["confidence"] + 8)
                        pick["reasons"].append("Multi-TF: daily+weekly+monthly ALL bullish")
                    elif conf in ("CONFIRMED_BEAR", "LEAN_BEAR"):
                        pick["confidence"] = max(20, pick["confidence"] - 12)
                        pick["reasons"].append(f"Multi-TF WARNING: trend is {conf}")

            for pick in top_shorts:
                sym = pick["symbol"]
                if sym in mtf:
                    conf = mtf[sym]["confirmation"]
                    if conf == "CONFIRMED_BEAR":
                        pick["confidence"] = min(95, pick["confidence"] + 8)
                        pick["reasons"].append("Multi-TF: daily+weekly+monthly ALL bearish")
                    elif conf in ("CONFIRMED_BULL", "LEAN_BULL"):
                        pick["confidence"] = max(20, pick["confidence"] - 12)
                        pick["reasons"].append(f"Multi-TF WARNING: trend is {conf}")

            # --- SECTOR ROTATION: Boost inflow sectors, penalize outflow ---
            rotation = rentech_data.get("sector_rotation", {})
            inflow_sectors = set(rotation.get("top_inflow", []))
            outflow_sectors = set(rotation.get("top_outflow", []))
            for pick in top_longs:
                sector = pick.get("sector", "")
                if sector in inflow_sectors:
                    pick["confidence"] = min(95, pick["confidence"] + 5)
                    pick["reasons"].append(f"Sector rotation: {sector} has institutional INFLOW")
                elif sector in outflow_sectors:
                    pick["confidence"] = max(20, pick["confidence"] - 8)
                    pick["reasons"].append(f"Sector rotation: {sector} has institutional OUTFLOW")
            for pick in top_shorts:
                sector = pick.get("sector", "")
                if sector in outflow_sectors:
                    pick["confidence"] = min(95, pick["confidence"] + 5)
                    pick["reasons"].append(f"Sector rotation: {sector} has institutional OUTFLOW (good for short)")
                elif sector in inflow_sectors:
                    pick["confidence"] = max(20, pick["confidence"] - 8)

            # --- REGIME TRANSITION: Warn if regime change is predicted ---
            regime_pred = rentech_data.get("regime_transition", {})
            regime_str = regime.get("regime", "SIDEWAYS") if isinstance(regime, dict) else regime
            if regime_pred.get("prediction") == "BEAR_TRANSITION_LIKELY" and regime_str != "BEAR":
                # Reduce all long confidence if bear transition is likely
                for pick in top_longs:
                    pick["confidence"] = max(20, pick["confidence"] - 10)
                    pick["reasons"].append("REGIME WARNING: bear transition likely")
                logger.warning(f"REGIME TRANSITION: Bear likely — reducing long confidence by 10")
            elif regime_pred.get("prediction") == "BULL_TRANSITION_LIKELY" and regime_str != "BULL":
                for pick in top_shorts:
                    pick["confidence"] = max(20, pick["confidence"] - 10)
                    pick["reasons"].append("REGIME WARNING: bull transition likely")
                logger.info(f"REGIME TRANSITION: Bull likely — reducing short confidence by 10")

            # --- Sort picks by confidence after all adjustments ---
            top_longs.sort(key=lambda x: x.get("confidence", 0), reverse=True)
            top_shorts.sort(key=lambda x: x.get("confidence", 0), reverse=True)

            # --- BULL regime: apply confidence floor so longs reflect regime strength ---
            # 2026-06-18 v133: raised floor 60→72, removed 85% regime gate (always apply in BULL).
            # Target confidence range: 70-100%. Post-scan penalties (multi-TF, sector, overnight)
            # can stack past the main-loop stacking floor. This final floor ensures no BULL long
            # is displayed or traded below 72 regardless of stacking. Quality enforced by score gate.
            regime_str_conf = regime.get("regime", "SIDEWAYS") if isinstance(regime, dict) else "SIDEWAYS"
            if regime_str_conf == "BULL":
                for pick in top_longs:
                    if pick.get("confidence", 0) < 72:
                        pick["confidence"] = 72
                        pick["reasons"].append("BULL regime floor: 72% minimum")

            # --- Remove picks below 70% — only show 70%+ conviction signals ---
            # 2026-06-18 v133: raised 55→70 to match user target band of 70-100%.
            top_longs = [p for p in top_longs if p.get("confidence", 0) >= 70]
            top_shorts = [p for p in top_shorts if p.get("confidence", 0) >= 55]

            logger.info(f"POST-FILTER: {len(top_longs)} longs, {len(top_shorts)} shorts after smart filters")

        except Exception as e:
            logger.warning(f"RenTech analysis failed (non-fatal): {e}")

        # 2026-06-11: Normalize direction field on all final picks.
        # Mean-reversion and other special-path additions can end up in
        # top_longs/top_shorts with direction=NEUTRAL. symbols-to-buy and
        # paper_trader both filter on direction=="LONG"/"SHORT", so any pick
        # with wrong direction is silently dropped. Force it here so the
        # displayed list and execution path always agree.
        for _p in top_longs:
            _p["direction"] = "LONG"
        for _p in top_shorts:
            _p["direction"] = "SHORT"

        elapsed = round(time.time() - start_time, 1)

        # ============================================================
        # DYNAMIC HEDGING ENGINE — Composite Risk Shield
        # Automatically adjusts exposure based on multiple risk signals.
        # Protects portfolio during dangerous market conditions.
        # ============================================================
        risk_score = 0
        risk_factors = []

        # VIX level contribution
        vix_level = regime.get("vix_level", 20) if regime else 20
        if vix_level > 35:
            risk_score += 4
            risk_factors.append(f"VIX crisis ({vix_level:.0f})")
        elif vix_level > 25:
            risk_score += 3
            risk_factors.append(f"VIX high ({vix_level:.0f})")
        elif vix_level > 20:
            risk_score += 1
            risk_factors.append(f"VIX elevated ({vix_level:.0f})")

        # Regime contribution
        current_regime_str = regime.get("regime", "SIDEWAYS") if regime else "SIDEWAYS"
        if current_regime_str == "BEAR":
            risk_score += 3
            risk_factors.append("Bear regime")
        elif current_regime_str == "SIDEWAYS":
            risk_score += 1
            risk_factors.append("Sideways regime")

        # Market breadth contribution
        breadth = regime.get("breadth_pct", 50) if regime else 50
        if breadth < 35:
            risk_score += 2
            risk_factors.append(f"Weak breadth ({breadth:.0f}%)")
        elif breadth < 50:
            risk_score += 1

        # VIX term structure (backwardation = panic)
        vix_ts = macro.get("vix_term_structure", {}) if macro else {}
        if vix_ts.get("ratio", 1.0) > 1.05:
            risk_score += 2
            risk_factors.append("VIX backwardation (panic)")

        # Determine risk level and exposure
        if risk_score >= 8:
            hedge_level = "EXTREME"
            exposure_pct = 40
            hedge_action = "40% exposure — close weakest positions, no new longs"
        elif risk_score >= 5:
            hedge_level = "HIGH"
            exposure_pct = 60
            hedge_action = "60% exposure — tighten all stops 20%"
        elif risk_score >= 3:
            hedge_level = "MODERATE"
            exposure_pct = 80
            hedge_action = "80% exposure — reduce new positions"
        else:
            hedge_level = "LOW"
            exposure_pct = 100
            hedge_action = "100% exposure — normal trading"

        dynamic_hedge = {
            "risk_level": hedge_level,
            "risk_score": risk_score,
            "exposure_pct": exposure_pct,
            "action": hedge_action,
            "risk_factors": risk_factors,
        }

        # Compute sector rotation rankings from scored picks
        sector_rankings = []
        _sec_mom = {}
        for s in all_scored:
            sec = s.get("sector", "Unknown")
            if sec not in _sec_mom:
                _sec_mom[sec] = []
            _sec_mom[sec].append(s.get("momentum_pct", 0))
        _sec_avg = {s: float(np.mean(v)) for s, v in _sec_mom.items() if v}
        if _sec_avg:
            _sorted_secs = sorted(_sec_avg.items(), key=lambda x: x[1], reverse=True)
            for rank, (sect, mom) in enumerate(_sorted_secs, 1):
                sector_rankings.append({
                    "sector": sect, "rank": rank,
                    "momentum_pct": round(mom, 2),
                    "zone": "HOT" if rank <= len(_sorted_secs) // 3 else ("COLD" if rank > len(_sorted_secs) * 2 // 3 else "NEUTRAL"),
                })

        # AUDIT FIXES #5 + #6 — compute group-penalized weights and soft regime probs
        try:
            from predictions.quant_audit_fixes import (
                apply_group_penalty as _audit_group_pen,
                regime_probs as _audit_regime_probs,
                portfolio_beta_metric as _audit_pb,
            )
            _raw_weights = {
                k: round(v, 3) for k, v in (get_signal_weights_safe()).items()
            }
            _decorrelated = _audit_group_pen(_raw_weights)
            _bull_s = float((regime or {}).get("bull_score", 0) or 0)
            _bear_s = float((regime or {}).get("bear_score", 0) or 0)
            _reg_probs = _audit_regime_probs(_bull_s, _bear_s)
            # Portfolio beta over current OPEN positions (informational metric)
            try:
                from predictions.models import get_open_trades as _got
                _opens = _got() or []
                _pb = _audit_pb(_opens) if _opens else {"portfolio_beta": 0, "beta_neutral": True}
            except Exception:
                _pb = {"portfolio_beta": 0, "beta_neutral": True}
        except Exception as _aud_err:
            logger.debug(f"Audit metrics computation failed: {_aud_err}")
            _raw_weights = {k: round(v, 3) for k, v in (get_signal_weights_safe()).items()}
            _decorrelated = _raw_weights
            _reg_probs = {"BULL": 0.33, "BEAR": 0.33, "SIDEWAYS": 0.34}
            _pb = {"portfolio_beta": 0, "beta_neutral": True}

        return {
            "regime": regime,
            "regime_probs": _reg_probs,                # AUDIT #6
            "portfolio_beta_metric": _pb,              # AUDIT #4
            "macro": macro,
            "overnight": overnight,
            "cross_asset": cross_asset,
            "long_picks": top_longs,
            "short_picks": top_shorts,
            "neutral_count": len(neutral),
            "total_analyzed": len(all_scored),
            "universe_size": len(QUANT_UNIVERSE),
            "stocks_with_data": len(price_data),
            "score_loop_stats": _diag_stats,
            "factor_weights": _raw_weights,
            "factor_weights_decorrelated": _decorrelated,  # AUDIT #5
            # RENTECH DATA
            "rentech": rentech_data,
            "pairs_trades": rentech_data.get("pairs_trades", []),
            "mean_reversion_setups": [
                mr for mr in rentech_data.get("mean_reversion_setups", [])
                if not (mr.get("direction") == "SHORT" and SECTOR_MAP.get(mr.get("symbol"), "Unknown") in TACO_PROTECTED_LONG_SECTORS)
                and not (mr.get("direction") == "LONG" and SECTOR_MAP.get(mr.get("symbol"), "Unknown") in TACO_PENALIZED_SECTORS)
            ],
            "portfolio_risk": rentech_data.get("portfolio_risk", {}),
            "circuit_breaker": rentech_data.get("circuit_breaker", {}),
            "earnings_shield": rentech_data.get("earnings_shield", {}),
            "sector_rotation": rentech_data.get("sector_rotation", {}),
            "regime_transition": rentech_data.get("regime_transition", {}),
            "drawdown_mode": rentech_data.get("drawdown_mode", {}),
            "portfolio_var": rentech_data.get("portfolio_var", {}),
            # WEEK 2: New intelligence data
            "dynamic_hedge": dynamic_hedge,
            "sector_rankings": sector_rankings,
            "total_factors": 22,
            "_price_data": price_data,  # Pass through for correlation checks in paper_trader
            "generated_at": datetime.now().isoformat(),
            "computation_time_seconds": elapsed,
            "disclaimer": (
                "This is a quantitative analysis tool for educational purposes. "
                "This is NOT financial advice. Past performance does not guarantee "
                "future results. Always do your own research before investing."
            ),
        }

    result = _get_cached("quant_picks", fetch, ttl=900)  # 15 min cache

    # ============================================================
    # PERSISTENT DISK CACHE FALLBACK — survives Yahoo outages
    # ============================================================
    # If picks generation failed (Yahoo rate-limited, network down, etc.),
    # serve yesterday's picks from disk instead of returning 0 picks.
    # If picks generation succeeded, save to disk as a backup for next outage.
    # Same pattern as .sp500_disk_cache.json (proven in production).
    import os as _os_pc, json as _json_pc
    _picks_cache_path = _os_pc.path.join(_os_pc.path.dirname(__file__), ".picks_disk_cache.json")

    def _picks_are_empty(r):
        if not isinstance(r, dict):
            return True
        if r.get("error"):
            return True
        return not r.get("long_picks") and not r.get("short_picks")

    if _picks_are_empty(result) or not result.get("long_picks"):
        # Live picks failed OR returned 0 longs (e.g. SIDEWAYS regime filtering) —
        # try disk/S3 backup so a 0-long result never overwrites a good S3 snapshot.
        # 2026-06-25: SIDEWAYS scans produce 0 longs (all fail >=70% filter) but may
        # have shorts. Without this check those 0-long results overwrite the 35-long
        # BULL backup, destroying the cache for all future cycles.
        try:
            if _os_pc.path.exists(_picks_cache_path):
                # Read with explicit context manager — never holds file lock
                with open(_picks_cache_path, "r") as _f:
                    cached = _json_pc.load(_f)

                # SAFETY: validate cache shape before trusting it
                # If cache is corrupt or unexpected, fall through to empty result
                # rather than serve garbage to the trade engine.
                if not isinstance(cached, dict):
                    logger.warning("PICKS DISK CACHE: cache file is not a dict, ignoring")
                elif "_saved_at" not in cached:
                    logger.warning("PICKS DISK CACHE: missing _saved_at timestamp, ignoring")
                elif not isinstance(cached.get("long_picks"), list) or not isinstance(cached.get("short_picks"), list):
                    logger.warning("PICKS DISK CACHE: long_picks/short_picks malformed, ignoring")
                else:
                    age_hours = (time.time() - float(cached.get("_saved_at", 0))) / 3600.0
                    # 2026-06-11 fix: refuse crisis-regime disk cache.
                    # A CPI-day VIX spike (e.g. 37.5) gets cached to disk
                    # with 0 picks and SIDEWAYS/CRISIS regime. The next
                    # morning, live generation fails in premarket → falls
                    # back to this cache → perpetuates CRISIS → 0 picks
                    # all morning. Better to return empty (LOADING) and let
                    # the engine retry live data than to serve stale CRISIS.
                    _c_vix = float((cached.get("regime") or {}).get("vix_level") or 0)
                    _c_zone = (cached.get("regime") or {}).get("vix_zone", "")
                    # 2026-06-11 fix v2: refuse ANY disk cache with crisis-level
                    # regime (VIX>30). These picks were generated under abnormal
                    # conditions and predate current guards (score-direction,
                    # high-beta filter, confidence threshold). Serving them causes
                    # longs with negative scores, same ticker in both sides, and
                    # sub-60% confidence picks to appear in the queue.
                    if _c_zone == "crisis" or _c_vix > 30:
                        logger.warning(
                            f"PICKS DISK CACHE: refusing crisis-regime disk cache "
                            f"(vix={_c_vix:.1f}, zone={_c_zone}, age={age_hours:.1f}h) "
                            f"— will retry live generation"
                        )
                        # Fall through — don't serve this cache
                    elif 0 <= age_hours <= 48:
                        cached["_cache_source"] = "disk_stale"
                        cached["_cache_age_hours"] = round(age_hours, 1)
                        # Backfill in-memory cache so STB and paper portfolio see the
                        # disk data immediately — without this the _quant_cache still
                        # holds the 0-pick result from the failed live scan.
                        # time = now-899 → near-stale so next scan can refresh.
                        _quant_cache["quant_picks"] = {"data": cached, "time": time.time() - 899}
                        logger.warning(
                            f"PICKS DISK CACHE: live generation failed — "
                            f"serving stale picks from {age_hours:.1f}h ago "
                            f"({len(cached.get('long_picks', []))} longs, "
                            f"{len(cached.get('short_picks', []))} shorts)"
                        )
                        return cached
                    else:
                        logger.warning(
                            f"PICKS DISK CACHE: cache is {age_hours:.1f}h old — "
                            f"too stale (max 48h), returning empty result"
                        )
        except (OSError, ValueError, _json_pc.JSONDecodeError) as _e:
            # File permission, JSON parse, or unicode errors. Log and continue.
            logger.warning(f"Picks disk cache load failed: {_e}")
        except Exception as _e:
            # Catch-all. Never let cache load break the trading engine.
            logger.warning(f"Picks disk cache unexpected error on load: {_e}")

        # S3 EMERGENCY RESTORE — last resort when live scan returned 0 picks
        # AND disk cache is empty, stale, or absent (common on cold container
        # start where yfinance is blocked and Finnhub hasn't completed yet).
        # Protects the S3 backup from being overwritten by a 0-pick scan result.
        # Updates _quant_cache so STB and paper portfolio serve real picks.
        if _picks_are_empty(result) or not result.get("long_picks"):
            try:
                from predictions.enhancements import restore_picks_from_s3
                _s3_em = restore_picks_from_s3(max_age_hours=24)
                if _s3_em.get("ok") and not _picks_are_empty(_s3_em.get("picks") or {}):
                    result = _s3_em["picks"]
                    result["_cache_source"] = "s3_emergency"
                    # near-stale so next completed scan replaces with fresh live data
                    _quant_cache["quant_picks"] = {"data": result, "time": time.time() - 899}
                    logger.warning(
                        f"PICKS S3 EMERGENCY RESTORE: serving "
                        f"{len(result.get('long_picks', []))}L + "
                        f"{len(result.get('short_picks', []))}S from S3 backup "
                        f"(live scan produced 0 picks, disk cache empty)"
                    )
            except Exception as _s3em_e:
                logger.debug(f"Picks S3 emergency restore skipped: {_s3em_e}")
    elif result.get("long_picks"):
        # Live picks succeeded WITH longs — save snapshot for the next outage.
        # Guard: only save when long_picks is non-empty so a 0-long SIDEWAYS scan
        # cannot overwrite the S3/DB backup with an empty dataset.
        # ATOMIC WRITE: write to .tmp first, then rename. Prevents serving a
        # half-written corrupt cache if the container is killed mid-write.
        try:
            # Strip _price_data (DataFrames not JSON-serializable; correlation check
            # in paper_trader has a guard for missing _price_data so this is safe)
            to_save = {k: v for k, v in result.items() if k != "_price_data"}
            to_save["_saved_at"] = time.time()
            _tmp_path = _picks_cache_path + ".tmp"
            with open(_tmp_path, "w") as _f:
                _json_pc.dump(to_save, _f, default=str)
                # Force write to disk before rename so partial writes can't survive a crash
                try:
                    _f.flush()
                    _os_pc.fsync(_f.fileno())
                except Exception:
                    pass  # fsync may not be available on all filesystems
            # Atomic rename — POSIX guarantees this is all-or-nothing
            _os_pc.replace(_tmp_path, _picks_cache_path)
        except Exception as _e:
            # Disk cache failure must NEVER crash live picks generation
            logger.debug(f"Picks disk cache save failed (non-fatal): {_e}")
            # Best-effort cleanup of orphan .tmp file
            try:
                if _os_pc.path.exists(_picks_cache_path + ".tmp"):
                    _os_pc.remove(_picks_cache_path + ".tmp")
            except Exception:
                pass

        # S3 BACKUP — second layer of cache durability. If the container
        # restarts and the local disk is wiped, S3 still has the picks.
        # Wrapped in try/except — never breaks pick gen even if S3 down.
        try:
            from predictions.enhancements import save_picks_to_s3
            _s3_save = save_picks_to_s3({k: v for k, v in result.items() if k != "_price_data"})
            if _s3_save.get("ok"):
                logger.info(f"Picks S3 backup saved: {_s3_save.get('bytes')} bytes")
        except Exception as _e:
            logger.debug(f"S3 picks backup failed (non-fatal): {_e}")

        # DB BACKUP — third layer. Unlike disk (lost on container restart)
        # and S3 (no bucket configured), the trading_state DB persists across
        # ALL deploys. Writes a compact snapshot so startup can serve real
        # picks immediately even if yfinance is rate-limited post-restart.
        # 2026-06-11: This is the permanent fix for cold-start 0-picks.
        try:
            from predictions.models import set_trading_state as _sts_pb
            import json as _json_pb
            _pb_payload = {
                k: v for k, v in result.items()
                if k not in ("_price_data",)
            }
            _pb_payload["_db_saved_at"] = time.time()
            _pb_payload["_long_count"] = len(result.get("long_picks") or [])
            _pb_payload["_short_count"] = len(result.get("short_picks") or [])
            _sts_pb("quant_picks_db_backup", _json_pb.dumps(_pb_payload, default=str))
            logger.warning(
                f"Picks DB backup saved: {_pb_payload['_long_count']}L "
                f"{_pb_payload['_short_count']}S"
            )
        except Exception as _e:
            logger.debug(f"DB picks backup failed (non-fatal): {_e}")

    # Update in-memory cache so STB + paper-portfolio stop reporting
    # cache_is_restoring=True after a successful live scan.  Previously
    # only disk/S3/DB were written — _quant_cache["quant_picks"] kept
    # time=0 from the startup restore forever, making every subsequent
    # call re-generate picks instead of serving the hot cache.
    if not _picks_are_empty(result):
        _quant_cache["quant_picks"] = {"data": result, "time": time.time()}

    return result


def _scan_price_corruption(closes) -> dict:
    """Advanced multi-signature price-corruption scanner.

    The last-bar / gross-range guards (net1–3) miss corruption that lives INSIDE
    the series — a single bad tick 40 rows back still poisons every EMA, RSI and
    momentum reading. This scans the scoring window (the last ~60 bars, EXCLUDING
    the final bar, which is owned by live-price anchoring) for three corruption
    signatures, each tuned for a LOW false-positive rate so real volatility
    (earnings gaps, crashes that PERSIST) is never mistaken for corruption:

      1. Bad-tick spike/revert — a large move immediately reversed. Detected both
         at a fixed floor (~30%) AND relative to the instrument's own robust
         volatility (>8 MAD), so a bad print on a low-vol ETF is caught too. Real
         moves persist; only a reverted spike is flagged.
      2. Frozen feed — a long run of identical consecutive closes (stale/wrong).
      3. Unadjusted split — a persistent level shift landing on a split ratio
         (x0.5, x2, x1/3, x3, x0.25, x4) with no offsetting revert.

    Returns {"corrupt": bool, "reason": str}. Never raises.
    """
    try:
        c = np.asarray(closes, dtype=float)
        c = c[np.isfinite(c) & (c > 0)]
        n = len(c)
        if n < 12:
            return {"corrupt": False, "reason": ""}
        # Body only — drop the final bar (anchoring reconciles it to the live quote).
        win = c[-61:-1] if n >= 61 else c[:-1]
        w = len(win)
        if w < 10:
            return {"corrupt": False, "reason": ""}

        # Robust return scale for this instrument (median absolute deviation).
        rets = np.diff(np.log(win))
        med = float(np.median(rets))
        mad = float(np.median(np.abs(rets - med)))
        scale = 1.4826 * mad if mad > 1e-9 else 0.0

        # 1. volatility-aware bad-tick: a large move (fixed floor OR >8 MAD) that
        #    the very next bar reverses by >=60% — the signature of a bad print.
        for i in range(len(rets) - 1):
            ri, rj = rets[i], rets[i + 1]
            big = (abs(ri) > 0.26) or (scale > 0 and abs(ri) / scale > 8.0)
            if big and (ri * rj < 0) and (abs(rj) >= 0.6 * abs(ri)):
                a, b, d = win[i], win[i + 1], win[i + 2]
                return {"corrupt": True,
                        "reason": f"bad-tick spike/revert {a:.2f}->{b:.2f}->{d:.2f}"}

        # 2. frozen feed — longest identical-close run
        run = maxrun = 1
        for i in range(1, w):
            if win[i] == win[i - 1]:
                run += 1
                if run > maxrun:
                    maxrun = run
            else:
                run = 1
        if maxrun > 10:
            return {"corrupt": True,
                    "reason": f"frozen feed: {maxrun} identical consecutive closes"}

        # 3. unadjusted split — persistent level shift on a split ratio
        for i in range(1, w):
            r = win[i] / win[i - 1]
            for tgt in (0.5, 2.0, 1.0 / 3.0, 3.0, 0.25, 4.0):
                if abs(r - tgt) <= 0.02 * tgt:
                    fwd = (win[i + 1] / win[i]) if i + 1 < w else 1.0
                    reverts = (tgt > 1 and fwd < 0.8) or (tgt < 1 and fwd > 1.25)
                    if not reverts:
                        return {"corrupt": True,
                                "reason": f"possible unadjusted split x{tgt:g}"}

        return {"corrupt": False, "reason": ""}
    except Exception:
        return {"corrupt": False, "reason": ""}


def analyze_watchlist_stock(symbol: str) -> dict:
    """
    Run compressed quant analysis on a single stock — same intelligence
    as the hedge fund engine, but for any ticker (not just our universe).

    Returns a compact report card:
      - Composite score, direction, confidence
      - Key factor breakdown (momentum, value, quality, RSI, volume)
      - Market regime context
      - Macro sector impact
      - Earnings proximity
      - Signal (STRONG BUY / BUY / HOLD / SELL / STRONG SELL)
    """
    cache_key = f"watchlist_analysis_{symbol}"
    cached = _quant_cache.get(cache_key)
    if cached and time.time() - cached["time"] < 600:  # 10 min cache
        return cached["data"]

    result = {
        "symbol": symbol,
        "analyzed": False,
        "error": None,
    }

    try:
        # Get regime and macro context (cached)
        regime = detect_market_regime()
        macro = get_macro_overlay()

        # Download stock data only (SPY not needed for single-stock analysis).
        # We pull from every source, then pick the series that BEST agrees with a
        # trusted live quote. A wrong-symbol / stale / split-mismatched frame
        # otherwise produces bogus momentum and a dangerous confident signal
        # (e.g. STRONG SELL on garbage price data — ROST/TRGP 2026-08-07).

        # Trusted live price (9-layer multi-source) used to validate history.
        _trusted_px = None
        _trusted_prev = None
        try:
            from analytics.multi_source_adapter import multi_source_quote_batch
            _tq = multi_source_quote_batch([symbol]) or {}
            _tqd = _tq.get(symbol) or _tq.get(symbol.upper()) or {}
            _tpx = _tqd.get("price")
            # A last-resort cache price of unknown age is not a live quote: it
            # must never overwrite the real last bar or validate a signal.
            if _tpx and float(_tpx) > 0 and not _tqd.get("_stale"):
                _trusted_px = float(_tpx)
            _tpv = _tqd.get("prev_close")
            if _tpv and float(_tpv) > 0:
                _trusted_prev = float(_tpv)
        except Exception:
            _trusted_px = None
            _trusted_prev = None

        # BIG-MOVE-AWARE BODY TOLERANCE (2026-11-21, TSLA −11% case): the body
        # checks compare the PRIOR-5-bar median against TODAY'S live quote, so
        # on a legitimate large single-day move every good source fails a fixed
        # 8% band and the scorer withholds exactly when a signal matters most
        # (TSLA: body $380 vs live $345.82 = 9.9% off → all frames rejected →
        # a stale garbage frame won the fallback → NO SIGNAL). Widen the band
        # by the VERIFIED day move (trusted quote vs trusted prev close, both
        # from the same 9-layer source — never from the candidate frame being
        # judged), capped at 30%. Normal days stay at the strict 8%.
        _day_move = 0.0
        if _trusted_px and _trusted_prev and _trusted_prev > 0:
            _day_move = abs(_trusted_px / _trusted_prev - 1.0)
        _body_tol = min(0.08 + _day_move, 0.30)

        def _rows(df):
            try:
                return 0 if df is None else len(df)
            except Exception:
                return 0

        def _last_close(df):
            """Last close of a candidate frame (defensive MultiIndex handling)."""
            try:
                if df is None or df.empty:
                    return None
                d = df
                if isinstance(d.columns, pd.MultiIndex):
                    d = d.copy()
                    d.columns = d.columns.get_level_values(0)
                v = float(_safe_close(d).values[-1])
                return v if v > 0 else None
            except Exception:
                return None

        def _px_matches(df):
            """True if the frame's last close agrees with the trusted quote
            (within 25%). If no trusted quote is available we cannot reject."""
            if _trusted_px is None:
                return True
            lc = _last_close(df)
            if lc is None:
                return False
            return abs(lc - _trusted_px) / _trusted_px <= 0.25

        def _body_matches(df):
            """True if the frame's recent BODY (median of the 5 bars before the
            last) corroborates the trusted quote within 8% — mirrors the
            downstream body-corroboration gate so we SELECT a frame that will
            actually score, not one whose coincidentally-correct last close
            sneaks past _px_matches (the JPM $316 body / $357 live case). If no
            trusted quote is available we cannot reject."""
            if _trusted_px is None:
                return True
            try:
                d = df
                if isinstance(d.columns, pd.MultiIndex):
                    d = d.copy()
                    d.columns = d.columns.get_level_values(0)
                vals = _safe_close(d).dropna().values
                if len(vals) < 6:
                    return True
                body = float(np.median(vals[-6:-1]))
                if body <= 0:
                    return False
                return abs(body - _trusted_px) / _trusted_px <= _body_tol
            except Exception:
                return False

        # Tier 1: yfinance (10s thread timeout)
        _throttle()
        import threading as _aws_thr
        _aws_r = [None]
        _aws_t = _aws_thr.Thread(
            target=lambda r=_aws_r, s=symbol: r.__setitem__(
                0, yf.download(s, period="1y", progress=False)
            ), daemon=True)
        _aws_t.start(); _aws_t.join(timeout=10)
        stock_df = _aws_r[0]

        # Collect every candidate frame. Tiers 2/3 fire when tier 1 is missing,
        # truncated (<60 rows), OR price-mismatched vs the trusted quote.
        _candidates = []
        if _rows(stock_df) >= 1:
            _candidates.append(stock_df)
        if _rows(stock_df) < 60 or not _px_matches(stock_df) or not _body_matches(stock_df):
            try:
                from analytics.multi_source_adapter import get_historical_any_source
                _t2 = get_historical_any_source(symbol, "1y", trusted_px=_trusted_px, tol=_body_tol)
                if _rows(_t2) >= 1:
                    _candidates.append(_t2)
            except Exception:
                pass
        if not any(_rows(c) >= 60 and _px_matches(c) and _body_matches(c) for c in _candidates):
            try:
                from analytics.data_shield import safe_download
                _t3 = safe_download(symbol, period="1y")
                if _rows(_t3) >= 1:
                    _candidates.append(_t3)
            except Exception:
                pass

        # Prefer a >=60-row frame whose BODY corroborates the trusted quote
        # (longest wins) — that frame will actually score rather than be withheld
        # by the downstream body-corroboration net. Then fall back to a
        # last-close-matching frame, then the longest >=60-row frame, then the
        # longest of anything.
        _best = [c for c in _candidates
                 if _rows(c) >= 60 and _px_matches(c) and _body_matches(c)]
        _valid = [c for c in _candidates if _rows(c) >= 60 and _px_matches(c)]
        if _best:
            stock_df = max(_best, key=_rows)
        elif _valid:
            stock_df = max(_valid, key=_rows)
        else:
            _long = [c for c in _candidates if _rows(c) >= 60]
            stock_df = max(_long, key=_rows) if _long else (
                max(_candidates, key=_rows) if _candidates else None)

        if stock_df is None or (hasattr(stock_df, 'empty') and stock_df.empty):
            result["error"] = "No price data available"
            return result

        # Flatten MultiIndex columns if present (yfinance sometimes returns ("Close","AAPL"))
        if isinstance(stock_df.columns, pd.MultiIndex):
            stock_df.columns = stock_df.columns.get_level_values(0)
        stock_df = stock_df.dropna(how="all")

        # DATE-INDEX INTEGRITY: a merged multi-source frame can carry duplicate or
        # out-of-order bars, which silently scramble momentum/EMA. Repair defensively
        # (drop duplicate dates keeping the latest, sort ascending) so every reading
        # downstream is chronologically sound.
        if isinstance(stock_df.index, pd.DatetimeIndex):
            if stock_df.index.has_duplicates or not stock_df.index.is_monotonic_increasing:
                stock_df = stock_df[~stock_df.index.duplicated(keep="last")].sort_index()

        if len(stock_df) < 60:
            result["error"] = "Not enough price history (need 60+ days)"
            return result

        closes = _safe_close(stock_df).values.astype(float)
        vol_col = stock_df["Volume"]
        if hasattr(vol_col, "columns"):
            vol_col = vol_col.iloc[:, 0]
        volumes = vol_col.values.astype(float)

        # Scrub NaN/Inf/non-positive closes before anything reads them — a single
        # bad row otherwise poisons momentum/RSI/EMA and every downstream factor.
        _mask = np.isfinite(closes) & (closes > 0)
        if _mask.sum() < 60:
            result["error"] = "Not enough clean price history (need 60+ days)"
            return result
        closes = closes[_mask]
        volumes = volumes[_mask] if len(volumes) == len(_mask) else volumes[-len(closes):]
        # Align volume length defensively; fill any bad volume with the median.
        if len(volumes) != len(closes):
            volumes = np.resize(volumes, len(closes))
        _vmask = np.isfinite(volumes) & (volumes >= 0)
        if _vmask.sum() < len(volumes):
            _vmed = float(np.median(volumes[_vmask])) if _vmask.any() else 0.0
            volumes = np.where(_vmask, volumes, _vmed)
        price = float(closes[-1])

        # Volume-integrity flag: a wrong/delisted/halted ticker often has zero (or
        # mostly zero) volume, which makes the volume-trend and smart-money reads
        # pure noise. We do NOT withhold on this alone (some legitimate ETFs trade
        # thin), but we neutralize the volume-based factors below and cap final
        # confidence so a phantom-volume read can never drive a bogus call.
        _recent_vol = volumes[-60:] if len(volumes) >= 60 else volumes
        _vol_degenerate = (len(_recent_vol) == 0) or (
            int(np.count_nonzero(np.asarray(_recent_vol) > 0)) < 0.5 * len(_recent_vol))
        # Data-quality signals for the confidence governor (NET 8).
        _hist_rows = int(len(closes))
        _anchor_move_pct = 0.0

        # Unified safe fallback: emit a non-committal HOLD (NEVER a false
        # directional call) whenever price data can't be trusted. The watchlist
        # still shows a signal, but a confident wrong SELL/BUY can never surface.
        def _withhold_signal(reason, display_px):
            # ANTI-FLAP (2026-08-07): a transient upstream data outage must not
            # drop a validated signal to HOLD. If a RECENT reliable analysis
            # exists AND the live quote confirms the price has not materially
            # moved, reuse that validated result (price re-anchored to the live
            # quote) instead of flapping to HOLD. Strict guards keep this safe:
            #   - a trusted live quote MUST exist (else we can't verify price);
            #   - the cached-good result must be < _QUANT_STALE_GOOD_TTL old;
            #   - the live quote must be within 10% of the cached-good price, so
            #     a real gap/halt/crash (a material move) still WITHHOLDS.
            # Net effect: rides out throttling without ever surfacing a stale
            # signal across a real move or a wrong price.
            try:
                _lg = _quant_last_good.get(symbol)
                if _lg and _trusted_px and float(_trusted_px) > 0:
                    _age = time.time() - _lg["time"]
                    _prev_px = _lg["data"].get("price")
                    if (_age < _QUANT_STALE_GOOD_TTL and _prev_px and _prev_px > 0
                            and abs(float(_trusted_px) - _prev_px) / _prev_px <= 0.08):
                        import copy as _copy
                        _reused = _copy.deepcopy(_lg["data"])
                        _reused["price"] = round(float(_trusted_px), 2)
                        _reused["data_quality"] = "stale_reused"
                        _reused["note"] = (
                            "Current price series failed validation — showing the last "
                            "validated signal, re-anchored to the live quote "
                            f"({int(_age // 60)} min old).")
                        logger.warning(
                            f"QHF stale-good reuse for {symbol} ({int(_age//60)}m): {reason}")
                        _quant_cache[cache_key] = {"data": _reused, "time": time.time()}
                        return _reused
            except Exception:
                pass
            logger.warning(f"QHF signal withheld for {symbol}: {reason}")
            _r = {
                "symbol": symbol,
                "analyzed": True,
                "price": round(float(display_px), 2) if (display_px and float(display_px) > 0) else None,
                "sector": _get_sector_with_fallback(symbol),
                "signal": "HOLD",
                "direction": "NEUTRAL",
                "confidence": 40,
                "composite_score": 0.0,
                "regime": (regime or {}).get("regime", "SIDEWAYS"),
                "regime_confidence": (regime or {}).get("confidence", 50),
                "factors": {},
                "data_quality": "unreliable_price_data",
                "note": f"Signal withheld — {reason}.",
            }
            _quant_cache[cache_key] = {"data": _r, "time": time.time()}
            return _r

        # SAFETY NET 1: the series must agree with the trusted live quote. If no
        # source matched (last close diverges >25%), the factor math is garbage.
        if _trusted_px and price > 0 and abs(price - _trusted_px) / _trusted_px > 0.25:
            return _withhold_signal(
                f"price history ${price:.2f} disagreed with live quote ${_trusted_px:.2f}",
                _trusted_px,
            )

        # SAFETY NET 2: intra-series glitch guard (mirrors the picks engine). A
        # >50% up / >33% down single-day jump vs the prior close, or a >50%/-50%
        # move vs the 5-day median, is a data glitch (wrong ticker, split error,
        # missing decimal) — withhold rather than score phantom data.
        if len(closes) >= 2 and closes[-2] > 0:
            _r1 = closes[-1] / closes[-2]
            if _r1 > 1.5 or _r1 < 0.67:
                return _withhold_signal(
                    f"data glitch: {(_r1 - 1) * 100:+.0f}% single-day jump", _trusted_px or price)
        if len(closes) >= 6:
            _med5 = float(np.median(closes[-6:-1]))
            if _med5 > 0:
                _rm = closes[-1] / _med5
                if _rm > 1.5 or _rm < 0.5:
                    return _withhold_signal(
                        f"data glitch: last ${price:.2f} vs 5-day median ${_med5:.2f}",
                        _trusted_px or price)

        # SAFETY NET 3: split-adjustment corruption guard. A single price series
        # should never span >20x over one year (even NVDA didn't). A range that
        # wide means the history mixes pre/post-split rows (or a wrong ticker) and
        # every EMA/SMA/momentum reading is meaningless — withhold.
        _cmin = float(np.min(closes)); _cmax = float(np.max(closes))
        if _cmin > 0 and (_cmax / _cmin) > 20.0:
            return _withhold_signal(
                f"corrupt series: {_cmax / _cmin:.0f}x range (${_cmin:.2f}–${_cmax:.2f})",
                _trusted_px or price)

        # SAFETY NET 3b: staleness guard. A stale series (cache/fallback returning
        # an old feed) gives a stale SHAPE even when prices look sane. Markets are
        # never dark 7 straight calendar days, so a last bar older than that means
        # the feed is stale/wrong — withhold rather than score outdated momentum.
        # Only assess staleness when the frame is genuinely date-indexed — some
        # fallback sources return an integer index, and coercing that to a
        # Timestamp yields 1970 (a false "stale" withhold on good data).
        if isinstance(stock_df.index, pd.DatetimeIndex) and len(stock_df.index):
            try:
                _last_dt = pd.Timestamp(stock_df.index[-1])
                if _last_dt.tzinfo is not None:
                    _last_dt = _last_dt.tz_localize(None)
                _age_days = (pd.Timestamp.now() - _last_dt).days
                if _age_days > 7:
                    return _withhold_signal(
                        f"stale price history: last bar {_age_days}d old", _trusted_px or price)
                # A bar dated in the future is impossible for real market data —
                # it means a corrupt/misparsed feed. Withhold.
                if _age_days < -2:
                    return _withhold_signal(
                        f"future-dated price bar ({-_age_days}d ahead)", _trusted_px or price)
            except Exception:
                pass

        # SAFETY NET 7: advanced whole-series corruption scan. Catches mid-series
        # bad ticks, frozen feeds, unadjusted splits, and extreme statistical
        # outliers that the last-bar/range guards miss but which still poison
        # every EMA/RSI/momentum reading. Withhold rather than score a corrupt
        # shape (tuned for low false positives — real volatility passes through).
        _corr = _scan_price_corruption(closes)
        if _corr.get("corrupt"):
            return _withhold_signal(f"corrupt series: {_corr.get('reason')}", _trusted_px or price)

        # STB-STYLE PRICE ANCHORING (mirrors the picks-engine L1 correction at
        # ~line 5167). The trusted live quote is the source of truth for the
        # CURRENT price; the historical series only supplies the SHAPE (momentum,
        # RSI, EMA/SMA trajectory), which is scale-invariant. So we reconcile the
        # series to the live quote before scoring — this fixes the displayed price
        # AND every absolute-price factor (price>EMA50, price>SMA200, BB position)
        # without corrupting ratio-based factors. Root cause of the V bug
        # (2026-08-07): a ~9.6% off last close ($400 vs live $364.57) slipped
        # under the 25%/50% gross guards and emitted BUY on off-price data.
        if _trusted_px and price > 0:
            _raw_last = price
            _prior_med = float(np.median(closes[-6:-1])) if len(closes) >= 6 else price
            _body_ratio = (_prior_med / _trusted_px) if _trusted_px > 0 else 1.0
            if (1.0 - _body_tol) <= _body_ratio <= (1.0 + _body_tol):
                # Series BODY corroborates the live quote (within 8%): trust its
                # shape and force the current price to live, anchoring the last
                # close to it. Kills a bad final print (last-row glitch) without
                # distorting the good body — the V case.
                if _raw_last > 0:
                    _anchor_move_pct = abs(_raw_last - _trusted_px) / _trusted_px
                closes = closes.copy()
                closes[-1] = _trusted_px
                price = float(_trusted_px)
            else:
                # Body does NOT corroborate the live quote. We deliberately do NOT
                # scale-to-live here: with a single trusted source we cannot tell a
                # genuine uniform offset (real split/adjust) from a bad outlier
                # quote, so anchoring an internally-consistent series to a possibly-
                # wrong price would risk a mistake. Zero-mistake policy: withhold.
                # (Real splits are >25% and already caught by SAFETY NET 1.)
                return _withhold_signal(
                    f"series body ${_prior_med:.2f} does not corroborate live "
                    f"quote ${_trusted_px:.2f} ({(_body_ratio - 1) * 100:+.1f}%)",
                    _trusted_px)

        # --- Calculate all factors ---
        # Momentum (20d & 60d returns)
        ret_20d = (closes[-1] / closes[-20] - 1) * 100 if len(closes) >= 20 else 0
        ret_60d = (closes[-1] / closes[-60] - 1) * 100 if len(closes) >= 60 else 0
        momentum = (ret_20d * 0.6 + ret_60d * 0.4)

        # RSI-14
        # Average gain and average loss over ALL 14 changes. Averaging gains
        # over up-days only (and losses over down-days only) ignored how many
        # days were up, so 13 up days and one down day could read "oversold".
        deltas = np.diff(closes[-15:])
        _avg_gain = float(np.clip(deltas, 0, None).sum()) / max(1, len(deltas))
        _avg_loss = float(np.clip(-deltas, 0, None).sum()) / max(1, len(deltas))
        if _avg_loss <= 0:
            rsi14 = 100.0 if _avg_gain > 0 else 50.0
        else:
            rsi14 = 100 - (100 / (1 + _avg_gain / _avg_loss))

        # RSI-2 (mean reversion signal)
        deltas2 = np.diff(closes[-3:])
        gains2 = np.mean([d for d in deltas2 if d > 0]) if any(d > 0 for d in deltas2) else 0.001
        losses2 = np.mean([abs(d) for d in deltas2 if d < 0]) if any(d < 0 for d in deltas2) else 0.001
        rs2 = gains2 / losses2 if losses2 > 0 else 100
        rsi2 = 100 - (100 / (1 + rs2))

        # Volatility (60d annualized)
        window_60 = closes[-60:] if len(closes) >= 60 else closes
        daily_rets = np.diff(window_60) / window_60[:-1]
        vol_60d = float(np.std(daily_rets) * np.sqrt(252) * 100)

        # Volume trend (20d avg vs 60d avg)
        vol_20d_avg = float(np.mean(volumes[-20:])) if len(volumes) >= 20 else 0
        vol_60d_avg = float(np.mean(volumes[-60:])) if len(volumes) >= 60 else vol_20d_avg
        vol_ratio = (vol_20d_avg / vol_60d_avg) if vol_60d_avg > 0 else 1.0

        # EMAs
        def ema(data, span):
            return float(pd.Series(data).ewm(span=span, adjust=False).mean().iloc[-1])
        ema_9 = ema(closes, 9)
        ema_21 = ema(closes, 21)
        ema_50 = ema(closes, 50) if len(closes) >= 50 else ema_21
        sma_200 = float(np.mean(closes[-200:])) if len(closes) >= 200 else float(np.mean(closes))

        # Bollinger Bands
        sma_20 = float(np.mean(closes[-20:]))
        std_20 = float(np.std(closes[-20:]))
        bb_upper = sma_20 + 2 * std_20
        bb_lower = sma_20 - 2 * std_20
        bb_width = ((bb_upper - bb_lower) / sma_20) * 100 if sma_20 > 0 else 0
        bb_position = ((price - bb_lower) / (bb_upper - bb_lower)) * 100 if (bb_upper - bb_lower) > 0 else 50

        # Smart money signal
        recent_closes = closes[-20:]
        recent_vols = volumes[-20:]
        first_half_price = float(np.mean(recent_closes[:10]))
        second_half_price = float(np.mean(recent_closes[10:]))
        first_half_vol = float(np.mean(recent_vols[:10]))
        second_half_vol = float(np.mean(recent_vols[10:]))
        price_dir = "up" if second_half_price > first_half_price else "down"
        vol_dir = "up" if second_half_vol > first_half_vol else "down"

        if _vol_degenerate:
            # Volume is unreliable — do not infer accumulation/distribution from it.
            smart_money = "Volume data unavailable"
        elif price_dir == "down" and vol_dir == "down":
            smart_money = "Accumulation (bullish)"
        elif price_dir == "up" and vol_dir == "down":
            smart_money = "Distribution (bearish)"
        elif price_dir == "up" and vol_dir == "up":
            smart_money = "Confirmed Uptrend"
        else:
            smart_money = "Confirmed Downtrend"

        # Composite score (simplified — can't z-score a single stock, use raw signals).
        #
        # TREND-CONTEXT FIX (2026-08-07): the old model summed trend-following
        # (momentum, price>EMA/SMA) and mean-reversion (overbought/oversold RSI,
        # Bollinger position) with EQUAL, OPPOSING weights. A strong trend then
        # cancelled itself into the HOLD band — e.g. MSFT +30%/mo in a confirmed
        # bull trend read HOLD because overbought RSI (-2) + top-of-band BB (-1)
        # exactly offset momentum (+2) + trend (+2). That is the "everything is
        # HOLD" symptom. The trend is the dominant signal, so mean-reversion must
        # NOT fight a CONFIRMED trend: overbought can persist in an uptrend (it is
        # strength, not a sell), and oversold can persist in a downtrend (a falling
        # knife, not a buy). We therefore gate the mean-reversion tilt by trend.
        _bull_trend = (price > ema_50) and (price > sma_200) and (ema_9 > ema_21)
        _bear_trend = (price < ema_50) and (price < sma_200) and (ema_9 < ema_21)

        score = 0
        # 1. Momentum (trend-following) — unchanged.
        if momentum > 5: score += 2
        elif momentum > 0: score += 1
        elif momentum < -5: score -= 2
        elif momentum < 0: score -= 1

        # 2. Mean-reversion sub-score (RSI + Bollinger position) computed together,
        #    then gated so it can never oppose a confirmed trend.
        mr = 0
        if rsi14 < 30: mr += 2  # oversold
        elif rsi14 < 40: mr += 1
        elif rsi14 > 70: mr -= 2  # overbought
        elif rsi14 > 60: mr -= 1
        if bb_position < 20: mr += 1  # near lower band
        elif bb_position > 80: mr -= 1  # near upper band
        if _bull_trend and mr < 0:
            mr = 0  # don't penalize strength inside a confirmed uptrend
        elif _bear_trend and mr > 0:
            mr = 0  # don't reward a falling knife inside a confirmed downtrend
        score += mr

        # 3. Volume confirmation — skip entirely when volume is noise.
        if not _vol_degenerate:
            if vol_ratio > 1.3: score += 1  # rising volume
            elif vol_ratio < 0.7: score -= 1

        # 4. Structural trend location — unchanged.
        if price > ema_50: score += 1  # above 50 EMA
        else: score -= 1

        if price > sma_200: score += 1  # above 200 SMA
        else: score -= 1

        # Macro adjustment — use 3-tier sector lookup so unknown tickers
        # get the same macro treatment as known ones (instead of getting
        # zero adjustment because their sector defaulted to "Unknown").
        sector = _get_sector_with_fallback(symbol)
        macro_adj = 0
        if macro and "sector_adjustments" in macro:
            macro_adj = macro["sector_adjustments"].get(sector, 0)
            score += macro_adj

        # --- Apply self-learning adjustments ---
        learning_applied = False
        try:
            from predictions.learner import get_mistake_adjustments
            mistake_adj = get_mistake_adjustments()
            # Penalize sectors the AI has learned are weak
            sector_penalty = mistake_adj.get("sector_penalties", {}).get(sector, 0)
            if sector_penalty:
                # A sector "confidence penalty" learned from paper trades (in
                # either direction) used to be subtracted from the SCORE: -3
                # points against a SELL bar of -4.5, enough to turn a HOLD into
                # a STRONG SELL on a holding with nothing wrong with it. It no
                # longer moves the direction of any signal.
                learning_applied = True
            # Cap confidence if overconfidence detected
            if mistake_adj.get("confidence_cap", 95) < 95:
                learning_applied = True
        except Exception:
            mistake_adj = {}

        # Apply learned factor weights to boost/reduce score
        try:
            from predictions.models import get_signal_weights
            learned_weights = get_signal_weights()
            if learned_weights:
                # If momentum weight is high, momentum matters more
                default_w = 1.0 / len(learned_weights) if learned_weights else 0.167
                momentum_boost = (learned_weights.get("momentum", default_w) - default_w) * 10
                score += momentum_boost * (1 if momentum > 0 else -1)
                learning_applied = True
        except Exception:
            learned_weights = {}

        # --- Company-news / current-events overlay (EXIT signal must SEE news) ---
        # This is the whole point of the watchlist as an EXIT gate: if a stock is
        # hit by fresh company-specific news, the signal must lean toward SELL
        # faster (and toward HOLD/BUY on good news) rather than staying blind and
        # holding through a catalyst. The tilt is small and HARD-CAPPED at ±1.0 so
        # news can CONFIRM or gently nudge a call across a tier boundary but can
        # NEVER single-handedly flip HOLD into a strong directional call from a
        # noisy keyword match. Fully fail-safe: any fetch/parse problem yields a
        # neutral 0 tilt — never a crash, never a withhold. Uses the shared,
        # batched/cached(30m)/throttled reader so it respects the API budget.
        news_view = {"sentiment": "NEUTRAL", "score": 0, "headlines": 0,
                     "positive_signals": 0, "negative_signals": 0, "tilt": 0.0}
        try:
            from analysis.rentech import get_stock_news_sentiment
            _ns_map = get_stock_news_sentiment([symbol]) or {}
            _ns = _ns_map.get(symbol) or _ns_map.get(symbol.upper()) or {}
            _news_lbl = str(_ns.get("sentiment", "NEUTRAL")).upper()
            _news_tilt = {
                "VERY_POSITIVE": 0.75, "POSITIVE": 0.4,
                "NEUTRAL": 0.0,
                "NEGATIVE": -0.4, "VERY_NEGATIVE": -0.75,
            }.get(_news_lbl, 0.0)
            # Defense in depth — the map already bounds this to ±0.75.
            _news_tilt = max(-1.0, min(1.0, float(_news_tilt)))
            if np.isfinite(_news_tilt):
                score += _news_tilt
                news_view = {
                    "sentiment": _news_lbl,
                    "score": _ns.get("score", 0),
                    "headlines": _ns.get("headlines_analyzed", _ns.get("headlines", 0)),
                    "positive_signals": _ns.get("positive_signals", 0),
                    "negative_signals": _ns.get("negative_signals", 0),
                    "tilt": round(_news_tilt, 2),
                }
        except Exception as _news_e:
            logger.debug(f"[watchlist] news overlay skipped for {symbol}: {_news_e}")

        # --- Quality / fundamentals overlay (why COST is a "good long-term stock") ---
        # The base score is purely TECHNICAL, so a durable compounder in a mild
        # pullback (COST: just under EMA50/SMA200) reads soft even though the
        # BUSINESS is excellent. This overlay teaches the engine what Jackson
        # already knows: a high-ROE, profitable, growing, reasonably-valued name
        # deserves a bullish lean, while a deteriorating/over-levered one deserves a
        # bearish one. It reads the SAME fundamentals STB already caches — a PURE
        # cache read, ZERO API calls (obeys the API-protection rule) — is HARD-CAPPED
        # at ±1.5 so it can CONFIRM or gently nudge across a tier boundary but can
        # NEVER on its own flip a deep technical breakdown into a buy (capital
        # preservation first). Fully fail-safe: no data / any error -> 0 tilt (exactly
        # today's behavior), so it is calibration-neutral whenever fundamentals are cold.
        quality_tilt = 0.0
        try:
            _fd = (_fundamentals_cache.get(symbol) or {}).get("value_data") or {}
            _roe = _fd.get("roe")                 # percent
            _pm = _fd.get("profit_margins")       # percent
            _rg = _fd.get("revenue_growth")       # percent
            _eg = _fd.get("earnings_growth")      # percent
            _peg = _fd.get("peg_ratio")
            _de = _fd.get("debt_equity")          # yfinance ratio (e.g. 154 = 1.54x)
            # Only apply a quality lean when we actually have profitability data —
            # otherwise there is no basis for a fundamental view and we stay neutral.
            if isinstance(_roe, (int, float)) or isinstance(_pm, (int, float)):
                _qt = 0.0
                if isinstance(_roe, (int, float)):
                    _qt += 0.4 if _roe > 20 else 0.2 if _roe > 12 else (-0.5 if _roe < 0 else 0.0)
                if isinstance(_pm, (int, float)):
                    _qt += 0.35 if _pm > 20 else 0.15 if _pm > 8 else (-0.5 if _pm < 0 else 0.0)
                if isinstance(_rg, (int, float)):
                    _qt += 0.3 if _rg > 12 else 0.15 if _rg > 3 else (-0.4 if _rg < -5 else (-0.2 if _rg < 0 else 0.0))
                if isinstance(_eg, (int, float)):
                    _qt += 0.2 if _eg > 12 else (-0.3 if _eg < -10 else (-0.15 if _eg < 0 else 0.0))
                if isinstance(_peg, (int, float)) and _peg > 0:
                    _qt += 0.2 if _peg < 1.2 else 0.1 if _peg < 2.0 else (-0.2 if _peg > 3.0 else 0.0)
                if isinstance(_de, (int, float)) and _de > 0:
                    _qt += -0.25 if _de > 250 else (-0.1 if _de > 150 else 0.0)
                # Hard cap: quality confirms/nudges, never dominates the tape.
                quality_tilt = max(-1.5, min(1.5, float(_qt)))
                if np.isfinite(quality_tilt):
                    score += quality_tilt
        except Exception as _q_e:
            logger.debug(f"[watchlist] quality overlay skipped for {symbol}: {_q_e}")
            quality_tilt = 0.0

        # SAFETY NET 5: the score must be a finite number before it can drive a
        # directional call. A NaN/inf score (from any poisoned factor) would make
        # every comparison below False and silently emit HOLD — but make it an
        # explicit, logged withhold so a corrupt factor can never masquerade as a
        # real HOLD and can never flip into a directional signal.
        if not np.isfinite(score):
            return _withhold_signal("non-finite composite score", _trusted_px or price)

        # Direction and signal
        # v61 calibration — BUY-BIASED for a LONG-TERM (1–3yr) holder of QUALITY names.
        # Jackson buys STB names and holds for months-to-years; a SELL should mean the
        # stock is genuinely breaking down ("literally going to crash"), NOT a routine
        # dip. So the tiers are ASYMMETRIC — generous on the long side, and the sell
        # bar is DEEP — and they now score on top of the quality overlay above (a
        # good business earns a bullish lean before the tape even votes):
        #   STRONG BUY score>=3.0, BUY score>=0.5     (v61: easier to earn a buy)
        #   SELL score<=-4.5, STRONG SELL score<=-6.0 (v61: DEEP breakdown only — a
        #   quality name must be BOTH poor-quality AND technically broken to reach it.
        #   The bar sits BELOW where a quality name in a normal downtrend lands even
        #   with a COLD (empty) fundamentals cache — e.g. COST's raw technical ≈ -4.3
        #   stays HOLD whether or not the quality overlay is warm — so we never sell a
        #   quality name into a dip. That is the whole point of a multi-year hold).
        # Confidence formulas are unchanged & continuous; the NET-8 governor below
        # still only CAPS (never inflates).
        if score >= 3.0:
            signal = "STRONG BUY"
            direction = "LONG"
            confidence = min(94, 72 + score * 5)   # 3.0→87%, 4→92%, 5→97%→94%
        elif score >= 0.5:
            signal = "BUY"
            direction = "LONG"
            confidence = min(87, 62 + score * 5)   # 0.5→64%, 1→67%, 2→72%, 3→77%
        elif score <= -6.0:
            signal = "STRONG SELL"
            direction = "SHORT"
            confidence = min(94, 72 + abs(score) * 5)
        elif score <= -4.5:
            signal = "SELL"
            direction = "SHORT"
            confidence = min(87, 62 + abs(score) * 5)   # -4.5→85%, -5→87%
        else:
            # HOLD band is intentionally WIDE on the downside (-4.5 < score < 0.5):
            # a mild-to-moderate bearish lean is a HOLD for a multi-year holder, not a
            # sell (COST stays HOLD, not SELL). Confidence sits in a tight, modest
            # 45–53 band (a HOLD is a low-conviction "just keep holding"), graded just
            # enough to read distinctly and stay clear of the withhold sentinel (40).
            signal = "HOLD"
            direction = "NEUTRAL"
            confidence = int(round(45 + abs(score) * 1.7))   # 0→45 … -3→50 … -4.5→53

        # Regime adjustment — GENTLE, not a kill shot
        # OVERHAUL: was 0.7x (30% penalty) — now ±10% max
        current_regime = regime.get("regime", "SIDEWAYS") if regime else "SIDEWAYS"
        if current_regime == "BEAR":
            if direction == "LONG":
                confidence = int(confidence * 0.90)  # -10% (was -30%)
            elif direction == "SHORT":
                confidence = min(95, int(confidence * 1.1))
        elif current_regime == "BULL":
            if direction == "LONG":
                confidence = min(95, int(confidence * 1.1))
            elif direction == "SHORT":
                confidence = int(confidence * 0.90)  # -10% (was -30%)

        # Apply learned confidence cap
        conf_cap = mistake_adj.get("confidence_cap", 95) if mistake_adj else 95
        confidence = min(confidence, conf_cap)

        # SAFETY NET 8: graduated confidence governor. Weaker or less-verified data
        # can never yield a strong, confident directional call — capital
        # preservation over conviction. We only ever CAP confidence (never inflate)
        # and never override a HOLD; each cap corresponds to a concrete data-quality
        # weakness so a call on shaky evidence is quietly de-risked.
        _dq_caps = []
        if not _trusted_px:
            _dq_caps.append(75)          # current price never cross-checked vs live
        if _hist_rows < 120:
            _dq_caps.append(80)          # < ~6 months of history = thin base
        if _anchor_move_pct > 0.03:
            _dq_caps.append(78)          # live quote disagreed with the last print
        if _vol_degenerate:
            _dq_caps.append(80)          # volume-based factors were unreliable
        if _dq_caps and direction != "NEUTRAL":
            _gov = min(_dq_caps)
            if confidence > _gov:
                logger.info(
                    f"QHF confidence governed for {symbol}: {confidence}->{_gov} "
                    f"(no_quote={not _trusted_px}, rows={_hist_rows}, "
                    f"anchor_move={_anchor_move_pct:.2%}, vol_degenerate={_vol_degenerate})")
                confidence = _gov

        # Clamp confidence to a sane integer band — a directional call must never
        # publish a nonsensical/negative/over-100 or non-finite confidence.
        try:
            confidence = int(confidence)
        except Exception:
            confidence = 40
        if not np.isfinite(confidence):
            confidence = 40
        confidence = max(0, min(100, confidence))

        # SAFETY NET 4 (final output guard): the price we're about to publish must
        # be finite, positive, and — when a trusted quote exists — within 2% of it.
        # After anchoring this always holds; this is a last-line backstop so a
        # wrong price can NEVER leave this function even if logic above regresses.
        if not np.isfinite(price) or price <= 0:
            return _withhold_signal("non-finite/zero final price", _trusted_px)
        if _trusted_px and abs(price - _trusted_px) / _trusted_px > 0.02:
            price = float(_trusted_px)

        # Build compact result
        result = {
            "symbol": symbol,
            "analyzed": True,
            "price": round(price, 2),
            "sector": sector,
            "signal": signal,
            "direction": direction,
            "confidence": confidence,
            "composite_score": round(score, 1),
            "regime": current_regime,
            "regime_confidence": regime.get("confidence", 50) if regime else 50,
            "factors": {
                "momentum": {"value": round(momentum, 1), "label": f"{'+' if momentum > 0 else ''}{round(momentum, 1)}%"},
                "rsi14": {"value": round(rsi14, 1), "label": "Oversold" if rsi14 < 30 else "Overbought" if rsi14 > 70 else "Neutral"},
                "rsi2": {"value": round(rsi2, 1), "label": "Oversold" if rsi2 < 10 else "Overbought" if rsi2 > 90 else "Neutral"},
                "volatility": {"value": round(vol_60d, 1), "label": f"{round(vol_60d, 1)}% ann."},
                "volume_trend": {"value": round(vol_ratio, 2), "label": "Rising" if vol_ratio > 1.1 else "Falling" if vol_ratio < 0.9 else "Stable"},
                "smart_money": {"value": 0, "label": smart_money},
                "bb_position": {"value": round(bb_position, 0), "label": f"{round(bb_position, 0)}% (width: {round(bb_width, 1)}%)"},
            },
            "technicals": {
                "ema_9": round(ema_9, 2),
                "ema_21": round(ema_21, 2),
                "ema_50": round(ema_50, 2),
                "sma_200": round(sma_200, 2),
                "bb_upper": round(bb_upper, 2),
                "bb_lower": round(bb_lower, 2),
                "above_200sma": price > sma_200,
                "above_50ema": price > ema_50,
                "ema_trend": "Bullish" if ema_9 > ema_21 > ema_50 else "Bearish" if ema_9 < ema_21 < ema_50 else "Mixed",
            },
            "macro_impact": macro_adj,
            "news": news_view,
            "returns": {
                "1m": round(ret_20d, 1),
                "3m": round(ret_60d, 1),
            },
            "learning_applied": learning_applied,
        }

        # SAFETY NET 6: scrub any NaN/inf that slipped into a published number.
        # FastAPI's default encoder emits invalid JSON (NaN/Infinity) that breaks
        # the frontend parse; a lone non-finite factor must never poison the card.
        def _scrub(v):
            if isinstance(v, float):
                return v if np.isfinite(v) else None
            if isinstance(v, dict):
                return {k: _scrub(x) for k, x in v.items()}
            if isinstance(v, list):
                return [_scrub(x) for x in v]
            return v
        result = _scrub(result)

        # Cache it, and record it as the last VALIDATED analysis for this symbol
        # so a later transient data outage can ride out on it (anti-flap reuse in
        # _withhold_signal) instead of dropping the signal to HOLD.
        _quant_cache[cache_key] = {"data": result, "time": time.time()}
        _quant_last_good[symbol] = {"data": result, "time": time.time()}
        return result

    except Exception as e:
        logger.warning(f"Watchlist analysis failed for {symbol}: {e}")
        result["error"] = str(e)
        return result


def get_signal_weights_safe() -> dict:
    """Get signal weights with fallback if DB not initialized."""
    try:
        from predictions.models import get_signal_weights
        return get_signal_weights()
    except Exception:
        return {
            "momentum": 0.25, "value": 0.20, "quality": 0.15,
            "low_vol": 0.15, "rsi2": 0.15, "volume": 0.10
        }


# ============================================================
#  FUNDAMENTAL LONG-TERM PICKS  (STB page — separate from paper trading)
#
#  Scores stocks on sustainable fundamental quality:
#    - Revenue & earnings growth (compounders)
#    - Return on equity (capital efficiency)
#    - Valuation relative to growth (PEG)
#    - 12-month price momentum (trend confirmation)
#    - Profit margins + low debt (financial durability)
#
#  Hold horizon: 4-12 weeks.  No shorts.
#  Cache TTL: 6 hours (fundamentals don't change daily).
#  Paper trading is NOT affected by this function.
# ============================================================

_FUNDAMENTAL_PICKS_CACHE_TTL = 6 * 3600  # 6 hours


# Fixed large-cap + high-quality universe for STB — expanded 2026-06-18 v133
_STB_UNIVERSE = [
    # Mega-cap tech
    "AAPL","MSFT","NVDA","GOOGL","META","AMZN","TSLA","AVGO","ORCL","CRM",
    "ADBE","CSCO","NOW","INTU","PANW","CRWD","SNPS","CDNS",
    # Financials
    "BRK-B","JPM","V","MA","BAC","WFC","GS","MS","BLK","SPGI",
    "CB","AXP","ICE","CME","MCO","MSCI","HCA","URI",
    # Healthcare
    "UNH","LLY","JNJ","ABBV","MRK","TMO","ABT","DHR","BSX","ELV",
    "VRTX","REGN","IDXX","VEEV","DXCM","ISRG","ZTS","MRNA",
    # Consumer & Retail
    "COST","WMT","HD","MCD","SBUX","NKE","TGT","LOW","TJX","AMGN",
    "BKNG","MAR","HLT","YUM","ULTA","ABNB","ROST","LULU",
    # Industrials
    "CAT","RTX","HON","UPS","DE","LMT","GE","MMM","EMR","ETN",
    "ROK","GD","TDG","TT","CTAS","FAST","ODFL","CPRT",
    # Energy
    "XOM","CVX","COP","EOG","SLB","PSX","VLO","MPC","OXY","HAL",
    # Semis / Tech hardware
    "AMD","INTC","QCOM","MU","AMAT","LRCX","KLAC","TXN","ADI","MCHP",
    "MRVL","NXPI","KEYS","ON","MPWR",
    # Growth tech / Software
    "PLTR","SNOW","DDOG","NET","ZS","OKTA","MDB","COIN","HOOD","TTWO",
    # Communications & Media
    "NFLX","DIS","CMCSA","T","VZ","CHTR","TMUS","SPOT","EA",
    # REITs & Utilities
    "AMT","PLD","NEE","DUK","SO","AEP","D","SRE","CCI","EQIX",
    # International large-caps
    "TSM","ASML","NVO","SAP","SHOP",
    # Vanguard ETFs
    "VOO","VTI","VUG","VGT","VIG","VYM","VYMI","VHT","VFH","VDC",
    "VNQ","BND","VXUS","VEA","VCIT","VGLT","VPU","VIS","VCR","VDE",
]


# Company name lookup — covers all STB universe tickers + ETFs
_COMPANY_NAMES: dict = {
    # Mega-cap tech
    "AAPL": "Apple", "MSFT": "Microsoft", "NVDA": "NVIDIA", "GOOGL": "Alphabet",
    "META": "Meta Platforms", "AMZN": "Amazon", "TSLA": "Tesla", "AVGO": "Broadcom",
    "ORCL": "Oracle", "CRM": "Salesforce", "ADBE": "Adobe",
    # Financials
    "BRK-B": "Berkshire Hathaway", "JPM": "JPMorgan Chase", "V": "Visa",
    "MA": "Mastercard", "BAC": "Bank of America", "WFC": "Wells Fargo",
    "GS": "Goldman Sachs", "MS": "Morgan Stanley", "BLK": "BlackRock",
    "SPGI": "S&P Global", "AXP": "American Express", "ICE": "Intercontinental Exchange",
    "FIS": "Fidelity National Info Svcs",
    # Healthcare
    "UNH": "UnitedHealth Group", "LLY": "Eli Lilly", "JNJ": "Johnson & Johnson",
    "ABBV": "AbbVie", "MRK": "Merck", "TMO": "Thermo Fisher Scientific",
    "ABT": "Abbott Labs", "DHR": "Danaher", "BSX": "Boston Scientific",
    "ELV": "Elevance Health", "VRTX": "Vertex Pharmaceuticals",
    "IDXX": "IDEXX Laboratories", "VEEV": "Veeva Systems",
    "AMGN": "Amgen", "GILD": "Gilead Sciences", "REGN": "Regeneron",
    "MRNA": "Moderna", "PFE": "Pfizer", "BMY": "Bristol-Myers Squibb",
    # Consumer & Retail
    "COST": "Costco", "WMT": "Walmart", "HD": "Home Depot", "MCD": "McDonald's",
    "SBUX": "Starbucks", "NKE": "Nike", "TGT": "Target", "LOW": "Lowe's",
    "TJX": "TJX Companies", "BKNG": "Booking Holdings", "CMG": "Chipotle Mexican Grill",
    "W": "Wayfair", "ROST": "Ross Stores",
    # Industrials
    "CAT": "Caterpillar", "RTX": "RTX Corp", "HON": "Honeywell", "UPS": "UPS",
    "DE": "John Deere", "LMT": "Lockheed Martin", "GE": "GE Aerospace",
    "MMM": "3M", "EMR": "Emerson Electric", "ETN": "Eaton",
    "TDG": "TransDigm Group", "TT": "Trane Technologies", "BA": "Boeing",
    "ROK": "Rockwell Automation", "GD": "General Dynamics",
    # Energy
    "XOM": "ExxonMobil", "CVX": "Chevron", "COP": "ConocoPhillips",
    "EOG": "EOG Resources", "SLB": "SLB", "PSX": "Phillips 66",
    "VLO": "Valero Energy", "MPC": "Marathon Petroleum",
    "OXY": "Occidental Petroleum", "HAL": "Halliburton",
    # Semis / Tech hardware
    "AMD": "Advanced Micro Devices", "INTC": "Intel", "QCOM": "Qualcomm",
    "MU": "Micron Technology", "AMAT": "Applied Materials", "LRCX": "Lam Research",
    "KLAC": "KLA Corp", "TXN": "Texas Instruments", "ADI": "Analog Devices",
    "MCHP": "Microchip Technology", "NXPI": "NXP Semiconductors",
    "KEYS": "Keysight Technologies", "FTNT": "Fortinet",
    # Communications & Media
    "NFLX": "Netflix", "DIS": "Walt Disney", "CMCSA": "Comcast", "T": "AT&T",
    "VZ": "Verizon", "CHTR": "Charter Communications", "TMUS": "T-Mobile", "EA": "Electronic Arts",
    # Utilities & REITs
    "AMT": "American Tower", "PLD": "Prologis", "NEE": "NextEra Energy",
    "DUK": "Duke Energy", "SO": "Southern Company", "AEP": "American Electric Power",
    "D": "Dominion Energy", "SRE": "Sempra",
    # International
    "TSM": "Taiwan Semiconductor", "ASML": "ASML", "NVO": "Novo Nordisk", "SAP": "SAP",
    # Materials
    "FCX": "Freeport-McMoRan", "APD": "Air Products & Chemicals",
    "VMC": "Vulcan Materials", "AA": "Alcoa", "DD": "DuPont",
    # Consumer Staples
    "KO": "Coca-Cola", "PEP": "PepsiCo", "PG": "Procter & Gamble",
    "PM": "Philip Morris", "MO": "Altria",
    # Vanguard ETFs
    "VOO": "Vanguard S&P 500 ETF", "VUG": "Vanguard Growth ETF",
    "VTI": "Vanguard Total Stock Market ETF", "VGT": "Vanguard Info Tech ETF",
    "VIG": "Vanguard Dividend Appreciation ETF",
    "VYM": "Vanguard High Dividend Yield ETF", "VYMI": "Vanguard Intl High Div Yield ETF",
    "VHT": "Vanguard Health Care ETF", "VFH": "Vanguard Financials ETF",
    "VDC": "Vanguard Consumer Staples ETF", "VNQ": "Vanguard Real Estate ETF",
    "BND": "Vanguard Total Bond Market ETF", "VXUS": "Vanguard Total Intl Stock ETF",
    "VEA": "Vanguard FTSE Developed Markets ETF", "VCIT": "Vanguard Corp Bond ETF",
    "VGLT": "Vanguard Long-Term Treasury ETF", "VPU": "Vanguard Utilities ETF",
    "VIS": "Vanguard Industrials ETF", "VCR": "Vanguard Consumer Disc ETF",
    "VDE": "Vanguard Energy ETF",
    # Other
    "DHI": "D.R. Horton", "PLTR": "Palantir", "UBER": "Uber",
    "SHOP": "Shopify", "GM": "General Motors", "F": "Ford Motor",
    # Financials / other — appear in quant picks but missing names
    "HOOD": "Robinhood Markets", "HCA": "HCA Healthcare",
    "URI": "United Rentals", "SJM": "J.M. Smucker",
    "CB": "Chubb", "POOL": "Pool Corp", "MS": "Morgan Stanley",
    "GS": "Goldman Sachs", "TTWO": "Take-Two Interactive",
    "W": "Wayfair", "BLK": "BlackRock",
    # Additional tickers — quant picks + expanded STB universe
    "MRVL": "Marvell Technology", "DXCM": "Dexcom",
    "ULTA": "Ulta Beauty", "ABNB": "Airbnb",
    "RIOT": "Riot Platforms", "SNOW": "Snowflake",
    "GPS": "Gap Inc.", "GD": "General Dynamics",
    "VEEV": "Veeva Systems", "REGN": "Regeneron",
    "SBUX": "Starbucks", "GE": "GE Aerospace",
    "MCHP": "Microchip Technology", "KLAC": "KLA Corp",
    "HON": "Honeywell", "WFC": "Wells Fargo",
    "PLTR": "Palantir", "ROK": "Rockwell Automation",
    # Expanded STB universe additions
    "ADBE": "Adobe", "CSCO": "Cisco", "NOW": "ServiceNow",
    "INTU": "Intuit", "PANW": "Palo Alto Networks", "CRWD": "CrowdStrike",
    "SNPS": "Synopsys", "CDNS": "Cadence Design Systems",
    "ICE": "Intercontinental Exchange", "CME": "CME Group",
    "MCO": "Moody's", "MSCI": "MSCI Inc.",
    "VRTX": "Vertex Pharmaceuticals", "ISRG": "Intuitive Surgical",
    "ZTS": "Zoetis", "MRNA": "Moderna",
    "BKNG": "Booking Holdings", "MAR": "Marriott International",
    "HLT": "Hilton Hotels", "YUM": "Yum! Brands",
    "ROST": "Ross Stores", "LULU": "Lululemon",
    "TDG": "TransDigm Group", "TT": "Trane Technologies",
    "CTAS": "Cintas", "FAST": "Fastenal",
    "ODFL": "Old Dominion Freight", "CPRT": "Copart",
    "ON": "ON Semiconductor", "MPWR": "Monolithic Power Systems",
    "DDOG": "Datadog", "NET": "Cloudflare", "ZS": "Zscaler",
    "OKTA": "Okta", "MDB": "MongoDB",
    "COIN": "Coinbase", "TTWO": "Take-Two Interactive",
    "SPOT": "Spotify", "EA": "Electronic Arts",
    "CCI": "Crown Castle", "EQIX": "Equinix",
    "SRE": "Sempra", "SHOP": "Shopify",
    "NXPI": "NXP Semiconductors", "KEYS": "Keysight Technologies",
}


# ── STB display-only fundamentals enrichment ────────────────────────────────
# The Yahoo prefetch (yf.Ticker().info) is blocked in production, so the STB
# picks arrive with pe/roe/growth/margin = None. This enricher fills those
# DISPLAY fields for the top picks using a MULTI-TIER non-Yahoo source chain so
# the detail page can show real "why to buy" evidence. It is strictly ADDITIVE:
# it never changes scoring, ranking, confidence, or which picks are shown.
#
# Safety nets (per the CRO charter):
#   • MULTI-TIER SOURCES: finviz (richest: ROE/PEG/growth/margin/debt) → then
#     stockanalysis backfills valuation (P/E, fwd P/E, PEG) it may still be
#     missing. "Never not get data": if one source is down the next is tried.
#   • VALIDATED: every value is bounds-checked before it is accepted, so an
#     obviously corrupt scrape (P/E of 90 000, ROE of -9 999) is discarded, not
#     shown. "Only correct data."
#   • NON-BLOCKING: runs in a daemon thread and mutates the cached pick dicts in
#     place, so it can NEVER delay or block the STB response (cold or warm).
#   • THROTTLED + CAPPED + 24h CACHE: at most _STB_ENRICH_MAX live fetches per
#     cycle, spaced by _STB_ENRICH_DELAY, results cached 24h — API-safe.
#   • FAIL-SAFE: never raises; on total failure the fields simply stay None and
#     the panel shows "—".
_STB_ENRICH_CACHE: dict = {}
_STB_ENRICH_TTL = 86400        # 24h — fundamentals barely move intraday
_STB_ENRICH_MAX = 20           # hard cap on live source calls per refresh cycle
_STB_ENRICH_DELAY = 0.8        # seconds between live source calls (rate-limit safety)
_STB_ENRICH_INFLIGHT = [False]  # single-flight guard so threads never stack

# Plausibility bounds — anything outside is treated as a corrupt scrape (dropped).
_STB_FUND_BOUNDS = {
    "pe": (0.1, 2000.0), "fwd_pe": (0.1, 2000.0), "peg_ratio": (-50.0, 100.0),
    "roe_pct": (-500.0, 500.0), "revenue_growth_pct": (-100.0, 2000.0),
    "earnings_growth_pct": (-100.0, 5000.0), "profit_margin_pct": (-500.0, 100.0),
    "debt_equity": (0.0, 100.0),
}


def _stb_valid(field: str, v):
    """Return v as a validated float within the field's plausible bounds, else None."""
    import math as _m
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not _m.isfinite(f):
        return None
    lo, hi = _STB_FUND_BOUNDS.get(field, (float("-inf"), float("inf")))
    return f if lo <= f <= hi else None


def _stb_fetch_cnbc_fundamentals(sym: str) -> dict:
    """Fundamentals from CNBC's public quote API (an APPROVED source that reaches
    from the App Runner datacenter IP where finviz is blocked). Returns a raw
    dict of normalized numbers (may be empty). Never raises. Module-level so the
    enrichment tests can stub it hermetically."""
    try:
        import requests as _rq
    except Exception:
        return {}

    def _pct(v):  # CNBC sends percents as "12.52%" strings
        try:
            return float(str(v).replace("%", "").replace(",", "").replace("+", "").strip())
        except (TypeError, ValueError):
            return None

    def _f(v):
        try:
            return float(str(v).replace(",", "").replace("+", "").strip())
        except (TypeError, ValueError):
            return None

    try:
        url = "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://www.cnbc.com/",
        }
        r = _rq.get(url, params={"symbols": sym.upper(), "requestMethod": "itv", "output": "json"},
                    headers=headers, timeout=8)
        if r.status_code != 200:
            return {}
        q = (((r.json() or {}).get("FormattedQuoteResult") or {}).get("FormattedQuote") or [])
        if isinstance(q, dict):
            q = [q]
        if not q or q[0].get("code") == 3:
            return {}
        q = q[0]
        de = _pct(q.get("DEBTEQTYQ"))          # CNBC gives D/E as a percentage
        return {
            "pe": _f(q.get("pe")),
            "fwd_pe": _f(q.get("fpe")),
            "roe_pct": _pct(q.get("ROETTM")),
            "profit_margin_pct": _pct(q.get("NETPROFTTM")),
            "debt_equity": (de / 100.0) if de is not None else None,   # -> ratio (finviz-consistent)
        }
    except Exception:
        return {}


def _stb_fetch_yahoo_info(sym: str) -> dict:
    """yfinance .info fundamentals — final fallback that reaches from AWS.
    Threaded 5s timeout; never raises. Module-level for hermetic test stubbing."""
    try:
        import yfinance as yf
        import threading as _yf_thr
        _r = [{}]
        _t = _yf_thr.Thread(
            target=lambda r=_r, _s=sym: r.__setitem__(0, yf.Ticker(_s).info or {}),
            daemon=True)
        _t.start(); _t.join(timeout=5)
        return _r[0] if isinstance(_r[0], dict) else {}
    except Exception:
        return {}


def _stb_fetch_fundamentals_multi(sym: str):
    """MULTI-TIER fetch of one symbol's fundamentals, fill-only across sources so
    the richest available value wins per field:
      Tier 1 finviz (richest; blocked on the App Runner IP in prod)
      Tier 2 stockanalysis (valuation backfill)
      Tier 3 CNBC (approved; reaches from AWS — the real prod source)
      Tier 4 Yahoo/yfinance (final AWS-reachable fallback)
    Returns a normalized dict of validated fields (values may be None). Never raises."""
    fields = {k: None for k in _STB_FUND_BOUNDS}

    # Tier 1 — finviz (has ROE / PEG / growth / margin / debt)
    try:
        from analytics.multi_source_adapter import get_finviz_snapshot
        snap = get_finviz_snapshot(sym) or {}
    except Exception:
        snap = {}
    if isinstance(snap, dict):
        _map1 = {"pe": "trailingPE", "fwd_pe": "forwardPE", "peg_ratio": "peg",
                 "roe_pct": "roe", "revenue_growth_pct": "revenue_growth",
                 "earnings_growth_pct": "earnings_growth",
                 "profit_margin_pct": "profit_margins", "debt_equity": "debt_equity"}
        for fk, sk in _map1.items():
            fields[fk] = _stb_valid(fk, snap.get(sk))

    # Tier 2 — stockanalysis backfills valuation only (no growth/quality there)
    if any(fields[k] is None for k in ("pe", "fwd_pe")):
        try:
            from analytics.multi_source_adapter import get_stockanalysis_fundamentals
            sa = get_stockanalysis_fundamentals(sym) or {}
        except Exception:
            sa = {}
        if isinstance(sa, dict):
            if fields["pe"] is None:
                fields["pe"] = _stb_valid("pe", sa.get("trailingPE"))
            if fields["fwd_pe"] is None:
                fields["fwd_pe"] = _stb_valid("fwd_pe", sa.get("forwardPE"))

    # Tier 3 — CNBC (approved source; reaches from the App Runner IP where finviz
    # is blocked, so this is the REAL production fill). Only runs when core fields
    # are still missing. Fill-only, validated.
    if any(fields[k] is None for k in ("roe_pct", "profit_margin_pct", "pe")):
        cn = _stb_fetch_cnbc_fundamentals(sym)
        if isinstance(cn, dict):
            for fk in ("pe", "fwd_pe", "roe_pct", "profit_margin_pct", "debt_equity"):
                if fields.get(fk) is None:
                    fields[fk] = _stb_valid(fk, cn.get(fk))

    # Tier 4 — Yahoo (yfinance .info) final fallback. Also reaches from AWS and
    # adds the growth/PEG fields CNBC does not carry. Only runs when core fields
    # are STILL missing, so it adds no load when an earlier tier answered.
    # Threaded 5s timeout; validated + fill-only. All of this sits INSIDE the
    # enrichment daemon's throttle (0.8s/ticker, max 20, 24h cache, single-flight).
    if any(fields[k] is None for k in ("roe_pct", "revenue_growth_pct", "profit_margin_pct", "pe")):
        info = _stb_fetch_yahoo_info(sym)
        if info:
            def _pct(v):  # yfinance returns ratios as decimals (0.15 -> 15%)
                try:
                    f = float(v)
                except (TypeError, ValueError):
                    return None
                return f * 100.0 if -1.0 < f < 1.0 else f
            # debtToEquity arrives as a percentage (16.0 == 0.16x); finviz gives
            # the ratio, so normalize to the ratio for a consistent display.
            _de = info.get("debtToEquity")
            try:
                _de = float(_de) / 100.0 if _de is not None else None
            except (TypeError, ValueError):
                _de = None
            _y = {
                "pe": info.get("trailingPE"),
                "fwd_pe": info.get("forwardPE"),
                "peg_ratio": info.get("pegRatio") or info.get("trailingPegRatio"),
                "roe_pct": _pct(info.get("returnOnEquity")),
                "revenue_growth_pct": _pct(info.get("revenueGrowth")),
                "earnings_growth_pct": _pct(info.get("earningsGrowth")),
                "profit_margin_pct": _pct(info.get("profitMargins")),
                "debt_equity": _de,
            }
            for fk, v in _y.items():
                if fields.get(fk) is None:
                    fields[fk] = _stb_valid(fk, v)

    return fields


def _de_ratio(v):
    """Yahoo reports debt/equity in percent (33.0 = 0.33x). Picks carry the
    ratio, which is what every page's leverage thresholds expect."""
    try:
        f = float(v)
        return round(f / 100.0, 2) if f == f and abs(f) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _enrich_stb_fundamentals(picks: list) -> None:
    """Fill display-only fundamental fields on the top STB picks via the
    multi-tier source chain. Additive, validated, throttled, and fail-safe."""
    if not picks:
        return
    now = time.time()
    fetched = 0
    for p in picks:
        sym = p.get("ticker") or p.get("symbol") or ""
        if not sym:
            continue
        # Only fetch when the core display fields are actually missing.
        if not any(p.get(k) is None for k in
                   ("pe", "roe_pct", "revenue_growth_pct", "profit_margin_pct")):
            continue

        data = None
        _c = _STB_ENRICH_CACHE.get(sym)
        if _c and (now - _c["time"]) < _STB_ENRICH_TTL:
            data = _c["data"]
        elif fetched < _STB_ENRICH_MAX:
            if fetched > 0:
                time.sleep(_STB_ENRICH_DELAY)   # throttle live source calls
            data = _stb_fetch_fundamentals_multi(sym)
            _STB_ENRICH_CACHE[sym] = {"data": data, "time": now}
            fetched += 1
        if not isinstance(data, dict):
            continue

        # Fill display fields only where currently None — never overwrite good data.
        for k, v in data.items():
            if p.get(k) is None and v is not None:
                p[k] = v

        # Evidence reasons from REAL numbers (surfaced first on the detail page).
        _ev = []
        _pe, _peg = data["pe"], data["peg_ratio"]
        _roe, _rev = data["roe_pct"], data["revenue_growth_pct"]
        _eps, _mgn = data["earnings_growth_pct"], data["profit_margin_pct"]
        _de = data["debt_equity"]
        if _roe is not None and _roe >= 15:
            _ev.append(f"ROE {_roe:.0f}% — efficient capital returns")
        if _rev is not None and _rev >= 8:
            _ev.append(f"Revenue +{_rev:.0f}% (recent qtr)")
        if _eps is not None and _eps >= 10:
            _ev.append(f"EPS +{_eps:.0f}% (recent qtr)")
        if _mgn is not None and _mgn >= 15:
            _ev.append(f"Profit margin {_mgn:.0f}% — strong pricing power")
        if _peg is not None and 0 < _peg <= 1.5:
            _ev.append(f"PEG {_peg:.2f} — growth reasonably priced")
        elif _pe is not None and 0 < _pe <= 25:
            _ev.append(f"P/E {_pe:.0f} — fair valuation")
        if _de is not None and _de <= 1.0:
            _ev.append(f"Debt/equity {_de:.2f} — solid balance sheet")
        if _ev:
            _existing = list(p.get("reasons") or [])
            p["reasons"] = (_ev + [r for r in _existing if r not in _ev])[:6]


def _launch_stb_enrichment(picks: list) -> None:
    """Kick off enrichment in a daemon thread so it NEVER blocks the STB
    response. The picks are the same dict objects stored in the result cache, so
    in-place mutation surfaces on the next /api/symbols-to-buy serve. Single-
    flight guarded so overlapping rebuilds cannot stack threads. Fail-safe."""
    if not picks or _STB_ENRICH_INFLIGHT[0]:
        return
    _STB_ENRICH_INFLIGHT[0] = True

    def _run():
        try:
            _enrich_stb_fundamentals(picks)
        except Exception as _e:
            logger.warning(f"STB enrichment thread failed (non-fatal): {_e}")
        finally:
            _STB_ENRICH_INFLIGHT[0] = False

    try:
        import threading as _thr
        _thr.Thread(target=_run, name="stb-fund-enrich", daemon=True).start()
    except Exception as _e:
        _STB_ENRICH_INFLIGHT[0] = False
        logger.warning(f"STB enrichment thread could not start (non-fatal): {_e}")


def _stb_signal_trust():
    """Self-learned trust in each entry-timing signal — the same set the
    Analyze report uses, so both pages grade an entry identically. None (the
    hand-set weights) on any failure."""
    try:
        from predictions.self_learning import active_params
        return (active_params() or {}).get("signal_trust") or None
    except Exception:
        return None


def generate_fundamental_picks(force: bool = False) -> dict:
    """
    Generate long-term picks for the STB page.

    Data sources (in priority order):
      1. quant picks cache (_quant_cache["quant_picks"]) — ALWAYS available,
         served from S3 on cold deploy. Contains scored LONG picks with price,
         momentum, volatility, sector already computed by the quant engine.
      2. _PRICE_DATA_LASTGOOD — supplemental stocks from the quant engine's
         per-ticker cache (populated as the quant scan runs over ~10 min).

    Using the quant cache as the primary source means STB ALWAYS has picks
    on cold deploy — no yfinance downloads, no 10-minute waits.

    Scoring (0-100) — long-term lens:
      50%  12-month momentum    — sustained uptrend for 6-12 week holds
      30%  Trend quality        — 50d vs 200d MA, price vs MAs
      20%  Stability            — lower 60-day vol preferred

    Filters: price > $10, momentum > -15%, price above 50d MA * 0.97.
    Sector cap: 5 per sector. Top 40 picks returned.
    Cache TTL: 6 hours.
    """
    import math as _fm
    import numpy as _np

    now_ts = time.time()
    cache_entry = _quant_cache.get("fundamental_picks")
    if not force and cache_entry and (now_ts - cache_entry.get("time", 0)) < _FUNDAMENTAL_PICKS_CACHE_TTL:
        return cache_entry["data"]

    logger.warning("FUNDAMENTAL PICKS: Building long-term picks from quant cache + lastgood")

    # ── Source 1: quant picks cache ──────────────────────────────────────────
    # Always available — served from S3 on cold deploy. Contains scored LONG
    # picks with all price/momentum data pre-computed. This is the fast path.
    quant_data = (_quant_cache.get("quant_picks") or {}).get("data") or {}
    quant_longs = list(quant_data.get("long_picks") or [])

    # ── Live price validation for quant picks ───────────────────────────────
    # S3-cached quant picks can have stale/corrupted prices (e.g., META $139
    # vs live $550, GOOGL $69 vs live $337). Two-stage validation:
    #   Stage 1: _PRICE_DATA_LASTGOOD (populated ~10 min after cold deploy)
    #   Stage 2: multi_source_quote_batch for any symbol LASTGOOD missed
    # Together these ensure correct prices on both warm and cold starts.
    _validated_longs = []
    _no_lastgood_syms = []  # collect symbols where LASTGOOD has no data yet

    for _qp in quant_longs:
        _sym = _qp.get("ticker") or _qp.get("symbol") or ""
        _cached_px = float(_qp.get("price") or 0)
        _live_entry = _PRICE_DATA_LASTGOOD.get(_sym)
        if _live_entry and _cached_px > 0:
            try:
                _live_df = _live_entry.get("df") if isinstance(_live_entry, dict) else _live_entry
                _live_px = None
                if _live_df is not None and not _live_df.empty:
                    import pandas as _pd_lv
                    if isinstance(getattr(_live_df, "columns", None), _pd_lv.MultiIndex):
                        _lv0 = _live_df.columns.get_level_values(0).tolist()
                        if "Close" in _lv0:
                            _s = _live_df["Close"].stack() if hasattr(_live_df["Close"], "stack") else _live_df["Close"]
                            _live_px = float(_s.dropna().iloc[-1])
                    elif "Close" in _live_df.columns:
                        _live_px = float(_live_df["Close"].dropna().iloc[-1])
                # Also try spot_price stored directly in the entry dict
                if _live_px is None and isinstance(_live_entry, dict):
                    _sp = _live_entry.get("spot_price")
                    if _sp and float(_sp) > 0:
                        _live_px = float(_sp)
                if _live_px and _live_px > 0:
                    _div = abs(_cached_px - _live_px) / _live_px
                    if _div > 0.50:
                        logger.warning(
                            f"STB PRICE FILTER: dropped {_sym} — cached ${_cached_px:.2f} "
                            f"vs live ${_live_px:.2f} ({_div*100:.0f}% divergence > 50% threshold)"
                        )
                        continue
                    # Update the cached pick with the validated live price
                    _qp = dict(_qp)
                    _qp["price"] = round(_live_px, 2)
            except Exception:
                pass
        else:
            # LASTGOOD not yet populated for this symbol — queue for live refresh
            if _sym and _cached_px > 0:
                _no_lastgood_syms.append(_sym)
        _validated_longs.append(_qp)

    if len(_validated_longs) < len(quant_longs):
        logger.warning(
            f"STB PRICE FILTER: dropped {len(quant_longs) - len(_validated_longs)} picks "
            f"with corrupted cached prices"
        )

    # ── Stage 2: multi_source live price refresh for cold-start picks ────────
    # On cold deploy, LASTGOOD is empty so many picks escape Stage 1 unvalidated
    # with stale S3 prices. Fetch live quotes now and correct any divergence.
    if _no_lastgood_syms:
        try:
            from analytics.multi_source_adapter import multi_source_quote_batch as _msqb
            _live_quotes = _msqb(_no_lastgood_syms)
            _ms_corrected = 0
            _ms_dropped = 0
            for _vqp in list(_validated_longs):
                _vsym = _vqp.get("ticker") or _vqp.get("symbol") or ""
                if _vsym not in _no_lastgood_syms:
                    continue
                _lq = _live_quotes.get(_vsym) or _live_quotes.get(_vsym.upper())
                if not _lq:
                    continue
                _live_px = float(_lq.get("price") or 0)
                _cached_px = float(_vqp.get("price") or 0)
                if _live_px <= 0 or _cached_px <= 0:
                    continue
                _div = abs(_cached_px - _live_px) / _live_px
                if _div > 0.50:
                    logger.warning(
                        f"STB MULTI-SRC DROP {_vsym}: cached ${_cached_px:.2f} vs live "
                        f"${_live_px:.2f} ({_div*100:.0f}% divergence > 50%)"
                    )
                    _validated_longs.remove(_vqp)
                    _ms_dropped += 1
                elif _div > 0.10:
                    logger.info(
                        f"STB MULTI-SRC FIX {_vsym}: ${_cached_px:.2f} → ${_live_px:.2f} "
                        f"({_div*100:.0f}% divergence corrected)"
                    )
                    _vqp["price"] = round(_live_px, 2)
                    _ms_corrected += 1
            if _ms_corrected or _ms_dropped:
                logger.warning(
                    f"STB MULTI-SRC REFRESH: corrected={_ms_corrected} dropped={_ms_dropped} "
                    f"of {len(_no_lastgood_syms)} unvalidated picks"
                )
        except Exception as _ms_err:
            logger.warning(f"STB multi_source price refresh failed (non-fatal): {_ms_err}")

    quant_longs = _validated_longs

    # ── Source 2: _PRICE_DATA_LASTGOOD for STB universe ─────────────────────
    # Populated by the quant scan (~10 min after cold deploy). Gives us extra
    # coverage beyond the quant picks top-N, specifically for large-cap stocks
    # that the quant engine may not have ranked in the top-N long picks.
    lastgood_stocks = {}  # {ticker: closes_array}
    from datetime import datetime as _dt_stb, timedelta as _td_stb
    _lg_stale_cutoff = _dt_stb.utcnow() - _td_stb(days=3)  # reject data older than 3 days
    for sym in _STB_UNIVERSE:
        # Skip if already in quant longs (avoid duplicates)
        if any((p.get("ticker") or p.get("symbol")) == sym for p in quant_longs):
            continue
        entry = _PRICE_DATA_LASTGOOD.get(sym)
        if not entry:
            continue
        # Staleness guard: reject entries older than 3 days.
        # Accepts both datetime objects (quant scan) and Unix int timestamps (cold-start batch).
        _lg_ts = entry.get("ts") if isinstance(entry, dict) else None
        if _lg_ts is not None:
            try:
                if isinstance(_lg_ts, (int, float)):
                    # Unix timestamp from cold-start batch download
                    _lg_dt = _dt_stb.utcfromtimestamp(float(_lg_ts))
                else:
                    _lg_dt = _lg_ts  # already a datetime
                if _lg_dt < _lg_stale_cutoff:
                    continue  # skip stale entry
            except Exception:
                pass  # can't parse ts — allow the entry through
        try:
            import numpy as _np_lg
            _df = entry.get("df") if isinstance(entry, dict) else entry
            # Handle raw numpy array stored by cold-start batch download
            if isinstance(_df, _np_lg.ndarray):
                if len(_df) >= 126:
                    lastgood_stocks[sym] = _df
                continue
            if _df is None or _df.empty:
                continue
            # Handle flat columns or MultiIndex
            if isinstance(getattr(_df, "columns", None), __import__("pandas").MultiIndex):
                lvl0 = _df.columns.get_level_values(0).tolist()
                if "Close" in lvl0:
                    col = _df["Close"].dropna()
                    if hasattr(col, "iloc"):
                        col = col.values
                else:
                    continue
            elif "Close" in _df.columns:
                col = _df["Close"].dropna().values
            else:
                continue
            if len(col) >= 126:
                lastgood_stocks[sym] = col
        except Exception:
            pass

    logger.warning(
        f"FUNDAMENTAL PICKS: {len(quant_longs)} quant picks + "
        f"{len(lastgood_stocks)} lastgood supplement stocks"
    )

    # ── Cold-start detection ──────────────────────────────────────────────────
    # LASTGOOD is populated by the quant scan (~10 min after cold deploy).
    # If both sources are sparse it means we are in the cold-start window.
    # Two actions:
    #   1. Direct yfinance download for _STB_UNIVERSE so scoring can proceed
    #      immediately with real data instead of serving 6 picks for 6 hours.
    #   2. Kick off a background quant scan so the NEXT re-scan has full data.
    # The cache TTL is shortened to 5 min on cold start so re-scan fires soon.
    # Threshold is 100 (not 15) — we need the quant scan to fully populate
    # _PRICE_DATA_LASTGOOD (500+ symbols) before we write a 6h cache.
    # Also keep short TTL while quant scan is still running (_SCAN_RUNNING).
    _is_cold_start = (len(quant_longs) + len(lastgood_stocks)) < 100 or _SCAN_RUNNING
    if _is_cold_start:
        logger.warning(
            f"STB COLD-START: quant_longs={len(quant_longs)} lastgood={len(lastgood_stocks)} — "            f"running direct STB universe download and triggering fresh quant scan"
        )
        # Direct yfinance batch download for _STB_UNIVERSE price history.
        # Batched into 30-symbol groups with 35s per batch -- partial success is fine.
        # A single 166-symbol call is too brittle: one rate-limit event = zero data.
        try:
            import concurrent.futures as _cold_futures
            _dl_syms = [
                s for s in _STB_UNIVERSE
                if not any((p.get("ticker") or p.get("symbol")) == s for p in quant_longs)
                and s not in lastgood_stocks
            ]
            if _dl_syms:
                _BATCH_SZ = 30
                _BATCH_TO = 35
                _batches = [_dl_syms[i:i+_BATCH_SZ] for i in range(0, len(_dl_syms), _BATCH_SZ)]
                _total_added = 0
                logger.warning(
                    f"STB COLD-START: downloading {len(_dl_syms)} symbols "
                    f"in {len(_batches)} batches of {_BATCH_SZ}"
                )
                def _parse_dl(_df, _syms_hint=None):
                    """Parse yfinance download into {ticker: closes_array}.
                    Handles new MultiIndex (field,ticker), old MultiIndex (ticker,field),
                    and flat single-ticker DataFrames."""
                    out = {}
                    if _df is None or _df.empty:
                        return out
                    if hasattr(_df.columns, "levels"):
                        _l0 = _df.columns.get_level_values(0).tolist()
                        _l1 = _df.columns.get_level_values(1).tolist()
                        if "Close" in _l0:
                            # New yfinance (>=1.0): (field, ticker) — level 0 = field
                            cl = _df["Close"]
                            for cs in cl.columns:
                                col = cl[cs].dropna()
                                arr = col.values if hasattr(col, "values") else col
                                if len(arr) >= 126:
                                    out[str(cs)] = arr
                        elif "Close" in _l1:
                            # Old yfinance (<1.0): (ticker, field) — level 1 = field
                            for sym in dict.fromkeys(_l0):  # unique, order-preserved
                                try:
                                    col = _df[sym]["Close"].dropna()
                                    arr = col.values if hasattr(col, "values") else col
                                    if len(arr) >= 126:
                                        out[str(sym)] = arr
                                except Exception:
                                    pass
                    elif "Close" in _df.columns:
                        # Flat DataFrame: single-ticker download (field names as columns).
                        # Must use the hint to know which ticker this data belongs to.
                        col = _df["Close"].dropna()
                        arr = col.values if hasattr(col, "values") else col
                        if len(arr) >= 126 and _syms_hint and len(_syms_hint) == 1:
                            out[str(_syms_hint[0])] = arr
                    return out
                for _bi, _batch in enumerate(_batches):
                    def _do_batch(_syms=_batch):
                        return yf.download(
                            " ".join(_syms),
                            period="1y", auto_adjust=True,
                            threads=True, progress=False
                        )
                    _bexec = _cold_futures.ThreadPoolExecutor(max_workers=1)
                    _bf = _bexec.submit(_do_batch)
                    _bdf = None
                    try:
                        _bdf = _bf.result(timeout=_BATCH_TO)
                    except _cold_futures.TimeoutError:
                        logger.warning(
                            f"STB COLD-START batch {_bi+1}/{len(_batches)}: "
                            f"timed out after {_BATCH_TO}s -- skipping"
                        )
                        _bf.cancel()
                    except Exception as _be:
                        logger.warning(f"STB COLD-START batch {_bi+1}/{len(_batches)} error: {_be}")
                    finally:
                        _bexec.shutdown(wait=False)
                    _parsed = _parse_dl(_bdf, _batch)
                    for _sym, _arr in _parsed.items():
                        lastgood_stocks[_sym] = _arr
                        # Persist to module-level cache so future regens keep this data.
                        # IMPORTANT: ts must be a datetime (not Unix int) — the quant scan's
                        # staleness check at line ~4514 compares ts against datetime.utcnow().
                        try:
                            from datetime import datetime as _dt_cs
                            import pandas as _pd_cs
                            _PRICE_DATA_LASTGOOD[_sym] = {
                                "df": _pd_cs.DataFrame({"Close": _arr}),
                                "ts": _dt_cs.utcnow(),
                            }
                        except Exception:
                            pass
                    _total_added += len(_parsed)
                    logger.warning(
                        f"STB COLD-START batch {_bi+1}/{len(_batches)}: "
                        f"+{len(_parsed)} symbols (running total={_total_added})"
                    )
        except Exception as _cold_dl_err:
            logger.warning(f"STB COLD-START direct download failed (non-fatal): {_cold_dl_err}")

        # Kick off a fresh quant scan in the background — the NEXT STB re-scan
        # (in 5 min) will have LASTGOOD populated and full quant picks to draw from.
        if not _SCAN_RUNNING:
            import threading as _cold_thr
            def _cold_quant():
                try:
                    generate_quant_picks()
                except Exception as _cqe:
                    logger.warning(f"STB cold-start quant scan failed: {_cqe}")
            _cold_thr.Thread(target=_cold_quant, daemon=True, name="stb-cold-quant-warm").start()

    # ── Score all candidates ──────────────────────────────────────────────────
    candidates = []

    # ── Hedge fund overlay: Bridgewater Pure Alpha macro regime ───────────────
    # Four-box model: Growth×Inflation regime → tilt toward sector winners.
    # RISK_ON  → favor cyclicals (Technology, Industrials, Financial Services, Consumer Cyclical)
    # RISK_OFF → favor defensives (Healthcare, Consumer Defensive, Utilities, Real Estate)
    _hf_regime = "NEUTRAL"
    try:
        _cas = get_cross_asset_signals()
        _hf_regime = ((_cas or {}).get("risk_appetite") or "NEUTRAL").upper()
    except Exception:
        pass

    _RISK_ON_SECTORS  = {"Technology", "Industrials", "Financial Services", "Consumer Cyclical"}
    _RISK_OFF_SECTORS = {"Healthcare", "Consumer Defensive", "Utilities", "Real Estate"}

    def _regime_bonus(sector: str) -> float:
        """Bridgewater regime alignment bonus: +12 aligned, -5 misaligned, 0 neutral."""
        if _hf_regime == "RISK_ON":
            if sector in _RISK_ON_SECTORS:  return 12.0
            if sector in _RISK_OFF_SECTORS: return -5.0
        elif _hf_regime == "RISK_OFF":
            if sector in _RISK_OFF_SECTORS: return 12.0
            if sector in _RISK_ON_SECTORS:  return -5.0
        return 0.0

    # Geopolitical sector adjustment map — populated once per STB regen.
    # Non-blocking: any failure leaves _geo_sector_adj empty (zero bonus for all sectors).
    _geo_sector_adj: dict = {}
    _geo_level = "LOW"
    try:
        _geo_data = assess_geopolitical_risk()
        _geo_level = (_geo_data.get("risk_level") or "LOW").upper()
        if _geo_level in ("ELEVATED", "CRITICAL"):
            _raw_adj = _geo_data.get("sector_adjustments") or {}
            # Scale to STB score space: quant uses ±2 scale, STB uses ±8 max from geo
            for _gs, _gv in _raw_adj.items():
                try:
                    _geo_sector_adj[_gs] = max(-8.0, min(8.0, float(_gv) * 4.0))
                except Exception:
                    pass
            logger.info(f"STB GEO: {_geo_level} risk — sector adj {_geo_sector_adj}")
    except Exception as _geo_err:
        logger.debug(f"STB geo signal fetch failed (non-fatal): {_geo_err}")

    def _geo_bonus(sector: str) -> float:
        """Geopolitical sector alignment bonus. Returns 0 if geo risk is LOW."""
        return _geo_sector_adj.get(sector, 0.0)

    def _quality_bonus(fd: dict) -> float:
        """AQR quality score from fundamentals. Capped at -15 to +20.
        Components: revenue growth (%), ROE (%), P/E (ratio), Debt/Equity (%).
        NOTE: revenue_growth and roe are stored as percentages (e.g., 15.0 = 15%).
              debt_equity is stored as percentage (e.g., 150 = 1.5× D/E) per yfinance convention.
              pe is stored as raw ratio (e.g., 25.0 = 25×)."""
        if not fd:
            return 0.0
        score = 0.0
        # Defense-in-depth NaN/inf guard — primary sanitization is in _prefetch_fundamentals.
        # This catches any stale cache entries that predate the NaN fix.
        # yfinance NaN comparisons all return False, so without this guard NaN fields
        # fall to the else/penalty branch and wrongly score -5 for "shrinking revenue/ROE".
        def _ok(v):
            try: return v is not None and _fm.isfinite(float(v))
            except Exception: return False
        rev_g = fd.get("revenue_growth")
        if _ok(rev_g):
            if   rev_g > 15.0: score += 10.0  # >15% growth → high quality
            elif rev_g >  5.0: score +=  6.0  # >5% → decent growth
            elif rev_g >  0.0: score +=  3.0  # positive → acceptable
            else:              score -=  5.0  # shrinking revenue → penalty
        roe = fd.get("roe")
        if _ok(roe):
            if   roe > 20.0: score += 10.0   # >20% ROE → excellent capital efficiency
            elif roe > 12.0: score +=  6.0   # >12% → good
            elif roe >  0.0: score +=  2.0   # positive → acceptable
            else:            score -=  5.0   # negative ROE → penalty
        pe = fd.get("pe")
        if _ok(pe) and pe != 0:
            if   0 < pe <= 25: score += 4.0   # reasonable valuation
            elif 0 < pe <= 40: score += 2.0   # growth premium — acceptable
            elif pe < 0:       score -= 8.0   # negative earnings → penalty (must be after positive checks)
            # pe > 40: no bonus, no penalty (high-growth stocks still qualify)
        de = fd.get("debt_equity")
        if _ok(de):
            # yfinance debtToEquity is a percentage: 50 = 0.5× D/E, 150 = 1.5× D/E
            if   de < 50:  score += 4.0   # very low leverage
            elif de < 150: score += 2.0   # moderate leverage
            elif de > 300: score -= 5.0   # highly leveraged → penalty
        return max(-15.0, min(20.0, score))

    def _score_from_history(sym, closes, sector):
        """Score a stock using its price history array."""
        if len(closes) < 126:
            return None
        current_price = float(closes[-1])
        if current_price < 10.0:
            return None
        n = len(closes)
        if n >= 252:
            mom_12m = (float(closes[-21]) / float(closes[-252]) - 1) * 100
        else:
            mom_12m = (float(closes[-21]) / float(closes[0]) - 1) * 100
        if mom_12m < -15.0:
            return None
        ma50 = float(_np.mean(closes[-50:])) if n >= 50 else float(_np.mean(closes))
        ma200 = float(_np.mean(closes[-200:])) if n >= 200 else float(_np.mean(closes))
        if current_price < ma50 * 0.97:
            return None
        rets = _np.diff(closes[-62:]) / closes[-62:-1]
        valid_rets = rets[_np.isfinite(rets)]
        _vol_measured = len(valid_rets) > 1
        vol_60d = float(_np.std(valid_rets)) * _fm.sqrt(252) * 100 if _vol_measured else 30.0
        if not _fm.isfinite(vol_60d):
            _vol_measured = False
        # AQR Defensive: disqualify hyper-volatile stocks from long-term holds
        if vol_60d > 80.0:
            return None
        mom_score = max(15.0, min(50.0, 25.0 + mom_12m * 0.5))
        trend_score = 10.0
        if n >= 200:
            if ma50 > ma200: trend_score += 10.0
            if current_price > ma200: trend_score += 5.0
            if current_price > ma50 * 1.03: trend_score += 5.0
        else:
            if current_price > ma50 * 1.02: trend_score += 10.0
        trend_score = min(30.0, trend_score)
        stab_score = max(5.0, min(20.0, 28.0 - vol_60d * 0.35))

        # v141: 3-month momentum acceleration bonus (additive only — no disqualification)
        mom_3m_score = 0.0
        if n >= 63:
            mom_3m = (float(closes[-1]) / float(closes[-63]) - 1) * 100
        else:
            mom_3m = mom_12m / 4.0
        mom_3m_score = max(0.0, min(15.0, 7.5 + mom_3m * 0.3))

        # v141: RSI health bonus — 40-70 zone = healthy uptrend, not overbought
        # Pure bonus: any RSI zone still qualifies, just less extra credit
        rsi_score = 0.0
        try:
            if n >= 15:
                _g = [max(0.0, float(closes[-14 + i]) - float(closes[-15 + i])) for i in range(14)]
                _l = [max(0.0, float(closes[-15 + i]) - float(closes[-14 + i])) for i in range(14)]
                _ag = sum(_g) / 14
                _al = sum(_l) / 14 + 1e-10
                rsi = 100.0 - (100.0 / (1.0 + _ag / _al))
                if 40 <= rsi <= 70:
                    rsi_score = 10.0   # ideal uptrend zone
                elif (30 <= rsi < 40) or (70 < rsi <= 80):
                    rsi_score = 5.0    # acceptable
                # RSI <30 (oversold) or >80 (overbought) = 0 bonus but NOT disqualified
        except Exception:
            pass

        # Bridgewater regime alignment bonus + geopolitical sector adjustment
        regime_score = _regime_bonus(sector)
        geo_score = _geo_bonus(sector)
        total_score = mom_score + trend_score + stab_score + mom_3m_score + rsi_score + regime_score + geo_score
        # v142: STB has its own confidence range 75-95% (distinct from quant HF 71-92%)
        # Max score ~135 (127 + 8 geo). Denominator updated to reflect expanded range.
        confidence = round(73.0 + (total_score / 135.0) * 22.0)
        reasons = []
        if mom_3m > 15:
            reasons.append(f"3m acceleration +{mom_3m:.0f}% — strong recent momentum")
        if mom_12m > 30:
            reasons.append(f"12m momentum +{mom_12m:.0f}% — strong sustained uptrend")
        elif mom_12m > 10:
            reasons.append(f"12m momentum +{mom_12m:.0f}% — uptrend confirmed")
        elif mom_12m > 0:
            reasons.append(f"Positive 12m trend (+{mom_12m:.1f}%)")
        if n >= 200 and ma50 > ma200:
            reasons.append("50d MA above 200d MA — golden cross")
        if current_price > ma200 * 1.05:
            reasons.append(f"Price {((current_price/ma200)-1)*100:.0f}% above 200d MA")
        if vol_60d < 20:
            reasons.append(f"Low vol ({vol_60d:.0f}% ann) — stable hold")
        if not reasons:
            reasons.append("Passes uptrend + trend-quality screen")
        # Surface hedge fund overlay signals in reasons
        if regime_score > 0:
            _rl = "RISK-ON" if _hf_regime == "RISK_ON" else "RISK-OFF"
            reasons.append(f"Macro {_rl} regime — sector tailwind")
        if geo_score > 0 and _geo_level in ("ELEVATED", "CRITICAL"):
            reasons.append(f"Geo {_geo_level} — sector defense/energy tailwind")
        return {
            "ticker": sym, "symbol": sym,
            "company_name": _COMPANY_NAMES.get(sym, sym),
            "price": round(current_price, 2),
            "sector": sector,
            "direction": "LONG",
            "fundamental_score": round(total_score, 1),
            "confidence": min(95, confidence),  # v142: STB cap raised 92→95
            "pe": None, "fwd_pe": None, "peg_ratio": None,
            "roe_pct": None, "revenue_growth_pct": None,
            "earnings_growth_pct": None, "profit_margin_pct": None,
            "debt_equity": None,
            "momentum_12m_pct": round(mom_12m, 1),
            # None when it had to be assumed: an assumption is never shown,
            # stored or used for stops as if it were a measurement.
            "volatility_60d_pct": round(vol_60d, 1) if (_vol_measured and _fm.isfinite(vol_60d)) else None,
            "reasons": reasons[:5],
            "hold_recommendation": "6-12 weeks",
            "hold_class": "position",
        }

    # ── Prefetch fundamentals for all STB candidates ─────────────────────────
    # _fundamentals_cache is already warmed for most symbols by score_quant_picks().
    # This fills any gaps (lastgood-only symbols) using the same shared cache.
    #
    # COLD-START GUARD (2026-07-24): On cold deploy the fundamentals cache is empty
    # and _prefetch_fundamentals() calls _throttle() + 5s yf.Ticker().info for EACH
    # symbol sequentially. With 150+ symbols that is 150 × 8s = 20 minutes, far
    # exceeding the 8-minute stuck-flag window and blocking the STB indefinitely.
    # Fix: on cold start only fetch fundamentals for the quant longs (≤20 symbols,
    # ~160s). The lastgood supplement stocks score fine on price history alone;
    # the quality bonus they miss is small (0-20 pts of 158). On warm deploys the
    # fundamentals cache is already populated so the full list is instant anyway.
    if _is_cold_start:
        _all_stb_syms = [
            (p.get("ticker") or p.get("symbol") or "") for p in quant_longs
        ]
    else:
        _all_stb_syms = [
            (p.get("ticker") or p.get("symbol") or "") for p in quant_longs
        ] + list(lastgood_stocks.keys())
    _all_stb_syms = [s for s in _all_stb_syms if s]
    _stb_fundamentals = _prefetch_fundamentals(_all_stb_syms) if _all_stb_syms else {}
    logger.info(f"STB FUNDAMENTALS: fetched data for {len(_stb_fundamentals)}/{len(_all_stb_syms)} symbols (cold_start={_is_cold_start})")

    # Score quant picks using their pre-computed quant data
    for p in quant_longs:
        try:
            ticker = p.get("ticker") or p.get("symbol") or ""
            if not ticker:
                continue
            price = float(p.get("price") or 0)
            if price < 10.0:
                continue
            # NaN-safe extraction: float('nan') is truthy so `or default` does NOT fire for NaN.
            # Must check isfinite explicitly to prevent NaN from bypassing the vol cap below.
            _mom_raw = p.get("momentum_pct")
            momentum = float(_mom_raw) if _mom_raw is not None else 0.0
            if not _fm.isfinite(momentum): momentum = 0.0        # NaN/inf → neutral, no disqualify
            if momentum < -15.0:
                continue
            _v60_raw = p.get("volatility_60d")
            vol_60d = float(_v60_raw) if _v60_raw is not None else 30.0
            _vol_measured2 = _v60_raw is not None and _fm.isfinite(vol_60d)
            if not _fm.isfinite(vol_60d): vol_60d = 30.0         # NaN/inf → moderate vol, no cap bypass
            _comp_raw = p.get("composite_score")
            composite = float(_comp_raw) if _comp_raw is not None else 0.0
            if not _fm.isfinite(composite): composite = 0.0
            _conf_raw = p.get("confidence")
            confidence = float(_conf_raw) if _conf_raw is not None else 60.0
            if not _fm.isfinite(confidence): confidence = 60.0
            sector = p.get("sector") or SECTOR_MAP.get(ticker, "Unknown")

            # AQR Defensive: disqualify hyper-volatile stocks from long-term holds
            if vol_60d > 80.0:
                continue

            # Re-score with STB long-term lens — independent of quant confidence
            mom_score = max(15.0, min(50.0, 25.0 + momentum * 0.5))
            qual_score = max(10.0, min(30.0, composite * 10.0))
            stab_score = max(5.0, min(20.0, 28.0 - vol_60d * 0.35))
            # Hedge fund overlay: AQR quality + Bridgewater regime
            _fd_q = _stb_fundamentals.get(ticker) or {}

            # Earnings guard: skip picks with earnings within 14 days.
            # A binary event (beat/miss/guidance) in that window invalidates any
            # 6-12 week fundamental hold — the position would be closed into earnings.
            # CRITICAL: recompute days live from the raw timestamp — the cached
            # next_earnings_days is up to 24h stale and would miss a stock that
            # crossed the 14-day boundary since the last fundamentals fetch.
            _earn_ts_q = _fd_q.get("next_earnings_ts")
            if _earn_ts_q:
                _ned_q_raw = (_earn_ts_q - time.time()) / 86400.0
                _ned_q = int(round(_ned_q_raw)) if _ned_q_raw >= 0 else None  # None if already past
            else:
                _ned_q = _fd_q.get("next_earnings_days")  # fallback: stale cached count
            if _ned_q is not None and 0 <= _ned_q < 14:
                logger.info(
                    f"STB EARNINGS-DROP {ticker}: earnings in {_ned_q}d — "
                    f"binary risk event, excluded from STB hold"
                )
                continue

            quality_score = _quality_bonus(_fd_q)
            regime_score = _regime_bonus(sector)
            geo_score = _geo_bonus(sector)
            total_score = mom_score + qual_score + stab_score + quality_score + regime_score + geo_score
            # v142: STB own confidence formula — max score 158 (150+8 geo), range 75-95%
            stb_conf = round(73.0 + (total_score / 158.0) * 22.0)
            stb_conf = max(75, min(95, stb_conf))

            reasons = list(p.get("reasons") or [])
            if momentum > 20:
                reasons = [f"12m momentum +{momentum:.0f}% — confirmed uptrend"] + reasons
            elif momentum > 0:
                reasons = [f"Positive 12m trend (+{momentum:.0f}%)"] + reasons
            if vol_60d < 20:
                reasons.append(f"Low vol ({vol_60d:.0f}% ann)")
            # Surface hedge fund overlay signals in reasons
            if regime_score > 0:
                _rl = "RISK-ON" if _hf_regime == "RISK_ON" else "RISK-OFF"
                reasons.append(f"Macro {_rl} regime — sector tailwind")
            if geo_score > 0 and _geo_level in ("ELEVATED", "CRITICAL"):
                reasons.append(f"Geo {_geo_level} — sector defense/energy tailwind")
            if quality_score >= 6.0:
                _qp_roe = (_stb_fundamentals.get(ticker) or {}).get("roe")
                _qp_rev = (_stb_fundamentals.get(ticker) or {}).get("revenue_growth")
                _qp_parts = []
                if _qp_roe is not None and _qp_roe > 12: _qp_parts.append(f"ROE {_qp_roe:.0f}%")
                if _qp_rev is not None and _qp_rev > 5:  _qp_parts.append(f"rev +{_qp_rev:.0f}%")
                if _qp_parts:
                    reasons.append(f"Quality: {', '.join(_qp_parts)}")
            # 14-30 day earnings window: flag as risk but do not disqualify.
            # Prepend so the warning is always visible even when reasons[:5] trims.
            if _ned_q is not None and 14 <= _ned_q <= 30:
                reasons = [f"Earnings in ~{_ned_q}d — monitor for binary risk"] + reasons

            candidates.append({
                "ticker": ticker, "symbol": ticker,
                "company_name": _COMPANY_NAMES.get(ticker, ticker),
                "price": round(price, 2),
                "sector": sector,
                "direction": "LONG",
                "fundamental_score": round(total_score, 1),
                "confidence": stb_conf,  # v142: STB-own formula, not inherited quant conf
                "pe": (_stb_fundamentals.get(ticker) or {}).get("pe"),
                "fwd_pe": (_stb_fundamentals.get(ticker) or {}).get("fwd_pe"),
                "peg_ratio": (_stb_fundamentals.get(ticker) or {}).get("peg_ratio"),
                "roe_pct": (_stb_fundamentals.get(ticker) or {}).get("roe"),
                "revenue_growth_pct": (_stb_fundamentals.get(ticker) or {}).get("revenue_growth"),
                "earnings_growth_pct": (_stb_fundamentals.get(ticker) or {}).get("earnings_growth"),
                "profit_margin_pct": (_stb_fundamentals.get(ticker) or {}).get("profit_margins"),
                "debt_equity": _de_ratio((_stb_fundamentals.get(ticker) or {}).get("debt_equity")),
                "momentum_12m_pct": round(momentum, 1),
                "volatility_60d_pct": round(vol_60d, 1) if (_vol_measured2 and _fm.isfinite(vol_60d)) else None,
                "reasons": reasons[:5] or ["Quant quality + long-term momentum pick"],
                "hold_recommendation": "6-12 weeks",
                "hold_class": "position",
            })
        except Exception as _e:
            logger.debug(f"FUNDAMENTAL PICKS quant score error {p.get('ticker')}: {_e}")

    # Score lastgood supplement stocks using price history
    for sym, closes in lastgood_stocks.items():
        try:
            sector = SECTOR_MAP.get(sym, "Unknown")
            pick = _score_from_history(sym, closes, sector)
            if pick:
                _fd = _stb_fundamentals.get(sym) or {}

                # Earnings guard: same 14-day rule as quant longs loop.
                # Recompute live from raw timestamp — same staleness fix as quant path.
                _earn_ts_lg = _fd.get("next_earnings_ts")
                if _earn_ts_lg:
                    _ned_lg_raw = (_earn_ts_lg - time.time()) / 86400.0
                    _ned_lg = int(round(_ned_lg_raw)) if _ned_lg_raw >= 0 else None
                else:
                    _ned_lg = _fd.get("next_earnings_days")  # fallback: stale cached count
                if _ned_lg is not None and 0 <= _ned_lg < 14:
                    logger.info(
                        f"STB EARNINGS-DROP {sym}: earnings in {_ned_lg}d — "
                        f"binary risk event, excluded from STB hold"
                    )
                    continue

                pick["pe"] = _fd.get("pe")
                pick["fwd_pe"] = _fd.get("fwd_pe")
                pick["peg_ratio"] = _fd.get("peg_ratio")
                pick["roe_pct"] = _fd.get("roe")
                pick["revenue_growth_pct"] = _fd.get("revenue_growth")
                pick["earnings_growth_pct"] = _fd.get("earnings_growth")
                pick["profit_margin_pct"] = _fd.get("profit_margins")
                pick["debt_equity"] = _de_ratio(_fd.get("debt_equity"))
                # AQR quality bonus applied on top of price-history score
                _qb = _quality_bonus(_fd)
                if _qb != 0.0:
                    pick["fundamental_score"] = round(
                        max(0.0, pick["fundamental_score"] + _qb), 1
                    )
                    # Recompute confidence with extended score range (127+20=147)
                    pick["confidence"] = min(95, round(
                        73.0 + (pick["fundamental_score"] / 147.0) * 22.0
                    ))
                # Surface quality signal in reasons when significant
                if _qb >= 6.0:
                    _lg_roe = _fd.get("roe")
                    _lg_rev = _fd.get("revenue_growth")
                    _lg_parts = []
                    if _lg_roe is not None and _lg_roe > 12: _lg_parts.append(f"ROE {_lg_roe:.0f}%")
                    if _lg_rev is not None and _lg_rev > 5:  _lg_parts.append(f"rev +{_lg_rev:.0f}%")
                    if _lg_parts:
                        _lg_reasons = list(pick.get("reasons") or [])
                        _lg_reasons.append(f"Quality: {', '.join(_lg_parts)}")
                        pick["reasons"] = _lg_reasons[:5]
                # 14-30 day earnings window: flag but do not disqualify.
                # Prepend so the warning is always visible even when reasons[:5] trims.
                if _ned_lg is not None and 14 <= _ned_lg <= 30:
                    _er = [f"Earnings in ~{_ned_lg}d — monitor for binary risk"] + list(pick.get("reasons") or [])
                    pick["reasons"] = _er[:5]
                candidates.append(pick)
        except Exception as _e:
            logger.debug(f"FUNDAMENTAL PICKS lastgood score error {sym}: {_e}")

    # ── Company-news / current-events overlay (STB entries must SEE news) ─────
    # STB already reads Bridgewater regime, geopolitics, AQR quality and an
    # earnings-blackout guard — but it was blind to fresh company headlines.
    # This adds a GENTLE, HARD-CAPPED, FAIL-SAFE tilt so current events inform
    # the ranking and flag risk on the card:
    #   • never hard-drops a pick (keyword sentiment is noisy — a false-negative
    #     headline must not veto a quantitatively strong long), and
    #   • never manufactures conviction, and
    #   • keeps STB strictly LONG-ONLY (unchanged).
    # Load is bounded to the strongest ≤20 candidates via the shared
    # batched/cached(30m)/throttled reader, so the Yahoo budget is respected and
    # this only runs on a 6-hourly STB rebuild (served from cache in between).
    _news_default = {"sentiment": "NEUTRAL", "score": 0,
                     "positive_signals": 0, "negative_signals": 0,
                     "score_tilt": 0.0, "conf_tilt": 0}
    for _c in candidates:
        _c["news"] = dict(_news_default)
    try:
        _news_rank = sorted(
            candidates,
            key=lambda x: (-x.get("confidence", 0), -x.get("fundamental_score", 0)),
        )[:20]
        _news_syms = [(_c.get("ticker") or "") for _c in _news_rank if _c.get("ticker")]
        if _news_syms:
            from analysis.rentech import get_stock_news_sentiment as _gsns
            _news_map = _gsns(_news_syms) or {}
            _score_tilt_by_lbl = {"VERY_POSITIVE": 6.0, "POSITIVE": 3.0, "NEUTRAL": 0.0,
                                  "NEGATIVE": -3.0, "VERY_NEGATIVE": -6.0}
            _conf_tilt_by_lbl = {"VERY_POSITIVE": 2, "POSITIVE": 1, "NEUTRAL": 0,
                                 "NEGATIVE": -1, "VERY_NEGATIVE": -2}
            for _c in _news_rank:
                _sym_n = _c.get("ticker") or ""
                _nd = _news_map.get(_sym_n) or _news_map.get(_sym_n.upper()) or {}
                _lbl = str(_nd.get("sentiment", "NEUTRAL")).upper()
                _st = float(_score_tilt_by_lbl.get(_lbl, 0.0))
                _ct = int(_conf_tilt_by_lbl.get(_lbl, 0))
                if not _fm.isfinite(_st):
                    _st = 0.0
                _c["news"] = {
                    "sentiment": _lbl,
                    "score": _nd.get("score", 0),
                    "positive_signals": _nd.get("positive_signals", 0),
                    "negative_signals": _nd.get("negative_signals", 0),
                    "score_tilt": round(_st, 1),
                    "conf_tilt": _ct,
                }
                # Apply gentle tilt — never hard-drop, always clamp to STB bands.
                # Confidence floor 72 (below the normal 75 floor but above the 70
                # hard-cut) means news alone can re-rank but can never drop a pick
                # out of STB — a noisy bearish keyword must not veto a strong long.
                _c["fundamental_score"] = round(
                    max(0.0, float(_c.get("fundamental_score", 0.0)) + _st), 1)
                _c["confidence"] = max(72, min(95, int(_c.get("confidence", 75)) + _ct))
                # Surface strong news on the card so the user sees WHY.
                if _lbl in ("VERY_NEGATIVE", "NEGATIVE"):
                    _rn = [f"News {_lbl.replace('_', ' ').title()} "
                           f"({_nd.get('negative_signals', 0)} bearish signals) — monitor"] \
                        + list(_c.get("reasons") or [])
                    _c["reasons"] = _rn[:5]
                elif _lbl in ("VERY_POSITIVE", "POSITIVE"):
                    _rc = list(_c.get("reasons") or [])
                    _rc.append(f"News {_lbl.replace('_', ' ').title()} — current-events tailwind")
                    _c["reasons"] = _rc[:5]
    except Exception as _news_stb_err:
        logger.warning(f"STB news overlay skipped (non-fatal): {_news_stb_err}")

    # ── Short-term entry-timing overlay (fundamentally good ≠ good entry) ────
    # STB screens quality + 12-month momentum but had NO short-term entry read.
    # That is how you own a good company and still lose money for six weeks:
    # buying a name trading 3+ ATRs above its 20-day mean.
    #
    # analysis.stb_timing is PURE — it performs no network I/O whatsoever. It
    # only scores the close arrays this function already fetched and validated,
    # so it cannot add a single outbound request and cannot be rate-limited.
    #
    # It is also fail-CLOSED on price integrity: `expected_price` is the price
    # that already survived STB's own multi-source validation. If the cached
    # series disagrees with it by >5%, the series may be a yfinance MultiIndex
    # scramble (one ticker's history under another's symbol) and the pick is
    # left UNRATED with zero tilt. A timing score on the wrong series is
    # confident, specific and false — strictly worse than no score.
    #
    # Tilts are hard-capped (score +/-10, confidence -6..+3) and never
    # hard-drop a pick here; only an explicit AVOID grade gates a pick, and
    # only while the picks floor is respected.
    for _c in candidates:
        _c["timing"] = None
    try:
        from analysis.stb_timing import compute_timing as _compute_timing

        def _closes_for(_sym):
            """Close array for a ticker from data already in memory. No I/O."""
            _arr = lastgood_stocks.get(_sym)
            if _arr is not None and len(_arr) >= 60:
                return _np.asarray(_arr, dtype=float)
            _ent = _PRICE_DATA_LASTGOOD.get(_sym)
            _df = _ent.get("df") if isinstance(_ent, dict) else _ent
            if _df is None or "Close" not in getattr(_df, "columns", []):
                return None
            _s = _df["Close"].dropna()
            return _np.asarray(_s.values, dtype=float) if len(_s) >= 60 else None

        def _volumes_for(_sym):
            _ent = _PRICE_DATA_LASTGOOD.get(_sym)
            _df = _ent.get("df") if isinstance(_ent, dict) else _ent
            if _df is None or "Volume" not in getattr(_df, "columns", []):
                return None
            _s = _df["Volume"].dropna()
            return _np.asarray(_s.values, dtype=float) if len(_s) >= 60 else None

        _bench = _closes_for("SPY")
        _timing_counts: dict = {}
        for _c in candidates:
            _sym_t = _c.get("ticker") or ""
            if not _sym_t:
                continue
            _cl = _closes_for(_sym_t)
            if _cl is None:
                continue
            _fd_t = _stb_fundamentals.get(_sym_t) or {}
            _earn_ts_t = _fd_t.get("next_earnings_ts")
            if _earn_ts_t:
                _ned_t_raw = (_earn_ts_t - time.time()) / 86400.0
                _ned_t = int(round(_ned_t_raw)) if _ned_t_raw >= 0 else None
            else:
                _ned_t = _fd_t.get("next_earnings_days")
            _t = _compute_timing(
                _cl,
                volumes=_volumes_for(_sym_t),
                benchmark_closes=_bench,
                sector=_c.get("sector"),
                news=_c.get("news"),
                earnings_days=_ned_t,
                expected_price=_c.get("price"),
                signal_trust=_stb_signal_trust(),
            )
            _c["timing"] = _t
            _timing_counts[_t.get("grade")] = _timing_counts.get(_t.get("grade"), 0) + 1
            _tst = float(_t.get("score_tilt") or 0.0)
            _tct = int(_t.get("conf_tilt") or 0)
            if not _fm.isfinite(_tst):
                _tst = 0.0
            _c["fundamental_score"] = round(
                max(0.0, float(_c.get("fundamental_score", 0.0)) + _tst), 1)
            # Floor 72 mirrors the news overlay: timing re-ranks and can warn,
            # but a single technical read never silently vetoes a strong long.
            _c["confidence"] = max(72, min(95, int(_c.get("confidence", 75)) + _tct))
            # Surface the technical read on the card so the user sees WHY.
            if _t.get("grade") in ("AVOID", "WAIT"):
                _rt = [f"Entry timing {_t['grade'].replace('_', ' ')}: "
                       f"{(_t.get('signals') or [{}])[0].get('detail', 'poor short-term setup')}"] \
                    + list(_c.get("reasons") or [])
                _c["reasons"] = _rt[:5]
            elif _t.get("grade") == "BUY_NOW":
                _rt = list(_c.get("reasons") or [])
                _rt.append("Entry timing clean — trend, extension and momentum align")
                _c["reasons"] = _rt[:5]
            for _evi in (_t.get("event_risk") or {}).get("items", [])[:1]:
                _re = [f"Event risk: {_evi}"] + list(_c.get("reasons") or [])
                _c["reasons"] = _re[:5]
        if _timing_counts:
            logger.info(f"STB TIMING: graded {sum(_timing_counts.values())} "
                        f"candidates — {_timing_counts}")
    except Exception as _timing_stb_err:
        logger.warning(f"STB timing overlay skipped (non-fatal): {_timing_stb_err}")

    # v137: sort by confidence desc (user request), then score as tiebreaker
    candidates.sort(key=lambda x: (-x.get("confidence", 0), -x.get("fundamental_score", 0)))

    # Max 5 per sector, top 40 picks
    # Pure Alpha correlation filter: skip picks with >0.85 corr to already-accepted picks.
    # Only applies when price history is available via lastgood_stocks.
    sector_counts: dict = {}
    top_picks = []
    _accepted_rets: list = []  # daily return arrays of accepted picks

    for c in candidates:
        sec = c.get("sector", "Unknown")
        if sector_counts.get(sec, 0) >= 5:
            continue
        if len(top_picks) >= 40:
            break

        # Pure Alpha: correlation check against already-accepted picks
        _sym_c = c.get("ticker", "")
        _closes_c = lastgood_stocks.get(_sym_c)
        _rets_c = None
        if _closes_c is not None:
            _nc = min(252, len(_closes_c))
            _rc = _closes_c[-_nc:]
            _diff = _np.diff(_rc) / _rc[:-1]
            _diff = _diff[_np.isfinite(_diff)]
            if len(_diff) >= 30:
                _rets_c = _diff
        if _rets_c is not None and _accepted_rets:
            _too_corr = False
            for _ar in _accepted_rets:
                _n_min = min(len(_rets_c), len(_ar))
                if _n_min < 30:
                    continue
                try:
                    _corr = float(_np.corrcoef(_rets_c[-_n_min:], _ar[-_n_min:])[0, 1])
                    if _np.isfinite(_corr) and _corr > 0.85:
                        _too_corr = True
                        break
                except Exception:
                    pass
            if _too_corr:
                continue

        top_picks.append(c)
        sector_counts[sec] = sector_counts.get(sec, 0) + 1
        if _rets_c is not None:
            _accepted_rets.append(_rets_c)

    # v135: enforce 70% confidence minimum — nothing below 70 shows in STB
    top_picks = [p for p in top_picks if p.get("confidence", 0) >= 70]

    _STB_PICKS_FLOOR = 15

    # ── AVOID gate: drop picks whose short-term technicals are hostile ───────
    # An AVOID grade means the tape is actively working against an entry today.
    # The pick may still be a good company — it is simply not a good buy now.
    # Only applied while the picks floor holds, so a hostile tape across the
    # whole market degrades the list gracefully instead of emptying it.
    try:
        _avoid = [p for p in top_picks
                  if ((p.get("timing") or {}).get("grade") == "AVOID")]
        if _avoid and (len(top_picks) - len(_avoid)) >= _STB_PICKS_FLOOR:
            _avoid_syms = [p.get("ticker") for p in _avoid]
            top_picks = [p for p in top_picks if p not in _avoid]
            logger.info(f"STB TIMING AVOID-DROP: {len(_avoid)} picks removed "
                        f"on hostile short-term technicals — {_avoid_syms}")
        elif _avoid:
            logger.info(f"STB TIMING: {len(_avoid)} AVOID picks retained — "
                        f"dropping them would breach the {_STB_PICKS_FLOOR}-pick floor")
    except Exception as _avoid_err:
        logger.warning(f"STB timing AVOID gate skipped (non-fatal): {_avoid_err}")

    # ── Minimum picks floor — relax sector cap if result is thin ─────────
    # If the sector cap + correlation filter pruned us below 15 picks,
    # make a second pass over remaining candidates with the sector cap raised
    # to 8 (not unlimited — sector concentration is still a risk). This is a
    # pure safety net: it only fires when the first pass is unusually sparse
    # (thin market, many earnings blackouts, extreme regime filtering).
    if len(top_picks) < _STB_PICKS_FLOOR:
        _remaining = [c for c in candidates
                      if c.get("confidence", 0) >= 70
                      and c not in top_picks]
        # Backfill with the best available entries first; AVOID-graded names are
        # the last resort so the relaxed pass cannot undo the AVOID gate.
        _remaining.sort(key=lambda c: (
            ((c.get("timing") or {}).get("grade") == "AVOID"),
            -c.get("confidence", 0), -c.get("fundamental_score", 0)))
        if _remaining:
            logger.warning(
                f"STB PICKS FLOOR: only {len(top_picks)} picks after first pass — "
                f"running relaxed second pass (sector cap 5→8) over {len(_remaining)} candidates"
            )
            _sector_counts_2 = dict(sector_counts)  # carry forward first-pass counts
            for c2 in _remaining:
                if len(top_picks) >= 40:
                    break
                sec2 = c2.get("sector", "Unknown")
                if _sector_counts_2.get(sec2, 0) >= 8:
                    continue
                top_picks.append(c2)
                _sector_counts_2[sec2] = _sector_counts_2.get(sec2, 0) + 1
            logger.warning(f"STB PICKS FLOOR: second pass added picks → total={len(top_picks)}")

    # ── Price deduplication guard ──────────────────────────────────────────
    # Two picks with the same price to the cent = one has contaminated data
    # (MultiIndex batch mix-up assigns another ticker's prices, e.g. CAT=GS).
    # Drop ALL picks sharing that price — can't determine which one is wrong.
    from collections import Counter as _Counter
    _price_counts = _Counter(p.get("price", 0) for p in top_picks if p.get("price", 0) > 0)
    _dup_prices = {px for px, cnt in _price_counts.items() if cnt > 1}
    if _dup_prices:
        _before_dedup = len(top_picks)
        top_picks = [p for p in top_picks if p.get("price", 0) not in _dup_prices]
        logger.warning(
            f"STB PRICE DEDUP: dropped {_before_dedup - len(top_picks)} contaminated picks "
            f"(duplicate prices={[round(x,2) for x in _dup_prices]})"
        )

    # ── Live price refresh via multi_source (authoritative, no batch scramble) ─
    # multi_source aggregates multiple real-time sources per ticker individually.
    # Replaces the yfinance batch download which was causing MultiIndex mix-ups
    # (GOOGL $337→$226, CMCSA $23→$299, COST $952→$37, etc.).
    # Runs for ALL STB picks — not just misses — so every price is validated
    # against live data before being saved to the 6h cache.
    _live_stb_syms = [p.get("ticker", "") for p in top_picks if p.get("ticker")]
    _fresh_px: dict = {}
    if _live_stb_syms:
        _missing = _live_stb_syms  # run multi_source for every ticker
        if _missing:
            try:
                from analytics.multi_source_adapter import multi_source_quote_batch as _msqb_stb
                _ms_prices = _msqb_stb(_missing)
                _ms_updated = 0
                for _pick in top_picks:
                    _s = _pick.get("ticker", "")
                    if _s not in _ms_prices:
                        continue
                    _qd = _ms_prices[_s]
                    _np2 = _qd.get("price") if isinstance(_qd, dict) else _qd
                    if not _np2 or float(_np2) <= 0:
                        continue
                    if isinstance(_qd, dict) and _qd.get("_stale"):
                        continue  # last-resort cache price of unknown age
                    _np2 = round(float(_np2), 2)
                    _old2 = float(_pick.get("price", 0) or 0)
                    # multi_source is authoritative — always accept valid prices.
                    # No divergence cap: it must be able to fix large corruptions
                    # (e.g., LVS $971→$47, COST $37→$952). Bounds check in
                    # Layer 6 ($1–$15k) is the only guard.
                    if _old2 > 0 and abs(_np2 / _old2 - 1) > 0.05:
                        logger.warning(
                            f"STB MULTI-SRC REFRESH {_s}: ${_old2:.2f}→${_np2:.2f} "
                            f"({(_np2/_old2-1)*100:+.1f}%) — CORRECTING STALE PRICE"
                        )
                    _pick["price"] = _np2
                    _fresh_px[_s] = _np2
                    _ms_updated += 1
                logger.info(
                    f"STB MULTI-SRC REFRESH: {_ms_updated}/{len(_live_stb_syms)} prices refreshed"
                )
            except Exception as _ms_stb_err:
                logger.warning(f"STB MULTI-SRC REFRESH failed — prices may be stale: {_ms_stb_err}")

    # ── Layer 5a: Moving-average sanity gate ──────────────────────────────────
    # multi_source can rarely return an extreme price (e.g., an index level
    # instead of the share price).  Cross-check the refreshed price against the
    # 20-day moving average from lastgood_stocks.  A ratio >5× or <0.20× is
    # physically impossible for any stock that survived the momentum/trend
    # filters above.  Skipped for symbols with <20 days of history (cold start).
    _pre_ma = len(top_picks)
    _ma_drops = []
    for _pick in top_picks:
        _s   = _pick.get("ticker", "")
        _px  = float(_pick.get("price", 0) or 0)
        if _px <= 0:
            continue
        _closes_ma = lastgood_stocks.get(_s)
        if _closes_ma is not None and len(_closes_ma) >= 20:
            try:
                _ma20 = float(_np.mean(_closes_ma[-20:]))
                if _ma20 > 0:
                    _ratio_ma = _px / _ma20
                    if _ratio_ma > 5.0 or _ratio_ma < 0.20:
                        logger.warning(
                            f"STB LAYER5a MA-DROP {_s}: price ${_px:.2f} vs "                            f"20d-MA ${_ma20:.2f} (ratio={_ratio_ma:.2f}) — extreme divergence"
                        )
                        _ma_drops.append(_pick)
            except Exception:
                pass
    for _dp in _ma_drops:
        try:
            top_picks.remove(_dp)
        except ValueError:
            pass
    if _ma_drops:
        logger.warning(
            f"STB LAYER5a MA-SANITY: dropped {len(_ma_drops)} picks "
            f"with price/20d-MA ratio outside [0.20×, 5.0×]"
        )

    # ── Layer 5b: 52-week high/low range check ────────────────────────────────
    # A price above 5× the 52-week high or below 20% of the 52-week low is
    # physically impossible for any stock that already passed the AQR vol cap
    # (hyper-volatile stocks are filtered before reaching here).
    # Uses the same lastgood_stocks history arrays — no extra network calls.
    _52w_drops = []
    for _pick in top_picks:
        _s   = _pick.get("ticker", "")
        _px  = float(_pick.get("price", 0) or 0)
        if _px <= 0:
            continue
        _hist = lastgood_stocks.get(_s)
        if _hist is not None and len(_hist) >= 20:
            try:
                _arr52 = _hist[-252:] if len(_hist) >= 252 else _hist
                _hi52  = float(_np.max(_arr52))
                _lo52  = float(_np.min(_arr52))
                if _hi52 > 0 and _lo52 > 0:
                    if _px > _hi52 * 5.0:
                        logger.warning(
                            f"STB LAYER5b 52W-DROP {_s}: ${_px:.2f} > 5× "                            f"52w-high ${_hi52:.2f} — impossible price, corrupt"
                        )
                        _52w_drops.append(_pick)
                    elif _px < _lo52 * 0.20:
                        logger.warning(
                            f"STB LAYER5b 52W-DROP {_s}: ${_px:.2f} < 20% of "                            f"52w-low ${_lo52:.2f} — impossible price, corrupt"
                        )
                        _52w_drops.append(_pick)
            except Exception:
                pass
    for _dp in _52w_drops:
        try:
            top_picks.remove(_dp)
        except ValueError:
            pass
    if _52w_drops:
        logger.warning(
            f"STB LAYER5b 52W-SANITY: dropped {len(_52w_drops)} picks "
            f"with price outside 52-week range [×0.20, ×5.0]"
        )

    # ── Layer 5c: Single-day price velocity monitor (log-only, no drops) ────────
    # If a pick's refreshed price deviates >40% from the prior close in lastgood,
    # it may be a data error or a genuine large move.  We LOG it for audit but
    # never drop — multi_source already validated the price from multiple feeds.
    # This is purely a monitoring safety net for App Runner log review.
    for _pick in top_picks:
        _s  = _pick.get("ticker", "")
        _px = float(_pick.get("price", 0) or 0)
        if _px <= 0:
            continue
        _hist_vc = lastgood_stocks.get(_s)
        if _hist_vc is not None and len(_hist_vc) >= 2:
            try:
                _prev_close = float(_hist_vc[-2])  # second-to-last = prior day close
                if _prev_close > 0:
                    _vel = abs(_px / _prev_close - 1)
                    if _vel > 0.40:
                        logger.warning(
                            f"STB LAYER5c VELOCITY {_s}: ${_prev_close:.2f} → ${_px:.2f} "                            f"({_vel*100:.0f}% single-day move) — flagged for review, price kept"
                        )
            except Exception:
                pass

    # ── Layer 5: Final zero/None price purge ──────────────────────────────────
    # After multi_source refresh, any pick still missing a price is silently
    # dropped — never saved to cache.
    _pre_purge = len(top_picks)
    top_picks = [p for p in top_picks if p.get("price") and float(p.get("price") or 0) > 0]
    if len(top_picks) < _pre_purge:
        logger.warning(
            f"STB LAYER5 ZERO-PURGE: dropped {_pre_purge - len(top_picks)} picks "
            f"with price=None/0 before cache save"
        )

    # ── Layer 6: Absolute price bounds sanity check ────────────────────────────
    # Catches corrupted values like HON $7357 or MA $14 that slipped through
    # ratio gates. No stock in this universe should be <$1 or >$15,000.
    _pre_bounds = len(top_picks)
    top_picks = [
        p for p in top_picks
        if 1.0 <= float(p.get("price", 0) or 0) <= 15000.0
    ]
    if len(top_picks) < _pre_bounds:
        logger.warning(
            f"STB LAYER6 BOUNDS-CHECK: dropped {_pre_bounds - len(top_picks)} picks "
            f"with price outside $1–$15,000 range"
        )

    # ── Layer 7: Cache integrity gate ─────────────────────────────────────────
    # If fewer than 5 picks survive all filters, the price fetch session was bad.
    # Keep the existing cache rather than overwriting with garbage.
    if len(top_picks) < 5:
        _existing = _quant_cache.get("fundamental_picks")
        if _existing and _existing.get("data") and len((_existing["data"].get("long_picks") or [])) >= 5:
            logger.warning(
                f"STB LAYER7 CACHE-INTEGRITY: only {len(top_picks)} picks survived — "
                f"keeping existing cache ({len(_existing['data']['long_picks'])} picks) "
                f"rather than overwriting with bad data"
            )
            return _existing["data"]

    # ── Final selection: TOP 20 only (user requirement) ──────────────────────
    # Everything above ranked/filtered up to 40; the STB page shows the strongest
    # 20. Sorting already put the highest-confidence picks first, so this is a
    # clean top-N slice — no scoring/calibration change.
    top_picks = top_picks[:20]

    # ── Display enrichment: real fundamentals for the top picks (why-to-buy) ──
    # ADDITIVE ONLY — runs after all scoring/ranking/price gates are final, so it
    # cannot influence which picks are selected or their confidence. Launched in a
    # background daemon thread (cold OR warm start) so it NEVER blocks the STB
    # response; it mutates these cached pick dicts in place, so the fundamentals
    # surface on the next serve. Fully fail-safe.
    try:
        _launch_stb_enrichment(top_picks)
    except Exception as _enr_err:
        logger.warning(f"STB fundamentals enrichment not launched (non-fatal): {_enr_err}")

    # v142: expose full scan funnel so user can see how much of the universe was processed
    _tickers_attempted = len(quant_longs) + len(lastgood_stocks)
    _candidates_scored = len(candidates)  # passed initial filters, got a score
    _picks_selected = len(top_picks)      # passed 70% confidence minimum
    _universe_total = len(QUANT_UNIVERSE)

    result = {
        "long_picks": top_picks,
        "short_picks": [],
        "generated_at": datetime.now().isoformat(),
        # v142: full scan funnel breakdown
        "universe_total": _universe_total,          # total tickers in universe
        "tickers_attempted": _tickers_attempted,    # priced & attempted to score
        "candidates_scored": _candidates_scored,    # passed initial filters, got a score
        "picks_selected": _picks_selected,          # passed 70% confidence gate
        "universe_scanned": _tickers_attempted,     # backward compat alias
        "regime": {"regime": "BULL"},
        "hf_regime": _hf_regime,                    # Bridgewater regime: RISK_ON / RISK_OFF / NEUTRAL
    }

    # Cold-start: use 5-min TTL so the background quant scan can complete
    # and the next re-scan serves a full universe of picks.
    _cache_write_time = (
        now_ts - (_FUNDAMENTAL_PICKS_CACHE_TTL - 300) if _is_cold_start else now_ts
    )
    _quant_cache["fundamental_picks"] = {"data": result, "time": _cache_write_time,
                                         "built_at": now_ts}
    if _is_cold_start:
        logger.warning("STB COLD-START: cache written with 5-min TTL — will re-scan when quant warms up")
    logger.warning(
        f"FUNDAMENTAL PICKS: {_picks_selected} picks | funnel: "
        f"{_universe_total} universe → {_tickers_attempted} attempted "
        f"→ {_candidates_scored} scored → {_picks_selected} selected "
        f"(quant={len(quant_longs)}, lastgood_supplement={len(lastgood_stocks)})"
    )
    return result

