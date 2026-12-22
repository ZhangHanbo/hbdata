import { useEffect, useState, type FormEvent } from 'react'
import { ArrowRight, CirclePause, CirclePlay, FileCheck2, Shield, SlidersHorizontal } from 'lucide-react'
import { type Command, describe } from './api'
import { Dialog, Empty, ErrorNotice, Facts, ProjectSelect, Status, Table } from './components'
import { GiB, size, when } from './format'
import type { Overview, Policy, Project, View } from './model'

const labels = {
  floor_bytes:'全机保护底线',
  default_limit_bytes:'默认项目额度',
  public_limit_bytes:'公共库额度',
  limit_bytes:'项目额度',
  temp_days:'临时文件复核期',
  cache_days:'可重建缓存复核期',
  intermediate_days:'实验中间结果复核期',
  quarantine_days:'隔离保留期',
  auto_quarantine:'自动隔离',
}
type Field = keyof typeof labels
type Values = Partial<Pick<Policy,Exclude<Field,'limit_bytes'>> & {limit_bytes:number}>
type Preview = { preview_id:string, before:Values, after:Values, expires:number, scope:string[] }
const days: Field[] = ['temp_days','cache_days','intermediate_days','quarantine_days']
const volumes: Field[] = ['floor_bytes','default_limit_bytes','public_limit_bytes']
const fieldsFor = (project: boolean):Field[] =>
  [...(project ? ['limit_bytes' as const] : volumes), ...days, 'auto_quarantine']

function display(field:Field, value: number | boolean | undefined) {
  if (value === undefined) return '未设置'
  if (typeof value === 'boolean') return value ? '已开启' : '已关闭'
  return field.endsWith('_bytes') ? size(value) : value + ' 天'
}

export function PolicyPage({ data, open }: View) {
  const policy = data.policy
  const admin = data.role === 'admin'
  return <>
    <section className="card">
      <div className="card-title"><h2><SlidersHorizontal size={18}/>{admin?'全局模板':'当前生效规则'} <span className="tag">版本 {policy.revision}</span></h2>
        {admin && <button type="button" className="light" onClick={()=>open({kind:'policy'})}>编辑并预览</button>}
      </div>
      <div className="setting-grid">{[...volumes,...days].map(f=>
        <div key={f}><span>{labels[f]}</span><strong>{display(f,(policy as Values)[f])}</strong></div>)}
      </div>
      <div className="setting-line"><div><strong>自动隔离</strong><p>允许显式调用批量隔离操作，仅处理符合已确认规则的资产，隔离期间仍计入预算。</p></div>
        <span className={'tag '+(policy.auto_quarantine?'orange':'')}>{display('auto_quarantine',policy.auto_quarantine)}</span>
      </div>
      <div className="setting-line"><div><strong>隔离操作 {policy.paused ? '已暂停' : '未暂停'}</strong><p>自动处理开关与隔离权限分别设置。恢复运行前请核对全局模板与项目覆盖。</p></div>
        {admin && <button className="light" onClick={()=>open({kind:'pause'})}>
          {policy.paused ? <><CirclePlay size={16}/>恢复运行</> : <><CirclePause size={16}/>暂停隔离</>}
        </button>}
      </div>
    </section>
    <section className="card">
      <div className="card-title"><h2><Shield size={18}/>项目规则</h2></div>
      <Table columns={['项目','额度','生效规则']} rows={data.projects} empty="项目登记后可在这里检查有效规则"
        row={p=><tr key={p.project_id}><td>{p.name}</td><td>{size(p.limit_bytes)}</td>
          <td><button className="link" onClick={()=>open({kind:'policy',project:p})}>{admin?'查看与调整':'查看'}</button></td></tr>}/>
    </section>
  </>
}

