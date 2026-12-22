import { ArrowUpRight, Database, FolderKanban, HardDrive, Layers3, ListChecks, RadioTower, Workflow } from 'lucide-react'
import { fraction, number, operation, percent, size, when } from './format'
import { BudgetMeter, Empty, More } from './components'
import type { Audit, Budget, Disk, View, Screen } from './model'
import { ProjectsTable } from './Records'

function Capacity({ disk }: { disk: Disk }) {
  const { total_bytes: total, free_bytes: free, reserved_bytes: reserved, floor_bytes: floor, available_bytes: available } = disk
  const parts = [
    ['可新分配', available, '#73e8ba'],
    ['待写入预留', reserved, '#ffcc85'],
    ['保护底线', floor, '#a2bcf9'],
    ['卷上已用', Math.max(0, total-free), '#568681'],
  ] as const
  // Render the physical volume as a whole. Clip reservations to remaining free space.
  const stops = [available, Math.min(free, available + reserved), free]
  const center = size(available).split(' ')
  return <section className="disk card" aria-label="本机磁盘容量">
    <div className="card-title"><h2><HardDrive size={19}/>本机磁盘</h2>
      <span>总容量 {size(total)}</span>
    </div>
    <div className="capacity-body">
      <div className="radial">
        <svg aria-hidden="true" viewBox="0 0 196 196">
          <circle cx="98" cy="98" r="71" stroke="#b5ffda" fill="none" strokeOpacity=".13"/>
          {Array.from({length:100},(_,i)=>{
            const color = stops.findIndex(n=>(i+0.5) * total / 100 <= n)
            return <line key={i} x1="98" x2="98" y1="6" y2="21" strokeWidth="3.1" strokeLinecap="round"
              stroke={parts[color === -1 ? 3 : color][2]} transform={'rotate('+i*3.6+' 98 98)'}/>
          })}
        </svg>
        <div className="radial-label">可新分配<strong>{center[0]}</strong>{center[1]}</div>
      </div>
      <div className="legend">{parts.map(([label,n,color])=>
        <div key={label}><span><svg width="9" height="9" aria-hidden="true"><circle cx="4.5" cy="4.5" r="4.5" fill={color}/></svg>{label}</span><b>{size(n)}</b></div>)}
      </div>
    </div>
    <div className="disk-foot"><span>卷空闲 {size(free)}</span>
      <span>{available > 0 ? '已扣除预留与保护底线' : '暂无可分配空间'}</span>
    </div>
  </section>
}

function PublicBudget({ budget, admin, configure }: { budget:Budget, admin:boolean, configure:()=>void }) {
  const { used_bytes:used, reserved_bytes:held, limit_bytes:limit } = budget
  const ratio = fraction(used+held,limit)
  return <section className="card public-budget">
    <div className="card-title"><h2><Database size={18}/>公共库预算</h2>
      {admin && <button className="link" onClick={configure}>调整额度</button>}
    </div>
    <div className="public-used"><span>已用与预留</span><div>
      <strong>{size(used+held)}</strong><span> / {size(limit)}</span></div>
      <BudgetMeter budget={budget} summary/>
    </div>
    <div className="public-details"><span><i className="dot"/>已用 {size(used)}</span><span><i className="dot reserved"/>预留 {size(held)}</span></div>
    <div className="public-foot"><span>预算使用率</span><strong className={ratio>=0.8?'alert-text':''}>{percent(ratio)}</strong></div>
  </section>
}

function Events({ rows, open }: { rows:Audit[], open:View['open'] }) {
  return rows.length ? <div className="events">{rows.map((item,i)=>
    <button key={i} onClick={()=>open({kind:'audit', audit:item})}>
      <span className="timeline"/><span><b>{operation(item.operation)}</b>
        <small>{item.project_id || '全局'} · {item.operation}</small></span>
      <time title={when(item.time)}>{when(item.time).slice(5,16)}</time>
    </button>)}</div> : <Empty title="暂无审计记录">项目登记和策略变更等操作会记录在这里。</Empty>
}

export function Home({ data, open, go }:View) {
  const metrics: [Screen, typeof Database, string, number][] = [
    ['projects',FolderKanban,'已登记项目',data.projects.length],
    ['assets',Layers3,'资产版本',data.assets.length],
    ['runs',Workflow,'任务记录',data.runs.length],
    ['handoffs',RadioTower,'远程交接',data.handoffs.length],
  ]
  const busiest = [...data.projects].sort((a,b)=> fraction(b.used_bytes+b.reserved_bytes,b.limit_bytes) -
    fraction(a.used_bytes+a.reserved_bytes,a.limit_bytes)).slice(0,5)
  return <div className="overview">
    <div className="overview-columns">
      <Capacity disk={data.disk}/>
      <PublicBudget budget={data.public} admin={data.role==='admin'} configure={()=>go('policy')}/>
    </div>
    <section className="card metrics" aria-label="工作区统计">{metrics.map(([screen,Icon,label,total])=>
      <button key={screen} onClick={()=>go(screen)}>
        <span className={'stat-icon '+screen}><Icon size={21}/></span>
        <span>{label}<strong>{number(total)}</strong></span><ArrowUpRight size={15}/>
      </button>)}
    </section>
    <div className="overview-columns">
      <section className="card">
        <div className="card-title"><h2><FolderKanban size={18}/>项目预算</h2>
          <More onClick={()=>go('projects')}>全部项目</More>
        </div>
        {busiest.length ? <ProjectsTable projects={busiest} open={open} compact/> :
          <Empty title="尚未登记项目">登记后可为每个项目单独设定额度，查看用量和预留。</Empty>}
      </section>
      <section className="card">
        <div className="card-title"><h2><ListChecks size={19}/>近期操作</h2>
          <More onClick={()=>go('audit')}>审计记录</More>
        </div>
        <Events rows={data.audit.slice(0,5)} open={open}/>
      </section>
    </div>
  </div>
}
