import { useState } from 'react'
import { ArrowDown, ArrowUp, ArrowUpDown, ChevronLeft, ChevronRight, Folder, FolderGit2, FolderTree, GitBranch } from 'lucide-react'
import { Empty, SearchField } from './components'
import { matches, number, size, when } from './format'
import { filterBy, filters, formatPercent, pretty, readings, rootKinds, statusText,
  type Filter, type RootEntry, type Snapshot, type Watched } from './monitorModel'
import { deltaLabel, Sparkline } from './Trends'

export type Tab = 'projects' | 'shared' | 'unassigned'
type Sort = 'name' | 'used' | 'change' | 'day' | 'budget'
const columns: Record<Sort,string> = {name:'项目名称',used:'当前占用',change:'与上次相比',day:'24 小时变化',budget:'预算使用率'}
const tabs: Record<Tab,string> = {projects:'项目用量',shared:'共享目录',unassigned:'待归属'}
export const usage = (amount:number|null) => amount==null?'未知':size(amount)
function rate(p:Watched) {
  return p.limit_bytes && p.used_bytes!=null && p.complete ? p.used_bytes/p.limit_bytes : null
}

function compare(a:Watched,b:Watched,by:Sort,asc:boolean) {
  const direction=asc ? 1 : -1
  if(by!=='name') {
    const value = (p:Watched) => by==='used'?p.used_bytes:by==='change'?p.delta_bytes:by==='day'?p.delta_day_bytes:rate(p)
    const aValue=value(a), bValue=value(b)
    if(aValue!=null && bValue!=null && aValue!==bValue) return (aValue-bValue)*direction
    if((aValue==null)!==(bValue==null))return aValue==null?1:-1
  }
  return a.name.localeCompare(b.name,'zh-CN')*(by==='name'?direction:1)
}

export function WatchLevel({project:p}:{project:Watched}) {
  const mode = p.complete ? p.level : 'unknown'
  return <span className={'obs-state obs-'+mode}><i/>{mode==='over' && (rate(p)??0)>1?'超出预算':statusText[mode]}</span>
}

export function MonitorBudget({project:p}:{project:Watched}) {
  const ratio=rate(p)
  return ratio==null?<span className="obs-muted">
      {p.limit_bytes?'待核实 · '+size(p.limit_bytes):'等待基线'}
      {!p.complete && (p.last_valid_level==='warning' || p.last_valid_level==='over') &&
        <small className="obs-prior">上次{statusText[p.last_valid_level]}</small>}
    </span>
    : <div className={'obs-meter obs-'+p.level}>
        <span><b>{formatPercent(ratio)}</b> <small> / {usage(p.limit_bytes)}</small></span>
        <div><i style={{width:Math.min(1,ratio)*100+'%'}}/></div>
      </div>
}

function ProjectRow({p,select}:{p:Watched;select:()=>void}) {
  const Icon = p.kind==='worktree'?GitBranch:p.parent_id?FolderTree:p.kind==='repo'?FolderGit2:Folder
  const path = pretty(p.path)
  const parent = path.slice(0,path.lastIndexOf('/'))
  return <div className="obs-item obs-grid-row" role="row" onClick={select}>
    <div className="obs-name" role="cell">
      <span className="obs-folder"><Icon size={18}/></span>
      <div>
        <button className="obs-open" title={p.path} onClick={e=>{e.stopPropagation();select()}}>{p.name}</button>
        <small title={p.path}>{p.parent_id?'嵌套 · ':''}{parent || path}</small>
      </div>
    </div>
    <div role="cell" className="obs-amount">
      {p.complete ? <>
        <b>{usage(p.used_bytes)}</b>
        <small>{p.external_bytes>0?'含关联 '+size(p.external_bytes):'工程目录'}</small>
      </> : p.last_valid_bytes!=null ? <>
        <b>上次 {size(p.last_valid_bytes)}</b>
        <small className="obs-prior">{when(p.verified_at??p.last_complete??null)}</small>
      </> : <span className="obs-muted">暂无有效读数</span>}
    </div>
    <div role="cell" className="obs-diff"><span>
      <small className="obs-mobile-label">较上次 </small>
      <Delta value={p.delta_bytes}/>
    </span>
    <Sparkline points={readings(p.history)}/></div>
    <div role="cell" className="obs-day">
      <small className="obs-mobile-label">24 小时 </small>
      <Delta value={p.delta_day_bytes}/>
    </div>
    <div role="cell" className="obs-quota"><MonitorBudget project={p}/></div>
    <div role="cell" className="obs-status"><WatchLevel project={p}/><ChevronRight size={16}/></div>
  </div>
}

export function Delta({value}:{value:number|null}) {
  return <span className={value==null?'obs-muted':value>0?'obs-up':value<0?'obs-down':''}
    title={value==null?'完整样本不足':number(value)+' B'}>{deltaLabel(value)}</span>
}

