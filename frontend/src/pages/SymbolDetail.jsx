import { useState, useEffect } from 'react'
import { useParams, useSearchParams, useLocation, Link } from 'react-router-dom'
import AnalysisDashboard from '../components/AnalysisDashboard'
import QuantAnalytics from '../components/QuantAnalytics'
import { addPickToWatchlist, WATCHLIST_ENABLED } from '../lib/watchlist'

// ─── Quant HF Signal Card ─────────────────────────────────────────────────────
function QuantHFCard({ sig }) {
  if (!sig) return null
  const isLong  = sig.direction === 'LONG'
  const isShort = sig.direction === 'SHORT'
  const dirCol  = isLong ? 'text-emerald-300' : isShort ? 'text-rose-300' : 'text-neutral-400'
  const borderCol = isLong ? 'border-emerald-800/40' : isShort ? 'border-rose-800/40' : 'border-neutral-700'
  const bgCol     = isLong ? 'bg-emerald-950/20' : isShort ? 'bg-rose-950/20' : 'bg-neutral-900/20'
  const arrow     = isLong ? '▲' : isShort ? '▼' : '·'

  const topFactors = sig.factors
    ? Object.entries(sig.factors)
        .map(([k, v]) => ({ name: k, contrib: v?.contribution ?? 0 }))
        .filter(e => Math.abs(e.contrib) > 0.02)
        .sort((a, b) => Math.abs(b.contrib) - Math.abs(a.contrib))
        .slice(0, 6)
    : []
  const maxAbs = topFactors.length ? Math.max(...topFactors.map(e => Math.abs(e.contrib)), 0.01) : 0.01

  return (
    <div className={`${bgCol} border ${borderCol} rounded-xl p-5 mb-6`}>
      <div className="flex flex-wrap items-start justify-between gap-3 mb-4">
        <div>
          <p className="text-[10px] font-bold uppercase tracking-widest text-neutral-500 mb-1">
            Quant HF · 22-Factor Technical Model
          </p>
          <div className="flex items-center gap-3">
            <span className={`text-2xl font-black ${dirCol}`}>{arrow} {sig.direction}</span>
            <span className="text-neutral-600">|</span>
            <div>
              <div className="text-[10px] text-neutral-500">Confidence</div>
              <div className={`text-xl font-black font-mono ${dirCol}`}>{sig.confidence ?? '—'}%</div>
            </div>
            <div>
              <div className="text-[10px] text-neutral-500">Composite score</div>
              <div className="text-xl font-black font-mono text-white">{sig.composite_score?.toFixed(2) ?? '—'}</div>
            </div>
          </div>
        </div>
        <div className="text-[10px] text-neutral-600 text-right">
          <div>Regime-aware multi-factor</div>
          <div>momentum · value · quality</div>
          <div>RSI · vol · smart money</div>
        </div>
      </div>

      {topFactors.length > 0 && (
        <div>
          <p className="text-[10px] font-bold uppercase tracking-widest text-neutral-500 mb-2">Factor breakdown</p>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-x-6 gap-y-1.5">
            {topFactors.map(e => {
              const bull = e.contrib > 0
              const pct  = Math.abs(e.contrib) / maxAbs * 100
              return (
                <div key={e.name} className="flex items-center gap-2">
                  <span className="text-[10px] text-neutral-400 w-28 truncate capitalize">{e.name.replace(/_/g, ' ')}</span>
                  <div className="flex-1 h-1.5 bg-neutral-800 rounded-full overflow-hidden">
                    <div
                      className={`h-full rounded-full ${bull ? 'bg-emerald-500/70' : 'bg-rose-500/70'}`}
                      style={{ width: `${pct}%` }}
                    />
                  </div>
                  <span className={`text-[10px] font-mono w-10 text-right ${bull ? 'text-emerald-400' : 'text-rose-400'}`}>
                    {e.contrib > 0 ? '+' : ''}{e.contrib.toFixed(2)}
                  </span>
                </div>
              )
            })}
          </div>
        </div>
      )}
    </div>
  )
}