export function PolicyDialog({ data, project, command, finish, close }: {
  data:Overview, project?:Project, command:Command, finish:(s:string)=>void, close:()=>void,
}) {
  const [base,setBase] = useState<Values|null>(project ? null : data.policy)
  const [preview,setPreview] = useState<Preview>()
  const [changes,setChanges] = useState<Values>({})
  const [busy,setBusy] = useState(false)
  const [error,setError] = useState('')
  const [accepted,setAccepted] = useState(false)
  const fields = fieldsFor(!!project)
  const admin = data.role === 'admin'
  useEffect(()=>{
    let alive = true
    if (project) command<Values>('policies.effective',{project_id:project.project_id})
      .then(values=>{ if (alive) setBase({ ...values, limit_bytes:values.limit_bytes ?? project.limit_bytes }) })
      .catch(err=>{ if (alive) setError(describe(err)) })
    return ()=>{alive=false}
  }, [project,command])

  async function submit(e:FormEvent<HTMLFormElement>) {
    e.preventDefault()
    if (!admin || !base || busy) return
    setError('')
    setBusy(true)
    try {
      if (preview) {
        if (!accepted) return
        await command('policies.confirm',{ preview_id:preview.preview_id })
        finish('已确认配置')
        return
      }
      const form = new FormData(e.currentTarget)
      const delta: Values = {}
      for (const key of fields) {
        if (key === 'auto_quarantine') {
          const on = form.has(key)
          if (on !== base[key]) delta[key] = on
          continue
        }
        const n = Number(form.get(key))
        const val = key.endsWith('_bytes') ? Math.round(GiB * n) : n
        if (!Number.isSafeInteger(val)) { setError('请输入有效的整数天数或可精确换算的 GiB 数值。'); return }
        if (val !== base[key]) delta[key] = val
      }
      if (!Object.keys(delta).length) { setError('请先调整需要更改的项目。'); return }
      const result = await command<Preview>('policies.preview',{ changes:delta, project_id:project?.project_id })
      setChanges(delta)
      setAccepted(false)
      setPreview(result)
    } catch (err) {
      setError(describe(err))
    } finally {setBusy(false)}
  }

  return <Dialog title={preview?'确认策略变更':project?'项目生效规则':'全局模板'} busy={busy} close={close}>
    <form onSubmit={submit}>
      <div className="dialog-body">
        <p className="notice">{project ? '仅应用于 '+project.name+' · '+project.project_id :
          '全局变更影响新登记项目和继承相应设置的现有项目。项目覆盖项按权限优先。'}</p>
        {!base && !error && <p role="status">正在读取生效规则…</p>}
        {base && !preview && !admin && <Facts items={fields.map(f=>[labels[f],display(f,base[f])])}/>}
        {base && !preview && admin && <div className="fields" key="policy-edit">
          {fields.map(f=>{
            const bytes = f.endsWith('_bytes')
            const value = changes[f] ?? base[f]
            if (f==='auto_quarantine') return <label className="check full" key={f}>
              <input name={f} type="checkbox" defaultChecked={!!value}/>
              允许符合条件的数据自动隔离
            </label>
            return <label key={f}>{labels[f]} ({bytes?'GiB':'天'})
              <input name={f} required type="number" step={bytes?'any':1} min={bytes?0:1} max={bytes?undefined:36500}
                defaultValue={value === undefined ? '' : Number(value)/(bytes ? GiB : 1)}/>
            </label>
          })}
        </div>}
        {preview && <>
          <div>
            <p>预览有效至 {when(preview.expires)}。</p>
            {preview.scope?.length>0 && <details><summary>核对配置范围内的 {preview.scope.length} 个项目</summary>
              <p className="scope">{preview.scope.join('、')}</p>
            </details>}
          </div>
          <div className="changes">{fields.filter(key=>key in changes || preview.before[key]!==preview.after[key]).map(key=>
            <div key={key}><span>{labels[key]}</span>
              <span>{display(key,preview.before[key] ?? base?.[key])}</span><ArrowRight size={15}/>
              <strong>{display(key,preview.after[key] ?? changes[key])}</strong>
            </div>)}</div>
          <label className="check"><input type="checkbox" checked={accepted} onChange={e=>setAccepted(e.target.checked)}/>
            已核对影响范围、预算与隔离权限，确认应用以上变更。</label>
        </>}
        {error && <ErrorNotice message={error}/>}
      </div>
      <div className="actions">
        <button type="button" className="light" disabled={busy} onClick={()=>{
          if (preview) { setPreview(undefined); setError('') }
          else close()
        }}>{preview?'返回修改':'关闭'}</button>
        {admin && base && <button type="submit" className="primary" disabled={busy || (!!preview && !accepted)}>
          {busy?'处理中…':preview?'确认应用':'预览变更'}
        </button>}
      </div>
    </form>
  </Dialog>
}

