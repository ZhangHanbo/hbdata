import { useState, type FormEvent } from 'react'
import { ArrowRight, ChartNoAxesCombined, ChevronRight, Database, FolderTree, Settings2 } from 'lucide-react'
import { describe } from './api'
import { Dialog, ErrorNotice, Facts } from './components'
import { GiB, number, size, when } from './format'
import { isDirect, kindText, pretty, readings, type Snapshot, type Watched } from './monitorModel'
import { Delta, MonitorBudget, Paths, WatchLevel, usage } from './MonitorList'
import { History } from './Trends'

function BudgetForm({project:p, cancel, save, busy}:{
  project:Watched; cancel:()=>void; save:(bytes:number|null)=>Promise<void>; busy:boolean
}) {
  const [reset,setReset]=useState(false)
  const [value,change]=useState(p.limit_bytes==null?'':String(p.limit_bytes/GiB))
  const [preview,showPreview]=useState(false)
  const [error,report]=useState('')
  const bytes=Math.round(Number(value)*GiB)
  const valid=reset || (Number.isSafeInteger(bytes) && bytes>0)
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if(!valid || busy)return
    if(!preview){showPreview(true);return}
    report('')
    try{await save(reset?null:bytes)}
    catch(e){report(describe(e))}
  }
  return <form className="obs-budget-form" onSubmit={submit}>
    {preview ? <>
      <div className="obs-change"><span>{usage(p.limit_bytes)}</span><ArrowRight size={16}/>
        <strong>{reset?'按基线自动设定':size(bytes)}</strong></div>
      {p.complete && !reset && p.used_bytes!=null && p.used_bytes>=bytes &&
        <p className="obs-warn">按本次扫描，当前占用已达到新预算。</p>}
    </> : <>
      <label>监控预算（GiB）
        <input type="number" value={value} step="any" placeholder="输入正数" required={!reset}
          disabled={reset} onChange={e=>change(e.target.value)}/>
      </label>
      {p.budget_source==='custom' && <label className="check"><input type="checkbox" checked={reset} onChange={e=>setReset(e.target.checked)}/>恢复默认预算</label>}
    </>}
    <p>只修改这个项目的预警标准。不会限制写入或修改项目文件。</p>
    {error && <ErrorNotice message={error}/>}
    <div className="row">
      <button type="button" className="light" disabled={busy} onClick={()=>preview?showPreview(false):cancel()}>{preview?'返回':'取消'}</button>
      <button className="primary" disabled={!valid||busy}>{busy?'保存中…':preview?'确认预算':'预览变更'}</button>
    </div>
  </form>
}

function forecast(p:Watched) {
  if (!p.complete || p.limit_bytes==null || p.used_bytes==null) return '等待完整数据'
  if (p.used_bytes>=p.limit_bytes) return '已达到预算'
  if (p.forecast_days==null) return '不足以预测'
  return p.forecast_days<1?'不足 1 天':'约 '+Math.ceil(p.forecast_days)+' 天'
}

export function ProjectInspector({project:p,data,scanning,close,assign,select}:{
  project:Watched;data:Snapshot;scanning:boolean;close:()=>void;assign:(bytes:number|null)=>Promise<void>;select:(id:string)=>void
}) {
  const [editing,edit]=useState(false)
  const [busy,wait]=useState(false)
  const relatives=data.projects.filter(c=>c.id===p.parent_id || c.parent_id===p.id)
  const save=async(value:number|null)=>{
    wait(true)
    try {await assign(value);edit(false)}
    finally {wait(false)}
  }
  return <div className="obs-inspector">
    <Dialog title="项目详情" close={close} busy={busy}>
      <div className="obs-inside">
        <section>
          <div className="obs-identity">
            <h3>{p.name}</h3><WatchLevel project={p}/>
          </div>
          <code title={p.path}>{pretty(p.path)}</code>
          <p>{[kindText[p.kind],p.basis].filter(Boolean).join(' · ')}</p>
          {!p.complete && <div className="notice warning">
            {p.pending_reason||'本次用量不完整，预算状态待核实。'}
            {p.last_valid_bytes!=null ? ' 上次有效读数取自 '+when(p.verified_at??p.last_complete??null)+'，未计入本轮合计。' : ' 暂无有效读数。'}
          </div>}
          <div className="obs-parts">
            <div><span>{p.complete?'当前占用':'上次有效占用'}</span><strong>{usage(p.complete?p.used_bytes:p.last_valid_bytes??null)}</strong></div>
            <div><span>工程目录</span><strong>{usage(p.used_bytes==null || !p.roots.some(r=>r.kind==='project' && r.bytes!=null) ? null : p.code_bytes)}</strong></div>
            <div><span>关联目录</span><strong>{usage(p.used_bytes==null || (!p.external_bytes && p.roots.some(r=>r.kind==='offline' || (r.kind==='external' && r.bytes==null))) ? null : p.external_bytes)}</strong></div>
          </div>
          <p>嵌套项目、公共空间和仅引用目录均单独列示。</p>
        </section>
        <section>
          <div className="obs-side"><h2><Settings2 size={17}/>监控预算</h2>
            {data.saved===false ? <small>重读记录后可调整预算</small> : !editing && <button disabled={busy||scanning} className="link" onClick={()=>edit(true)}>调整预算</button>}
          </div>
          <MonitorBudget project={p}/>
          <div className="obs-side obs-summary-line">
            <span>基线 {usage(p.baseline_bytes)} · {{custom:'自定义',default:'默认预算',pending:'待建立'}[p.budget_source]}</span>
            <span>{p.limit_bytes!=null && p.used_bytes!=null && p.complete ?
              (p.used_bytes>p.limit_bytes?'超出 ':'剩余 ')+size(Math.abs(p.limit_bytes-p.used_bytes)) : null}</span>
          </div>
          {editing && <BudgetForm project={p} busy={busy} cancel={()=>edit(false)} save={save}/>}
        </section>
        <section>
          <h2><ChartNoAxesCombined size={18}/>用量趋势</h2>
          <div className="obs-parts">
            <div><span>与上次相比</span><strong><Delta value={p.delta_bytes}/></strong></div>
            <div><span>24 小时变化</span><strong><Delta value={p.delta_day_bytes}/></strong></div>
            <div><span>预计用尽预算</span><strong>{forecast(p)}</strong></div>
          </div>
          <History points={readings(p.history)}/>
          <p>按最近 7 天内的平均日增长量预测。连续记录不足 24 小时或平均增长量不为正时不作预测。</p>
        </section>
        <section>
          <div className="obs-side"><h2><Database size={17}/>目录归属</h2><small>{number(p.roots.length)} 项</small></div>
          <Paths entries={p.roots} data={data}/>
          {p.last_seen && <p>最近发现于 {when(p.last_seen)}{p.complete && p.verified_at && <> · {p.verification==='unchanged'?'已核实无变化':'已核实'} {when(p.verified_at)}</>}</p>}
        </section>
        {relatives.length>0 && <section>
          <h2><FolderTree size={17}/>相关项目</h2>
          {relatives.map(child=><button className="obs-relative" key={child.id} disabled={editing || busy} onClick={()=>select(child.id)}>
            <small>{child.id===p.parent_id?'上层':'嵌套'}</small><b>{child.name}</b><span>{usage(child.used_bytes)}</span><ChevronRight size={14}/>
          </button>)}
        </section>}
      </div>
    </Dialog>
  </div>
}

