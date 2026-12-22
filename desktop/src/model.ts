import type { ChangedFile } from './Review'

export type Target = { cwd: string; sessionId?: string }
export type Sandbox = { state: 'host' | 'on' | 'unavailable'; detail?: string; configError?: boolean }
export type Meta = {
  id: string
  cwd: string
  title: string
  updatedAt: number
  ownerAlive: boolean
  messageCount: number
}
export type Preferences = { draft?: string; pin?: boolean; archived?: boolean; title?: string }
export type Thread = Target &
  Preferences & { id: string; title: string; updatedAt?: number; occupied?: boolean }
export type TurnProgress = {
  turnId: string
  inputId: string
  startedAt: number
  endedAt?: number
  entries: {
    id: string
    kind: 'thinking' | 'summary' | 'update' | 'tool' | 'agent'
    text: string
    at: number
    endedAt?: number
    callId?: string
    agentId?: string
    status?: 'running' | 'success' | 'failed' | 'denied' | 'cancelled' | 'returned' | 'sent' | 'submitted'
  }[]
  truncated?: boolean
}
export type FinishedTurn = TurnProgress & { phase: Snapshot['desktop']['phase'] }
export type Message = {
  inputId?: string
  role: string
  content: string
  index?: number
  contentLength?: number
  contentTruncated?: boolean
  toolCallsTruncated?: boolean
  toolCallId?: string
  toolCalls?: { id: string; name: string; args: string; argsTruncated?: boolean }[]
}
export type History = { sessions: Meta[]; branch: string; messages?: Message[]; warning?: string }
type Identity = { sessionId: string; instanceId: string }
export type MessagePage = Identity & {
  cwd: string
  messages: Message[]
  pagination: {
    total: number
    start: number
    end: number
    revision: string
    hasMore: boolean
    nextBefore: number
  }
}
export type Attention = {
  id?: string
  kind: string
  replyable?: boolean
  text: string
  requests?: { id: string; toolName: string; summary: string; cwd?: string }[]
}
export type Snapshot = MessagePage & {
  desktop: {
    phase: 'idle' | 'running' | 'stopping' | 'stopped' | 'done' | 'failed' | 'unknown'
    busy: boolean
    canAbandon?: boolean
    turnId: string
    sandbox: boolean
    controlledLearning: boolean
    progress?: TurnProgress
    usage?: {
      contextUsed: number | null
      contextWindow: number | null
      costCNY: number | null
      cachePercent: number | null
      costPartial: boolean
      cachePartial: boolean
      settling: boolean
    }
    warning?: string
  }
  title: string
  model: string
  permissionMode?: string
  activity: string
  state: string
  lastActivityAt: number
  live: string
  attention?: Attention
  error?: string
  runningTasks?: number
  capabilities: { permissions: boolean; answer: boolean; message: boolean; history: boolean }
  receipts: { id: string; text: string; status: string }[]
  events: { id: string; kind: string; text: string; at: number }[]
  tasks: unknown[]
}
export type Changes = Identity & {
  turnId: string
  files: ChangedFile[]
  warnings: string[]
  unavailable?: string
}
export type Action =
  | { type: 'message'; text: string }
  | { type: 'permission'; mode: string }
  | { type: 'answer'; promptId: string; decision?: 'allow' | 'deny'; text?: string }
  | { type: 'stop'; turnId: string }
declare global {
  interface Window {
    ruocunWindow: {
      minimize(): void
      toggleMaximize(): void
      onMaximized(callback: (maximized: boolean) => void): () => void
      close(): void
      onClosing(callback: (id: string, unresolved: boolean, canRelease: boolean) => void): () => void
      respondClosing(id: string, stop: boolean): void
      projects(): Promise<string[]>
      sandbox(cwd: string, enabled?: boolean): Promise<Sandbox>
      choose(): Promise<string | null>
      history(cwd: string, sessionId?: string): Promise<History>
      progress(cwd: string, sessionId: string, inputIds: string[]): Promise<FinishedTurn[]>
      open(cwd: string, sessionId?: string, firstId?: string, learning?: boolean): Promise<Snapshot>
      snapshot(): Promise<Snapshot | null>
      messages(before: number): Promise<MessagePage>
      command(input: Identity & Action & { id: string }): Promise<{ id: string; status: string }>
      changes(): Promise<Changes>
    }
  }
}
export const host = window.ruocunWindow
export const modes: Record<string, string> = {
  default: '默认权限',
  auto: '自动审批',
  plan: '仅规划',
  bypassPermissions: '全权放行',
}
export const keyOf = ({ cwd, sessionId }: Target) => JSON.stringify([cwd, sessionId])
export const nameOf = (cwd: string) => cwd.split(/[\\/]/).filter(Boolean).at(-1) || cwd
export const errorOf = (e: unknown) =>
  (e instanceof Error ? e.message : String(e)).replace(/^Error invoking remote method .*?: (?:Error: )?/, '')
export const locationOf = (s: Snapshot) =>
  s.desktop.sandbox ? '受管 Shell · 已启用沙箱' : '受管 Shell · 宿主机'
export function statusOf(s: Snapshot) {
  const { phase, busy, turnId } = s.desktop
  if (phase === 'unknown') return '任务状态未确认'
  if (phase === 'stopping') return '正在停止'
  if (s.attention) return s.attention.kind === 'approval' ? '待审批' : '等待回答'
  const receipt = s.receipts.find((r) => r.id === turnId)
  if (receipt?.status === 'queued') return '已接收，等待执行'
  if (busy) {
    if (s.state === 'idle' && (s.runningTasks ?? 0) > 0) return '仍有任务运行'
    return '执行中' + (s.activity ? ' · ' + s.activity : '')
  }
  return { idle: '就绪', running: '执行中', done: '本轮已结束', stopped: '已停止', failed: '执行失败' }[phase]
}
export function load<T>(key: string, fallback: T): T {
  try {
    return JSON.parse(localStorage.getItem('ruocun-desktop:' + key) ?? 'null') ?? fallback
  } catch {
    return fallback
  }
}
export function save(key: string, value: unknown) {
  try {
    localStorage.setItem('ruocun-desktop:' + key, JSON.stringify(value))
    return true
  } catch {
    return false
  }
}