interface PlanItem { version_id:string, eligible:boolean, reason:string, review_after:number|null }
export function Maintenance({ data, open, command }:View & {command:Command}) {
  const [project,pick] = useState(data.projects[0]?.project_id || '')
  const [plan,setPlan] = useState<{data:Overview,items:PlanItem[]}>()
  const [error,setError] = useState('')
  const [busy,setBusy] = useState(false)
  const current = plan?.data === data ? plan.items : undefined
  const assets = data.assets.filter(a=>a.project_id===project)
  const versions = new Map(assets.map(a=>[a.version_id,a]))
  const admin = data.role==='admin'
  async function load() {
    setBusy(true)
    setError('')
    setPlan(undefined)
    try {
      const result = await command<{items:PlanItem[]}>('maintenance.plan',{project_id:project})
      setPlan({data,items:result.items})
    } catch (err) {setError(describe(err))}
    finally {setBusy(false)}
  }
  if (!data.projects.length) return <section className="card"><Empty title="尚未登记项目">请先登记项目，再预览保留规则。</Empty></section>
  return <>
    <div className="review-header">
      <ProjectSelect projects={data.projects} value={project} onChange={id=>{if (busy) return; pick(id);setError('');setPlan(undefined)}}/>
      <button className="primary" disabled={busy} onClick={load}><FileCheck2 size={16}/>{busy?'核对中…':'预览清单'}</button>
    </div>
    {error && <ErrorNotice message={error}/>}
    <section className="card">
      <div className="card-title"><h2>待复核资产</h2>
        {data.policy.paused && <span className="tag orange">隔离已暂停</span>}
      </div>
      {!current ? <Empty title="按当前生效规则检查资产">预览会列出每项资产的保护原因与隔离资格，不会改动文件。</Empty> :
        <Table columns={['资产','复核结果','最早复核时间','原因','操作']} rows={current} empty="本项目暂无待复核资产"
          row={item=>{
            const asset = versions.get(item.version_id)
            return <tr key={item.version_id}><td className="wrap">{asset?.name || item.version_id}</td>
              <td><Status code={item.eligible ? '可隔离' : 'protected'}/></td>
              <td>{when(item.review_after)}</td><td className="wrap">{item.reason}</td><td>
                {admin && asset && item.eligible && !data.policy.paused && asset.status==='active'
                  ? <button className="link" onClick={()=>open({kind:'lifecycle',action:'maintenance.quarantine',asset})}>隔离</button>
                  : asset && <button className="link" onClick={()=>open({kind:'asset',asset})}>详情</button>}
              </td></tr>
          }}/>}
    </section>
    <section className="card">
      <div className="card-title"><h2>已隔离资产</h2></div>
      <Table columns={['资产','版本','逻辑大小','操作']} rows={assets.filter(a=>a.status==='quarantined')}
        empty="本项目没有已隔离的资产" row={asset=><tr key={asset.version_id}>
          <td>{asset.name}</td><td>{asset.version_id}</td><td>{size(asset.bytes)}</td>
          <td>{admin ? <button className="link" onClick={()=>open({kind:'lifecycle',action:'maintenance.restore',asset})}>恢复</button>
            : <button className="link" onClick={()=>open({kind:'asset',asset})}>详情</button>}</td>
        </tr>}/>
    </section>
  </>
}