// SYMBOL DETAIL — drill-down for a Symbols-to-Buy pick.
// Shows the why-to-buy (entry/stop/target/R-R/reasons from the picks engine)
// PLUS the full /api/analyze view (chart, signal, indicators, risk, forecast).

function formatPrice(v) {
  if (v == null || isNaN(v)) return '—'
  return '$' + Number(v).toFixed(2)
}
function formatPct(v) {
  if (v == null || isNaN(v)) return '—'
  const n = Number(v)
  return (n >= 0 ? '+' : '') + n.toFixed(2) + '%'
}

// Carry an STB pick into the Watchlist with its entry/stop/target intact, so the
function PickSummaryCard({ pick, side }) {
  if (!pick) return null
  const isLong = side === 'long'
  // ONE VERDICT: this card speaks with the System Decision and the entry call
  // shown below it and on the Symbols-to-Buy page. A selected name whose
  // verdict is not bullish is shown in neutral, never as a green "LONG".
  const sv = pick.system_verdict || null
  const grade = pick.timing && pick.timing.ok ? pick.timing.grade : null
  const buyable = sv ? (grade === 'BUY_NOW' || grade === 'ACCUMULATE') : isLong
  const bearish = sv ? (sv.ok && (sv.action === 'REDUCE' || sv.action === 'AVOID')) : !isLong
  const badge = sv ? (sv.ok ? sv.action : (sv.action === 'UNRATED' ? 'UNRATED' : 'GRADING')) : (isLong ? 'LONG' : 'SHORT')
  const dirColor = buyable ? 'text-emerald-300' : bearish ? 'text-rose-300' : 'text-neutral-200'
  const dirBg = buyable ? 'from-emerald-950/30 to-emerald-900/10 border-emerald-700/40'
    : bearish ? 'from-rose-950/30 to-rose-900/10 border-rose-700/40'
    : 'from-neutral-900/60 to-neutral-900/20 border-neutral-700'
  const [wlState, setWlState] = useState(null) // null | 'added' | 'exists' | 'error'

  return (
    <div className={`bg-gradient-to-br ${dirBg} border rounded-xl p-6 mb-6`}>
      <div className="flex flex-wrap items-start justify-between gap-4 mb-5">
        <div>
          <div className="flex items-center gap-3">
            <h2 className="text-3xl font-black text-white">{pick.ticker}</h2>
            <span className={`px-2 py-1 rounded text-xs font-bold border ${
              buyable ? 'bg-emerald-500/15 border-emerald-500/40 text-emerald-300'
                : bearish ? 'bg-rose-500/15 border-rose-500/40 text-rose-300'
                : 'bg-neutral-800 border-neutral-600 text-neutral-200'
            }`}>
              {badge}
            </span>
          </div>
          <p className="text-sm text-neutral-400 mt-1">
            {pick.sector || 'Unknown sector'} · Hold {pick.recommended_hold || '3-5 days minimum'}
          </p>
        </div>
        <div className="text-right">
          <div className="text-[10px] uppercase tracking-wider text-neutral-500">Model confidence</div>
          <div className={`text-2xl font-black ${dirColor}`}>
            {pick.confidence != null ? Math.round(pick.confidence) + '%' : '—'}
          </div>
          <div className="text-[10px] text-neutral-500">
            Score {pick.composite_score?.toFixed(2) ?? '—'}
          </div>
        </div>
      </div>

      <div className="grid grid-cols-2 md:grid-cols-4 gap-3 mb-5">
        <div className="bg-neutral-900/60 border border-neutral-800 rounded-lg px-3 py-2">
          <div className="text-[10px] uppercase tracking-wider text-neutral-500">Entry</div>
          <div className="text-lg font-bold text-white font-mono">{formatPrice(pick.entry_price)}</div>
        </div>
        <div className="bg-neutral-900/60 border border-rose-800/40 rounded-lg px-3 py-2">
          <div className="text-[10px] uppercase tracking-wider text-rose-400">Stop loss</div>
          <div className="text-lg font-bold text-rose-200 font-mono">{formatPrice(pick.stop_loss)}</div>
          <div className="text-[10px] text-neutral-500">
            {pick.stop_distance_pct != null
              ? (isLong ? '-' : '+') + pick.stop_distance_pct.toFixed(1) + '%'
              : '—'}
          </div>
        </div>
        <div className="bg-neutral-900/60 border border-emerald-800/40 rounded-lg px-3 py-2">
          <div className="text-[10px] uppercase tracking-wider text-emerald-400">Target</div>
          <div className="text-lg font-bold text-emerald-200 font-mono">{formatPrice(pick.target_price)}</div>
          <div className="text-[10px] text-neutral-500">
            {pick.target_distance_pct != null
              ? (isLong ? '+' : '-') + pick.target_distance_pct.toFixed(1) + '%'
              : '—'}
          </div>
        </div>
        <div className="bg-neutral-900/60 border border-neutral-700/60 rounded-lg px-3 py-2">
          <div className="text-[10px] uppercase tracking-wider text-neutral-400">Reward / Risk</div>
          <div className="text-lg font-bold text-white font-mono">
            {pick.reward_risk_ratio != null ? pick.reward_risk_ratio.toFixed(2) + 'x' : '—'}
          </div>
          <div className="text-[10px] text-neutral-500">volatility-sized · 1.25x floor</div>
        </div>
      </div>

      {pick.reasons && pick.reasons.length > 0 && (
        <div>
          <div className="text-[11px] uppercase tracking-wider text-neutral-500 mb-2 font-bold">
            Why {isLong ? 'BUY' : 'SHORT'} — model reasoning
          </div>
          <ul className="space-y-1.5">
            {pick.reasons.map((r, i) => (
              <li key={i} className="text-sm text-neutral-200 flex items-start gap-2">
                <span className={`mt-1.5 w-1.5 h-1.5 rounded-full flex-shrink-0 ${isLong ? 'bg-emerald-400' : 'bg-rose-400'}`}></span>
                <span>{r}</span>
              </li>
            ))}
          </ul>
        </div>
      )}

      <div className="mt-5 grid grid-cols-3 gap-3 text-xs">
        {pick.rsi14 != null && (
          <div className="bg-neutral-900/60 border border-neutral-800 rounded px-3 py-2">
            <span className="text-neutral-500">RSI(14)</span>
            <span className="ml-2 text-white font-mono font-bold">{pick.rsi14.toFixed(1)}</span>
          </div>
        )}
        {pick.volatility_60d_pct != null && (
          <div className="bg-neutral-900/60 border border-neutral-800 rounded px-3 py-2">
            <span className="text-neutral-500">60d vol</span>
            <span className="ml-2 text-white font-mono font-bold">{pick.volatility_60d_pct.toFixed(1)}%</span>
          </div>
        )}
        {pick.momentum_pct != null && (
          <div className="bg-neutral-900/60 border border-neutral-800 rounded px-3 py-2">
            <span className="text-neutral-500">Momentum</span>
            <span className={`ml-2 font-mono font-bold ${pick.momentum_pct >= 0 ? 'text-emerald-300' : 'text-rose-300'}`}>
              {formatPct(pick.momentum_pct)}
            </span>
          </div>
        )}
      </div>

      {isLong && WATCHLIST_ENABLED && (
        <div className="mt-5">
          <button
            onClick={() => setWlState(addPickToWatchlist(pick))}
            disabled={wlState === 'added' || wlState === 'exists'}
            className={`w-full px-4 py-3 rounded-lg font-bold text-sm transition-colors ${
              wlState === 'added'
                ? 'bg-emerald-600/20 border border-emerald-600/50 text-emerald-300 cursor-default'
                : wlState === 'exists'
                ? 'bg-neutral-800 border border-neutral-700 text-neutral-400 cursor-default'
                : wlState === 'error'
                ? 'bg-rose-600/20 border border-rose-600/50 text-rose-300 hover:bg-rose-600/30'
                : 'bg-white text-black hover:bg-neutral-200'
            }`}
          >
            {wlState === 'added'
              ? '✓ Added to watchlist — stop & target carried over'
              : wlState === 'exists'
              ? 'Already in your watchlist'
              : wlState === 'error'
              ? 'Could not add — try again'
              : (buyable ? 'Add to watchlist (buy this pick)' : 'Add to watchlist (track only — no entry now)')}
          </button>
          <p className="text-[11px] text-neutral-500 mt-2 text-center">
            Adds {pick.ticker} with the entry, stop {formatPrice(pick.stop_loss)} & target {formatPrice(pick.target_price)} above.
            Watchlist will alert you to SELL when price hits either level.
          </p>
        </div>
      )}

      <div className="mt-5 px-3 py-2 bg-neutral-900/50 border border-neutral-700/50 rounded text-xs text-neutral-300">
        <span className="font-bold text-white">Position discipline.</span> Minimum hold horizon of 3–5
        trading days; leading positions typically run 4–8 weeks. Honor the predefined stop without exception.
      </div>
    </div>
  )
}

