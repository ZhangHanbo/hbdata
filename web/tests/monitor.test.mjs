// Offline browser contract test with generated metadata. Never enumerate a user's projects.
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdir,mkdtemp } from 'node:fs/promises'
import { resolve } from 'node:path'
import { chromium } from 'playwright'

const GiB=1024**3
const at=i=>new Date(Date.now()-(40-i)*3600000).toISOString()
function supplied(){
  const projects=Array.from({length:61},(_,i)=>{
    const name=['research-fixture','robot-demo','daily-demo','simulation-sandbox','offline-example','tiny-cache'][i] ||
        ('A-Long-Name-Developer-Research-Repository-Alpha-Unit-'+i)
    const bytes=i===4?null:(i===0?125:i===1?72:i===2?22:i===3?10:7/i)*GiB
    const path=i===0?'/Users/sample/projects/'+name:'/Users/sample/research/sub/'+name
    const history=Array.from({length:40},(_,j)=>({
      at:at(j),bytes:i===4||j===10?null:bytes*(.85+.07*(j/40)+Math.cos(j*.8)*.03)
    }))
    return {
      id:'project-'+i,name,path,parent_id:i===0?null:'project-0',kind:i===3?'worktree':'repo',
      basis:'工程含源码仓库标记',used_bytes:bytes,code_bytes:bytes,external_bytes:i===0?75*GiB:0,
      baseline_bytes:bytes,limit_bytes:(i===0?110:i===1?80:120)*GiB,
      budget_source:'default',level:['over','warning','normal','normal','unknown'][i]||'normal',
      complete:i!==4,last_seen:at(40),delta_bytes:i===4?null:5*1024**2,delta_day_bytes:i===4?null:102403995,
      forecast_days:i===0||i===4?null:161,history,
      roots:[
        {path,label:'示例工程',kind:'project',bytes,basis:'工程仓库',owners:['project-'+i],complete:true,files:219,issue:null},
        {path:'/Volumes/External/associated/files-'+i,label:'示例关联',kind:i===4?'offline':'external',bytes:i===4?null:350000,basis:'同名缓存',owners:['project-'+i],complete:i!==4,files:9,issue:i===4?'无法读取外部目录':null}
      ]
    }
  })
  return {
    scanning:false,progress:{done:10,total:20,label:'正在核对关联目录'},last_error:null,interval_seconds:0,last_scan:at(40),started_at:at(38),duration_seconds:32,sample_count:41,
    disk:{free_bytes:220*GiB,total_bytes:926*GiB,floor_bytes:100*GiB}, projects,other:[
      {path:'/Users/sample/.cache/common',label:'公共缓存',kind:'shared',bytes:2*GiB,basis:'多项目使用',owners:['project-0','project-1'],complete:true,files:300,issue:null},
      {path:'/Users/sample/cache-test',label:'疑似缓存',kind:'unassigned',bytes:15*GiB,basis:'未匹配同名仓库',owners:[],complete:true,files:548,issue:null}
    ],warnings:['测试 · 外部目录无法读取'],scopes:['~/projects','~/research'],excluded:['排除云端占位文件'],volume_history:[],shared_bytes:2*GiB,unassigned_bytes:15*GiB,
    watching:false,last_full_scan:at(40),sample_type:'full'
  }
}

