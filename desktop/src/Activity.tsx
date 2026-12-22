import React, { type ReactNode } from 'react'
import {
  ChevronRight,
  FileText,
  Flower,
  MessageCircle,
  Search,
  Sparkles,
  SquareTerminal,
  Terminal,
} from 'lucide-react'
import { statusOf, type Message, type Snapshot, type TurnProgress } from './model'
import './Activity.css'

type Call = NonNullable<Message['toolCalls']>[number]
type Entry = TurnProgress['entries'][number]
type Item = { entry: Entry; call?: Call; result?: Message }
type Group = { kind: 'command' | 'tool' | 'agent'; items: Item[] }
type Agents = Map<string, { color: number; active?: string }>
const clock = new Intl.DateTimeFormat('zh-CN', {
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hour12: false,
})
function duration(ms: number) {
  if (ms < 1000) return '不到 1 秒'
  const seconds = Math.floor(ms / 1000)
  return seconds < 60 ? seconds + ' 秒' : Math.floor(seconds / 60) + ' 分 ' + (seconds % 60) + ' 秒'
}

const tools = new Map([
  ['Read', '读取文件'],
  ['Glob', '查找文件'],
  ['Grep', '搜索内容'],
  ['Edit', '编辑文件'],
  ['Write', '写入文件'],
  ['Bash', '运行命令'],
  ['AskUserQuestion', '询问用户'],
  ['SendUserMessage', '汇报进展'],
  ['WebSearch', '搜索网络'],
  ['WebFetch', '读取网页'],
  ['Agent', '派发子代理'],
  ['TaskSend', '发送消息'],
])

export function Truncated({ message: m }: { message: Message }) {
  return (
    <>
      {m.contentTruncated && (
        <small className="hint">
          内容已截断{m.contentLength ? ' · 原文 ' + m.contentLength + ' 字符' : ''}
        </small>
      )}
      {m.toolCallsTruncated && <small className="hint">仅展示部分工具请求</small>}
    </>
  )
}

function Detail({
  call,
  result,
  expanded = false,
  children,
}: {
  call?: Call
  result?: Message
  expanded?: boolean
  children?: ReactNode
}) {
  return (
    <details open={expanded}>
      <summary>
        {children ?? (
          <>
            {call ? <FileText size={15} /> : <Terminal size={15} />}
            {call ? call.name : '工具结果 · 请求记录不在当前页'}
          </>
        )}
        <ChevronRight size={13} />
      </summary>
      {call && (
        <pre>
          {call.args}
          {call.argsTruncated && '\n参数已截断'}
        </pre>
      )}
      {result ? (
        <>
          <pre>{result.content || '没有文本输出'}</pre>
          <Truncated message={result} />
        </>
      ) : (
        <small className="hint">尚无可用结果</small>
      )}
    </details>
  )
}

function records(rows: Message[]) {
  const calls = rows.flatMap((m) => m.toolCalls ?? [])
  const reports = rows.filter((m) => m.role === 'tool')
  const results = new Map(reports.map((m) => [m.toolCallId, m]))
  const byId = new Map(calls.map((call) => [call.id, call]))
  const extra = reports.filter((m) => !m.toolCallId || !byId.has(m.toolCallId))
  return { calls, results, byId, extra }
}

export function Work({ rows, unfold }: { rows: Message[]; unfold: boolean }) {
  return <ToolLog {...records(rows)} unfold={unfold} />
}

function ToolLog({
  calls,
  results,
  extra,
  unfold,
}: Pick<ReturnType<typeof records>, 'calls' | 'results' | 'extra'> & { unfold: boolean }) {
  const [open, set] = React.useState(unfold)
  if (!calls.length && !extra.length) return null
  return (
    <div className={'work ' + (open ? 'unfold' : '')}>
      <button className="summary" aria-expanded={open} onClick={() => set(!open)}>
        <Terminal size={14} />
        工具记录 · {calls.length + extra.length} 项
        <ChevronRight className="car" size={14} />
      </button>
      {open && (
        <div className="steps">
          {calls.map((call, i) => (
            <Detail key={call.id + ':' + i} call={call} result={results.get(call.id)} />
          ))}
          {extra.map((m, i) => (
            <Detail key={i} result={m} />
          ))}
        </div>
      )}
    </div>
  )
}

