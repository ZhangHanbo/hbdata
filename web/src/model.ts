export interface Budget {
  used_bytes: number
  reserved_bytes: number
  limit_bytes: number
}
export interface Project extends Budget {
  project_id: string
  name: string
  inbox: string
}
export interface Disk {
  free_bytes: number
  total_bytes: number
  floor_bytes: number
  available_bytes: number
  reserved_bytes: number
}
export interface Asset {
  project_id: string
  version_id: string
  name: string
  kind: string
  public: boolean
  bytes: number
  created_at: string
  status: string
  pinned: boolean
  digest: string
  origin:string
}
export interface Run {
  project_id: string
  run_id: string
  status: string
  risk: string
  accounted_bytes:number
  heartbeat:number
  input_ids:string
  reserved_bytes: number
  created_at: string
}
export interface Handoff {
  project_id: string
  handoff_id: string
  backend: string
  target: string
  attempt_id: string
  run_id:string
  version_id:string|null
  receipt:string
  status: string
  created_at: string
}
export interface Audit {
  time: string
  operation: string
  project_id: string | null
  message: string
}
export interface Policy {
  paused: boolean
  revision: number
  temp_days: number
  cache_days: number
  intermediate_days: number
  quarantine_days: number
  auto_quarantine: boolean
  floor_bytes: number
  default_limit_bytes: number
  public_limit_bytes: number
}
export interface Overview {
  role: 'admin' | 'project'
  public: Budget
  disk: Disk
  projects: Project[]
  assets: Asset[]
  runs: Run[]
  handoffs: Handoff[]
  audit: Audit[]
  policy: Policy
}
export type Screen = 'home' | 'projects' | 'assets' | 'runs' | 'handoffs' | 'maintenance' | 'policy' | 'audit'
export type Overlay =
  | {kind:'register'}
  | {kind:'policy', project?:Project}
  | {kind:'pause'}
  | {kind:'project', project:Project}
  | {kind:'asset', asset:Asset}
  | {kind:'run', run:Run}
  | {kind:'handoff', handoff:Handoff}
  | {kind:'audit', audit:Audit}
  | {kind:'lifecycle', asset:Asset, action:'maintenance.quarantine'|'maintenance.restore'|'retention.pin'|'retention.release'}
export interface View {
  data: Overview
  go: (screen: Screen, project?: string) => void
  open: (overlay: Overlay) => void
}