export function Scope({ data, close, filter }:{ data: Snapshot;close:()=>void;filter:()=>void }) {
  const incomplete=data.projects.filter(p=>!p.complete || p.level==='unknown')
  return <div className="obs-inspector">
    <Dialog title="监控范围与统计方式" close={close}>
      <div className="obs-inside">
        <section>
          <h2>本机扫描</h2>
          <Facts items={[
            ['发现项目',number(data.projects.length)+' 个，其中 '+number(data.projects.filter(isDirect).length)+' 个直属 ~/projects'],
            [(data.saved===false?'本次未保存':'上次刷新'),when(data.observed_at??data.last_scan)+(data.observed_at || data.last_scan ? data.sample_type==='incremental'?' · 增量':' · 全量' : '')],
            ['全量扫描',when(data.last_full_scan)],
            ['扫描耗时',data.duration_seconds==null?'—':Number(data.duration_seconds.toFixed(1))+' 秒'],
            ['更新方式','手动刷新'],
            ['磁盘空闲',size(data.disk.free_bytes)+' / '+size(data.disk.total_bytes)],
            ['保护底线',size(data.disk.floor_bytes)],
          ]}/>
          <p>仅在点击「刷新」时核对项目与关联目录的元数据。预算仅用于提醒，不会限制项目写入或清理文件。</p>
        </section>
        {data.fallback_reason && <p>扩大核查原因 · {data.fallback_reason}</p>}
        {(incomplete.length>0 || data.warnings.length>0) && <section>
          <div className="obs-side"><h2>扫描提示</h2>{incomplete.length>0 && <button className="link" onClick={filter}>查看待核实项目 <ChevronRight size={15}/></button>}</div>
          {incomplete.length>0 && <p>{incomplete.map(p=>p.name).join('、')} 的用量待核实。</p>}
          {data.warnings.map((warning,i)=><p key={i} className="obs-warn">{warning}</p>)}
        </section>}
        <section>
          <h2>磁盘空闲变化</h2>
          <History points={readings(data.volume_history)}/>
        </section>
        <section>
          <h2>用量与预算</h2>
          <p>按目录分配量归属空间，父项目不含已单列的嵌套项目。共享目录和待归属目录单独统计。APFS 克隆共享的数据块可能重复显示，目录占用总和不等于实际可释放空间。</p>
          <p>默认预算根据首次完整扫描的占用增加 5 GiB。初始占用达到 5 GiB 的项目增加 20 GiB。在项目详情中可以调整。达到预算的 80% 提醒，达到 100% 显示已达上限。</p>
          <p>「与上次相比」需两次连续完整读数，「24 小时变化」需约一天前的可比样本。读数不足时以横线表示。</p>
        </section>
        <section>
          <h2>扫描范围</h2>
          {data.scopes.map((s,i)=><code key={i}>{s}</code>)}
          {data.excluded.length>0 && <details><summary>未纳入的范围 · {data.excluded.length} 项</summary>
            {data.excluded.map((s,i)=><code key={i}>{s}</code>)}</details>}
        </section>
      </div>
    </Dialog>
  </div>
}