function currentAction(s: Snapshot) {
  if (s.attention || s.desktop.phase !== 'running') return statusOf(s)
  if (s.activity.startsWith('执行 ')) {
    const name = s.activity.slice(3)
    return '正在' + (tools.get(name) ?? s.activity)
  }
  if (s.activity === '正在思考') return '正在分析'
  return s.activity || statusOf(s)
}

// 仅用当前可见页的投影补全详情。一个调用可能派发多位子代理或产生多个事件，只挂一次详情。
function timeline(entries: Entry[], rows: Message[]) {
  const { calls, results, byId, extra } = records(rows)
  const parts: (Entry | Group)[] = []
  const covered = new Set<string>()
  const agents: Agents = new Map()
  const actions = new Set(entries.filter((e) => e.kind === 'agent' && e.callId).map((e) => e.callId))
  for (const entry of entries) {
    const { callId, kind, text } = entry
    if (kind !== 'agent' && kind !== 'tool') {
      if (text.trim() || kind === 'thinking') parts.push(entry)
      // 有附件或截断时保留工具结果。只显示正文的进展消息无需另列一次。
      if (kind === 'update' && callId) {
        const result = results.get(callId)
        if (result && !result.contentTruncated && result.content === text) covered.add(callId)
      }
      continue
    }
    if (kind === 'tool' && (text === 'Agent' || text === 'TaskSend') && actions.has(callId)) continue
    if (kind === 'agent') {
      const id = entry.agentId || text
      const agent = agents.get(id) ?? { color: agents.size }
      if (entry.status !== 'sent') agent.active = entry.status === 'running' ? entry.id : undefined
      agents.set(id, agent)
    }
    const group = kind === 'agent' ? 'agent' : text === 'Bash' ? 'command' : 'tool'
    const item: Item = { entry }
    if (callId && !covered.has(callId)) {
      item.call = byId.get(callId)
      item.result = results.get(callId)
      covered.add(callId)
    }
    const last = parts.at(-1)
    if (last && 'items' in last && last.kind === group) last.items.push(item)
    else parts.push({ kind: group, items: [item] })
  }
  const log = {
    calls: calls.filter((c) => !covered.has(c.id)),
    extra: extra.filter((m) => !m.toolCallId || !covered.has(m.toolCallId)),
    results,
  }
  return { parts, agents, log }
}

function Fold({ label, initial, children }: { label: ReactNode; initial: boolean; children: ReactNode }) {
  const [manual, setManual] = React.useState<boolean>()
  const open = manual ?? initial
  if (!children) return <div className="activityLine">{label}</div>
  return (
    <>
      <button type="button" className="activityLine" aria-expanded={open} onClick={() => setManual(!open)}>
        {label}
        <ChevronRight className="car" size={13} />
      </button>
      {open && <div className="activityBranch">{children}</div>}
    </>
  )
}

function Thought({ entry, active }: { entry: Entry; active: boolean }) {
  const { kind, at, endedAt, text } = entry
  const label = kind === 'summary' ? '分析摘要' : active ? '思考中' : '已思考'
  const ms = active ? Date.now() - at : endedAt != null ? endedAt - at : null
  return (
    <div className={'kind-' + kind}>
      <Fold
        key={active ? 'stream' : 'complete'}
        initial={active}
        label={
          <>
            {active && <span className="pulse" />}
            {label}
            {ms != null && ms >= 0 && ' ' + duration(ms)}
          </>
        }
      >
        {!!text.trim() && <div className="progressText">{text}</div>}
      </Fold>
    </div>
  )
}