// ─── Why-to-buy evidence panel (detail page only) ─────────────────────────────
// Turns the STB pick's real fundamentals + momentum + risk into a grouped,
// plain-English case so the user can SEE why to buy, not just be told to.
// Every metric is optional: shows "—" with a neutral note when unavailable.
// Palette discipline: green = favorable/bullish, red = unfavorable/bearish,
// everything else white/neutral.
function num1(v, suffix = '') {
  return (v == null || isNaN(v)) ? '—' : Number(v).toFixed(1) + suffix
}
function num2(v, suffix = '') {
  return (v == null || isNaN(v)) ? '—' : Number(v).toFixed(2) + suffix
}

function MetricRow({ label, value, tone = 'neutral', note }) {
  const valCol = tone === 'good' ? 'text-emerald-300' : tone === 'bad' ? 'text-rose-300' : 'text-white'
  return (
    <div className="flex items-baseline justify-between gap-3 py-1.5 border-b border-neutral-800/50 last:border-0">
      <span className="text-[11px] uppercase tracking-wider text-neutral-500 shrink-0">{label}</span>
      <div className="text-right min-w-0">
        <span className={`text-sm font-mono font-bold ${valCol}`}>{value}</span>
        {note && <div className="text-[10px] text-neutral-500 leading-tight">{note}</div>}
      </div>
    </div>
  )
}

