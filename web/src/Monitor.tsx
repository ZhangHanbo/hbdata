import { useCallback, useEffect, useRef, useState, type ComponentType } from 'react'
import {
  ArrowRight, Check, ChevronRight, CircleHelp, Database,
  FolderKanban, HardDrive, LogOut, Radio, RefreshCw, TriangleAlert,
} from 'lucide-react'
import { ApiError, describe, request } from './api'
import { Brand, Empty, ErrorNotice } from './components'
import { number, size, when } from './format'
import { filterBy, isDirect, visibleSnapshot, type Filter, type Snapshot, type Watched } from './monitorModel'
import { ProjectInspector, Scope } from './MonitorDetails'
import { MonitorList, type Tab } from './MonitorList'
import { MonitorStatus } from './MonitorStatus'
import './monitor.css'

type LoginProps={connect:(token:string)=>void, message:string, loading:boolean, monitor?:boolean}

const palette=['#76e8be','#8bc4ff','#b8a1fe','#ffd188','#598582']
function Distribution({ data, select }:{data:Snapshot,select:(p:Watched)=>void}) {
  const measured=data.projects.filter(p=>p.used_bytes!=null && p.used_bytes>0)
    .sort((a,b)=>b.used_bytes!-a.used_bytes!)
  const total=measured.reduce((sum,p)=>sum+p.used_bytes!,0)
  const known = data.projects.some(p=>p.used_bytes!=null)
  const parts:{p?:Watched,label:string,bytes:number}[] = measured.slice(0,4)
    .map(p=>({p,label:p.name,bytes:p.used_bytes!}))
  if (measured.length>4) parts.push({label:'其他项目',bytes:measured.slice(4).reduce((sum,p)=>sum+p.used_bytes!,0)})
  return <section className="card obs-distribution">
    <div className="obs-side">
      <h2><HardDrive size={17}/>项目占用</h2>
      <span>{number(data.projects.length)} 个项目 · {number(data.projects.filter(isDirect).length)} 个直属 ~/projects</span>
    </div>
    <div className="obs-usage">
      <strong>{known ? size(total).split(' ')[0] : '待核实'} <small>{known && size(total).split(' ')[1]}</small></strong>
      <span>{data.projects.some(p=>!p.complete)?'仅计已核实项目 · ':''}共享与待归属目录另计</span>
    </div>
    <div className="obs-segments" aria-hidden="true">{parts.map((entry,i)=>
      <i key={entry.p?.id || '_others'} style={{flex:entry.bytes, background:palette[i]}}/>)}</div>
    <div className="obs-keys">
      {parts.map(({p,label,bytes},i)=>{
        const content=<><span><i style={{background:palette[i]}}/>{label}</span><b>{size(bytes)}</b></>
        return p ?
          <button title={p.name+' · '+p.path} key={p.id} onClick={()=>select(p)}>{content}</button> :
          <div key={label}>{content}</div>
      })}
    </div>
  </section>
}

function Alerts({ data, filter }: { data:Snapshot; filter:(f:Filter)=>void }) {
  const counts = data.projects.reduce((counts, p) => {
    counts[p.level]++
    return counts
  }, { normal:0, warning:0, over:0, unknown:0 })
  const n=counts.warning+counts.over
  let used=0
  return <section className="card obs-alerts">
    <div className="obs-side"><h2><TriangleAlert size={17}/>预算预警</h2>
      <button className="link" onClick={()=>filter('alert')}>查看预警<ArrowRight size={14}/></button>
    </div>
    <div className="obs-alert-body">
      <button className="obs-ring" onClick={()=>filter('alert')} aria-label={'筛选预警项目，共 '+n+' 个'}>
        <svg viewBox="0 0 126 126" aria-hidden="true">
          <circle cx="63" cy="63" r="54" stroke="#e3ebec" strokeWidth="12" fill="none"/>
          {(['over','warning','normal','unknown'] as const).map(level=>{
            const part=counts[level]/(data.projects.length || 1)*100
            const prev=used
            used+=part
            return part>0 && <circle key={level} cx="63" cy="63" r="54" stroke={'var(--obs-'+level+')'}
              strokeWidth="12" pathLength={100} strokeDasharray={part+' '+(100-part)} strokeDashoffset={-prev}
              fill="none" transform="rotate(-90 63 63)"/>
          })}
        </svg>
        <span><strong>{n}</strong>预警项目</span>
      </button>
      <div className="obs-counts">
        {([['over','达到预算','≥100%'],['warning','接近预算','≥80%'],['normal','正常',''],['unknown','待核实','']] as const)
          .map(([level,name,hint])=><button key={level} onClick={()=>filter(level)}>
            <i style={{background:'var(--obs-'+level+')'}}/>{name}<small>{hint}</small><b>{counts[level]}</b><ChevronRight size={13}/>
          </button>)}
      </div>
    </div>
  </section>
}

