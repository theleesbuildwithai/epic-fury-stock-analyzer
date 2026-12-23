import { useState, useEffect, Component } from 'react'

// TRACK RECORD — the system grading its own calls, on the page that made them.
//
// NOT MOUNTED: removed from every page at the owner's request (2026-12-23).
// Code kept. To restore, import it and render <TrackRecord page="analyze|stb|news|daily" ticker={...} />.
//
// One request to /api/learning-scorecard (cached ten minutes on the server).
// Every call is graded good, bad or neutral net of the index; this panel shows
// the count, the calls behind it, and what the system changed as a result.
//
// Fail-quiet by design: a scorecard that cannot be loaded renders nothing. It
// must never take the page down or show a figure it cannot stand behind.

class Boundary extends Component {
  constructor(props) { super(props); this.state = { failed: false } }
  static getDerivedStateFromError() { return { failed: true } }
  componentDidCatch(e) { try { console.error('Track record panel error:', e) } catch {} }
  render() { return this.state.failed ? null : this.props.children }
}

const isNum = (v) => typeof v === 'number' && Number.isFinite(v)
const arr = (v) => (Array.isArray(v) ? v : [])
const obj = (v) => (v && typeof v === 'object' && !Array.isArray(v) ? v : {})
const signed = (v) => (isNum(v) ? (v > 0 ? '+' : '') + v.toFixed(1) + '%' : '—')

function Counts({ rec }) {
  const r = obj(rec)
  const good = isNum(r.good) ? r.good : 0
  const bad = isNum(r.bad) ? r.bad : 0
  const neutral = isNum(r.neutral) ? r.neutral : 0
  const pending = isNum(r.pending) ? r.pending : 0
  if (good + bad + neutral === 0) {
    return (
      <span className="text-neutral-500">
        No graded calls yet{pending > 0 ? ` — ${pending} awaiting their result` : ''}.
      </span>
    )
  }
  const range = arr(r.range)
  return (
    <span className="text-neutral-400">
      <span className="font-mono font-bold text-emerald-400">{good}</span> good
      <span className="text-neutral-600"> · </span>
      <span className="font-mono font-bold text-rose-400">{bad}</span> bad
      <span className="text-neutral-600"> · </span>
      <span className="font-mono font-bold text-neutral-300">{neutral}</span> inside the noise band
      {isNum(r.good_rate) && isNum(r.independent) && r.independent >= 5 && (
        <span className="text-neutral-500">
          {' '}— {r.good_rate.toFixed(0)}% of decided calls good
          {range.length === 2 && isNum(range[0]) && isNum(range[1]) &&
            ` (likely range ${range[0].toFixed(0)}–${range[1].toFixed(0)}%, ${r.independent} independent tests)`}
        </span>
      )}
      {isNum(r.good_rate) && !(isNum(r.independent) && r.independent >= 5) && (
        <span className="text-neutral-600"> — too few to state a rate</span>
      )}
      {pending > 0 && <span className="text-neutral-600"> · {pending} pending</span>}
    </span>
  )
}

function Row({ label, children }) {
  return (
    <div className="grid grid-cols-[110px_1fr] gap-x-3 py-1.5 border-b border-neutral-800/40 last:border-0 text-[11px] leading-snug">
      <div className="text-neutral-500 font-mono uppercase tracking-wider text-[10px] pt-px">{label}</div>
      <div>{children}</div>
    </div>
  )
}

function CallList({ rows, tone, showTicker }) {
  const list = arr(rows).filter(r => r && typeof r === 'object').slice(0, 4)
  if (!list.length) return <span className="text-neutral-600">None yet.</span>
  return (
    <div className="space-y-0.5">
      {list.map((m, i) => (
        <div key={i} className="text-neutral-400">
          {showTicker && <span className="font-mono font-bold text-neutral-200">{String(m.ticker || '')} </span>}
          <span className="font-mono text-neutral-500">{String(m.date || '')}</span>{' '}
          <span className="font-mono text-neutral-300">{String(m.call || '').replace('_', ' ')}</span>
          {' — '}
          <span className={tone === 'bad' ? 'text-rose-400' : 'text-emerald-400'}>{String(m.result || '')}</span>
          {isNum(m.excess) && <span className="text-neutral-500"> ({signed(m.excess)} vs index{isNum(m.horizon) ? `, ${m.horizon}d` : ''})</span>}
          {m.cause && tone === 'bad' && <span className="text-neutral-500">. Misled by: {String(m.cause)}</span>}
        </div>
      ))}
    </div>
  )
}