function Group({ title, children }) {
  return (
    <div className="bg-neutral-900/50 border border-neutral-800 rounded-lg px-4 py-3">
      <div className="text-[10px] font-bold uppercase tracking-widest text-neutral-400 mb-2">{title}</div>
      {children}
    </div>
  )
}

function WhyToBuyPanel({ pick }) {
  if (!pick) return null
  const n = (v) => (v == null || isNaN(v)) ? null : Number(v)
  const pe = n(pick.pe), fpe = n(pick.fwd_pe), peg = n(pick.peg_ratio)
  const roe = n(pick.roe_pct), margin = n(pick.profit_margin_pct), de = n(pick.debt_equity)
  const rev = n(pick.revenue_growth_pct), eps = n(pick.earnings_growth_pct)
  const mom = n(pick.momentum_12m_pct) ?? n(pick.momentum_pct)
  const vol = n(pick.volatility_60d_pct)
  const rr = n(pick.reward_risk_ratio)

  // Nothing to show if the enrichment + risk fields are all missing.
  const hasFund = [pe, fpe, peg, roe, margin, de, rev, eps].some(v => v != null)
  const hasMom = mom != null || vol != null
  if (!hasFund && !hasMom && rr == null) return null

  // valuation
  const peTone = pe == null ? 'neutral' : pe <= 20 ? 'good' : 'neutral'
  const pegTone = peg == null ? 'neutral' : (peg > 0 && peg <= 1.5) ? 'good' : 'neutral'
  const growsEarn = (fpe != null && pe != null && fpe > 0 && pe > 0 && fpe < pe)

  return (
    <div className="bg-neutral-900/30 border border-neutral-700/50 rounded-xl p-6 mb-6">
      <div className="mb-4">
        <h3 className="text-lg font-black text-white">Why to buy — the evidence</h3>
        <p className="text-xs text-neutral-500 mt-0.5">
          Fundamentals, growth, trend and risk behind the model call. Sourced from live financials;
          blanks show where data is unavailable.
        </p>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
        <Group title="Valuation">
          <MetricRow label="P/E (ttm)" value={num1(pe)} tone={peTone}
            note={pe == null ? 'not available' : pe <= 20 ? 'reasonably valued' : pe <= 35 ? 'fair valuation' : 'premium valuation'} />
          <MetricRow label="Forward P/E" value={num1(fpe)} tone={growsEarn ? 'good' : 'neutral'}
            note={fpe == null ? 'not available' : growsEarn ? 'earnings expected to grow' : 'vs trailing P/E'} />
          <MetricRow label="PEG" value={num2(peg)} tone={pegTone}
            note={peg == null ? 'not available' : (peg > 0 && peg <= 1) ? 'growth cheaply priced' : (peg <= 1.5) ? 'growth reasonably priced' : 'growth fully priced'} />
        </Group>

        <Group title="Quality">
          <MetricRow label="ROE" value={num1(roe, '%')} tone={roe == null ? 'neutral' : roe >= 15 ? 'good' : 'neutral'}
            note={roe == null ? 'not available' : roe >= 15 ? 'efficient capital returns' : 'return on equity'} />
          <MetricRow label="Profit margin" value={num1(margin, '%')} tone={margin == null ? 'neutral' : margin >= 15 ? 'good' : 'neutral'}
            note={margin == null ? 'not available' : margin >= 15 ? 'strong pricing power' : 'net margin'} />
          <MetricRow label="Debt / equity" value={num2(de)} tone={de == null ? 'neutral' : de <= 1 ? 'good' : de > 2 ? 'bad' : 'neutral'}
            note={de == null ? 'not available' : de <= 1 ? 'solid balance sheet' : de > 2 ? 'elevated leverage' : 'moderate leverage'} />
        </Group>

        <Group title="Growth">
          <MetricRow label="Revenue growth" value={num1(rev, '%')} tone={rev == null ? 'neutral' : rev > 0 ? 'good' : 'bad'}
            note={rev == null ? 'not available' : rev >= 8 ? 'expanding top line (recent qtr)' : rev > 0 ? 'modest growth (recent qtr)' : 'contracting (recent qtr)'} />
          <MetricRow label="EPS growth" value={num1(eps, '%')} tone={eps == null ? 'neutral' : eps > 0 ? 'good' : 'bad'}
            note={eps == null ? 'not available' : eps >= 10 ? 'earnings accelerating (recent qtr)' : eps > 0 ? 'earnings rising (recent qtr)' : 'earnings falling (recent qtr)'} />
        </Group>

        <Group title="Trend & risk">
          <MetricRow label="12m momentum" value={num1(mom, '%')} tone={mom == null ? 'neutral' : mom > 0 ? 'good' : 'bad'}
            note={mom == null ? 'not available' : mom >= 20 ? 'strong sustained uptrend' : mom > 0 ? 'positive trend' : 'downtrend'} />
          <MetricRow label="60d volatility" value={num1(vol, '%')} tone={vol == null ? 'neutral' : vol <= 25 ? 'good' : 'neutral'}
            note={vol == null ? 'not available' : vol <= 25 ? 'stable — lower drawdown risk' : vol <= 50 ? 'moderate volatility' : 'high volatility'} />
          <MetricRow label="Reward / risk" value={rr == null ? '—' : num2(rr, 'x')} tone={rr == null ? 'neutral' : rr >= 1.5 ? 'good' : 'neutral'}
            note={rr == null ? 'not available' : rr >= 1.5 ? 'target 1.5x the stop or better' : 'target sized to what the stock can reach'} />
        </Group>
      </div>
    </div>
  )
}

