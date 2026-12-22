import React, { useState, useLayoutEffect, useRef, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { Activity, Work, Truncated } from './Activity'
import { ChevronDown, Copy, Pencil, FileCode2, Check } from 'lucide-react'
import { locationOf, type Message, type Snapshot, type Action, type FinishedTurn } from './model'
import { stats, type ChangedFile } from './Review'
import logo from '../assets/ruocun.ico'

export function Logo({ size = 21 }: { size?: number }) {
  return <img src={logo} width={size} height={size} alt="若存" draggable={false} />
}
export function Btn({
  label,
  children,
  cl = '',
  ...props
}: { label: string; children: ReactNode; cl?: string } & React.ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <button type="button" className={'ico ' + cl} aria-label={label} data-tip={label} {...props}>
      {children}
    </button>
  )
}
export function Pop({
  label,
  button,
  children,
  cls = '',
  up = false,
  end = false,
  width = 205,
  dialogLabel,
}: {
  label: string
  button: ReactNode
  children: ReactNode
  cls?: string
  up?: boolean
  end?: boolean
  width?: number
  dialogLabel?: string
}) {
  const [open, set] = useState(false),
    anchor = useRef<HTMLButtonElement>(null),
    node = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    if (!open) return
    const d = node.current!,
      b = anchor.current!,
      composer = dialogLabel ? b.closest('.composer') : null
    const position = () => {
      const r = b.getBoundingClientRect()
      const top = composer?.getBoundingClientRect().top ?? r.top
      const x = end ? r.right - d.offsetWidth : r.left,
        y = up ? top - d.offsetHeight - (composer ? 8 : 6) : r.bottom + 5
      d.style.top = Math.max(7, Math.min(y, innerHeight - d.offsetHeight - 8)) + 'px'
      d.style.left = Math.max(8, Math.min(x, innerWidth - d.offsetWidth - 8)) + 'px'
    }
    position()
    // 结算回执、草稿换行都可能改变高度，详情浮层避开输入区。
    const observer = dialogLabel ? new ResizeObserver(position) : null
    observer?.observe(d)
    if (composer) observer?.observe(composer)
    if (dialogLabel) d.focus({ preventScroll: true })
    const down = (e: Event) => {
      if (!d.contains(e.target as Node) && !b.contains(e.target as Node)) set(false)
    }
    const key = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopImmediatePropagation()
        set(false)
        b.focus()
      }
    }
    const close = () => set(false)
    window.addEventListener('pointerdown', down, true)
    window.addEventListener('keydown', key, true)
    window.addEventListener('resize', close)
    window.addEventListener('scroll', down, true)
    return () => {
      observer?.disconnect()
      window.removeEventListener('pointerdown', down, true)
      window.removeEventListener('keydown', key, true)
      window.removeEventListener('resize', close)
      window.removeEventListener('scroll', down, true)
    }
  }, [open, dialogLabel, end, up])
  return (
    <>
      <button
        ref={anchor}
        aria-label={label}
        data-tip={label}
        aria-haspopup={dialogLabel ? 'dialog' : 'menu'}
        aria-expanded={open}
        onClick={() => set(!open)}
        className={cls}
      >
        {button}
      </button>
      {open &&
        createPortal(
          <div
            className="popover"
            role={dialogLabel ? 'dialog' : 'menu'}
            aria-label={dialogLabel}
            tabIndex={dialogLabel ? -1 : undefined}
            style={{ width }}
            ref={node}
            onClick={(e) => {
              if ((e.target as HTMLElement).closest('button')) set(false)
              e.stopPropagation()
            }}
          >
            {children}
          </div>,
          document.body,
        )}
    </>
  )
}
export function Pick({
  values,
  chosen,
  choose,
}: {
  values: string[]
  chosen: number
  choose: (i: number) => void
}) {
  return (
    <>
      {values.map((v, i) => (
        <button
          key={v}
          className="option"
          role="menuitemradio"
          aria-checked={chosen === i}
          onClick={() => choose(i)}
        >
          {v}
          {chosen === i && <Check size={15} />}
        </button>
      ))}
    </>
  )
}
export function Inline({ s }: { s: string }) {
  return (
    <>
      {s
        .split(/(`[^`\n]+`|\*\*[^*]+?\*\*)/g)
        .map((p, i) =>
          p.startsWith('`') && p.endsWith('`') && p.length > 1 ? (
            <code key={i}>{p.slice(1, -1)}</code>
          ) : p.startsWith('**') && p.endsWith('**') ? (
            <strong key={i}>{p.slice(2, -2)}</strong>
          ) : (
            p
          ),
        )}
    </>
  )
}
function Prose({ s }: { s: string }) {
  return (
    <div className="prose">
      {s.split('\n\n').map((p, i) =>
        p.startsWith('- ') ? (
          <ul key={i}>
            {p.split('\n').map((v, j) => (
              <li key={j}>
                <Inline s={v.replace(/^- /, '')} />
              </li>
            ))}
          </ul>
        ) : (
          <p key={i}>
            <Inline s={p} />
          </p>
        ),
      )}
    </div>
  )
}
export function Delta({ files }: { files: ChangedFile[] }) {
  const v = stats(files)
  if (v.limited) return <span className="hint">统计不完整</span>
  return (
    <span className="delta">
      <span>+{v.added}</span>
      <span>−{v.removed}</span>
    </span>
  )
}

type Notice = (text: string) => void
function copy(text: string, toast: Notice) {
  navigator.clipboard.writeText(text).then(
    () => toast('已复制'),
    () => toast('请选中文字，按 Ctrl+C 复制'),
  )
}
export function Conversation({
  messages,
  finished,
  snapshot,
  unfold,
  toast,
  reuse,
}: {
  messages: Message[]
  finished?: ReadonlyMap<string, FinishedTurn>
  snapshot: Snapshot | null
  unfold: boolean
  toast: Notice
  reuse: Notice
}) {
  const items: ReactNode[] = []
  const current = snapshot?.desktop.progress
  let hasCurrent = false
  let inProgress = false
  let tools: Message[] = []
  function flush() {
    if (tools.length)
      items.push(<Work key={'work' + (tools[0].index ?? items.length)} rows={tools} unfold={unfold} />)
    tools = []
  }
  for (const [n, m] of messages.entries()) {
    const i = m.index ?? n
    if (m.role === 'user') {
      flush()
      items.push(
        <div key={i} className="userRow">
          <div className="userOps">
            <Btn label="复制消息" onClick={() => copy(m.content, toast)}>
              <Copy size={14} />
            </Btn>
            {!m.contentTruncated && (
              <Btn label="放入输入框" onClick={() => reuse(m.content)}>
                <Pencil size={14} />
              </Btn>
            )}
          </div>
          <div className="bubble">
            {m.content}
            <Truncated message={m} />
          </div>
        </div>,
      )
      const live = current && current.inputId === m.inputId && current.turnId === snapshot?.desktop.turnId
      if (live) hasCurrent = true
      const prior = m.inputId ? finished?.get(m.inputId) : undefined
      const progress = live ? current : prior
      inProgress = !!progress
      if (progress) {
        // 只能从这条用户输入之后的当前投影提取工具详情，不回放上一会话的原文。
        let end = n + 1
        while (end < messages.length && messages[end].role !== 'user') end++
        items.push(
          <Activity
            key={progress.turnId}
            Prose={Prose}
            turn={progress}
            phase={live && snapshot ? snapshot.desktop.phase : (prior?.phase ?? 'done')}
            snapshot={live ? (snapshot ?? undefined) : undefined}
            rows={messages.slice(n + 1, end)}
            unfold={unfold}
          />,
        )
      }
    } else {
      if (m.role !== 'tool' && (m.content || m.contentTruncated || m.toolCallsTruncated)) {
        flush()
        items.push(
          <div className="assistant" key={i}>
            <div className="response">
              <Prose s={m.content} />
              <Truncated message={m} />
            </div>
            {!m.toolCalls?.length && m.content && (
              <div className="feedback">
                <Btn label="复制回复" onClick={() => copy(m.content, toast)}>
                  <Copy />
                </Btn>
              </div>
            )}
          </div>,
        )
      }
      if (!inProgress && (m.toolCalls?.length || m.role === 'tool')) tools.push(m)
    }
  }
  flush()
  // 长任务的输入行可能已移出尾页。只显示引擎确认的当前进展，不猜测工具属于哪轮。
  if (!hasCurrent && current && snapshot && current.turnId === snapshot.desktop.turnId) {
    items.push(
      <Activity
        key={current.turnId}
        Prose={Prose}
        turn={current}
        phase={snapshot.desktop.phase}
        snapshot={snapshot}
        rows={[]}
        unfold={unfold}
      />,
    )
  }
  return <article className="turn">{items}</article>
}

export function Live({
  snapshot: s,
  disabled,
  run,
}: {
  snapshot: Snapshot
  disabled: boolean
  run: (a: Action) => void
}) {
  const [answer, set] = useState('')
  const p = s.attention
  const approval = p?.kind === 'approval'
  const requests = p?.requests ?? []
  const complete =
    requests.length > 0 && requests.every((r) => r.summary?.trim() && r.toolName && r.cwd?.trim())
  const replyable =
    !!p?.id && p.replyable && s.capabilities.answer && s.desktop.busy && s.desktop.phase === 'running'
  const send = (decision?: 'allow' | 'deny') => {
    if (!replyable || disabled || !p?.id) return
    run(
      decision
        ? { type: 'answer', promptId: p.id, decision }
        : { type: 'answer', promptId: p.id, text: answer },
    )
  }
  return (
    <article className="turn live">
      {s.live && s.desktop.busy && (
        <div className="response stream">
          <small className="hint">实时输出 · 仅最近片段</small>
          <Prose s={s.live} />
        </div>
      )}
      {p && (
        <div className="approval">
          <strong>{approval ? '是否允许若存执行以下操作？' : '若存需要你回答'}</strong>
          {approval && requests.length ? (
            requests.map((r, i) => (
              <pre key={r.id}>
                <bdi>
                  {i + 1}. {r.toolName}
                  {'\n'}
                  工作目录 {r.cwd || '未核实'}
                  {'\n'}
                  {r.summary}
                </bdi>
              </pre>
            ))
          ) : (
            <pre>{p.text}</pre>
          )}
          <p>
            {approval ? '会话默认设置' : s.cwd} · {locationOf(s)}
          </p>
          {approval && <p>仅批准本批 {requests.length} 项操作一次，执行位置以各项说明为准。</p>}
          {!replyable ? (
            <p>当前请求不可在此回答。</p>
          ) : approval ? (
            <>
              {!complete && <p>操作内容不完整，请拒绝本次请求。</p>}
              <div>
                <button disabled={disabled} onClick={() => send('deny')}>
                  拒绝
                </button>
                <button className="dark" disabled={disabled || !complete} onClick={() => send('allow')}>
                  允许本次
                </button>
              </div>
            </>
          ) : p.kind === 'question' ? (
            <>
              <textarea
                aria-label="回答问题"
                placeholder="输入回答"
                value={answer}
                maxLength={16000}
                onChange={(e) => set(e.target.value)}
              />
              <div>
                <button className="dark" disabled={disabled || !answer.trim()} onClick={() => send()}>
                  提交回答
                </button>
              </div>
            </>
          ) : (
            <p>请在终端核对请求类型。</p>
          )}
        </div>
      )}
      {s.error && <p className="notice">{s.error}</p>}
      {s.desktop.warning && <p className="notice">{s.desktop.warning}</p>}
    </article>
  )
}
export function ReviewCard({
  files,
  open,
  sel,
}: {
  files: ChangedFile[]
  open: (path?: string) => void
  sel: boolean
}) {
  const [expanded, set] = useState(innerHeight >= 780 && innerWidth > 1024)
  return (
    <div className="changeCard">
      <div className="changeLine">
        <button className="changeLabel" onClick={() => open()}>
          <span>{files.length} 个文件已更改</span>
          <Delta files={files} />
        </button>
        <Btn
          label={expanded ? '折叠文件' : '展开文件'}
          aria-expanded={expanded}
          onClick={() => set(!expanded)}
        >
          <ChevronDown size={14} style={{ transform: expanded ? 'rotate(180deg)' : '' }} />
        </Btn>
        <div className="spacer" />
        <button className="see" onClick={() => open()}>
          {sel ? '关闭审查' : '审查'}
        </button>
      </div>
      {expanded &&
        files.map((f) => (
          <button className="changeFile" key={f.path} onClick={() => open(f.path)}>
            <FileCode2 size={15} />
            <span className="ell">
              <span className="fileDir">{f.path.slice(0, f.path.lastIndexOf('/') + 1)}</span>
              {f.path.slice(f.path.lastIndexOf('/') + 1)}
            </span>
            <Delta files={[f]} />
          </button>
        ))}
    </div>
  )
}
