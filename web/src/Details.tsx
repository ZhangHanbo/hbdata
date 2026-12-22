import { useState, type FormEvent } from 'react'
import { Copy, ShieldCheck } from 'lucide-react'
import { Dialog, ErrorNotice, Facts, Status } from './components'
import { PolicyDialog } from './Governance'
import { describe, type Command } from './api'
import { GiB, size, when } from './format'
import type { Overlay, View } from './model'

type Props = View & { item:Overlay, close:()=>void, finish:(s:string)=>void, command:Command }
type Issued = { project_id:string, token:string, inbox:string }

function Register({ close, command, finish, data }:Props) {
  const [busy,setBusy] = useState(false)
  const [error,setError] = useState('')
  const [issued,setIssued] = useState<Issued>()
  const [copied,setCopied] = useState(false)
  const done = ()=>issued ? finish('已登记项目 '+issued.project_id) : close()
  async function submit(event:FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const project_id = String(form.get('id')).trim()
    const name = String(form.get('name')).trim()
    if (!name || !project_id || !form.get('limit')) {setError('请填写完整的项目信息。');return}
    setBusy(true)
    setError('')
    try {
      const response = await command<Issued>('projects.register',{
        project_id, name, limit_bytes:Math.round(Number(form.get('limit'))*GiB),
      })
      setIssued(response)
    } catch (err) {setError(describe(err))}
    finally {setBusy(false)}
  }
  async function copy() {
    if (!issued) return
    try { await navigator.clipboard.writeText(issued.token); setCopied(true); setError('') }
    catch {setError('剪贴板不可用，请手动复制令牌。')}
  }
  return <Dialog title={issued?'项目已登记':'登记项目'} close={done} busy={busy}>
    {issued ? <>
      <div className="dialog-body">
        <p className="notice warning">此项目令牌只显示一次。请安全保存后关闭，避免将令牌写入代码仓库。</p>
        <Facts items={[['项目 ID',issued.project_id],['接收目录',<code>{issued.inbox}</code>]]}/>
        <label>项目令牌<input className="token" readOnly value={issued.token} onFocus={e=>e.target.select()}/></label>
        {error && <ErrorNotice message={error}/>}
      </div>
      <div className="actions"><button className="light" onClick={copy}><Copy size={15}/>{copied?'已复制':'复制令牌'}</button>
        <button className="primary" onClick={done}>完成</button></div>
    </> : <form onSubmit={submit}>
      <div className="dialog-body">
        <p className="notice">登记会创建受管目录并签发项目令牌。现有仓库与项目文件保持原位。</p>
        <label>项目 ID<input required name="id" maxLength={96} autoComplete="off" placeholder="如 robot-sim" spellCheck={false}/></label>
        <label>项目名称<input required name="name" maxLength={128} autoComplete="off" placeholder="便于识别的名称"/></label>
        <label>项目额度 (GiB)<input required name="limit" type="number" min="0" step="any"
          defaultValue={data.policy.default_limit_bytes / GiB}/></label>
        {error && <ErrorNotice message={error}/>}
      </div>
      <div className="actions"><button className="light" disabled={busy} type="button" onClick={close}>取消</button>
        <button className="primary" disabled={busy} type="submit">{busy?'登记中…':'确认登记'}</button></div>
    </form>}
  </Dialog>
}

const actionContent = {
  'retention.pin':['固定版本','固定后此版本将受到保护。'],
  'retention.release':['解除固定','该版本仍保留在库中。其他引用和保留规则继续生效。'],
  'maintenance.quarantine':['隔离版本','隔离后暂时不可使用，期间继续计入容量。服务会重新核对依赖和权限。'],
  'maintenance.restore':['恢复版本','恢复后该版本可重新使用。服务会核对版本身份与可用性。'],
}
function Confirm({ item, close, finish, command, data }:Props) {
  const [busy,setBusy] = useState(false)
  const [error,setError] = useState('')
  if (item.kind!=='lifecycle' && item.kind!=='pause') return null
  const asset = item.kind==='lifecycle' ? item.asset : null
  const [title,description] = item.kind==='lifecycle' ? actionContent[item.action] :
    data.policy.paused ? ['恢复运行','重新允许生效规则范围内的隔离操作，请先确认当前授权。'] :
      ['暂停隔离','暂停新的隔离操作。已隔离的资产将继续保留。']
  const operation = item.kind==='lifecycle' ? item.action : 'policies.pause'
  async function act() {
    setBusy(true)
    try {
      await command(operation,asset ? {project_id:asset.project_id,version_id:asset.version_id} : {paused:!data.policy.paused})
      finish(title + '成功')
    } catch (err) {setError(describe(err));setBusy(false)}
  }
  return <Dialog title={title} busy={busy} close={close}>
    <div className="dialog-body">
      {asset && <Facts items={[['项目',asset.project_id],['资产名',asset.name],['固定版本',asset.version_id]]}/>}
      <p>{description}</p>{error && <ErrorNotice message={error}/>}
    </div>
    <div className="actions">
      <button disabled={busy} className="light" onClick={close}>取消</button>
      <button disabled={busy} className="primary" onClick={act}>{busy?'处理中…':'确认'+title}</button>
    </div>
  </Dialog>
}

