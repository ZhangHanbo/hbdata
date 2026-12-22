// Integration test against a new, isolated ledger. No existing token or service is used.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'node:net'
import { spawn } from 'node:child_process'
import { mkdir, mkdtemp, readFile, writeFile } from 'node:fs/promises'
import { resolve } from 'node:path'
import { once } from 'node:events'
import { chromium } from 'playwright'

async function ephemeralPort() {
  const listener = createServer()
  listener.listen(0, '127.0.0.1')
  await once(listener, 'listening')
  const port = listener.address().port
  listener.close()
  await once(listener, 'close')
  return port
}

test('loopback console, project permissions and two-step changes', { timeout:60000 }, async t=>{
  await mkdir('.lab',{recursive:true})
  const work = await mkdtemp(resolve('.lab/console-'))
  const port = await ephemeralPort()
  const url = 'http://127.0.0.1:'+port+'/'
  const service = spawn(process.env.HBDATA_BIN || '../.venv/bin/hbdata',
    ['serve','--root',work,'--port',String(port)],{stdio:['ignore','ignore','pipe']})
  t.after(async ()=>{
    if (service.exitCode===null && service.pid) {
      service.kill('SIGTERM')
      await once(service,'exit')
    }
  })
  await new Promise((yes,no)=>{
    service.once('error',no)
    service.once('exit',()=>no(new Error('Isolated service failed to start')))
    service.stderr.on('data', chunk=>{ if (chunk.toString().includes('Application startup complete')) yes() })
  })
  const token = (await readFile(work+'/admin.token','utf8')).trim()
  const browser = await chromium.launch({executablePath:process.env.HBDATA_TEST_CHROMIUM})
  t.after(()=>browser.close())
  const page = await browser.newPage({viewport:{width:1366,height:840}})
  const errors = []
  page.setDefaultTimeout(5000)
  page.on('pageerror', error=>errors.push(error.message))
  page.on('request',req=>{
    if (!req.url().startsWith(url)) errors.push('Unexpected external request')
    if (req.url().includes(token)) errors.push('Credential exposed in a URL')
  })
  const button = name=>page.getByRole('button',{name,exact:true})
  const click = name=>button(name).click()
  const shot = async name=>{if(process.env.HBDATA_TEST_SCREENSHOTS) await page.screenshot({path:work+'/'+name+'.png',fullPage:true})}
  await page.goto(url)
  await page.getByText('连接本地工作区').waitFor()
  await shot('login')
  await page.goto(url+'#token='+encodeURIComponent(token))
  await page.reload()
  await page.getByRole('heading',{name:'存储总览'}).waitFor()
  assert.ok(page.url()===url)
  await shot('overview')
  await click('登记项目')
  await page.getByLabel('项目 ID').fill('test-project')
  await page.getByLabel('项目名称').fill('合成数据实验')
  await click('确认登记')
  const projectToken = await page.getByLabel('项目令牌').inputValue()
  assert.ok(projectToken.length>20)
  await page.getByRole('dialog').getByRole('button',{name:'完成'}).click()
  await page.getByText('合成数据实验',{exact:true}).first().waitFor()
  await click('策略配置')
  await click('编辑并预览')
  await page.getByLabel('临时文件复核期').fill('11')
  await click('预览变更')
  await page.getByRole('dialog').getByText('11 天').waitFor()
  assert.ok(await button('确认应用').isDisabled())
  await page.getByRole('checkbox').check()
  await click('确认应用')
  await page.getByText('11 天').waitFor()
  await click('查看与调整')
  await page.getByLabel('项目额度').fill('8')
  await click('预览变更')
  await page.getByRole('checkbox').check()
  await click('确认应用')
  await page.getByText('8 GiB',{exact:true}).waitFor()
  await click('隔离与恢复')
  await click('预览清单')
  await page.getByText('本项目暂无待复核资产').waitFor()
  for (const screen of ['任务记录','远程交接','审计记录','资产版本','存储总览']) {
    await page.getByRole('navigation').getByText(screen).click()
    await page.getByRole('heading',{name:screen}).waitFor()
  }
  // Exercise the same local data API used by SDK clients. These records never leave the test ledger.
  const project_id = 'test-project'
  const rpc = async (operation,body) => {
    const result = await fetch(url+'api/v1/'+operation,{
      method:'POST',headers:{Authorization:'Bearer '+projectToken,'Content-Type':'application/json','X-HBData-Request':'1'},
      body:JSON.stringify({project_id,...body}),
    })
    assert.equal(result.status,200,operation)
    return result.json()
  }
  await mkdir(work+'/projects/'+project_id+'/inbox/example')
  await writeFile(work+'/projects/'+project_id+'/inbox/example/data.txt','isolated test sample')
  const {version_id} = await rpc('assets.import_tree',{name:'测试数据集',source:'example',request_id:'sample'})
  const {run_id} = await rpc('runs.begin',{request_id:'experiment',reserve_bytes:1048576,inputs:[version_id]})
  const {handoff_id} = await rpc('handoffs.prepare',{run_id,backend:'ssh',target:'local-test',attempt_id:'test-01'})
  await click('刷新')
  await page.getByRole('navigation').getByText('资产版本').click()
  await page.getByText('测试数据集').click()
  await click('固定版本')
  await click('确认固定版本')
  await page.getByLabel('已固定').waitFor()
  await page.getByText('测试数据集').click()
  await click('解除固定')
  await click('确认解除固定')
  await page.getByLabel('已固定').waitFor({state:'hidden'})
  await page.getByRole('navigation').getByText('任务记录').click()
  await click(run_id)
  await page.getByRole('dialog').getByText(version_id,{exact:false}).waitFor()
  await click('关闭')
  await page.getByRole('navigation').getByText('远程交接').click()
  await click(handoff_id)
  await page.getByRole('dialog').getByText('test-01').waitFor()
  await click('关闭')
  await page.getByRole('navigation').getByText('隔离与恢复').click()
  await click('预览清单')
  await page.getByText('运行记录依赖该版本',{exact:false}).waitFor()
  await page.getByRole('navigation').getByText('存储总览').click()
  await shot('registered')
  await page.setViewportSize({width:390,height:844})
  await shot('mobile')
  assert.equal(await page.evaluate(()=>document.body.scrollWidth),390)
  await click('展开导航')
  await click('断开连接')
  await page.getByLabel('访问令牌').fill(projectToken)
  await click('连接工作区')
  await page.getByRole('heading',{name:'存储总览'}).waitFor()
  await page.setViewportSize({width:1280,height:800})
  assert.equal(await button('登记项目').count(),0)
  await click('策略配置')
  assert.equal(await button('编辑并预览').count(),0)
  assert.equal(await page.evaluate(()=>localStorage.length + sessionStorage.length),0)
  assert.deepEqual(errors,[])
})