test('monitor supports sparse histories, warning drill-down, budget preview and mobile', {timeout:30000}, async t=>{
  const root=resolve('monitor-dist')
  await mkdir('.lab',{recursive:true})
  const work=await mkdtemp(resolve('.lab/monitor-ui-'))
  const browser=await chromium.launch({executablePath:process.env.HBDATA_TEST_CHROMIUM})
  t.after(()=>browser.close())
  const page=await browser.newPage({viewport:{width:1392,height:885}})
  page.setDefaultTimeout(4500)
  await page.clock.install()
  await page.addInitScript(()=>{
    const timeout = AbortSignal.timeout.bind(AbortSignal)
    window.timeouts = []
    AbortSignal.timeout = delay=>{
      window.timeouts.push(delay)
      return timeout(delay)
    }
  })
  const errors=[]
  page.on('pageerror',e=>errors.push(e.message))
  const view=supplied(),actions=[]
  view.batch_id='legacy-41'
  Object.assign(view.projects[4],{used_bytes:41*GiB,last_valid_bytes:17*GiB,verified_at:at(20),
    last_valid_level:'over',pending_reason:'权限不足',level:'over'})
  let calls=0,fail=false,complete
  const ready=new Promise(resolve=>{complete=resolve})
  const base='http://127.0.0.1:51719'
  await page.route('**/*',async route=>{
    const request=route.request()
    const url=new URL(request.url())
    if(url.origin!==base || url.href.includes('offline-token')) {
      errors.push('Unexpected request or credential in URL')
      return route.abort()
    }
    if(url.pathname.startsWith('/api/v1/monitor')){
      assert.equal(request.headers().authorization,'Bearer offline-token')
      if(request.method()==='POST'){
        assert.equal(request.headers()['x-hbdata-request'],'1')
        const params=request.postDataJSON()
        actions.push({path:url.pathname,params})
        if(url.pathname.endsWith('/scan')){
          assert.equal(url.searchParams.get('snapshot'),'true')
          assert.match(url.searchParams.get('request_id'),/^[a-f0-9-]{36}$/)
          if(fail) return route.fulfill({status:503,json:{error:{message:'模拟刷新失败'}}})
          await ready
          view.last_scan=at(41)
          view.sample_count++
          view.projects[0].history.length=1
          view.projects[0].delta_bytes=null
          view.batch_id=url.searchParams.get('request_id')
          return route.fulfill({json:{scanning:false,snapshot:view}})
        }
        else if(url.pathname.endsWith('/budget')){
          const p=view.projects.find(p=>p.id===params.project_id)
          p.limit_bytes=params.limit_bytes
          p.budget_source='custom'
          p.level='normal'
        }
        return route.fulfill({json:{ok:true}})
      }
      calls++
      return route.fulfill({json:view})
    }
    const path=url.pathname==='/monitor'?'/index.html':url.pathname
    assert.ok(path==='/index.html'||/^\/(assets\/[\w.-]+|mark.svg)$/.test(path))
    return route.fulfill({path:root+path})
  })
  const button=name=>page.getByRole('button',{name,exact:true})
  const click=async name=>button(name).click()
  const shot=async name=>{
    if(process.env.HBDATA_TEST_SCREENSHOTS)await page.screenshot({path:work+'/'+name+'.png'})
  }
  if(process.env.HBDATA_TEST_SCREENSHOTS)console.log('Test screenshots:',work)
  await page.goto(base+'/monitor#token=offline-token')
  await page.getByRole('heading',{name:'项目空间监控'}).waitFor()
  assert.equal(page.url(),base+'/monitor')
  assert.equal(await button('登记项目').count(),0)
  const stamp=page.locator('.obs-refresh time')
  const firstStamp=view.last_scan
  assert.equal(await stamp.getAttribute('datetime'),firstStamp)
  assert.equal(await button('重新扫描').count(),0)
  assert.equal(await button('刷新').count(),1)
  assert.equal(await page.getByText(/复核|监听/).count(),0)
  await page.clock.fastForward(120000)
  await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')))
  await page.waitForTimeout(80)
  assert.equal(calls,1)
  assert.equal(actions.length,0)
  await shot('desktop')
  await click('查看预警')
  assert.equal(await page.locator('.obs-item').count(),2)
  await click('research-fixture')
  await shot('project')
  const slider=page.getByRole('slider')
  await slider.focus()
  await page.keyboard.press('ArrowLeft')
  assert.equal(await slider.getAttribute('aria-valuenow'),'39')
  await click('调整预算')
  await page.getByLabel('监控预算（GiB）').fill('250')
  await click('预览变更')
  assert.equal(actions.length,0)
  await click('确认预算')
  await button('调整预算').waitFor()
  assert.deepEqual(actions,[{path:'/api/v1/monitor/budget',params:{project_id:'project-0',limit_bytes:250*GiB}}])
  await click('关闭')
  await click('监控范围')
  await click('查看待核实项目')
  await page.getByText('上次 17 GiB',{exact:true}).waitFor()
  await page.getByText('上次达到预算',{exact:true}).waitFor()
  await click('offline-example')
  await page.getByText(/权限不足/).waitFor()
  await page.getByText('无法读取外部目录',{exact:true}).waitFor()
  await click('关闭')
  await page.locator('.obs-tabs button').nth(1).click()
  await page.getByText('公共缓存',{exact:true}).waitFor()
  await page.locator('.obs-tabs button').nth(2).click()
  await page.getByText('疑似缓存',{exact:true}).waitFor()
  await page.locator('.obs-tabs button').nth(0).click()
  await page.getByLabel('筛选项目').selectOption('direct')
  assert.equal(await page.locator('.obs-item').count(),1)
  await page.getByLabel('筛选项目').selectOption('all')
  await page.getByLabel('搜索项目或路径').fill('robot-demo')
  assert.equal(await page.locator('.obs-item').count(),1)
  await page.getByLabel('搜索项目或路径').fill('')
  for (const width of [1152,980,810,769,390,330,320]){
    await page.setViewportSize({width,height:860})
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),width)
    if([980,390].includes(width))await shot('width-'+width)
  }
  await click('robot-demo')
  await shot('detail-mobile')
  assert.ok(await page.locator('dialog').evaluate(d=>d.scrollWidth<=d.clientWidth))
  await click('关闭')
  assert.equal(calls,2)
  assert.equal(await stamp.getAttribute('datetime'),firstStamp)
  fail=true
  await click('刷新')
  await page.getByRole('alert').getByText(/模拟刷新失败/).waitFor()
  assert.equal(await stamp.getAttribute('datetime'),firstStamp)
  assert.equal(calls,2)
  fail=false
  await click('刷新')
  await button('刷新中…').waitFor()
  assert.ok(await button('刷新中…').isDisabled())
  assert.equal(await stamp.getAttribute('datetime'),firstStamp)
  assert.ok(await button('research-fixture').isVisible())
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),320)
  await page.clock.fastForward(90000)
  assert.equal(calls,2)
  assert.deepEqual(actions.slice(1),Array(2).fill({path:'/api/v1/monitor/scan',params:{}}))
  assert.equal(await page.evaluate(()=>window.timeouts.at(-1)),600000)
  complete()
  await button('刷新').waitFor()
  assert.equal(calls,2)
  assert.notEqual(view.last_scan,firstStamp)
  assert.equal(await stamp.getAttribute('datetime'),view.last_scan)
  assert.equal(await page.getByRole('alert').count(),0)
  await click('research-fixture')
  await page.getByText(/已记录首次用量/).waitFor()
  await click('关闭')
  await click('断开连接')
  await page.getByRole('heading',{name:'连接空间监控'}).waitFor()
  assert.equal(calls,2)
  Object.assign(view,{projects:[],last_scan:null,sample_count:0})
  await page.goto(base+'/monitor#token=offline-token')
  await page.reload()
  await page.getByText('尚未刷新',{exact:true}).waitFor()
  assert.equal(calls,3)
  assert.equal(actions.length,3)
  assert.deepEqual(errors,[])
})