const states = {
  running: '执行中',
  failed: '执行失败',
  denied: '已拒绝',
  cancelled: '已取消',
  returned: '已返回',
  success: '已完成',
  submitted: '已提交',
  sent: '已发送',
}

function argument(call?: Call): string {
  if (!call?.args || call.argsTruncated) return ''
  try {
    const args = JSON.parse(call.args)
    const value = args.command ?? args.path ?? args.pattern ?? args.query ?? args.url
    if (typeof value === 'string') return value.replace(/\s+/g, ' ').trim()
    if (Array.isArray(args.test?.argv) && args.test.argv.every((v: unknown) => typeof v === 'string'))
      return args.test.argv.join(' ')
  } catch {
    // 当前权限无法展示、非 JSON 或不完整的参数仍按原投影保留在详情中。
  }
  return ''
}

function ToolIcon({ name }: { name: string }) {
  const Icon =
    name === 'Bash' ? SquareTerminal : ['Glob', 'Grep', 'WebSearch'].includes(name) ? Search : FileText
  return <Icon size={14} />
}

function toolLabel({ text, status = 'returned' }: Entry, live: boolean) {
  if (status === 'running' && !live) return (tools.get(text) ?? text) + ' · 待核实'
  if (text === 'Bash') {
    if (status === 'success') return '已运行'
    if (status === 'running') return '正在运行'
    return '命令' + states[status]
  }
  return (tools.get(text) ?? text) + ' · ' + states[status]
}

function agentMark(index = 0) {
  const Icon = index % 2 ? Flower : Sparkles
  return <Icon key={index} size={13} className={'agentMark mark' + (index % 6)} />
}

function agentLabel({ text, status = 'returned' }: Entry) {
  if (status === 'sent') return '已向 ' + text + ' 发送消息'
  if (status === 'returned') return text + ' 状态待核实'
  return text + ' ' + (status === 'running' ? '开始工作' : states[status])
}

function agentHeader(items: Item[], agents: Agents) {
  const latest = new Map<string, Entry>()
  for (const { entry } of items) {
    const id = entry.agentId || entry.text
    if (entry.status !== 'sent' || !latest.has(id)) latest.set(id, entry)
  }
  const people = [...latest.values()]
  const names = people.map((e) => e.text)
  const who =
    names.length > 2 || new Set(names).size !== names.length ? names.length + ' 个子代理' : names.join(' 和 ')
  const same = people.every((e) => e.status === people[0].status)
  const state = people[0].status
  const title = !same
    ? who + ' 的进展'
    : state === 'failed' || state === 'cancelled' || state === 'denied'
      ? who
      : agentLabel({ ...people[0], text: who })
  return (
    <>
      <span className="agentMarks">
        {[...latest.keys()].slice(0, 3).map((id) => agentMark(agents.get(id)?.color))}
      </span>
      <span className="ell">{title}</span>
    </>
  )
}

function toolHeader({ items, kind }: Group, active: boolean) {
  const n = items.length
  if (kind === 'command') {
    const run = items.every(({ entry }) => entry.status === 'success' || entry.status === 'failed')
    return (active ? '正在执行 ' : run ? '执行了 ' : '') + n + ' 条命令'
  }
  const name = items[0].entry.text
  if (items.every(({ entry }) => entry.text === name))
    return (tools.get(name) ?? name) + (n > 1 ? ' · ' + n + ' 次' : '')
  return n + ' 项工具操作'
}