export function Paths({entries,select,data}:{entries:RootEntry[];select?:(p:Watched)=>void;data:Snapshot}) {
  return <div className="obs-paths">{entries.map((r,i)=>{
    const owners=r.owners.map(id=>data.projects.find(p=>p.id===id)).filter((p):p is Watched=>!!p)
    return <div key={r.path+i} className="obs-path-row">
      <div className="obs-side">
        <span><b>{r.label || rootKinds[r.kind]}</b> {r.kind && rootKinds[r.kind]!==r.label && <small>{rootKinds[r.kind]}</small>}</span>
        <strong>{!r.complete && r.bytes!=null?'已知 ':''}{r.kind==='reference' && r.bytes==null?'不计入':usage(r.bytes)}</strong>
      </div>
      <code title={r.path}>{pretty(r.path)}</code>
      <div className="obs-path-info">
        {r.basis && <span>{r.basis}</span>}
        {r.bytes!=null && <span>{number(r.files)} 个文件</span>}
        {(!r.complete || r.issue) && <span className="obs-warn">{r.issue || '扫描不完整'}</span>}
      </div>
      {!!owners.length && select && <div className="obs-owners">{owners.map(p=>
        <button key={p.id} className="link" onClick={()=>select(p)}>{p.name}<ChevronRight size={12}/></button>)}</div>}
    </div>
  })}</div>
}

export function MonitorList({data,tab,switchTab,filter,filterBy:update,select}:{
  data:Snapshot;tab:Tab;switchTab:(t:Tab)=>void;filter:Filter;filterBy:(f:Filter)=>void;select:(p:Watched)=>void
}) {
  const [search,searchFor]=useState('')
  const [sort,sortBy]=useState<Sort>('used')
  const [asc,setAsc]=useState(false)
  const [page,changePage]=useState(0)
  const n=25
  const query=search.trim()
  const filtered=data.projects.filter(p=>filterBy(p,filter) && (!query ||
    matches([p.name,pretty(p.path),p.path,...p.roots.map(r=>r.path+' '+r.label)].join(' '),query)))
    .sort((a,b)=>compare(a,b,sort,asc))
  const paths=data.other.filter(r=>r.kind===tab && matches(r.path+' '+pretty(r.path)+' '+r.label+' '+r.basis,query))
    .sort((a,b)=>(b.bytes??-1)-(a.bytes??-1))
  const isProject=tab==='projects'
  const count=isProject?filtered.length:paths.length
  const pages=Math.ceil(count/n)
  const current=Math.max(0,Math.min(page,pages-1))
  const start=current*n
  const heading=(key:Sort)=>{
    const Icon=sort===key?asc?ArrowUp:ArrowDown:ArrowUpDown
    return <div role="columnheader" key={key} aria-sort={sort===key?(asc?'ascending':'descending'):'none'}>
      <button className={sort===key?'obs-sorted':''} onClick={()=>{
        changePage(0);sortBy(key);setAsc(sort===key?!asc:key==='name')
      }}>{columns[key]}<Icon size={13}/></button>
    </div>
  }
  return <section className="obs-list card">
    <div className="obs-controls">
      <div className="obs-tabs">
        {(Object.keys(tabs) as Tab[]).map(t=>
          <button key={t} onClick={()=>switchTab(t)} aria-pressed={tab===t}>
            {tabs[t]}<span>{t==='projects'?data.projects.length:data.other.filter(r=>r.kind===t).length}</span>
          </button>)}
      </div>
      <div className="obs-list-filters">
        <SearchField search={search} set={s=>{changePage(0);searchFor(s)}} placeholder={isProject?'搜索项目或路径':'搜索目录'}/>
        {isProject && <select value={filter} aria-label="筛选项目" onChange={e=>{changePage(0);update(e.target.value as Filter)}}>
          {(Object.keys(filters) as Filter[]).map(k=><option key={k} value={k}>{filters[k]}</option>)}
        </select>}
        {isProject && <select className="obs-mobile-sort" value={sort} aria-label="排序方式"
          onChange={e=>{changePage(0);sortBy(e.target.value as Sort);setAsc(e.target.value==='name')}}>
          {(Object.keys(columns) as Sort[]).map(k=><option key={k} value={k}>{columns[k]}{k==='name'?' ↑':' ↓'}</option>)}
        </select>}
      </div>
    </div>
    {!isProject && <div className="obs-list-note">{tab==='shared'?
      '共享目录单独计量，不重复分配到各项目。':'这些目录尚无明确归属，暂不计入任何项目的预算。'}</div>}
    {count===0 ? <Empty title={query || filter!=='all'?'没有符合条件的记录':'暂无记录'}>
      {(query || filter!=='all') && <button className="link" onClick={()=>{searchFor('');update('all')}}>清除筛选</button>}
    </Empty> :
      isProject ? <div className="obs-grid" role="table" aria-label="项目空间用量">
        <div className="obs-grid-head obs-grid-row" role="row">
          {(Object.keys(columns) as Sort[]).map(heading)}
          <div role="columnheader">预算状态</div>
        </div>
        {filtered.slice(start,start+n).map(p=><ProjectRow key={p.id} p={p} select={()=>select(p)}/>)}
      </div> : <Paths entries={paths.slice(start,start+n)} data={data} select={select}/>}
    <div className="table-foot">
      <span>共 {number(count)} 条{isProject?' · 仅统计项目直属用量，嵌套项目单列':''}</span>
      {pages>1 && <div className="row">
        <button className="icon" disabled={!current} aria-label="上一页" onClick={()=>changePage(current-1)}><ChevronLeft size={16}/></button>
        <span>{current+1} / {pages}</span>
        <button className="icon" disabled={current+1>=pages} aria-label="下一页" onClick={()=>changePage(current+1)}><ChevronRight size={16}/></button>
      </div>}
    </div>
  </section>
}