export function Details(props:Props) {
  const { item, close, open, data, go } = props
  const admin = data.role==='admin'
  switch (item.kind) {
    case 'register': return <Register {...props}/>
    case 'lifecycle':
    case 'pause': return <Confirm {...props}/>
    case 'policy': return <PolicyDialog {...props} project={item.project}/>
    case 'project': {
      const p = item.project
      return <Dialog title="项目详情" close={close}>
        <div className="dialog-body"><Facts items={[
          ['项目名称',p.name],['项目 ID',p.project_id],['接收目录',<code>{p.inbox}</code>],
          ['已用',size(p.used_bytes)],['待写入预留',size(p.reserved_bytes)],['额度',size(p.limit_bytes)],
          ['可用额度',size(Math.max(0,p.limit_bytes-p.used_bytes-p.reserved_bytes))],
        ]}/><p>实际可申请容量还取决于全机剩余空间。</p></div>
        <div className="actions">
          <button className="light" onClick={()=>go('runs',p.project_id)}>任务记录</button>
          <button className="light" onClick={()=>go('assets',p.project_id)}>资产版本</button>
          <button className="primary" onClick={()=>open({kind:'policy',project:p})}>{admin?'调整额度与规则':'生效规则'}</button>
        </div>
      </Dialog>
    }
    case 'asset': {
      const a = item.asset
      const action = a.pinned ? 'retention.release' : 'retention.pin'
      return <Dialog title="资产详情" close={close}>
        <div className="dialog-body"><Facts items={[
          ['资产名称',a.name],['版本 ID',a.version_id],['登记时间',when(a.created_at)],
          ['摘要',<code>{a.digest}</code>],['来源',a.origin],['类别',a.kind],['项目',a.project_id],['逻辑大小',size(a.bytes)],
          ['访问范围',<Status code={a.public?'public':'private'}/>],
          ['状态',<Status code={a.status}/>],['版本保护',a.pinned?'已固定':'未固定'],
        ]}/></div>
        <div className="actions"><button className="light" onClick={close}>关闭</button>
          {a.status==='active' && !a.public && <button className="primary" onClick={()=>open({kind:'lifecycle',asset:a,action})}>
            <ShieldCheck size={16}/>{actionContent[action][0]}</button>}
          {admin && a.status==='quarantined' && <button className="primary"
            onClick={()=>open({kind:'lifecycle',asset:a,action:'maintenance.restore'})}>恢复版本</button>}
        </div>
      </Dialog>
    }
    case 'run': {
      const r = item.run
      return <Dialog title="任务详情" close={close}><div className="dialog-body">
        <Facts items={[['任务 ID',r.run_id],['项目',r.project_id],['创建时间',when(r.created_at)],
          ['风险',<Status code={r.risk}/>],['状态',<Status code={r.status}/>],['预留',size(r.reserved_bytes)],['已计费',size(r.accounted_bytes)],['最近心跳',when(r.heartbeat)],['输入版本',<code>{r.input_ids}</code>]]}/>
      </div></Dialog>
    }
    case 'handoff': {
      const h = item.handoff
      return <Dialog title="交接详情" close={close}><div className="dialog-body">
        <Facts items={[['交接 ID',h.handoff_id],['项目',h.project_id],['执行端',h.backend],
          ['目标',h.target],['本机任务',h.run_id],['回执',h.receipt || '—'],['返回版本',h.version_id],['尝试 ID',h.attempt_id],['状态',<Status code={h.status}/>],['创建时间',when(h.created_at)]]}/>
      </div></Dialog>
    }
    case 'audit': {
      const a = item.audit
      return <Dialog title="审计详情" close={close}><div className="dialog-body">
        <Facts items={[['发生时间',when(a.time)],['项目',a.project_id || '全局'],['操作',a.operation],['说明',a.message]]}/>
      </div></Dialog>
    }
  }
}
