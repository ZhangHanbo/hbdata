import { useState } from 'react'
import { ChevronRight, ShieldCheck } from 'lucide-react'
import { matches, operation, size } from './format'
import { BudgetMeter, ProjectSelect, SearchField, Status, Table, Timestamp } from './components'
import type { Overview, Project, View } from './model'

export function ProjectsTable({ projects, open, compact = false }: {
  projects:Project[], open:View['open'], compact?:boolean,
}) {
  const columns = compact ? ['项目','已用与预留 / 额度','使用率'] : ['项目','已用','预留','额度','使用率','详情']
  return <Table columns={columns} rows={projects} compact={compact} empty="没有符合条件的项目"
    row={p=><tr key={p.project_id}>
      <td><button className="entity" onClick={()=>open({kind:'project',project:p})}>
        <strong>{p.name}</strong>{p.name !== p.project_id && <small>{p.project_id}</small>}
      </button></td>
      {compact ? <td className="numeric">{size(p.used_bytes+p.reserved_bytes)} <span>/ {size(p.limit_bytes)}</span></td>
        : <><td>{size(p.used_bytes)}</td><td>{size(p.reserved_bytes)}</td><td>{size(p.limit_bytes)}</td></>}
      <td><BudgetMeter budget={p}/></td>
      {!compact && <td><button className="link" onClick={()=>open({kind:'project',project:p})}>查看<ChevronRight size={14}/></button></td>}
    </tr>}/>
}

type RecordsScreen = 'projects'|'assets'|'runs'|'handoffs'|'audit'
const placeholders: Record<RecordsScreen,string> = {
  projects:'按项目名或 ID 搜索', assets:'按名称、版本或类别搜索',
  runs:'按任务 ID 或状态搜索', handoffs:'按目标端或尝试 ID 搜索', audit:'按操作名或说明搜索',
}
export function Records({ screen, data, open, selected }: {
  screen: RecordsScreen, data:Overview, open:View['open'], selected:string,
}) {
  const [search, setSearch] = useState('')
  const [project, setProject] = useState(selected)
  const [status, setStatus] = useState('')
  const accept = (id:string|null, values:string[]) => (!project || project === id) &&
    matches([id || '', ...values].join(' '), search)
  return <section className="card">
    <div className="toolbar">
      <SearchField search={search} set={setSearch} placeholder={placeholders[screen]}/>
      {screen !== 'projects' && <ProjectSelect projects={data.projects} value={project} onChange={setProject} all/>}
      {screen==='assets' && <select aria-label="资产状态" value={status} onChange={e=>setStatus(e.target.value)}>
        <option value="">全部状态</option><option value="active">使用中</option>
        <option value="quarantined">已隔离</option>
      </select>}
    </div>
    <div key={JSON.stringify([project,search,status])}>
      {screen==='projects' && <ProjectsTable projects={data.projects.filter(p=>accept(p.project_id,[p.name]))} open={open}/>}
      {screen==='assets' && <Table columns={['资产 / 版本','项目','类别','逻辑大小','访问范围','状态','登记时间']} empty="没有符合条件的资产版本"
        rows={data.assets.filter(a=>(!status || a.status === status) && accept(a.project_id,[a.name,a.kind,a.version_id]))}
        row={a=><tr key={a.version_id}>
          <td><button className="entity" onClick={()=>open({kind:'asset',asset:a})}>
            <strong>{a.name}{a.pinned && <ShieldCheck size={15} aria-label="已固定"/>}</strong><small>{a.version_id}</small>
          </button></td>
          <td>{a.project_id}</td><td>{a.kind}</td><td>{size(a.bytes)}</td>
          <td><Status code={a.public?'public':'private'}/></td>
          <td><Status code={a.status}/></td><td><Timestamp value={a.created_at}/></td>
        </tr>}/>}
      {screen==='runs' && <Table columns={['任务 ID','项目','风险','状态','预留','创建时间']} empty="没有符合条件的任务"
        rows={data.runs.filter(r=>accept(r.project_id,[r.run_id,r.risk,r.status]))}
        row={r=><tr key={r.run_id}>
          <td><button className="entity" onClick={()=>open({kind:'run',run:r})}>{r.run_id}</button></td>
          <td>{r.project_id}</td><td><Status code={r.risk}/></td><td><Status code={r.status}/></td>
          <td>{size(r.reserved_bytes)}</td><td><Timestamp value={r.created_at}/></td>
        </tr>}/>}
      {screen==='handoffs' && <Table columns={['交接 ID','项目','执行端','目标','尝试 ID','状态','创建时间']} empty="没有符合条件的交接记录"
        rows={data.handoffs.filter(h=>accept(h.project_id,[h.handoff_id,h.backend,h.target,h.attempt_id,h.status]))}
        row={h=><tr key={h.handoff_id}>
          <td><button className="entity" onClick={()=>open({kind:'handoff',handoff:h})}>{h.handoff_id}</button></td>
          <td>{h.project_id}</td><td>{h.backend}</td><td className="wrap">{h.target}</td><td>{h.attempt_id}</td>
          <td><Status code={h.status}/></td><td><Timestamp value={h.created_at}/></td>
        </tr>}/>}
      {screen==='audit' && <Table columns={['发生时间','操作','项目','说明']} empty="没有符合条件的审计记录"
        rows={data.audit.filter(a=>accept(a.project_id,[a.message,a.operation,operation(a.operation)]))}
        row={(a,i)=><tr key={i}>
          <td><Timestamp value={a.time}/></td><td><button className="entity" onClick={()=>open({kind:'audit',audit:a})}><strong>{operation(a.operation)}</strong><small>{a.operation}</small></button></td>
          <td>{a.project_id || '全局'}</td><td className="wrap">{a.message || '—'}</td>
        </tr>}/>}
    </div>
  </section>
}