function Dashboard({ data, error, refresh, scanning, assign, disconnect, busy, controls, detail }: {
  controls: React.ReactNode; detail:(id:string,n:number)=>Promise<Watched>
  data:Snapshot; error:string; refresh:()=>void; scanning:boolean; busy:boolean;
  assign:(id:string,bytes:number|null)=>Promise<void>; disconnect:()=>void
}) {
  const [tab,changeTab]=useState<Tab>('projects')
  const [filter,changeFilter]=useState<Filter>('all')
  const [reset,resetList]=useState(0)
  const [showScope,setScope]=useState(false)
  const [id,select]=useState<string>()
  const [notice,setNotice]=useState('')
  const list=useRef<HTMLDivElement>(null)
  useEffect(()=>{
    if(!notice) return
    const timer=setTimeout(()=>setNotice(''),3500)
    return ()=>clearTimeout(timer)
  },[notice])
  const summary=data.projects.find(p=>p.id===id)
  const [drill,setDrill]=useState<{id:string,data:Snapshot,project?:Watched,error?:string}>()
  const needDetail=!!summary && !!data.compact && data.saved!==false && data.latest_id!=null
  useEffect(()=>{
    if(!needDetail || !id || data.latest_id==null) return
    let current=true
    detail(id,data.latest_id)
      .then(project=>{
        if(current) setDrill({id,data,project:visibleSnapshot({...data,projects:[project]}).projects[0]})
      })
      .catch(e=>{if(current) setDrill({id,data,error:describe(e)})})
    return ()=>{current=false}
  },[needDetail,id,data,detail])
  const item=drill && drill.id===id && drill.data===data?drill:undefined
  const selected=needDetail?item?.project:summary
  const filterTo=(f:Filter, panel:Tab='projects')=>{
    changeTab(panel)
    changeFilter(f)
    resetList(n=>n+1)
    if(window.innerWidth<850) list.current?.scrollIntoView({block:'start'})
  }
  const alerts=data.projects.filter(p=>filterBy(p,'unknown')).length
  const multiple=data.sample_count>1
  const last=data.saved===false || data.last_success===undefined?data.last_scan:data.last_success
  const verified=data.projects.filter(p=>p.complete).length
  const known=(kind:'shared'|'unassigned',bytes:number)=>{
    const entries=data.other.filter(r=>r.kind===kind)
    return entries.some(r=>!r.complete) ?
      entries.some(r=>r.bytes!=null)?'已知 '+size(bytes):'待核实' : size(bytes)
  }
  return <div className="obs">
    <div className="obs-top">
      <div className="obs-limit obs-side">
        <div className="row"><Brand/><span className="obs-separator"/><span title="预算仅预警，不限制写入" className="obs-title">只读监控</span></div>
        <div className="row">
          <button className="obs-text-button" onClick={()=>setScope(true)}><CircleHelp size={16}/>监控范围</button>
          <button className="icon ghost" aria-label="断开连接" title="断开连接" onClick={disconnect}><LogOut size={17}/></button>
        </div>
      </div>
    </div>
    <main className="obs-limit obs-content">
      <header>
        <h1>项目空间监控</h1>
        <div className="row obs-refresh" data-sample-count={data.sample_count} data-batch-id={data.batch_id??undefined}>
          <span aria-live="polite">{last ?
            <>{data.saved===false?'上次保存 ':'上次刷新 '}<time dateTime={last}>{when(last)}</time></> : data.saved===false?'尚无已保存记录':data.last_scan?'暂无成功记录':'尚未刷新'}
            {verified<data.projects.length && <small>已核实 {verified}/{data.projects.length}</small>}
          </span>
          <button className="primary" disabled={busy} aria-busy={scanning} onClick={refresh}>
            <RefreshCw className={scanning?'spin':''} size={15}/>{scanning?'刷新中…':'刷新'}
          </button>
        </div>
      </header>
      <MonitorStatus data={data}/>
      {controls}
      {error && <ErrorNotice message={(data.last_scan?'页面保留上次读数。':'')+error}/>}
      {data.last_error && <ErrorNotice message={'上次扫描异常。'+data.last_error}/>}
      {notice && <div role="status" className="toast"><Check size={16}/>{notice}</div>}
      {!data.last_scan && data.projects.length===0 ? <section className="card">
        <Empty title={scanning?'正在核对磁盘占用':'暂无空间记录'}>
          {scanning?'本次刷新可能需要几分钟。':'点击「刷新」首次统计项目和关联目录的占用。'}
        </Empty>
      </section> : <>
        <div className="obs-summary">
          <Distribution data={data} select={p=>select(p.id)}/>
          <Alerts data={data} filter={filterTo}/>
        </div>
        <section className="card obs-bar" aria-label="其他空间与扫描状态">
          <button onClick={()=>filterTo('all','shared')}><Database size={17}/><span>共享目录</span><strong>{known('shared',data.shared_bytes)}</strong><ChevronRight size={14}/></button>
          <button onClick={()=>filterTo('all','unassigned')}><FolderKanban size={17}/><span>待归属</span><strong>{known('unassigned',data.unassigned_bytes)}</strong><ChevronRight size={14}/></button>
          <button onClick={()=>setScope(true)}><HardDrive size={17}/><span>磁盘空闲</span><strong className={data.disk.free_bytes<=data.disk.floor_bytes?'obs-warn':''}>{size(data.disk.free_bytes)}</strong><ChevronRight size={14}/></button>
          <button onClick={()=>setScope(true)}><Radio size={17}/><span>扫描记录</span><strong>{number(data.sample_count)} 次</strong><ChevronRight size={14}/></button>
        </section>
        {(alerts>0 || data.warnings.length>0 || data.disk.free_bytes<=data.disk.floor_bytes) && <div className="obs-summary-note">
          <TriangleAlert size={15}/><span>{[
            data.disk.free_bytes<=data.disk.floor_bytes && '磁盘空闲已触及 '+size(data.disk.floor_bytes)+' 保护底线',
            alerts>0 && alerts+' 个项目用量待核实',
            data.warnings.length>0 && data.warnings.length+' 条扫描提示',
          ].filter(Boolean).join(' · ')}</span>
          <button className="link" onClick={()=>setScope(true)}>查看详情 <ChevronRight size={14}/></button>
        </div>}
        <div ref={list}>
          <MonitorList key={reset} data={data} tab={tab} switchTab={t=>filterTo('all',t)}
            filter={filter} filterBy={changeFilter} select={p=>select(p.id)}/>
        </div>
        <div className="obs-footer">
          <span>{multiple?'变化按连续完整样本计算，间断处不推算。':'首次扫描仅记录基线，下一次完整采样后可查看用量变化。'}占用按目录分配量统计，APFS 共享块可能重复显示。</span>
          <span>只读监控 · 预算仅预警</span>
        </div>
      </>}
    </main>
    {showScope && <Scope data={data} close={()=>setScope(false)} filter={()=>{setScope(false);filterTo('unknown')}}/>}
    {id && !selected && <div className="toast">{needDetail ? item?.error || "正在读取项目详情…" : "本次未发现此项目。"}<button onClick={()=>select(undefined)}>关闭</button></div>}
    {selected && <ProjectInspector key={selected.id} project={selected} data={data} scanning={scanning} close={()=>select(undefined)} select={select}
      assign={async bytes=>{await assign(selected.id,bytes);setNotice('已更新项目预警预算')}}/>}
  </div>
}

