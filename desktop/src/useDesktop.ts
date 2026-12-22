import { useEffect, useRef, useState } from 'react'
import {
  errorOf,
  host,
  keyOf,
  load,
  save,
  type Action,
  type History,
  type FinishedTurn,
  type MessagePage,
  type Preferences,
  type Sandbox,
  type Snapshot,
  type Target,
  type Thread,
  type Changes,
} from './model'

type Cursor = { trail: Target[]; pos: number }
type Submission = { id: string; instanceId: string; target: Target; text: string }
type Preview = { key: string; data: History }

function samePage(a: MessagePage, b: MessagePage) {
  return (
    a.instanceId === b.instanceId && keyOf(a) === keyOf(b) && a.pagination.revision === b.pagination.revision
  )
}
// 快照只供应末页。保留已加载的前段，重叠区以新快照为准；投影变化后丢弃旧分页。
function prepend<T extends MessagePage>(older: MessagePage | null, page: T): T {
  const start = page.pagination.start
  if (!older || !samePage(older, page) || older.pagination.start >= start || older.pagination.end < start)
    return page
  return {
    ...page,
    messages: [...older.messages.slice(0, start - older.pagination.start), ...page.messages],
    pagination: {
      ...page.pagination,
      start: older.pagination.start,
      hasMore: older.pagination.hasMore,
      nextBefore: older.pagination.nextBefore,
    },
  }
}
function turnOf(s: Changes | Snapshot) {
  return JSON.stringify([s.instanceId, s.sessionId, 'desktop' in s ? s.desktop.turnId : s.turnId])
}
const labels = {
  message: '发送中',
  permission: '正在切换权限',
  stop: '正在停止',
  answer: '正在提交回答',
  open: '正在接续',
}

