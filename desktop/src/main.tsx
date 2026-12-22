import React, { useState as state, useEffect, useRef, useLayoutEffect, type CSSProperties } from 'react'
import { createRoot } from 'react-dom/client'
import { version } from '../package.json'
import {
  PanelLeft,
  PanelRight,
  ArrowLeft,
  ArrowRight,
  Folder,
  FolderPlus,
  SquarePen,
  Settings,
  ChevronDown,
  ChevronRight,
  MoreHorizontal,
  Pin,
  PinOff,
  Archive,
  ArchiveRestore,
  Check,
  Search,
  Plus,
  X,
  Minus,
  Copy,
  Square,
  Terminal,
  ArrowUp,
  ArrowDown,
  GitBranch,
  Monitor,
  MessageSquare,
  Ellipsis,
  LoaderCircle,
  Shield,
  Pencil,
  Keyboard,
  ArrowUpRight,
  RefreshCw,
} from 'lucide-react'
import { host, load, save, type Thread, type Target, statusOf, nameOf, modes, locationOf } from './model'
import { Conversation, Live, ReviewCard, Btn, Pop, Delta, Logo, Pick } from './chat'
import { useDesktop } from './useDesktop'
import { UsageRing } from './Usage'
import Review from './Review'
import './style.css'

const receiptNames: Record<string, string> = {
  queued: '已接收',
  consumed: '已开始处理',
  unknown: '状态未确认',
  canceled: '已取消',
  rejected: '已拒绝',
}
const shortcutKeys = [
  ['新建对话', 'Ctrl ⇧ O'],
  ['搜索会话', 'Ctrl K'],
  ['切换侧栏', 'Ctrl B'],
  ['审查改动', 'Ctrl ⇧ G'],
  ['显示执行记录', 'Ctrl J'],
  ['输入框换行', 'Shift Enter'],
  ['编辑上次提问', '↑'],
]
function age(at?: number) {
  if (!at) return ''
  const date = new Date(at)
  return date.toDateString() === new Date().toDateString()
    ? date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
    : date.toLocaleDateString('zh-CN', { month: 'numeric', day: 'numeric' })
}
function App() {
  const d = useDesktop()
  const {
    target,
    id,
    active,
    activeId,
    mine,
    busy,
    projects,
    selected: current,
    threads: chats,
    patch,
    run,
    blocked,
    sending,
    connection,
  } = d
  const { cwd, sessionId } = target
  const { pos, trail: history } = d.cursor
  const draft = current.draft ?? ''
  const messages = mine?.messages ?? d.history?.messages ?? []
  const blank =
    !sessionId || (!!mine && !messages.length && !mine.desktop.turnId && !mine.attention && !mine.live)
  const job = active && busy ? active : null
  const running = chats.find((t) => t.id === activeId)
  const branch = d.lists[cwd]?.branch
  const changes = d.review
  const files = changes?.files ?? []
  const reviewTurn = mine?.desktop.turnId || changes?.turnId
  const hasReview = !!reviewTurn
  const [reviewKey, showReview] = state('')
  const review = !!reviewKey && reviewKey === reviewTurn
  const [full, grow] = state(false),
    [out, showOut] = state(false)
  const [maximized, setMaximized] = state(false)
  useEffect(() => host?.onMaximized(setMaximized), [])
  const [vw, screen] = state(innerWidth),
    [side, showSide] = state(innerWidth > 860),
    [fold, collapse] = state<string[]>([])
  const [rw, width] = state(() => load('rw', Math.min(620, Math.round(innerWidth * 0.43)))),
    [sw, sideWidth] = state(() => load('sw', 264))
  const [modal, dialog] = state(''),
    [q, query] = state(''),
    [renameId, focusThread] = state(''),
    [msg, notify] = state('')
  const [size, font] = state(() => load('font', 1)),
    [unfold, foldAll] = state(() => load('unfold', false))
  const [bottom, near] = state(true),
    [paging, setPaging] = state(false)
  const scroller = useRef<HTMLDivElement>(null),
    writer = useRef<HTMLTextAreaElement>(null)
  const follow = useRef(true),
    timer = useRef(0),
    savedScroll = useRef<Record<string, number>>({})
  const small = vw <= 860,
    drawer = review && (vw <= 1030 || full)
  const sideVisible = side && !drawer && !(review && vw < 1260 && vw > 860)
  const area = Math.max(320, Math.min(rw, vw - (sideVisible ? sw : 0) - 435))
  const toast = (s: string) => {
    notify(s)
    clearTimeout(timer.current)
    timer.current = window.setTimeout(() => notify(''), 2200)
  }
  useEffect(() => {
    let task = 0
    let watch: MutationObserver | undefined
    const tip = document.createElement('div')
    tip.className = 'tip'
    tip.role = 'tooltip'
    function clear() {
      clearTimeout(task)
      watch?.disconnect()
      tip.remove()
    }
    function hover(e: PointerEvent) {
      if (e.pointerType === 'touch' || !(e.target instanceof Element)) return
      const el = e.target.closest<HTMLElement>('[data-tip]')
      if (!el || el.contains(e.relatedTarget as Node)) return
      clear()
      const place = () => {
        const r = el.getBoundingClientRect()
        tip.textContent = el.dataset.tip || ''
        document.body.append(tip)
        tip.style.left =
          Math.max(
            6,
            Math.min(r.left + r.width / 2 - tip.offsetWidth / 2, innerWidth - tip.offsetWidth - 6),
          ) + 'px'
        tip.style.top = (r.top > 55 ? r.top - tip.offsetHeight - 6 : r.bottom + 6) + 'px'
      }
      task = window.setTimeout(() => {
        if (!el.isConnected || el.getAttribute('aria-expanded') === 'true' || !el.matches(':hover'))
          return
        place()
        watch = new MutationObserver(place)
        watch.observe(el, { attributes: true, attributeFilter: ['data-tip'] })
      }, 450)
    }
    function leave(e: PointerEvent) {
      if (!(e.target instanceof Element)) return
      const el = e.target.closest('[data-tip]')
      if (el && !el.contains(e.relatedTarget as Node)) clear()
    }
    document.addEventListener('pointerover', hover)
    document.addEventListener('pointerout', leave)
    for (const ev of ['pointerdown', 'scroll', 'keydown']) document.addEventListener(ev, clear, true)
    return () => {
      clear()
      document.removeEventListener('pointerover', hover)
      document.removeEventListener('pointerout', leave)
      for (const ev of ['pointerdown', 'scroll', 'keydown'])
        document.removeEventListener(ev, clear, true)
    }
  }, [id, mine?.instanceId])
  useEffect(() => {
    document.title = current.title + ' · 若存'
  }, [current.title])
  useEffect(() => {
    for (const [k, v] of Object.entries({ sw, rw, font: size, unfold })) save(k, v)
  }, [sw, rw, size, unfold])
  useLayoutEffect(() => {
    const el = writer.current
    if (el) {
      el.style.height = 'auto'
      el.style.height = el.scrollHeight + 'px'
    }
  }, [draft, size, vw, blank, review, sw, rw])
  useLayoutEffect(() => {
    const saved = savedScroll.current[id]
    const el = scroller.current
    follow.current = saved === undefined
    if (el) el.scrollTop = saved ?? el.scrollHeight
    near(follow.current)
    writer.current?.focus({ preventScroll: true })
  }, [id, blank, !!d.history])
  useLayoutEffect(() => {
    const el = scroller.current
    if (el && follow.current && !drawer) el.scrollTop = el.scrollHeight
  })
  useEffect(() => {
    if (!review) grow(false)
  }, [review])
  async function earlier() {
    const el = scroller.current
    if (!el || paging) return
    const height = el.scrollHeight,
      top = el.scrollTop
    setPaging(true)
    await d.earlier()
    setPaging(false)
    requestAnimationFrame(() => {
      if (scroller.current === el) el.scrollTop = top + el.scrollHeight - height
    })
  }
  function reviewToggle(path?: string) {
    if (!hasReview) return
    if (review && !path) {
      showReview('')
      grow(false)
      return
    }
    showReview(reviewTurn)
    if ((busy || !changes) && !d.refreshing && mine?.desktop.turnId) void d.compare()
    if (path)
      requestAnimationFrame(() => {
        const item = Array.from(document.querySelectorAll<HTMLButtonElement>('.rv-toggle')).find(
          (el) => el.title === path,
        )
        if (item?.getAttribute('aria-expanded') === 'false') item.click()
        item?.scrollIntoView({ block: 'start' })
      })
  }
  function open(name: string, t?: Thread) {
    focusThread(t?.id ?? '')
    query(name === 'rename' && t ? t.title : '')
    dialog(name)
  }
  function clearPanels() {
    dialog('')
    showReview('')
    grow(false)
    showOut(false)
    if (small) showSide(false)
  }
  function go(t: Target) {
    clearPanels()
    d.go(t)
  }
  function choose() {
    clearPanels()
    void d.choose()
  }
  function create(path = cwd) {
    if (!path) {
      choose()
      return
    }
    collapse(fold.filter((p) => p !== path))
    go({ cwd: path })
    writer.current?.focus()
  }
  function travel(delta: number) {
    clearPanels()
    d.travel(delta)
  }
  function reuse(text: string) {
    if (draft) {
      toast('输入框已有草稿，请先处理草稿')
      return
    }
    patch(id, { draft: text })
    writer.current?.focus()
  }
  function send() {
    if (blocked || !draft.trim()) return
    follow.current = true
    delete savedScroll.current[id]
    near(true)
    void run({ type: 'message', text: draft })
  }
  function archive(c: Thread) {
    if (c.id === activeId && busy) return
    patch(c.id, { archived: !c.archived, pin: false })
    if (c.id === id && !c.archived) create(c.cwd)
    toast(c.archived ? '已恢复对话' : '已归档到本机')
  }
  function toggleSide() {
    if (review && vw < 1260) reviewToggle()
    showSide(!sideVisible)
  }
  useEffect(() => {
    const on = () => {
      if (innerWidth <= 860 !== small) showSide(innerWidth > 860)
      screen(innerWidth)
    }
    window.addEventListener('resize', on)
    return () => window.removeEventListener('resize', on)
  }, [small])
  function resize(e: React.PointerEvent, which: 'side' | 'review') {
    if (e.button !== 0) return
    e.preventDefault()
    document.body.classList.add('resizing')
    const drag = (ev: PointerEvent) =>
      which === 'review'
        ? width(Math.round(Math.max(360, Math.min(vw - (sideVisible ? sw : 0) - 435, vw - ev.clientX))))
        : sideWidth(Math.round(Math.max(212, Math.min(ev.clientX, 356))))
    const done = () => {
      document.body.classList.remove('resizing')
      window.removeEventListener('pointermove', drag)
      window.removeEventListener('pointerup', done)
      window.removeEventListener('pointercancel', done)
    }
    window.addEventListener('pointermove', drag)
    window.addEventListener('pointerup', done)
    window.addEventListener('pointercancel', done)
  }
  useEffect(() => {
    function keydown(e: KeyboardEvent) {
      if (e.isComposing || e.keyCode === 229) return
      if (e.key === 'Escape') {
        if (modal) dialog('')
        else if (small && side) showSide(false)
        else if (full) grow(false)
        else if (review) reviewToggle()
        else if (out) showOut(false)
        return
      }
      const k = e.key.toLowerCase()
      if (modal || !(e.ctrlKey || e.metaKey)) return
      if (['k', 'b', '[', ']', 'j'].includes(k) || (e.shiftKey && ['o', 'g'].includes(k))) {
        e.preventDefault()
        if (k === 'b') toggleSide()
        if (k === 'k') open('search')
        if (k === 'o') create()
        if (k === 'j' && mine) showOut(!out)
        if (k === 'g') reviewToggle()
        if (k === '[' || k === ']') travel(k === '[' ? -1 : 1)
      }
    }
    window.addEventListener('keydown', keydown)
    return () => window.removeEventListener('keydown', keydown)
  })
  const threadMenu = (c: Thread) => (
    <>
      <button onClick={() => open('rename', c)}>
        <Pencil />
        重命名
      </button>
      <button onClick={() => patch(c.id, { pin: !c.pin })}>
        {c.pin ? <PinOff /> : <Pin />}
        {c.pin ? '取消置顶' : '置顶'}
      </button>
      <hr />
      <button disabled={busy && c.id === activeId} onClick={() => archive(c)}>
        <Archive />
        归档
      </button>
    </>
  )
  function item(c: Thread) {
    const executing = busy && c.id === activeId
    return (
      <div key={c.id} className={'threadItem ' + (c.id === id ? 'chosen' : '')}>
        <button
          title={
            c.title + ' · ' + c.cwd + (c.updatedAt ? ' · ' + new Date(c.updatedAt).toLocaleString() : '')
          }
          aria-current={c.id === id ? 'page' : undefined}
          onClick={() => go(c)}
        >
          <span className="ell">{c.title}</span>
          {executing ? (
            job?.attention ? (
              <span className="waiting">{statusOf(job)}</span>
            ) : (
              <LoaderCircle className="spin" size={14} />
            )
          ) : (
            <small>{c.occupied ? '占用中' : c.draft ? '草稿' : age(c.updatedAt)}</small>
          )}
        </button>
        {c.sessionId && (
          <Pop cls="more ico" label={'管理 ' + c.title} button={<Ellipsis size={15} />} width={150}>
            {threadMenu(c)}
          </Pop>
        )}
      </div>
    )
  }
  const navTools = (
    <div className="navigation">
      <Btn
        label="切换侧栏 (Ctrl+B)"
        onClick={() => {
          if (review && vw < 1260) reviewToggle()
          showSide(!sideVisible)
        }}
      >
        <PanelLeft size={18} />
      </Btn>
      <Btn label="后退 (Ctrl+[)" disabled={pos <= 0} onClick={() => travel(-1)}>
        <ArrowLeft />
      </Btn>
      <Btn label="前进 (Ctrl+])" disabled={pos >= history.length - 1} onClick={() => travel(1)}>
        <ArrowRight />
      </Btn>
    </div>
  )
  const newChat = (
    <button className="navRow" onClick={() => create()} data-tip="新建对话 (Ctrl+Shift+O)">
      <SquarePen />
      新建对话
    </button>
  )
  const left = (
    <aside className="sidebar" style={{ width: small ? Math.min(300, vw - 50) : sw }}>
      <div className="topLeft">{navTools}</div>
      <nav>
        {newChat}
        <button className="navRow" onClick={() => open('search')} data-tip="搜索 (Ctrl+K)">
          <Search />
          搜索
        </button>
      </nav>
      <div className="folders">
        {chats.some((c) => c.pin && !c.archived) && (
          <div className="pins">
            <div className="caption">已置顶</div>
            {chats.filter((c) => c.pin && !c.archived).map(item)}
          </div>
        )}
        <div className="caption">
          项目
          <div className="spacer" />
          <Btn label="刷新当前项目" disabled={!cwd} onClick={() => void d.reload()}>
            <RefreshCw size={14} />
          </Btn>
          <Btn label="添加项目" onClick={choose}>
            <FolderPlus size={16} />
          </Btn>
        </div>
        {projects.map((p) => {
          const grouped = chats.filter((t) => t.cwd === p && !t.pin && !t.archived)
          const hidden = fold.includes(p)
          return (
            <section key={p} className="folder">
              <div className="prRow">
                <button
                  className="prName"
                  title={p}
                  onClick={() => collapse(hidden ? fold.filter((x) => x !== p) : [...fold, p])}
                  aria-expanded={!hidden}
                >
                  <Folder className="foldIcon" size={16} />
                  {hidden ? (
                    <ChevronRight className="arr" size={15} />
                  ) : (
                    <ChevronDown className="arr" size={15} />
                  )}
                  <span className="ell">
                    {projects.some((x) => x !== p && nameOf(x) === nameOf(p)) ? p : nameOf(p)}
                  </span>
                </button>
                <Btn label={'在 ' + nameOf(p) + ' 中新建对话'} cl="addThread" onClick={() => create(p)}>
                  <SquarePen size={15} />
                </Btn>
              </div>
              {!hidden && grouped.map(item)}
              {!hidden && !grouped.length && (
                <button className="noChat" onClick={() => create(p)}>
                  新建对话
                </button>
              )}
              {!hidden && d.lists[p]?.warning && (
                <div className="caption listWarning" title={d.lists[p].warning}>
                  {d.lists[p].warning}
                </div>
              )}
              {!hidden && !!d.loadErrors[p] && (
                <button className="noChat" onClick={() => create(p)}>
                  历史暂不可用
                </button>
              )}
            </section>
          )
        })}
      </div>
      <footer>
        <button className="navRow" onClick={() => open('settings')}>
          <Settings />
          设置
        </button>
      </footer>
      {!small && (
        <div
          className="resize sizer"
          onPointerDown={(e) => resize(e, 'side')}
          onDoubleClick={() => sideWidth(264)}
        />
      )}
    </aside>
  )
  const status =
    sending ||
    (connection && '未连接') ||
    (mine ? statusOf(mine) : current.occupied ? '其他会话占用中 · 只读' : sessionId ? '只读预览' : '')
  const shell = d.sandbox
  const shellEnabled = shell?.state === 'on' || (!shell && mine?.desktop.sandbox)
  const shellUnavailable = shell?.state === 'unavailable'
  const shellLabel =
    d.changingShell || (!shell && !busy)
      ? '沙箱 · 检测中'
      : !shell && !mine
        ? '沙箱 · 待确认'
        : shellUnavailable
          ? '沙箱 · 不可用'
          : shellEnabled
            ? '沙箱 · 已启用'
            : 'Shell · 宿主机'
  const notice = (
    <>
      {d.error && (
        <div className="notice" role="alert">
          {d.error} <button onClick={() => d.setError('')}>关闭</button>
        </div>
      )}
      {connection && (
        <p className="notice" role="alert">
          {connection}
        </p>
      )}
      {d.unknown && (
        <p className="notice" role="alert">
          {d.unknown}{' '}
          <button onClick={d.verified} disabled={busy || !!connection}>
            已核对结果
          </button>
        </p>
      )}
      {d.unsaved && <p className="notice">本地存储不可用，草稿仅在本窗口保留。</p>}
      {d.loadErrors[cwd] && (
        <p className="notice">
          {d.loadErrors[cwd]} <button onClick={() => void d.reload()}>刷新</button>
        </p>
      )}
    </>
  )
  const composer = (
    <div className="writerArea">
      {!bottom && !blank && (
        <Btn
          cl="jumpEnd"
          label="回到底部"
          onClick={() => {
            const el = scroller.current!
            follow.current = true
            near(true)
            delete savedScroll.current[id]
            el.scrollTop = el.scrollHeight
          }}
        >
          <ArrowDown size={17} />
        </Btn>
      )}
      {job && !mine && (
        <button className="elsewhere" onClick={() => go(job)}>
          <span className="ell">
            {statusOf(job)} · {nameOf(job.cwd)} · {running?.title}
          </span>
          返回 <ArrowUpRight size={14} />
        </button>
      )}
      {notice}
      {shellUnavailable && !d.changingShell && (
        <div className="notice" role="alert">
          {shell.detail}
          {!shell.configError && ' 已阻止发送，请重新检测或明确关闭沙箱。'}
        </div>
      )}
      {busy && !!draft.trim() && <div className="hint">草稿已保留，请在任务结束后发送。</div>}
      {mine && d.confirmed && (
        <div className="hint" role="status">
          {d.confirmed}
        </div>
      )}
      {sessionId && !mine && (
        <div className="resume">
          <span>{current.occupied ? '另一端正在使用，当前只读。' : '发送消息会接续这段历史。'}</span>
          <button disabled={blocked} onClick={() => void run({ type: 'open' })}>
            接续会话
          </button>
        </div>
      )}
      <div
        className="composer"
        onClick={(e) => {
          if (e.target === e.currentTarget) writer.current?.focus()
        }}
      >
        <textarea
          key={id}
          ref={writer}
          rows={1}
          data-testid="compose"
          aria-label="发送消息"
          spellCheck={false}
          placeholder={
            busy ? '可写草稿，任务结束后再发送' : blank ? '请若存完成一项任务' : '询问后续问题'
          }
          value={draft}
          onChange={(e) => patch(id, { draft: e.target.value })}
          onKeyDown={(e) => {
            if (e.nativeEvent.isComposing || e.keyCode === 229) return
            if (e.key === 'Enter' && !e.shiftKey) {
              e.preventDefault()
              send()
            }
            if (e.key === 'ArrowUp' && !draft) {
              const last = [...messages].reverse().find((m) => m.role === 'user' && !m.contentTruncated)
              if (last) {
                e.preventDefault()
                reuse(last.content)
              }
            }
          }}
        />
        <div className="writerTools">
          {blocked || (mine && !mine.capabilities.permissions) ? (
            <span className="pill">
              <Shield size={15} />
              <span>
                {mine?.permissionMode ? (modes[mine.permissionMode] ?? mine.permissionMode) : '权限模式'}
              </span>
            </span>
          ) : (
            <Pop
              cls="pill access"
              label="权限模式"
              up
              button={
                <>
                  <Shield size={15} />
                  <span>
                    {mine?.permissionMode
                      ? (modes[mine.permissionMode] ?? mine.permissionMode)
                      : '权限模式'}
                  </span>
                  <ChevronDown size={12} />
                </>
              }
            >
              <div className="menuTitle">权限模式</div>
              <Pick
                values={Object.values(modes)}
                chosen={Object.keys(modes).indexOf(mine?.permissionMode ?? '')}
                choose={(i) => void run({ type: 'permission', mode: Object.keys(modes)[i] })}
              />
              <hr />
              <div className="menuHelp">
                {mine ? '全权放行会跳过普通确认。' : '选择后将启动会话。直接发送沿用引擎配置。'}
              </div>
            </Pop>
          )}
          <div className="spacer" />
          {mine?.model && (
            <>
              <UsageRing key={mine.instanceId} usage={mine.desktop.usage} />
              <span className="pill model ell" title={mine.model}>
                {mine.model}
              </span>
            </>
          )}
          {mine && busy ? (
            <Btn
              cl="send busy"
              label="停止任务"
              disabled={!!sending || !!connection || mine.desktop.phase === 'stopping'}
              onClick={() => void run({ type: 'stop', turnId: mine.desktop.turnId })}
            >
              <Square size={12} fill="currentColor" />
            </Btn>
          ) : (
            <Btn cl="send" label="发送" disabled={!draft.trim() || blocked} onClick={send}>
              <ArrowUp size={19} strokeWidth={2.2} />
            </Btn>
          )}
        </div>
      </div>
      <div className="statusline">
        <Pop
          cls="pill"
          up
          width={320}
          label="本地环境"
          button={
            <>
              <Monitor size={14} />
              <span>{nameOf(cwd)}</span>
              <ChevronDown size={11} />
            </>
          }
        >
          <div className="menuTitle">项目目录</div>
          <div className="menuHelp selectable">{cwd}</div>
          {branch && <div className="menuHelp">当前分支 · {branch}</div>}
          {mine && !shellUnavailable && <div className="menuHelp">{locationOf(mine)}</div>}
        </Pop>
        {branch && (
          <span className="pill" title={branch}>
            <GitBranch size={14} />
            <span>{branch}</span>
          </span>
        )}
        <div className="spacer" />
        {shellUnavailable && !shell.configError && !d.sandboxLocked ? (
          <Pop
            cls="execution sandboxButton unavailable"
            label={shellLabel}
            button={
              <>
                {shellLabel}
                <ChevronDown size={12} />
              </>
            }
            up
            end
            width={246}
          >
            <div className="menuTitle">本项目的受管 Shell</div>
            <button onClick={() => void d.changeSandbox(true)}>重新检测</button>
            <button onClick={() => void d.changeSandbox(false)}>关闭沙箱并使用宿主机</button>
          </Pop>
        ) : (
          <button
            className={'execution sandboxButton' + (shellEnabled ? ' enabled' : '')}
            aria-label={shellLabel}
            aria-pressed={!!shellEnabled}
            disabled={d.sandboxLocked || !shell || shell.configError}
            data-tip={
              shell?.configError
                ? shell.detail
                : busy
                  ? '任务结束后可切换受管 Shell 执行位置'
                  : (shellEnabled ? '关闭本项目的 Shell 沙箱，改用宿主机' : '开启本项目的 Shell 沙箱') +
                    '，不改变审批模式'
            }
            onClick={() => void d.changeSandbox(!shellEnabled)}
          >
            {d.changingShell ? <LoaderCircle size={13} className="spin" /> : <Shield size={13} />}
            {shellLabel}
          </button>
        )}
        <span className="ell phase" role="status" title={status}>
          {status}
        </span>
      </div>
    </div>
  )
  const found = chats.filter(
    (c) =>
      !c.archived &&
      [c.title, c.cwd, c.sessionId].join(' ').toLowerCase().includes(q.trim().toLowerCase()),
  )
  const archived = chats.filter((c) => c.archived)
  const headings: Record<string, string> = {
    rename: '重命名对话',
    search: '搜索会话',
    settings: '设置',
    archive: '已归档的对话',
    keys: '键盘快捷键',
  }
  const overlay = modal && (
    <div
      className="shade"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) dialog('')
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label={headings[modal]}
        className={'dialog ' + modal}
        onKeyDown={(e) => {
          if (e.key === 'Tab') {
            const els = e.currentTarget.querySelectorAll<HTMLElement>(
              'button:not(:disabled),input,[tabindex="0"]',
            )
            if (!e.shiftKey && document.activeElement === els[els.length - 1]) {
              e.preventDefault()
              els[0].focus()
            }
            if (e.shiftKey && document.activeElement === els[0]) {
              e.preventDefault()
              els[els.length - 1].focus()
            }
          }
        }}
      >
        <header>
          <h3>{headings[modal]}</h3>
          <Btn label="关闭" onClick={() => dialog('')}>
            <X size={18} />
          </Btn>
        </header>
        {modal === 'search' && (
          <>
            <label className="searchBox">
              <Search size={18} />
              <input
                placeholder="搜索项目、会话标题或编号"
                autoFocus
                value={q}
                onChange={(e) => query(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && !e.nativeEvent.isComposing && found.length) go(found[0])
                }}
              />
            </label>
            <div className="results">
              {found.map((c) => (
                <button onClick={() => go(c)} key={c.id}>
                  <MessageSquare />
                  <span className="ell">{c.title}</span>
                  <small className="ell" title={c.cwd}>
                    {nameOf(c.cwd)}
                  </small>
                </button>
              ))}
              {!found.length && <p>没有匹配的会话</p>}
            </div>
          </>
        )}

        {modal === 'rename' && (
          <form
            onSubmit={(e) => {
              e.preventDefault()
              if (q.trim()) {
                patch(renameId, { title: q.trim() })
                dialog('')
              }
            }}
          >
            <input
              className="text"
              maxLength={90}
              autoFocus
              onFocus={(e) => e.target.select()}
              value={q}
              onChange={(e) => query(e.target.value)}
            />
            <p>仅更改这台电脑上的显示名称。</p>
            <div className="formFoot">
              <button type="button" onClick={() => dialog('')}>
                取消
              </button>
              <button className="dark" disabled={!q.trim()}>
                保存
              </button>
            </div>
          </form>
        )}
        {modal === 'settings' && (
          <>
            <div className="setting">
              对话字号
              <div className="segment">
                {['小', '默认', '大'].map((v, i) => (
                  <button key={v} aria-pressed={i === size} onClick={() => font(i)}>
                    {v}
                  </button>
                ))}
              </div>
            </div>
            <div className="setting">
              默认展开新对话的工具过程
              <button
                role="switch"
                aria-label="默认展开工具"
                aria-checked={unfold}
                onClick={() => foldAll(!unfold)}
              />
            </div>
            <div className="setting learning">
              <div>
                受控学习
                <p id="learning-hint">
                  自动提炼有依据的项目经验，可能增加模型调用。每次启动引擎最多分析 6 次，每次最多提炼 2 条。
                  {active && active.desktop.controlledLearning !== d.learning
                    ? `当前引擎的受控学习仍为${d.learning ? '关闭' : '开启'}状态，下次启动引擎时生效。`
                    : '下次启动引擎时生效。'}
                </p>
              </div>
              <button
                role="switch"
                aria-label="受控学习"
                aria-describedby="learning-hint"
                aria-checked={d.learning}
                onClick={() => {
                  if (!d.changeLearning(!d.learning)) toast('无法保存，受控学习设置未更改')
                }}
              />
            </div>
            <button className="lineBtn" onClick={() => open('archive')}>
              <Archive />
              已归档的对话
              <ChevronRight />
            </button>
            <button className="lineBtn" onClick={() => open('keys')}>
              <Keyboard />
              键盘快捷键
              <ChevronRight />
            </button>
            <div className="setting">
              若存桌面版
              <small>v{version}</small>
            </div>
          </>
        )}
        {modal === 'archive' && (
          <div className="results">
            {archived.map((c) => (
              <button key={c.id} onClick={() => archive(c)}>
                <ArchiveRestore />
                <span className="ell">{c.title}</span>
                <small>恢复</small>
              </button>
            ))}
            {!archived.length && <p>暂无已归档的对话</p>}
          </div>
        )}
        {modal === 'keys' &&
          shortcutKeys.map(([name, k]) => (
            <div className="setting" key={k}>
              {name}
              <kbd>{k}</kbd>
            </div>
          ))}
      </div>
    </div>
  )
  return (
    <div
      className={
        'app ' +
        (host ? 'native ' : '') +
        (drawer ? 'focusReview ' : '') +
        (review ? 'reviewing ' : '') +
        (sideVisible ? 'withSide' : 'withoutSide')
      }
      style={{ '--bodySize': [14, 16, 18][size] + 'px' } as CSSProperties}
    >
      {small && sideVisible && <div className="scrim" onClick={() => showSide(false)} />}
      {sideVisible && left}
      {host && (
        <div className="winControls">
          <Btn label="最小化" onClick={host.minimize}>
            <Minus size={15} />
          </Btn>
          <Btn label={maximized ? '还原' : '最大化'} onClick={host.toggleMaximize}>
            {maximized ? <Copy size={14} style={{ transform: 'scaleX(-1)' }} /> : <Square size={12} />}
          </Btn>
          <Btn label="关闭窗口" onClick={host.close}>
            <X size={16} />
          </Btn>
        </div>
      )}
      <main>
        <header className="bar">
          {(!sideVisible || small) && navTools}
          {(!sideVisible || small) && (
            <Btn label="新建对话" onClick={() => create()}>
              <SquarePen size={17} />
            </Btn>
          )}
          <span className="title ell" onDoubleClick={() => sessionId && open('rename', current)}>
            {current.title}
          </span>
          {sessionId && (
            <Pop cls="ico hDots" label="对话选项" button={<MoreHorizontal size={17} />} width={162}>
              {threadMenu(current)}
            </Pop>
          )}
          <div className="spacer" />

          {!!files.length && (
            <button className="statBtn" title="查看本轮改动" onClick={() => reviewToggle()}>
              <Delta files={files} />
            </button>
          )}
          {mine && (
            <Btn label="执行记录 (Ctrl+J)" cl={out ? 'lit' : ''} onClick={() => showOut(!out)}>
              <Terminal size={17} />
            </Btn>
          )}
          {hasReview && (
            <Btn label="审查改动 (Ctrl+Shift+G)" cl={review ? 'lit' : ''} onClick={() => reviewToggle()}>
              <PanelRight size={17} />
            </Btn>
          )}
        </header>
        {blank ? (
          <div className="emptyPage">
            <div className="welcome">
              <Logo size={39} />
              <h1>今天想做点什么？</h1>
              {cwd ? (
                <Pop
                  cls="projectMenu"
                  width={288}
                  label="切换项目"
                  button={
                    <>
                      <Folder size={17} />
                      <span className="ell" title={cwd}>
                        {nameOf(cwd)}
                      </span>
                      <ChevronDown size={15} />
                    </>
                  }
                >
                  {projects.map((p) => (
                    <button key={p} onClick={() => create(p)} title={p}>
                      <Folder />
                      <span className="ell">{p}</span>
                      {p === cwd && <Check style={{ marginLeft: 'auto' }} />}
                    </button>
                  ))}
                  <hr />
                  <button onClick={choose}>
                    <Plus />
                    添加项目
                  </button>
                </Pop>
              ) : d.ready ? (
                <button className="projectMenu" onClick={choose}>
                  <FolderPlus size={17} />
                  选择项目目录
                </button>
              ) : (
                <span className="hint">正在打开工作区…</span>
              )}
            </div>
            {cwd ? composer : notice}
          </div>
        ) : (
          <>
            <div
              className="scroll"
              key={id}
              ref={scroller}
              onScroll={(e) => {
                const el = e.currentTarget
                if (!el.clientHeight) return
                const at = el.scrollHeight - el.clientHeight - el.scrollTop < 40
                follow.current = at
                near(at)
                if (at) delete savedScroll.current[id]
                else savedScroll.current[id] = el.scrollTop
              }}
            >
              <div className="column">
                {mine?.pagination.hasMore && (
                  <button
                    disabled={paging || !!connection}
                    className="elsewhere"
                    onClick={() => void earlier()}
                  >
                    加载更早消息
                  </button>
                )}
                {!mine && d.history?.warning && <p className="notice">{d.history.warning}</p>}
                {!mine && !messages.length && (
                  <p className="hint">
                    {d.history
                      ? '没有可展示的历史消息'
                      : d.loadErrors[cwd]
                        ? '历史暂不可用'
                        : '正在读取历史…'}
                  </p>
                )}
                <Conversation
                  key={mine?.instanceId ?? id}
                  messages={messages}
                  finished={d.finished}
                  snapshot={mine}
                  unfold={unfold}
                  toast={toast}
                  reuse={reuse}
                />
                {mine && (
                  <Live
                    key={mine.instanceId + mine.attention?.id}
                    snapshot={mine}
                    disabled={!!sending || !!connection}
                    run={run}
                  />
                )}
                {hasReview && (
                  <div className="reviewSummary">
                    {files.length > 0 ? (
                      <ReviewCard files={files} open={reviewToggle} sel={review} />
                    ) : (
                      <button className="see" onClick={() => reviewToggle()}>
                        {review ? '关闭审查' : '审查'}
                      </button>
                    )}
                    {changes?.unavailable || changes?.warnings.length ? (
                      <p className="notice">
                        {changes.unavailable || '本轮对比范围有限，请打开审查查看详情。'}
                      </p>
                    ) : changes && !files.length ? (
                      <span className="hint"> 可比范围内暂无文件变化</span>
                    ) : null}
                  </div>
                )}
              </div>
            </div>
            {composer}
          </>
        )}
        {out && mine && (
          <div className="output">
            <div>
              <Terminal size={15} />
              执行记录<span>仅最近事件，较早的记录可能已移除</span>
              <div className="spacer" />
              <Btn label="关闭执行记录" onClick={() => showOut(false)}>
                <X size={15} />
              </Btn>
            </div>
            {mine.tasks.length > 0 && (
              <details className="receiptLog" open>
                <summary>受管任务 · {mine.tasks.length} 项</summary>
                {mine.tasks.map((entry, i) => {
                  const task = entry as Record<string, unknown>
                  return (
                    <pre key={String(task.runId ?? task.id ?? i)}>
                      {[task.description, task.status, task.runId ?? task.id, task.progress, task.result]
                        .filter(Boolean)
                        .map(String)
                        .join('\n')}
                    </pre>
                  )
                })}
              </details>
            )}
            {mine.receipts.length > 0 && (
              <details className="receiptLog">
                <summary>输入回执 · {mine.receipts.length} 条</summary>
                {mine.receipts.map((r) => (
                  <pre key={r.id}>
                    {receiptNames[r.status] ?? r.status} · {r.id}
                    {'\n'}
                    {r.text}
                  </pre>
                ))}
              </details>
            )}
            {mine.events.map((event) => (
              <pre key={event.id}>
                {new Date(event.at).toLocaleTimeString()} · {event.kind}
                {'\n'}
                {event.text}
              </pre>
            ))}
            {!mine.events.length && <pre>尚无事件记录</pre>}
          </div>
        )}
      </main>
      {review && (
        <div className="reviewSlot" style={{ width: drawer ? '100%' : area }}>
          {!drawer && (
            <div
              className="resize reviewResize"
              onPointerDown={(e) => resize(e, 'review')}
              onDoubleClick={() => width(Math.round(vw * 0.43))}
            />
          )}
          <Review
            key={reviewKey}
            change={changes}
            refresh={mine?.desktop.turnId ? d.compare : undefined}
            refreshing={d.refreshing}
            files={files}
            expanded={full}
            onExpand={() => grow(!full)}
            onClose={() => {
              showReview('')
              grow(false)
            }}
          />
        </div>
      )}
      {overlay}
      <CloseConfirmation />
      {msg && (
        <div className="toast" role="status">
          {msg}
        </div>
      )}
    </div>
  )
}
function CloseConfirmation() {
  const [{ id, unresolved, canRelease }, setStatus] = state({
    id: '',
    unresolved: false,
    canRelease: false,
  })
  const box = useRef<HTMLDialogElement>(null)
  useLayoutEffect(() => {
    if (id) box.current?.showModal()
  }, [id])
  useEffect(
    () =>
      host.onClosing((id: string, unresolved: boolean, canRelease: boolean) => {
        setStatus({ id, unresolved, canRelease })
      }),
    [],
  )
  function choose(stop: boolean) {
    host.respondClosing(id, stop)
    box.current?.close()
  }
  return (
    <dialog
      className="closePrompt"
      ref={box}
      aria-labelledby="closeTitle"
      onKeyDown={(e) => e.stopPropagation()}
      onCancel={(e) => {
        e.preventDefault()
        choose(false)
      }}
    >
      <h3 id="closeTitle">{unresolved ? '任务状态未确认' : '任务正在进行，要停止并退出吗？'}</h3>
      <p>
        {unresolved
          ? canRelease
            ? '将保留恢复记录并释放会话。请在终端核对未决结果。'
            : '仍有执行器尚未确认退出，请保留现场并核对执行记录。'
          : '若存会等待受管任务结束。已经写入的改动会保留。'}
      </p>
      <div className="formFoot">
        <button onClick={() => choose(false)}>{unresolved ? '返回核对' : '继续任务'}</button>
        <button className="dark" disabled={unresolved && !canRelease} onClick={() => choose(true)}>
          {unresolved ? '保留记录并退出' : '停止并退出'}
        </button>
      </div>
    </dialog>
  )
}
createRoot(document.getElementById('root')!).render(<App />)