export function PassiveMonitor({ initial, Login }: {initial:string; Login: ComponentType<LoginProps>}) {
  const [data,display]=useState<Snapshot>()
  const [loading,setLoading]=useState(false)
  const [error,report]=useState('')
  const [pending,setPending]=useState<'monitor/scan'|'monitor/budget'|null>(null)
  const [damaged,setDamaged]=useState(false)
  const [batch,setBatch]=useState('')
  const [cancelling,setCancelling]=useState(false)
  const active=useRef('')
  const currentRequest=useRef('')
  const sequence=useRef(0)

  const disconnect=useCallback(()=>{
    sequence.current++
    active.current=''
    currentRequest.current=''
    setDamaged(false);setBatch('');setCancelling(false)
    display(undefined)
    setPending(null);setLoading(false);report('')
  },[])
  const readSnapshot=useCallback(async(token:string,tag=++sequence.current)=>{
    if(!token) return
    setLoading(true)
    try {
      const next=await request<Snapshot>(token,'monitor')
      if(tag!==sequence.current) return
      if(!next.disk || !Array.isArray(next.projects) || !Array.isArray(next.other) || !next.progress) {
        throw new ApiError(200,'FORMAT','监控响应不完整。')
      }
      active.current=token
      setDamaged(false)
      display(visibleSnapshot(next))
      report('')
    } catch(e) {
      if(tag!==sequence.current) return
      if(e instanceof ApiError && (e.status===401 || e.status===403)) disconnect()
      if(e instanceof ApiError && e.code==='recovery_required') {
        active.current=token
        setDamaged(true)
      }
      report(describe(e))
    } finally {
      if(tag===sequence.current) setLoading(false)
    }
  },[disconnect])
  useEffect(()=>{
    document.title='项目空间监控 · HBData'
    if(initial) void readSnapshot(initial)
    const leave=()=>{active.current='';sequence.current++}
    const resume=(e:PageTransitionEvent)=>{if(e.persisted) disconnect()}
    window.addEventListener('pagehide',leave)
    window.addEventListener('pageshow',resume)
    return ()=>{
      window.removeEventListener('pagehide',leave)
      window.removeEventListener('pageshow',resume)
    }
  },[initial,readSnapshot,disconnect])

  const detail=useCallback(async(id:string,n:number)=>{
    const params=new URLSearchParams({project_id:id,latest_id:String(n)})
    const reply=await request<Watched>(active.current,'monitor/detail?'+params)
    if(reply.id!==id || reply.latest_id!==n) throw new ApiError(409,'STALE','记录已更新，请重读后查看。')
    return reply
  },[])

  async function recover(){
    if(!active.current || loading || pending || !damaged) return
    if(!window.confirm('确认修复本机监控记录？将保留原件，并在副本上核验最后一次提交。')) return
    const session=sequence.current
    setLoading(true)
    try {
      await request(active.current,'monitor/recover',{confirm:true})
      if(session===sequence.current) await readSnapshot(active.current,session)
    } catch(e) {
      if(session===sequence.current)report(describe(e))
    } finally { if(session===sequence.current)setLoading(false) }
  }
  async function cancel(){
    if(!active.current || !batch || cancelling) return
    const session=sequence.current
    setCancelling(true)
    try {
      await request(active.current,'monitor/cancel?request_id='+batch,{})
    } catch(e) {
      if(session===sequence.current && currentRequest.current===batch) {
        setCancelling(false)
        report(describe(e))
      }
    }
  }
  async function mutate(op:'monitor/scan'|'monitor/budget',body:object) {
    const token=active.current
    const session=sequence.current
    if(!token || pending || loading || damaged || data?.scanning)
      throw new ApiError(409,'BUSY','请先核对主机状态。')
    if(op==='monitor/budget' && data?.saved===false)
      throw new ApiError(409,'UNSAVED','本次未保存，请重读记录后调整预算。')
    setPending(op)
    report('')
    try {
      if(op==='monitor/scan' && data && (data.batch_id || data.latest_id!=null)) {
        const id=crypto.randomUUID()
        const params=new URLSearchParams({snapshot:'true',request_id:id})
        if(data.latest_id!=null)params.set('base_id',String(data.latest_id))
        currentRequest.current=id
        setBatch(id)
        setCancelling(false)
        let next:Snapshot|undefined
        try {
          const response=await request<{snapshot?:Snapshot}>(token,op+'?'+params,body)
          next=response.snapshot
        } catch(e) {
          if(sequence.current!==session || !(e instanceof ApiError) || e.code!=='NETWORK')throw e
          // Check the last commit after a lost response without starting another scan.
          next=await request<Snapshot>(token,'monitor')
          if(next.batch_id!==id)throw e
        }
        if(sequence.current!==session)return
        if(next?.batch_id!==id || !next.disk || !Array.isArray(next.projects) || !Array.isArray(next.other) || !next.progress)
          throw new ApiError(200,'FORMAT','未收到本次刷新结果，请重新打开页面核对。')
        display(visibleSnapshot(next))
      } else {
        await request(token,op,body)
        if(sequence.current===session)await readSnapshot(token,session)
      }
    } catch(e) {
      if(sequence.current!==session) return
      if(e instanceof ApiError && (e.status===401 || e.status===403)){disconnect();report(describe(e))}
      else {
        if(e instanceof ApiError && e.code==='recovery_required')setDamaged(true)
        throw e
      }
    } finally {
      if(sequence.current===session) {
        currentRequest.current=''
        setPending(null)
        setBatch('')
        setCancelling(false)
      }
    }
  }
  const read=()=>void readSnapshot(active.current)
  const repair=damaged && <button disabled={loading || !!pending} className="primary" onClick={recover}>修复监控记录</button>
  if(!data && damaged) return <main className="obs obs-limit obs-content">
    <h1>监控记录需要核验</h1>
    <p>请保留数据库和配套日志。修复不会扫描工程目录。</p>
    <ErrorNotice message={error}/>
    <div className="obs-progress">
      <button className="secondary" disabled={loading} onClick={read}>重试读取</button>
      {repair}
      <button onClick={disconnect}>断开连接</button>
    </div>
  </main>
  if(!data) return <Login connect={readSnapshot} message={error} loading={loading} monitor/>
  const canCancel=batch && data.latest_id!=null
  const controls=(canCancel || data.scanning || data.compact || error || damaged || data.saved===false) && (
    <div className="obs-progress" role="status">
      {canCancel && (cancelling?'已请求取消，正在等待扫描退出。':
        <button className="secondary" onClick={cancel}>取消本次刷新</button>)}
      {data.scanning && !canCancel && '主机正在刷新，可稍后重读状态。'}
      {!pending && <button className="secondary" disabled={loading} onClick={read}>重读记录</button>}
      {repair}
    </div>
  )
  return <Dashboard data={data} scanning={pending==='monitor/scan'||data.scanning} error={error}
    busy={!!pending || loading || damaged || data.scanning} disconnect={disconnect} controls={controls} detail={detail}
    refresh={()=>void mutate('monitor/scan',{}).catch(e=>report(describe(e)))}
    assign={(project_id,limit_bytes)=>mutate('monitor/budget',{project_id,limit_bytes})}/>
}
