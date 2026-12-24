import type { Reading } from './Trends'

export interface RootEntry {
  path: string
  label: string
  kind: 'project' | 'external' | 'shared' | 'unassigned' | 'reference' | 'offline'
  basis: string
  bytes: number | null
  owners: string[]
  complete: boolean
  files: number
  issue: string | null
}
type Sample = {at: string, bytes: number | null}
export type Level = 'warning' | 'over' | 'normal' | 'unknown'

export interface Watched {
  latest_id?: number
  id: string
  name: string
  path: string
  parent_id: string | null
  kind: string
  basis: string
  used_bytes: number | null
  code_bytes: number
  external_bytes: number
  baseline_bytes: number | null
  limit_bytes: number | null
  budget_source: 'custom' | 'default' | 'pending'
  level: Level
  complete: boolean
  last_seen: string | null
  last_complete?: string | null
  verification?: 'measured' | 'unchanged' | 'pending' | null
  last_valid_bytes?: number | null
  last_valid_level?: Level | null
  verified_at?: string | null
  pending_reason?: string | null
  delta_bytes: number | null
  delta_day_bytes: number | null
  forecast_days: number | null
  history: Sample[]
  roots: RootEntry[]
}
export interface Snapshot {
  saved?: boolean
  observed_at?: string | null
  history_limit?: number
  oldest_at?: string | null
  evict_next?: number
  evict_through?: string | null
  latest_id?: number
  compact?: boolean
  scanning: boolean
  progress: { done: number; total: number; label: string }
  last_error: string | null
  interval_seconds: number
  last_scan: string | null
  started_at: string | null
  duration_seconds: number | null
  sample_count: number
  disk: { free_bytes: number; total_bytes: number; floor_bytes: number }
  projects: Watched[]
  other: RootEntry[]
  warnings: string[]
  scopes: string[]
  excluded: string[]
  shared_bytes: number
  unassigned_bytes: number
  volume_history: Sample[]
  watching: boolean
  last_full_scan: string | null
  sample_type: 'full' | 'incremental'
  batch_id?: string | null
  verified_count?: number | null
  pending_count?: number | null
  last_success?: string | null
  fallback_reason?: string | null
}

export const statusText: Record<Level,string> = {
  over:'达到预算', warning:'接近预算', normal:'正常', unknown:'待核实',
}
export const rootKinds: Record<RootEntry['kind'],string> = {
  project:'工程目录', external:'关联数据', reference:'仅引用', offline:'离线', shared:'共享', unassigned:'待归属',
}
export const kindText: Record<string,string> = {
  project:'工程目录', repo:'代码仓库', worktree:'关联工作树', nested:'嵌套仓库', folder:'工程目录',
  directory:'工程目录', repository:'代码仓库', standalone:'独立项目',
}
export type Filter = 'all' | Level | 'alert' | 'direct' | 'nested' | 'external'
export const filters: Record<Filter,string> = {
  all:'全部项目', direct:'~/projects 直属', nested:'嵌套项目', external:'有关联数据',
  alert:'全部预警', warning:'接近预算', over:'达到预算', normal:'正常', unknown:'待核实',
}

export const pretty = (path:string) => path.replace(/^\/(?:Users|home)\/[^/]+(?=\/|$)/, '~')
export const isDirect = (p:Watched) => /^~\/projects\/[^/]+\/?$/.test(pretty(p.path))
export const readings = (entries: Sample[]): Reading[] => entries.map(p=>({ time:Date.parse(p.at), bytes:p.bytes }))
export const alerted = (p:Watched) => p.level==='warning' || p.level==='over'
export function filterBy(project:Watched,filter:Filter) {
  switch(filter){
    case 'all':return true
    case 'alert':return alerted(project)
    case 'nested':return !!project.parent_id
    case 'external':return project.roots.some(r=>r.kind!=='project')
    case 'direct':return isDirect(project)
    case 'unknown':return !project.complete || project.level==='unknown'
    default:return project.level===filter
  }
}
export function formatPercent(f:number) {
  if (f>0 && f<0.001) return '<0.1%'
  if (f>0.999 && f<1) return '>99.9%'
  if (f>0.799 && f<0.8) return '>79.9%'
  if (f>1 && f<1.001) return '>100%'
  return Number((f*100).toFixed(1)).toLocaleString()+'%'
}

// Exclude partial values in older ledgers from today's totals and alerts.
export function visibleSnapshot(data: Snapshot): Snapshot {
  return {
    ...data,
    projects: data.projects.map(p=>
      p.complete && p.verification!=='pending' && p.used_bytes!=null
        ? p
        : {...p,complete:false,used_bytes:null,level:'unknown',delta_bytes:null,
           delta_day_bytes:null,forecast_days:null}
    ),
  }
}