// Fetch JSON with a hard timeout. Never throws: returns { ok, json, error }.
async function fetchJson(url, ms, signal) {
  const ctl = new AbortController()
  const timer = setTimeout(() => ctl.abort(), ms)
  const onAbort = () => ctl.abort()
  if (signal) signal.addEventListener('abort', onAbort)
  try {
    const res = await fetch(url, { signal: ctl.signal })
    if (!res.ok) {
      let m = `HTTP ${res.status}`
      try { const e = await res.json(); m = (e && typeof e.detail === 'string' && e.detail) || m } catch { /* keep status */ }
      return { ok: false, json: null, error: m }
    }
    return { ok: true, json: await res.json(), error: null }
  } catch (e) {
    return { ok: false, json: null, error: ctl.signal.aborted ? 'Request timed out.' : (e && e.message) || 'Network error.' }
  } finally {
    clearTimeout(timer)
    if (signal) signal.removeEventListener('abort', onAbort)
  }
}

const ANALYZE_TIMEOUT_MS = 75000
const SIDE_TIMEOUT_MS = 25000

export default function SymbolDetail() {
  const { ticker: rawTicker } = useParams()
  const ticker = String(rawTicker || '').trim().toUpperCase()
  const [params] = useSearchParams()
  const location = useLocation()
  const side = params.get('side') || 'long'
  // The STB list hands its pick over with the navigation, so the pick card
  // paints on the first frame instead of waiting on a second list fetch.
  const handedPick = location.state && location.state.pick && location.state.pick.ticker === ticker
    ? location.state.pick : null
  const [analysis, setAnalysis] = useState(null)
  const [pick, setPick] = useState(handedPick)
  const [quantSignal, setQuantSignal] = useState(null)
  const [analysisLoading, setAnalysisLoading] = useState(true)
  const [error, setError] = useState(null)
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    const ctl = new AbortController()
    const live = () => !ctl.signal.aborted
    setAnalysis(null); setError(null); setQuantSignal(null)
    setPick(handedPick); setAnalysisLoading(true)
    if (!ticker) { setError('No ticker in the address.'); setAnalysisLoading(false); return () => ctl.abort() }
    const t = encodeURIComponent(ticker)

    // The three sources load IN PARALLEL and each paints the moment it lands.
    // Nothing on this page waits for anything else, and every request has a
    // hard timeout, so the page can never sit on a blank loading panel.

    // 1) Analysis — the page body. One automatic retry on failure.
    ;(async () => {
      let r = await fetchJson(`/api/analyze/${t}`, ANALYZE_TIMEOUT_MS, ctl.signal)
      if (!r.ok && live()) {
        await new Promise(res => setTimeout(res, 1500))
        if (live()) r = await fetchJson(`/api/analyze/${t}`, ANALYZE_TIMEOUT_MS, ctl.signal)
      }
      if (!live()) return
      if (r.ok && r.json && typeof r.json === 'object') setAnalysis(r.json)
      else setError(r.error || 'Unable to load analysis.')
      setAnalysisLoading(false)
    })()

    // 2) STB pick (refreshes the handed-over copy; failure keeps that copy).
    ;(async () => {
      const r = await fetchJson(`/api/symbols-to-buy`, SIDE_TIMEOUT_MS, ctl.signal)
      if (!live() || !r.ok || !r.json || !r.json.ok) return
      const longs = Array.isArray(r.json.long_picks) ? r.json.long_picks : []
      const shorts = Array.isArray(r.json.short_picks) ? r.json.short_picks : []
      const list = side === 'short' ? shorts : longs
      const found = list.find(p => p && p.ticker === ticker)
        || longs.find(p => p && p.ticker === ticker)
        || shorts.find(p => p && p.ticker === ticker)
      if (found) setPick(found)
    })()

    // 3) Quant signal — per-ticker scorer (small payload).
    ;(async () => {
      const r = await fetchJson(`/api/watchlist-analysis/${t}`, SIDE_TIMEOUT_MS, ctl.signal)
      if (!live() || !r.ok) return
      const w = r.json
      if (w && w.analyzed && w.direction) {
        setQuantSignal({
          direction: w.direction,
          confidence: w.confidence,
          composite_score: w.composite_score,
          factors: w.factors,
        })
      }
    })()

    return () => ctl.abort()
    // handedPick is derived from the navigation and is stable per ticker.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ticker, side, attempt])

  const loading = analysisLoading && !analysis && !pick
  const analysisFailed = !analysisLoading && !analysis

  return (
    <div className="max-w-6xl mx-auto px-4 sm:px-6 lg:px-8 py-6">
      <div className="mb-4">
        <Link to="/symbols-to-buy" className="text-sm text-neutral-400 hover:text-white inline-flex items-center gap-1">
          <span>←</span>
          <span>Back to Symbols to Buy</span>
        </Link>
      </div>

      {loading && (
        <div className="bg-neutral-900/40 border border-neutral-800/60 rounded-xl p-12 text-center text-neutral-500">
          Loading analysis for {ticker}…
        </div>
      )}

      {pick && <PickSummaryCard pick={pick} side={side} />}

      {/* Why-to-buy evidence — detail page only; keeps the STB list uncrowded */}
      {pick && side === 'long' && <WhyToBuyPanel pick={pick} />}

      {pick && analysisLoading && !analysis && (
        <div className="bg-neutral-900/40 border border-neutral-800/60 rounded-xl p-6 text-center text-neutral-500 text-sm mt-4">
          Loading full analysis for {ticker}…
        </div>
      )}

      {analysisFailed && (
        <div className="bg-red-900/30 border border-red-700 rounded-lg p-4 text-red-300 mt-4 mb-6 flex items-center justify-between gap-4">
          <span>Analysis for {ticker} did not load{error ? `: ${error}` : '.'}</span>
          <button
            onClick={() => setAttempt(a => a + 1)}
            className="shrink-0 px-3 py-1.5 rounded-md border border-neutral-600 text-white text-sm hover:bg-neutral-800"
          >Retry</button>
        </div>
      )}

      {!pick && analysis && (
        <div className="bg-neutral-900/50 border border-neutral-700/50 rounded-lg px-4 py-3 text-sm text-neutral-300 mb-6">
          <span className="font-bold text-white">{ticker}</span> is not currently in the Symbols-to-Buy
          selection set — displaying standard analysis only. The screening engine refreshes every ~30 minutes.
        </div>
      )}

      {/* Quant HF 22-factor signal card — shown when ticker appears in the quant engine queue */}
      {quantSignal && <QuantHFCard sig={quantSignal} />}

      {analysis && (
        <div className="mt-4">
          <AnalysisDashboard data={analysis} />
        </div>
      )}

      {/* Quant Analytics — advanced multi-panel section, analyze page only.
          Self-contained + fail-isolated; renders nothing on insufficient data. */}
      {analysis && (
        <div className="mt-4">
          <QuantAnalytics analysis={analysis} ticker={ticker} pick={pick} />
        </div>
      )}
    </div>
  )
}