export function useDesktop() {
  const [projects, setProjects] = useState<string[]>([])
  const [cursor, setCursor] = useState<Cursor>({ trail: [], pos: -1 })
  const target = cursor.trail[cursor.pos] ?? { cwd: '' }
  const id = keyOf(target)
  const [prefs, setPrefs] = useState(() => load<Record<string, Preferences>>('preferences', {}))
  const [learning, setLearning] = useState(() => load('controlledLearning', true) === true)
  const [shell, setShell] = useState<{ cwd: string; value: Sandbox }>()
  const [changingShell, setChangingShell] = useState(false)
  const [unsaved, setUnsaved] = useState(false)
  const [lists, setLists] = useState<Record<string, History>>({})
  const [preview, setPreview] = useState<Preview>()
  const [loadErrors, setLoadErrors] = useState<Record<string, string>>({})
  const [active, setActive] = useState<Snapshot | null>(null)
  const [finished, setFinished] = useState<{ key: string; turns: Map<string, FinishedTurn> }>()
  const [changes, setChanges] = useState<Changes & { cwd: string }>()
  const [refreshing, setRefreshing] = useState(false)
  const [sending, setSending] = useState('')
  const [error, setError] = useState('')
  const [connection, setConnection] = useState('')
  const [unknown, setUnknown] = useState('')
  const [confirmed, setConfirmed] = useState('')
  const [ready, setReady] = useState(false)
  const current = useRef<Snapshot | null>(null),
    submitting = useRef(false),
    polling = useRef<Promise<void> | null>(null)
  const previewRequest = useRef('')
  const pending = useRef<Submission | null>(null)
  const epoch = useRef(0),
    comparing = useRef(0),
    listRequests = useRef(new Map<string, number>())
  const listVersion = useRef(new Map<string, number>())
  const activeId = active ? keyOf(active) : ''
  const mine = id === activeId ? active : null
  const busy = !!active?.desktop.busy
  const sandbox = shell?.cwd === target.cwd ? shell.value : undefined
  useEffect(() => {
    const cwd = target.cwd
    // 预览其他项目时不能让后台自检拖住正在执行的停止和审批。
    if (!cwd || busy || changingShell || shell?.cwd === cwd) return
    let disposed = false
    host.sandbox(cwd).then(
      (value) => {
        if (!disposed) setShell({ cwd, value })
      },
      (e) => {
        if (!disposed) setShell({ cwd, value: { state: 'unavailable', detail: errorOf(e) } })
      },
    )
    return () => {
      disposed = true
    }
  }, [target.cwd, busy, changingShell, shell?.cwd])
  const threads: Thread[] = []
  for (const cwd of projects) {
    const blank = { cwd }
    if (id === keyOf(blank) || prefs[keyOf(blank)]?.draft)
      threads.push({ ...blank, id: keyOf(blank), title: '新对话', ...prefs[keyOf(blank)] })
    if (active?.cwd === cwd) {
      threads.push({
        cwd,
        id: activeId,
        sessionId: active.sessionId,
        title: active.title || '新对话',
        updatedAt: active.lastActivityAt,
        ...prefs[activeId],
      })
    }
    for (const meta of lists[cwd]?.sessions ?? []) {
      const row = { cwd, sessionId: meta.id },
        k = keyOf(row)
      if (meta.cwd === cwd && k !== activeId)
        threads.push({
          ...row,
          id: k,
          title: meta.title || '未命名对话',
          updatedAt: meta.updatedAt,
          occupied: meta.ownerAlive,
          ...prefs[k],
        })
    }
  }
  const selected: Thread = threads.find((t) => t.id === id) ?? {
    ...target,
    id,
    title: target.sessionId ? '历史对话' : '新对话',
    ...prefs[id],
  }
  const history = preview?.key === id ? preview.data : undefined
  // 只在切换会话、分页或换轮时取回旧进展，轮询时不重复传输。页面重连也能回看。
  const currentInput = mine?.desktop.progress?.inputId
  const inputIds = JSON.stringify(
    (mine?.messages ?? history?.messages ?? []).flatMap((m) =>
      m.inputId && m.inputId !== currentInput ? [m.inputId] : [],
    ),
  )
  useEffect(() => {
    let disposed = false
    if (target.sessionId && inputIds !== '[]') {
      host.progress(target.cwd, target.sessionId, JSON.parse(inputIds)).then(
        (turns) => {
          if (!disposed) setFinished({ key: id, turns: new Map(turns.map((t) => [t.inputId, t])) })
        },
        () => {
          if (!disposed) setFinished(undefined)
        },
      )
    } else setFinished(undefined)
    return () => {
      disposed = true
    }
  }, [id, inputIds])
  const browsing = !!target.sessionId && !mine
  const sandboxLocked =
    !ready ||
    !target.cwd ||
    busy ||
    !!active?.attention ||
    changingShell ||
    !!sending ||
    !!unknown ||
    !!connection ||
    active?.desktop.phase === 'unknown'
  const blocked =
    sandboxLocked ||
    !sandbox ||
    sandbox.state === 'unavailable' ||
    (browsing &&
      (!history ||
        history.sessions.some((t) => t.id === target.sessionId && t.ownerAlive) ||
        !!selected.occupied ||
        !threads.some((t) => t.id === id))) ||
    (!!mine && !mine.capabilities.message)
  useEffect(() => {
    setUnsaved(!save('preferences', prefs))
  }, [prefs])
  function patch(key: string, fields: Preferences) {
    setPrefs((map) => ({ ...map, [key]: { ...map[key], ...fields } }))
  }
  function go(t: Target) {
    const dest = { cwd: t.cwd, sessionId: t.sessionId }
    setCursor((c) => ({ trail: [...c.trail.slice(0, c.pos + 1), dest], pos: c.pos + 1 }))
  }
  function travel(delta: number) {
    setCursor((c) => (c.trail[c.pos + delta] ? { ...c, pos: c.pos + delta } : c))
  }
  async function fetchHistory({ cwd, sessionId }: Target) {
    if (!cwd) return
    const key = keyOf({ cwd, sessionId }),
      serial = (listRequests.current.get(key) ?? 0) + 1
    listRequests.current.set(key, serial)
    const version = (listVersion.current.get(cwd) ?? 0) + 1
    listVersion.current.set(cwd, version)
    if (sessionId) previewRequest.current = key
    try {
      const data = await host.history(cwd, sessionId)
      if (listRequests.current.get(key) !== serial) return
      if (listVersion.current.get(cwd) === version)
        setLists((old) => ({
          ...old,
          [cwd]: { sessions: data.sessions, branch: data.branch, warning: data.warning },
        }))
      if (sessionId && previewRequest.current === key) setPreview({ key, data })
      setLoadErrors((old) => ({ ...old, [cwd]: '' }))
    } catch (e) {
      if (listRequests.current.get(key) === serial) setLoadErrors((old) => ({ ...old, [cwd]: errorOf(e) }))
    }
  }
  useEffect(() => {
    previewRequest.current = ''
    setPreview(undefined)
    if (browsing) void fetchHistory(target)
  }, [id, browsing])
  async function choose() {
    try {
      const cwd = await host.choose()
      if (cwd) {
        setProjects((ps) => [cwd, ...ps.filter((p) => p !== cwd)])
        go({ cwd })
        void fetchHistory({ cwd })
      }
    } catch (e) {
      setError(errorOf(e))
    }
  }

  function acknowledge() {
    const entry = pending.current
    if (!entry) return
    pending.current = null
    setUnknown('')
    const key = keyOf(entry.target)
    setPrefs((map) => (map[key]?.draft === entry.text ? { ...map, [key]: { ...map[key], draft: '' } } : map))
  }
  function accept(snapshot: Snapshot) {
    if (!snapshot.desktop) throw Error('当前引擎不支持桌面托管，请核对若存版本。')
    const previous = current.current
    const next = prepend(previous, snapshot)
    if (next.desktop.turnId && (!previous || turnOf(previous) !== turnOf(next))) {
      // 新一轮已经由引擎接纳。丢弃上一轮的内存对比，同时使未返回的旧请求失效。
      ++comparing.current
      setRefreshing(false)
      setChanges(undefined)
    }
    current.current = next
    setActive(next)
    setConnection('')
    const entry = pending.current
    if (!entry || entry.instanceId !== next.instanceId || keyOf(entry.target) !== keyOf(next)) return
    const status = next.receipts.find((r) => r.id === entry.id)?.status
    if (status === 'queued' || status === 'consumed') acknowledge()
    if (status === 'rejected' || status === 'canceled') {
      pending.current = null
      setUnknown('')
      setError('引擎未执行这条消息，草稿已保留。')
    }
  }
  async function sync(switchAttempt = false) {
    const stamp = epoch.current
    try {
      const next = await host.snapshot()
      if (stamp !== epoch.current) return
      const prev = current.current
      if (switchAttempt && !next) {
        current.current = null
        setActive(null)
        setConnection('')
        return
      }
      if (prev && (!next || next.instanceId !== prev.instanceId || keyOf(next) !== keyOf(prev)))
        throw Error('原执行实例已断开或发生变化，请在终端核对任务与会话。')
      if (next) accept(next)
      else setConnection('')
    } catch (e) {
      if (stamp === epoch.current) setConnection('无法确认任务状态，正在重新连接。' + errorOf(e))
    }
  }
  useEffect(() => {
    let timer = 0,
      closed = false
    async function poll() {
      if (!submitting.current) {
        polling.current = sync()
        await polling.current
        polling.current = null
        setReady(true)
      }
      if (!closed)
        timer = window.setTimeout(poll, current.current?.desktop.busy || pending.current ? 300 : 1200)
    }
    async function start() {
      try {
        const paths = await host.projects()
        await poll()
        setProjects(paths)
        if (current.current) go(current.current)
        else if (paths.length) go({ cwd: paths[0] })
        for (const cwd of paths) {
          if (!listRequests.current.has(keyOf({ cwd }))) await fetchHistory({ cwd })
        }
      } catch (e) {
        setReady(true)
        setError(errorOf(e))
      }
    }
    void start()
    return () => {
      closed = true
      clearTimeout(timer)
    }
  }, [])

  async function compare() {
    const s = current.current
    if (!s?.desktop.turnId) return
    const version = ++comparing.current
    setRefreshing(true)
    try {
      const result = await host.changes()
      if (turnOf(result) !== turnOf(s)) throw Error('对比结果与本轮不匹配，请刷新。')
      if (version === comparing.current) setChanges({ ...result, cwd: s.cwd })
    } catch (e) {
      if (version === comparing.current)
        setChanges({
          cwd: s.cwd,
          sessionId: s.sessionId,
          instanceId: s.instanceId,
          turnId: s.desktop.turnId,
          files: [],
          warnings: [],
          unavailable: errorOf(e),
        })
    } finally {
      if (version === comparing.current) setRefreshing(false)
    }
  }
  const turn = active?.desktop.turnId ? turnOf(active) : ''
  useEffect(() => {
    if (turn && !busy) void compare()
  }, [turn, busy])
  const review =
    changes && keyOf(changes) === id && (!turn || (active && turnOf(changes) === turn)) ? changes : undefined

  async function changeSandbox(enabled: boolean) {
    if (submitting.current || sandboxLocked || !sandbox || current.current?.desktop.busy) return
    const cwd = target.cwd
    submitting.current = true
    ++epoch.current
    setChangingShell(true)
    setError('')
    try {
      await polling.current
      const value = await host.sandbox(cwd, enabled)
      setShell({ cwd, value })
    } catch (e) {
      setShell({ cwd, value: { state: 'unavailable', detail: errorOf(e) } })
    } finally {
      await sync()
      submitting.current = false
      setChangingShell(false)
    }
  }

  async function run(action: Action | { type: 'open' }) {
    if (submitting.current || connection || !target.cwd) return
    const control = action.type === 'answer' || action.type === 'stop'
    if (control) {
      if (
        !mine ||
        !mine.desktop.busy ||
        mine.desktop.phase === 'stopping' ||
        current.current?.instanceId !== mine.instanceId
      )
        return
      if (action.type === 'answer' && current.current?.attention?.id !== action.promptId) return
    } else if (blocked || current.current?.desktop.busy) return
    if (action.type === 'message') {
      if (!action.text.trim()) return
      if (action.text.length > 16000) {
        setError('消息超过 16,000 个字符，请分段发送。')
        return
      }
      if (action.text.trimStart().startsWith('/')) {
        setError('桌面不执行斜杠命令，请在原终端中使用。')
        return
      }
    }
    submitting.current = true
    ++epoch.current
    setSending(labels[action.type])
    setError('')
    setConfirmed('')
    const cmdId = crypto.randomUUID()
    let switching = false
    try {
      await polling.current
      let s = mine
      if (!s) {
        if (active && active.desktop.turnId && (!changes || turnOf(active) !== turnOf(changes)) && !busy)
          await compare()
        switching = true
        s = await host.open(
          target.cwd,
          target.sessionId,
          action.type === 'message' ? cmdId : undefined,
          learning,
        )
        switching = false
        if (
          s.cwd !== target.cwd ||
          !s.sessionId ||
          !s.instanceId ||
          (target.sessionId && target.sessionId !== s.sessionId)
        )
          throw Error('引擎返回了其他项目或会话，已停止提交。')
        accept(s)
        const session = { cwd: s.cwd, sessionId: s.sessionId }
        if (!target.sessionId) {
          const dest = keyOf(session)
          setPrefs((map) => ({ ...map, [dest]: { ...map[dest], draft: map[id]?.draft ?? '' }, [id]: {} }))
          setCursor((c) => ({
            ...c,
            trail: c.trail.map((item, i) => (i === cursor.pos && keyOf(item) === id ? session : item)),
          }))
        }
        if (active && active.cwd !== s.cwd) void fetchHistory({ cwd: active.cwd })
        void fetchHistory({ cwd: s.cwd })
      }
      if (action.type === 'open') return
      if (action.type === 'permission' && !s.capabilities.permissions)
        throw Error('当前引擎不支持改变权限模式。')
      if (action.type === 'message' && !s.capabilities.message) throw Error('该会话只能查看，草稿已保留。')
      if (!control && s.desktop.busy) throw Error('请等待当前任务收尾，草稿已保留。')
      const { sessionId, instanceId } = s
      if (action.type === 'message')
        pending.current = { id: cmdId, instanceId, target: { cwd: s.cwd, sessionId }, text: action.text }
      const receipt = await host.command({ ...action, sessionId, instanceId, id: cmdId })
      if (
        receipt.id !== cmdId ||
        receipt.status !==
          { message: 'queued', answer: 'answered', permission: 'applied', stop: 'stopping' }[action.type]
      )
        throw Error('未收到预期回执。')
      if (action.type === 'message') acknowledge()
      if (action.type === 'answer' && !action.decision) setConfirmed('上一个回答已提交给引擎')
    } catch (e) {
      if (pending.current?.id === cmdId)
        setUnknown('发送结果待核对，未自动重发。' + errorOf(e) + ' 指令 ' + cmdId)
      else setError(errorOf(e))
    } finally {
      await sync(switching)
      submitting.current = false
      setSending('')
    }
  }
  async function earlier() {
    if (!mine) return
    try {
      const page = await host.messages(mine.pagination.nextBefore)
      const s = current.current
      if (!s || !samePage(s, page) || page.pagination.end !== mine.pagination.start)
        throw Error('会话记录已更新，请重新载入。')
      accept(prepend(page, s))
    } catch (e) {
      setError(errorOf(e))
    }
  }
  return {
    projects,
    threads,
    selected,
    target,
    id,
    cursor,
    lists,
    history,
    finished: finished?.key === id ? finished.turns : undefined,
    mine,
    active,
    activeId,
    busy,
    blocked,
    ready,
    sending,
    unknown,
    connection,
    confirmed,
    error,
    unsaved,
    sandbox,
    sandboxLocked,
    changingShell,
    changeSandbox,
    learning,
    changeLearning: (enabled: boolean) => {
      if (!save('controlledLearning', enabled)) return false
      setLearning(enabled)
      return true
    },
    loadErrors,
    review,
    refreshing,
    run,
    choose,
    go,
    travel,
    patch,
    compare,
    earlier,
    setError,
    reload: () => fetchHistory(browsing ? target : { cwd: target.cwd }),
    verified: () => {
      pending.current = null
      setUnknown('')
    },
  }
}
