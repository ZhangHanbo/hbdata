export const GiB = 1024 ** 3
export const number = (n: number) => n.toLocaleString('zh-CN')
export function size(bytes: number) {
  if (!Number.isFinite(bytes)) return '—'
  if (!bytes) return '0 B'
  const i = Math.min(5, Math.max(0, Math.floor(Math.log(Math.abs(bytes)) / Math.log(1024))))
  return (bytes / 1024 ** i).toLocaleString('zh-CN', { maximumFractionDigits: 2 }) +
    ' ' + ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'][i]
}

export function when(value: string | number | null, timeOnly = false) {
  if (value == null) return '—'
  const date = new Date(typeof value === 'number' && value < 1e12 ? value * 1000 : value)
  if (!Number.isFinite(date.valueOf())) return '—'
  const pad = (n: number) => n.toString().padStart(2, '0')
  const time = [date.getHours(), date.getMinutes(), date.getSeconds()].map(pad).join(':')
  return timeOnly ? time : [date.getFullYear(), pad(date.getMonth() + 1), pad(date.getDate())].join('/') + ' ' + time
}

export function matches(text: string, query: string) {
  return text.toLowerCase().includes(query.trim().toLowerCase())
}

export function fraction(used: number, limit: number) {
  return limit > 0 ? used / limit : used > 0 ? Infinity : 0
}

export function percent(ratio: number) {
  if (!Number.isFinite(ratio)) return '已超额'
  return (ratio * 100).toLocaleString('zh-CN', {maximumFractionDigits: 1}) + '%'
}

const operations: Record<string,string> = {
  'projects.register':'登记项目', 'projects.token':'更新项目令牌',
  'policies.preview':'预览策略', 'policies.confirm':'确认策略', 'policies.pause':'切换维护状态',
  'policy.revision':'更新策略版本', 'assets.import_tree':'导入资产', 'assets.import_tree.version':'登记资产版本',
  'assets.materialize':'创建工作副本', 'assets.resolve':'读取固定版本', 'assets.verify':'校验资产',
  'runs.begin':'启动任务', 'runs.finish':'结束任务', 'runs.reserve_more':'追加预留', 'runs.heartbeat':'任务心跳',
  'runs.reconcile':'核对任务', 'outputs.stage':'暂存输出', 'outputs.abort':'撤销发布',
  'outputs.commit':'发布输出', 'outputs.commit.version':'登记输出版本', 'retention.pin':'固定版本',
  'retention.release':'解除固定', 'retention.attest':'核验重建依据', 'maintenance.quarantine':'隔离资产',
  'maintenance.restore':'恢复资产','maintenance.sweep':'批量隔离','handoffs.prepare':'准备交接',
  'handoffs.record':'登记交接状态','handoffs.receive':'接收回传','handoffs.receive.version':'登记回传版本',
  'restore.version':'恢复隔离版本','quarantine.version':'版本隔离',
}
export function operation(id:string) {
  return operations[id] || id
}
