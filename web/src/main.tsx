import { createRoot } from 'react-dom/client'
import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import { ArrowRight, ArrowRightLeft, Boxes, Check, ClipboardList, FolderKanban, KeyRound, LayoutDashboard,
  ListChecks, LogOut, Menu, Monitor, Plus, RefreshCw, Settings2, Workflow, X } from 'lucide-react'
import { ApiError, describe, request, takeToken } from './api'
import { Brand, ErrorNotice } from './components'
import { Details } from './Details'
import { Maintenance, PolicyPage } from './Governance'
import { Home } from './Overview'
import { Records } from './Records'
import { when } from './format'
import type { Overlay, Overview, Screen } from './model'
import './style.css'
import { PassiveMonitor } from './Monitor'

const navigation = {
  home:[LayoutDashboard,'存储总览','本机磁盘与项目预算'],
  projects:[FolderKanban,'项目预算','查看各项目占用与尚未写入的预留。点击项目名可查看规则。'],
  assets:[Boxes,'资产版本','按版本追溯归属、逻辑大小与保护状态。点击资产名查看详情。'],
  runs:[Workflow,'任务记录','查看每次任务的风险等级、运行状态与空间预留。'],
  handoffs:[ArrowRightLeft,'远程交接','检查执行端、尝试 ID 和回传状态。远端调度仍由原控制器负责。'],
  maintenance:[ListChecks,'隔离与恢复','按项目复核资产。隔离可撤销，隔离期间仍计入预算。'],
  policy:[Settings2,'策略配置','检查全局规则和各项目的生效配置。变更需先预览再确认。'],
  audit:[ClipboardList,'审计记录','查看最近 300 条操作，点击操作名核对项目、时间与说明。'],
} as const
const groups: [string,Screen[]][] = [
  ['工作区',['home','projects','assets','runs','handoffs']],
  ['数据治理',['maintenance','policy','audit']],
]
let startup = takeToken()

function Illustration() {
  return <svg className="illustration" width="310" height="240" viewBox="0 0 310 240" aria-hidden="true">
    <defs>
      <linearGradient id="edge" x1="0" x2="1" y1="0" y2="0">
        <stop offset="0%" stopColor="#35aa92"/><stop offset="50%" stopColor="#6bdbba"/>
        <stop offset="50%" stopColor="#1a867a"/><stop offset="100%" stopColor="#005854"/>
      </linearGradient>
      <linearGradient id="lid" x1="0" x2="1" y1="0" y2="1">
        <stop offset="0%" stopColor="#c8fce7"/><stop offset="100%" stopColor="#6fddbb"/>
      </linearGradient>
    </defs>
    <g transform="translate(155 30)">
      <path d="M-140 86L0 14L140 86L140 138L0 210L-140 138Z" stroke="#a4eed6" strokeDasharray="4 6" opacity=".4" fill="none"/>
      {[2,1,0].map(i=><g key={i} transform={'translate(0 '+i*34+')'}>
        <path d="M-96 48L0 0L96 48V69L0 117L-96 69Z" fill="url(#edge)" stroke="#c7f4ed" strokeWidth=".65"/>
        <path d="M-96 48L0 0L96 48L0 96Z" fill="url(#lid)" stroke="#e0fff8" strokeWidth=".85"/>
        <path d="M-77 67L-39 86" stroke="#12695d" opacity=".75" strokeWidth="3.8" strokeLinecap="round"/>
        <circle cx="70" cy="72" r="2.5" fill="#c0ffd8"/><circle cx="79" cy="67" r="2.5" fill="#c0ffd8"/>
      </g>)}
      <path d="M-34 48L0 31L34 48L0 65Z" stroke="#007e70" strokeWidth="2" fill="none"/>
      <path d="M-21 48L0 38L21 48L0 58Z" fill="#007e70"/>
    </g>
  </svg>
}

function Login({ connect, message, loading, monitor }:{ connect:(t:string)=>void, message:string, loading:boolean, monitor?:boolean }) {
  function submit(e:FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const token = String(new FormData(e.currentTarget).get('token')).trim()
    if (token) connect(token)
  }
  return <main className="login">
    <div className="login-panel">
      <section className="login-art"><Brand/><Illustration/><span><Monitor size={16}/>{location.host}</span></section>
      <form onSubmit={submit}>
        <span className="login-symbol"><KeyRound size={24}/></span>
        <h1>{monitor?'连接空间监控':'连接本地工作区'}</h1>
        <p>{monitor?'重新打开监控启动器即可连接。也可以使用本机监控令牌。':'使用本机服务签发的管理员令牌或项目令牌访问 HBData。'}</p>
        <label>访问令牌<input name="token" required autoComplete="off" spellCheck={false} type="password" placeholder="粘贴访问令牌"/></label>
        {message && <ErrorNotice message={message}/>}
        <button disabled={loading} className="primary">{loading?'正在连接…':'连接工作区'} <ArrowRight size={17}/></button>
        <small>管理台仅在本页内存中使用令牌。刷新或关闭标签页后需重新连接。</small>
      </form>
    </div>
  </main>
}