function Inputs({ rows }) {
  const list = arr(rows).filter(r => r && r.input && isNum(r.calls)).slice(0, 3)
  if (!list.length) return <span className="text-neutral-600">Not enough graded calls.</span>
  return <span className="text-neutral-400">{list.map(r => `${r.input} (${r.calls})`).join(' · ')}</span>
}

function Corrections({ data }) {
  const list = arr(data.corrections).filter(c => c && arr(c.changes).length).slice(0, 2)
  if (!list.length) return <span className="text-neutral-600">No change has been warranted yet. Settings stay at baseline until the record supports a move.</span>
  return (
    <div className="space-y-0.5">
      {list.map((c, i) => (
        <div key={i} className="text-neutral-400">
          <span className="font-mono text-neutral-500">{String(c.at || '').slice(0, 10)}</span>{' '}
          {arr(c.changes).slice(0, 3).map(String).join('; ')}
        </div>
      ))}
    </div>
  )
}

function AnalyzeBody({ data, ticker }) {
  const a = obj(data.analyze)
  const mem = obj(data.memory)
  return (
    <>
      <Row label={ticker ? `${ticker} calls` : 'Record'}><Counts rec={a.record} /></Row>
      {arr(a.mistakes).length > 0 && <Row label="Misses"><CallList rows={a.mistakes} tone="bad" showTicker={!ticker} /></Row>}
      {arr(a.wins).length > 0 && <Row label="Good calls"><CallList rows={a.wins} tone="good" showTicker={!ticker} /></Row>}
      {(mem.bull > 0 || mem.bear > 0) && (
        <Row label="Correction">
          <span className="text-neutral-300">
            Repeated misses on this name: {mem.bull > 0 ? 'bullish' : 'bearish'} calls are stepped one notch toward Hold until the record recovers.
          </span>
        </Row>
      )}
    </>
  )
}

function StbBody({ data }) {
  const s = obj(data.stb)
  const a = obj(data.analyze)
  return (
    <>
      <Row label="Picks"><Counts rec={s.record} /></Row>
      {arr(s.mistakes).length > 0 && <Row label="Misses"><CallList rows={s.mistakes} tone="bad" showTicker /></Row>}
      {arr(s.wins).length > 0 && <Row label="Good picks"><CallList rows={s.wins} tone="good" showTicker /></Row>}
      <Row label="All verdicts"><Counts rec={a.record} /></Row>
      <Row label="What misled"><Inputs rows={a.what_misled} /></Row>
      <Row label="What worked"><Inputs rows={a.what_worked} /></Row>
      {arr(a.repeat_misses).length > 0 && (
        <Row label="Repeat misses">
          <span className="text-neutral-400">
            {arr(a.repeat_misses).slice(0, 6).map(r => `${r.ticker} (${r.bad} bad, ${r.good} good)`).join(' · ')}
          </span>
        </Row>
      )}
      <Row label="Self-corrected"><Corrections data={data} /></Row>
    </>
  )
}

function NewsBody({ data }) {
  const n = obj(data.news)
  const stock = obj(n.stock)
  return (
    <>
      <Row label="Stock news"><Counts rec={stock.record} /></Row>
      <Row label="Tape read"><Counts rec={obj(n.tape).record} /></Row>
      {arr(stock.mistakes).length > 0 && <Row label="Misses"><CallList rows={stock.mistakes} tone="bad" showTicker /></Row>}
      {arr(stock.wins).length > 0 && <Row label="Good reads"><CallList rows={stock.wins} tone="good" showTicker /></Row>}
      <Row label="Self-corrected"><Corrections data={data} /></Row>
    </>
  )
}

