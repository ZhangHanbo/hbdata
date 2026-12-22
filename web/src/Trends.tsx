import { useState } from 'react'
import { ChartNoAxesCombined } from 'lucide-react'
import { size, when } from './format'

/** A missing observation must never be interpreted as zero bytes. */
export interface Reading {
  time: number // Unix milliseconds
  bytes: number | null
}

export function deltaLabel(n: number | null) {
  if (n == null || !Number.isFinite(n)) return '—'
  if (!n) return '0 B'
  return (n > 0 ? '+' : '−') + size(Math.abs(n))
}

function axes(points: Reading[], width: number, height: number) {
  const valid = points.flatMap(p => p.bytes == null ? [] : [p.bytes])
  const min = Math.min(...valid), max = Math.max(...valid)
  const range = Math.max(1, max - min)
  const time = points[0].time
  const span = points[points.length - 1].time - time
  const x = (p: Reading) => span ? 6 + (width - 12) * (p.time - time) / span : width / 2
  const y = (p: Reading) => max === min ? height / 2 : 6 + (height - 12) * (max - p.bytes!) / range
  const path = points.map((p, i) => p.bytes == null ? '' :
    (points[i - 1]?.bytes == null ? 'M' : 'L') + x(p).toFixed(1) + ' ' + y(p).toFixed(1)).join(' ')
  return { x, y, path, min, max }
}

export function Sparkline({ points }: { points: Reading[] }) {
  if (points.filter(p => p.bytes != null).length < 2) return null
  const { x, y, path } = axes(points, 96, 30)
  const tail = points[points.length - 1]
  return <svg className="obs-spark" viewBox="0 0 96 30" aria-hidden="true">
    <path d={path} fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round" strokeWidth="1.9"/>
    {tail.bytes != null && <circle cx={x(tail)} cy={y(tail)} r="2.8" fill="currentColor"/>}
  </svg>
}

function stamp(time: number, start: number, end: number) {
  const date = when(time)
  if (when(start).slice(0,10) === when(end).slice(0,10)) return date.slice(11)
  return date.slice(5,16)
}

export function History({ points }: { points: Reading[] }) {
  const [hovered, set] = useState<number>()
  const n = points.length
  const count = points.filter(p=>p.bytes!=null).length
  if (count < 2) return <div className="obs-no-trend"><ChartNoAxesCombined size={22}/>
    {count === 1 ? '已记录首次用量，下一次完整扫描后可查看变化。' : '暂无完整样本，暂不计算增长。'}</div>

  const start = points[0].time, end = points[n-1].time
  const current = Math.min(hovered ?? n - 1, n - 1)
  const selected = points[current]
  const chart = axes(points, 540, 126)
  const compact = chart.max!==chart.min && size(chart.max)===size(chart.min)
  const nearest = (fraction: number) => {
    const target = start + fraction * (end - start)
    let best = 0
    for (let i=1; i<n; i++) if (Math.abs(points[i].time - target) < Math.abs(points[best].time - target)) best = i
    return best
  }
  const value = selected.bytes == null ? '无完整读数' : size(selected.bytes)
  const content = when(selected.time)+'，'+value
  return <div className="obs-history">
    <div className="obs-reading">
      <span>{when(selected.time)}</span>
      <strong title={selected.bytes == null ? undefined : selected.bytes.toLocaleString()+' B'}>{value}</strong>
    </div>
    <div className="obs-history-plot">
      <div className={'obs-y'+(chart.max === chart.min ? ' flat' : '')}>
        <span>{compact?deltaLabel(chart.max-chart.min):size(chart.max)}</span>{chart.max !== chart.min && <span>{compact?'最低值':size(chart.min)}</span>}
      </div>
      <div className="obs-series" tabIndex={0} role="slider" aria-label="逐次查看用量，左右方向键切换样本"
        aria-valuemin={1} aria-valuemax={n} aria-valuenow={current+1} aria-valuetext={content}
        onKeyDown={e=>{
          const next = { ArrowLeft:current-1, ArrowRight:current+1, Home:0, End:n-1 }[e.key]
          if (next != null) { e.preventDefault(); set(Math.max(0,Math.min(next,n-1))) }
        }}
        onPointerMove={e=>{
          const box = e.currentTarget.getBoundingClientRect()
          set(nearest(((e.clientX-box.left)/box.width*540-6)/528))
        }}
        onPointerDown={e=>{
          const box = e.currentTarget.getBoundingClientRect()
          set(nearest(((e.clientX-box.left)/box.width*540-6)/528))
        }}
        onPointerLeave={e=>{ if (e.pointerType==='mouse') set(undefined) }}>
        <svg viewBox="0 0 540 126" preserveAspectRatio="none" aria-hidden="true">
          {[6,63,120].map(y=><path key={y} d={'M0 '+y+'H540'} stroke="#dae5e8" strokeDasharray="4 4"/>)}
          <path d={chart.path} stroke="#067b6b" fill="none" strokeWidth="2" vectorEffect="non-scaling-stroke" strokeLinejoin="round"/>
          {points.map((p,i)=>p.bytes!=null && (n<50 || (points[i-1]?.bytes == null && points[i+1]?.bytes == null))
            ? <circle key={i} cx={chart.x(p)} cy={chart.y(p)} r="2.5" fill="#067b6b"/> : null)}
          <path stroke="#568881" strokeDasharray="3 3" d={'M'+chart.x(selected)+' 0V126'}/>
          {selected.bytes!=null && <circle cx={chart.x(selected)} cy={chart.y(selected)} r="4.7" fill="#057968" stroke="white" strokeWidth="1.6"/>}
        </svg>
        <div className="obs-x"><span>{stamp(start, start, end)}</span><span>{stamp(end, start, end)}</span></div>
      </div>
    </div>
    <p>{compact?'纵轴为相对最低值的变化。':''}图中显示 {count} 个完整读数{count < n ? '，缺失期间的用量不作推算' : ''}。在图中移动或使用左右方向键查看。</p>
  </div>
}