function App() {
  const access = useRef('')
  const generation = useRef(0)
  const [data,setData] = useState<Overview>()
  const [time,setTime] = useState(0)
  const [loading,setLoading] = useState(false)
  const [error,setError] = useState('')
  const [success,notify] = useState('')
  const [menu,setMenu] = useState(false)
  const [screen,setScreen] = useState<Screen>('home')
  const [selected,select] = useState('')
  const [overlay,open] = useState<Overlay>()
  function go(page:Screen, id='') {
    notify(''); setMenu(false); setScreen(page); select(id); open(undefined)
    window.scrollTo(0,0)
  }
  function disconnect() {
    ++generation.current
    access.current=''
    setData(undefined); setLoading(false); setError(''); notify(''); go('home')
  }
  async function refresh(token=access.current) {
    const id = ++generation.current
    setLoading(true)
    try {
      const next = await request<Overview>(token,'overview')
      if (id !== generation.current) return
      if (!next.disk || !next.projects || !next.policy) throw new ApiError(200,'FORMAT','工作区响应不完整。')
      access.current=token
      setData(next); setTime(Date.now()); setError('')
    } catch (err) {
      if (id !== generation.current) return
      if (err instanceof ApiError && err.status===401) disconnect()
      setError(describe(err))
    } finally { if (id===generation.current) setLoading(false) }
  }
  const command = useCallback(<T,>(op:string, body:object)=>request<T>(access.current,op,body),[])
  useEffect(()=>{
    if (startup) {
      const token = startup
      startup = ''
      void refresh(token)
    }
    const leave = ()=>{access.current=''}
    const onShow = (event:PageTransitionEvent)=>{if (event.persisted) disconnect()}
    window.addEventListener('pagehide',leave)
    window.addEventListener('pageshow',onShow)
    return ()=>{
      window.removeEventListener('pagehide',leave)
      window.removeEventListener('pageshow',onShow)
    }
  },[])
  useEffect(()=>{
    if (!success) return
    const timer = setTimeout(()=>notify(''),4000)
    return ()=>clearTimeout(timer)
  },[success])
  useEffect(()=>{
    document.title = (data ? navigation[screen][1] : '本地数据管理')+' · HBData'
    const escape = (e:KeyboardEvent)=>{if (e.key==='Escape') setMenu(false)}
    window.addEventListener('keydown',escape)
    return ()=>window.removeEventListener('keydown',escape)
  },[screen,data])

  if (!data) return <Login connect={refresh} message={error} loading={loading}/>
  const view = {data,go,open}
  const admin = data.role==='admin'
  return <div className={'shell'+(menu?' expanded':'')}>
    <div className="mobile-top">
      <button aria-label="展开导航" aria-expanded={menu} className="icon ghost" onClick={()=>setMenu(true)}><Menu size={20}/></button>
      <Brand/>
    </div>
    {menu && <button className="scrim" aria-label="收起导航" onClick={()=>setMenu(false)}/>}
    <aside>
      <div className="sidebar-brand"><Brand/>
        <button className="icon ghost close-nav" aria-label="关闭导航" onClick={()=>setMenu(false)}><X size={18}/></button>
      </div>
      <nav aria-label="工作区导航">
        {groups.map(([label,items])=><div key={label}>
          <p>{label}</p>
          {items.map(key=>{
            const [Icon,title] = navigation[key]
            return <button key={key} aria-current={screen===key?'page':undefined} onClick={()=>go(key)}>
              <Icon size={18}/>{title}
              {key==='projects' && <span className="counter">{data.projects.length}</span>}
            </button>
          })}
        </div>)}
      </nav>
      <div className="session">
        <span className={'presence'+(error?' offline':'')}>{error?'数据待刷新':'本机服务已连接'}</span>
        <div><span className="avatar"><Monitor size={18}/></span>
          <span>{admin?'本机管理员':'项目访问'}<small>{location.host}</small></span>
          <button className="icon ghost" onClick={disconnect} title="断开连接" aria-label="断开连接"><LogOut size={17}/></button>
        </div>
      </div>
    </aside>
    <main className="workspace">
      <header>
        <div><h1>{navigation[screen][1]}</h1>
          <p>{screen==='home'?'最近更新于 '+when(time,true):navigation[screen][2]}</p></div>
        <div className="row">
          <button className="icon" disabled={loading} onClick={()=>void refresh()} aria-label="刷新" title="刷新">
            <RefreshCw className={loading?'spin':''} size={16}/></button>
          {admin && (screen==='home'||screen==='projects') &&
            <button className="primary" onClick={()=>open({kind:'register'})}><Plus size={17}/>登记项目</button>}
        </div>
      </header>
      {error && <ErrorNotice message={'当前显示上次读取的结果。'+error}/>}
      {success && <div role="status" className="toast"><Check size={16}/>{success}</div>}
      {data.disk.available_bytes<=0 && screen==='home' && <div className="notice warning">全机没有可新分配的空间。请核对保护底线、当前预留和卷空闲量。</div>}
      {screen==='home' ? <Home {...view}/> :
        screen==='maintenance' ? <Maintenance {...view} command={command}/> :
        screen==='policy' ? <PolicyPage {...view}/> :
        <Records {...view} key={screen+selected} screen={screen} selected={selected}/>}
    </main>
    {overlay && <Details {...view} key={overlay.kind} item={overlay} command={command} close={()=>open(undefined)}
      finish={s=>{open(undefined);notify(s);void refresh()}}/>}
  </div>
}

const monitor = location.pathname === '/monitor' || location.pathname === '/monitor/'
createRoot(document.getElementById('root')!).render(monitor ? <PassiveMonitor initial={startup} Login={Login}/> : <App/>)
if (monitor) startup = ''