function ActivityGroup({
  group,
  agents,
  live,
  unfold,
}: {
  group: Group
  agents: Agents
  live: boolean
  unfold: boolean
}) {
  const { items, kind } = group
  const outcomes = (['failed', 'denied', 'cancelled'] as const)
    .map((status) => ({ status, count: items.filter(({ entry }) => entry.status === status).length }))
    .filter(({ count }) => count > 0)
  const agent = kind === 'agent'
  const active =
    live &&
    items.some(({ entry }) =>
      agent ? agents.get(entry.agentId || entry.text)?.active === entry.id : entry.status === 'running',
    )
  return (
    <div className={'activityGroup group-' + kind}>
      <Fold
        key={active ? 'active' : 'complete'}
        initial={active || unfold}
        label={
          <>
            {agent ? (
              agentHeader(items, agents)
            ) : (
              <>
                <ToolIcon name={items[0].entry.text} />
                <span className="ell">{toolHeader(group, active)}</span>
              </>
            )}
            {outcomes.map(({ status, count }) => (
              <span key={status} className="activityOutcome" data-outcome={status}>
                {kind === 'command' && items.length > 1
                  ? count + ' 条' + ({ failed: '失败', denied: '被拒绝', cancelled: '取消' } as const)[status]
                  : states[status]}
              </span>
            ))}
          </>
        }
      >
        <div className="steps">
          {items.map(({ entry, call, result }) => {
            const row = (
              <span className="activityEvent" data-status={entry.status} title={clock.format(entry.at)}>
                {agent ? (
                  entry.status === 'sent' ? (
                    <MessageCircle size={13} />
                  ) : (
                    agentMark(agents.get(entry.agentId || entry.text)?.color)
                  )
                ) : (
                  <ToolIcon name={entry.text} />
                )}
                <span className="ell">
                  {agent ? agentLabel(entry) : toolLabel(entry, live) + ' ' + argument(call)}
                </span>
              </span>
            )
            return call || result ? (
              <Detail key={entry.id} call={call} result={result} expanded={unfold}>
                {row}
              </Detail>
            ) : (
              <div key={entry.id} className="eventOnly">
                {row}
              </div>
            )
          })}
        </div>
      </Fold>
    </div>
  )
}

export function Activity({
  turn,
  phase,
  snapshot,
  rows,
  unfold,
  Prose,
}: {
  turn: TurnProgress
  phase: Snapshot['desktop']['phase']
  snapshot?: Snapshot
  rows: Message[]
  unfold: boolean
  Prose: React.ComponentType<{ s: string }>
}) {
  const live = turn.endedAt == null
  const elapsed = duration((turn.endedAt ?? Date.now()) - turn.startedAt)
  const { parts, agents, log } = timeline(turn.entries, rows)
  const noSteps = !parts.length && !log.calls.length && !log.extra.length
  // 后台事件可能穿插在流式思考期间。只认片段的结束信号，不能按列表最后一项推断。
  const thinking =
    live && parts.some((part) => !('items' in part) && part.kind !== 'update' && part.endedAt == null)
  let hint = noSteps ? '本轮用时 ' + elapsed : ''
  if (phase === 'stopped') hint = '已停止'
  else if (phase === 'failed') hint = '执行失败'
  else if (live && snapshot && (!thinking || snapshot.attention || phase !== 'running'))
    hint = currentAction(snapshot) + ' · 用时 ' + elapsed
  return (
    <section className={'activity' + (live ? ' running' : '')} aria-label="本轮进展">
      {turn.truncated && <small className="hint">仅展示最近 120 条进展</small>}
      {parts.map((part) => {
        if ('items' in part) {
          return (
            <ActivityGroup
              key={part.items[0].entry.id}
              group={part}
              agents={agents}
              live={live && phase !== 'unknown'}
              unfold={unfold}
            />
          )
        }
        if (part.kind === 'update') {
          return (
            <div key={part.id} className="progressText kind-update">
              <Prose s={part.text} />
            </div>
          )
        }
        return <Thought key={part.id} entry={part} active={live && part.endedAt == null} />
      })}
      <ToolLog {...log} unfold={unfold} />
      {hint && (
        <div className="activityHint" data-status={phase}>
          {hint}
        </div>
      )}
    </section>
  )
}
