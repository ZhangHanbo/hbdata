import { useEffect, useRef, useState, type ReactNode } from 'react'
import { AlertTriangle, ArrowRight, ChevronLeft, ChevronRight, Layers, Search, X } from 'lucide-react'
import type { Budget, Project } from './model'
import { fraction, number, percent, size, when } from './format'

export function Brand() {
  return <div className="brand"><img src="/mark.svg" width="36" height="36" alt="" />HBData</div>
}

export function Empty({ title, children }: { title: string, children?: ReactNode }) {
  return <div className="empty">
    <span className="empty-icon"><Layers size={24}/></span>
    <strong>{title}</strong>
    {children && <div>{children}</div>}
  </div>
}

export function ErrorNotice({ message }: { message: string }) {
  return <div role="alert" className="notice error"><AlertTriangle size={17}/><span>{message}</span></div>
}

export function More({ onClick, children }: { onClick: () => void, children: ReactNode }) {
  return <button className="link" onClick={onClick}>{children}<ArrowRight size={15}/></button>
}

export function Timestamp({ value }: { value: string }) {
  return <time dateTime={value}>{when(value)}</time>
}

const statuses: Record<string, string> = {
  active:'使用中', quarantined:'已隔离', running:'运行中', pending:'等待中', completed:'已完成',
  done:'已完成', failed:'失败', aborted:'已中止', finished:'已结束', succeeded:'成功',
  prepared:'已准备', partial:'部分返回', received:'已接收', submitted:'已提交', conflict:'内容冲突',
  unknown:'待核实', cancelled:'已取消', verified:'已核验', high:'高风险', normal:'普通', low:'低风险',
  public:'公共', private:'私有', protected:'受保护', ready:'可用', pinned:'已固定',
}
export function Status({ code }: { code: string }) {
  const kind = ['quarantined','unknown','partial','pending','high'].includes(code) ? 'orange' :
    ['failed','aborted','conflict'].includes(code) ? 'red' :
    ['public','running','prepared','submitted'].includes(code) ? 'blue' :
    ['active','received','succeeded','verified','ready','completed','pinned'].includes(code) ? 'green' : ''
  return <span title={code} className={'tag '+kind}>{statuses[code] || code}</span>
}

export function BudgetMeter({ budget, summary = false }: { budget: Budget, summary?:boolean }) {
  const {used_bytes:used, reserved_bytes:held, limit_bytes:limit} = budget
  const ratio = fraction(used+held, limit)
  const tone = ratio >= 1 ? 'over' : ratio >= 0.8 ? 'warn' : ''
  const fill = Math.min(100, fraction(used,limit)*100)
  return <div className={'budget-meter '+tone}>
    <svg aria-label={'已用 '+size(used)+'，预留 '+size(held)+'，额度 '+size(limit)} role="img" viewBox="0 0 100 8" preserveAspectRatio="none">
      <rect width="100" height="8" fill="var(--track)"/>
      <rect width={fill} height="8" fill="currentColor"/>
      <rect x={fill} width={Math.max(0, Math.min(ratio * 100, 100)-fill)} height="8" fill="var(--held)"/>
    </svg>
    {!summary && <span>{percent(ratio)}</span>}
  </div>
}

export function Dialog({ title, close, children, busy = false }: {
  title:string, close:()=>void, children: ReactNode, busy?:boolean,
}) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const dialog = ref.current!
    dialog.showModal()
    return () => dialog.close()
  }, [])
  return <dialog aria-labelledby="dialog-heading" ref={ref} onCancel={e => {
    e.preventDefault()
    if (!busy) close()
  }}>
    <div className="dialog-head"><h2 id="dialog-heading">{title}</h2>
      <button className="icon ghost" aria-label="关闭" disabled={busy} onClick={close}><X size={19}/></button>
    </div>
    {children}
  </dialog>
}

export function Facts({ items }: { items: [string, ReactNode][] }) {
  return <dl className="facts">{items.map(([label,value]) => <div key={label}>
    <dt>{label}</dt><dd>{value ?? '—'}</dd>
  </div>)}</dl>
}

export function ProjectSelect({ projects, value, onChange, all }: {
  projects:Project[], value:string, onChange:(id:string)=>void, all?:boolean,
}) {
  return <select value={value} aria-label="选择项目" onChange={e=>onChange(e.target.value)}>
    {all && <option value="">全部项目</option>}
    {projects.map(p=><option key={p.project_id} value={p.project_id}>{p.name} · {p.project_id}</option>)}
  </select>
}

export function SearchField({ search, set, placeholder }: {
  search:string, set:(s:string)=>void, placeholder:string,
}) {
  return <label className="search">
    <Search size={17}/><input type="search" value={search} onChange={e=>set(e.target.value)}
      aria-label={placeholder} placeholder={placeholder}/>
  </label>
}

export function Table<T>({ columns, rows, row, empty, compact = false }: {
  columns: string[], rows:T[], row:(item:T, i:number)=>ReactNode, empty:string, compact?:boolean,
}) {
  const [current, change] = useState(0)
  if (!rows.length) return <Empty title={empty}/>
  const perPage = 15
  const max = Math.ceil(rows.length / perPage)
  const page = Math.min(current, max - 1)
  const offset = page * perPage
  return <>
    <div className="table-scroll">
      <table><thead><tr>{columns.map(title=><th key={title}>{title}</th>)}</tr></thead>
        <tbody>{rows.slice(offset,offset+perPage).map(row)}</tbody>
      </table>
    </div>
    {!compact && <div className="table-foot">
      <span>共 {number(rows.length)} 条</span>
      {max > 1 && <div className="row">
        <button className="icon" aria-label="上一页" disabled={!page} onClick={()=>change(page-1)}><ChevronLeft size={16}/></button>
        <span>{page + 1} / {max}</span>
        <button className="icon" aria-label="下一页" disabled={page+1 >= max} onClick={()=>change(page+1)}><ChevronRight size={16}/></button>
      </div>}
    </div>}
  </>
}