function DailyBody({ data }) {
  const d = obj(data.daily)
  const buckets = obj(d.buckets)
  const latest = obj(d.latest)
  const names = ['broad advance', 'mixed', 'broad decline'].filter(k => buckets[k])
  const need = isNum(d.min_sessions) ? d.min_sessions : 5
  const cell = (x) => {
    const c = obj(x)
    return isNum(c.up_rate) && isNum(c.avg_pct)
      ? `up ${c.up_rate.toFixed(0)}% of the time, avg ${signed(c.avg_pct)} (${c.scored})`
      : `collecting (${isNum(c.scored) ? c.scored : 0}/${need})`
  }
  return (
    <>
      <Row label="Sessions">
        <span className="text-neutral-400">
          <span className="font-mono font-bold text-neutral-200">{isNum(d.sessions) ? d.sessions : 0}</span> logged
          {latest.bucket && (
            <span className="text-neutral-500">
              {' '}— latest {String(latest.date || '')}: {String(latest.bucket)}
              {isNum(latest.adv_pct) ? ` (${latest.adv_pct.toFixed(0)}% advancing)` : ''}
            </span>
          )}
        </span>
      </Row>
      {names.length === 0 && (
        <Row label="Base rates">
          <span className="text-neutral-600">
            Each session's breadth is now logged at the close. What the index did next is reported here once {need} similar sessions are on record.
          </span>
        </Row>
      )}
      {names.map(k => (
        <Row key={k} label={k}>
          <span className={latest.bucket === k ? 'text-neutral-200' : 'text-neutral-400'}>
            Index next day: {cell(obj(buckets[k]).next_1d)} · next three days: {cell(obj(buckets[k]).next_3d)}
          </span>
        </Row>
      ))}
    </>
  )
}

const TITLES = {
  analyze: 'Track Record',
  stb: 'Track Record — picks graded against the index',
  news: 'Track Record — did prices follow the news read',
  daily: 'Track Record — what followed sessions like this one',
}

function Panel({ page, ticker }) {
  const [data, setData] = useState(null)

  useEffect(() => {
    let alive = true
    const ctrl = new AbortController()
    const timer = setTimeout(() => ctrl.abort(), 20000)
    const url = '/api/learning-scorecard' + (page === 'analyze' && ticker ? `?ticker=${encodeURIComponent(ticker)}` : '')
    setData(null)
    fetch(url, { signal: ctrl.signal })
      .then(r => (r.ok ? r.json() : null))
      .then(j => { if (alive && j && j.ok === true) setData(j) })
      .catch(() => {})
      .finally(() => clearTimeout(timer))
    return () => { alive = false; clearTimeout(timer); ctrl.abort() }
  }, [page, ticker])

  if (!data) return null
  const rules = obj(data.rules)
  return (
    <div className="bg-neutral-900/50 border border-neutral-800/60 rounded-xl px-4 py-3">
      <div className="flex items-baseline justify-between gap-3 mb-1">
        <div className="text-[10px] font-mono uppercase tracking-wider text-neutral-400">{TITLES[page] || 'Track Record'}</div>
        <div className="text-[10px] text-neutral-600">self-graded · {data.benchmark ? 'net of the index' : 'index series unavailable — raw returns'}</div>
      </div>
      {page === 'analyze' && <AnalyzeBody data={data} ticker={ticker} />}
      {page === 'stb' && <StbBody data={data} />}
      {page === 'news' && <NewsBody data={data} />}
      {page === 'daily' && <DailyBody data={data} />}
      <p className="text-[10px] text-neutral-600 mt-2 leading-snug">
        {page === 'daily' ? String(rules.daily || '')
          : page === 'news' ? String(rules.news || '')
          : page === 'stb' ? String(rules.picks || '')
          : 'Good or bad is judged at 30 days, net of the index, and only once the move clears a noise band sized to the stock’s own volatility.'}
      </p>
    </div>
  )
}

export default function TrackRecord(props) {
  return <Boundary><Panel {...props} /></Boundary>
}