test('offline recovery, bounded history, compact details, cancellation and unsaved results', {timeout:30000}, async t=>{
  const root=resolve('monitor-dist')
  const browser=await chromium.launch({executablePath:process.env.HBDATA_TEST_CHROMIUM})
  t.after(()=>browser.close())
  const page=await browser.newPage({viewport:{width:350,height:830}})
  page.setDefaultTimeout(4500)
  const errors=[]
  page.on('pageerror',e=>errors.push(e.message))
  const base='http://127.0.0.1:51719'
  const view=supplied()
  const project=view.projects[0]
  Object.assign(view,{
    latest_id:120, sample_count:120, history_limit:100, evict_next:21, oldest_at:at(0),
    evict_through:at(5), compact:true, projects:[{...project,history:[],roots:[]}],
  })
  let damaged=true, reads=0, scans=0, details=0, repairs=0, release, current=''
  const waitForCancellation=new Promise(resolve=>{release=resolve})
  await page.route('**/*',async route=>{
    const req=route.request()
    const url=new URL(req.url())
    assert.equal(url.origin,base)
    if(!url.pathname.startsWith('/api/v1/monitor')){
      const path=url.pathname==='/monitor'?'/index.html':url.pathname
      assert.ok(path==='/index.html'||/^\/(assets\/[\w.-]+|mark.svg)$/.test(path))
      return route.fulfill({path:root+path})
    }
    assert.equal(req.headers().authorization,'Bearer offline-token')
    if(req.method()==='GET') {
      if(url.pathname.endsWith('/detail')) {
        details++
        assert.equal(url.searchParams.get('latest_id'),'120')
        assert.equal(url.searchParams.get('project_id'),project.id)
        return route.fulfill({json:{...project,latest_id:120}})
      }
      reads++
      if(damaged) return route.fulfill({status:409,json:{error:{code:'recovery_required',message:'需要修复'}}})
      return route.fulfill({json:view})
    }
    assert.equal(req.headers()['x-hbdata-request'],'1')
    if(url.pathname.endsWith('/recover')) {
      repairs++
      assert.deepEqual(req.postDataJSON(),{confirm:true})
      damaged=false
      return route.fulfill({json:{ok:true}})
    }
    const id=url.searchParams.get('request_id')
    if(url.pathname.endsWith('/cancel')) {
      assert.equal(id,current)
      await route.fulfill({json:{ok:true}})
      release()
      return
    }
    assert.ok(url.pathname.endsWith('/scan'))
    assert.match(id,/^[a-f0-9-]{36}$/)
    assert.equal(url.searchParams.get('base_id'),'120')
    scans++
    current=id
    if(scans===1) {
      await waitForCancellation
      return route.fulfill({status:409,json:{error:{code:'cancelled',message:'已取消刷新'}}})
    }
    const out={...view,batch_id:id,saved:false,observed_at:at(43)}
    return route.fulfill({json:{scanning:false,snapshot:out}})
  })
  const button=name=>page.getByRole('button',{name,exact:true})
  await page.goto(base+'/monitor#token=offline-token')
  page.once('dialog',d=>d.dismiss())
  await button('修复监控记录').click()
  assert.equal(repairs,0)
  page.once('dialog',d=>d.accept())
  await button('修复监控记录').click()
  await page.getByText(/移除最早 21 轮/).waitFor()
  assert.equal(repairs,1)
  assert.equal(reads,2)
  assert.equal(scans,0)
  assert.equal(details,0)
  await button('research-fixture').click()
  await page.getByRole('slider').waitFor()
  assert.equal(details,1)
  await button('关闭').click()
  await button('刷新').click()
  await button('取消本次刷新').click()
  await page.getByText(/已取消刷新/).waitFor()
  await button('刷新').click()
  await page.getByText(/本次刷新.*未保存/).waitFor()
  assert.equal(await page.locator('.obs-refresh time').getAttribute('datetime'),view.last_scan)
  assert.equal(await page.locator('html').evaluate(el=>el.scrollWidth),350)
  assert.equal(scans,2)
  assert.equal(reads,2)
  await button('重读记录').click()
  await page.getByText(/本次刷新.*未保存/).waitFor({state:'hidden'})
  assert.equal(reads,3)
  assert.equal(scans,2)
  assert.deepEqual(errors,[])
})
