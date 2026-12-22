import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  Check,
  ChevronDown,
  ChevronRight,
  ChevronsDownUp,
  ChevronsUpDown,
  Columns2,
  Copy,
  FileCode2,
  Files,
  Maximize2,
  Minimize2,
  Rows2,
  RefreshCw,
  WrapText,
  X,
} from 'lucide-react'
import './review.css'
import type { Changes } from './model'

export type ChangedFile = {
  path: string
  before: string
  after: string
  line?: number
  status?: 'added' | 'deleted' | 'modified'
}
type Counts = { added: number; removed: number; limited?: boolean }
type Line = { kind: 'same' | 'add' | 'del'; left?: number; right?: number; text: string }
type Pair = [Line | undefined, Line | undefined]
type Props = {
  files: ChangedFile[]
  change?: Changes
  refreshing: boolean
  refresh?: () => void
  onClose: () => void
  onExpand: () => void
  expanded: boolean
}

function lines(s: string) {
  return s ? s.replace(/\r\n?/g, '\n').replace(/\n$/, '').split('\n') : []
}

// 只为去掉共同首尾后的变化区建立矩阵。超限时明确省略，避免把近似行数计入统计。
function calculate(file: ChangedFile) {
  const { path, line = 1 } = file
  const a = lines(file.before)
  const b = lines(file.after)
  let start = 0,
    endA = a.length,
    endB = b.length
  while (start < endA && start < endB && a[start] === b[start]) ++start
  while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) {
    --endA
    --endB
  }
  const unified: Line[] = []
  const paired: Pair[] = []
  const height = endA - start,
    width = endB - start
  const info = { path, unified, paired, status: file.status }
  if ((height + 1) * (width + 1) > 2_000_000 || a.length + b.length > 6000) {
    return { ...info, added: 0, removed: 0, limited: true, note: '文件行数或变化范围过大，未计算行差异。' }
  }
  const lcs = Array.from({ length: height + 1 }, () => new Uint32Array(width + 1))
  for (let i = height - 1; i >= 0; --i) {
    for (let j = width - 1; j >= 0; --j) {
      lcs[i][j] =
        a[i + start] === b[j + start] ? 1 + lcs[i + 1][j + 1] : Math.max(lcs[i + 1][j], lcs[i][j + 1])
    }
  }
  let i = 0,
    j = 0
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && i < endA === j < endB && a[i] === b[j]) {
      const same: Line = { kind: 'same', left: line + i, right: line + j, text: a[i] }
      unified.push(same)
      paired.push([same, same])
      ++i
      ++j
      continue
    }
    const dels: Line[] = [],
      adds: Line[] = []
    while ((i < endA || j < endB) && (i === endA || j === endB || a[i] !== b[j])) {
      if (j === endB || (i < endA && lcs[i - start + 1][j - start] >= lcs[i - start][j - start + 1])) {
        dels.push({ kind: 'del', left: line + i, text: a[i++] })
      } else {
        adds.push({ kind: 'add', right: line + j, text: b[j++] })
      }
    }
    unified.push(...dels, ...adds)
    for (let k = 0; k < Math.max(dels.length, adds.length); ++k) paired.push([dels[k], adds[k]])
  }
  const note =
    !height && !width && file.before !== file.after
      ? '仅换行符或文件末尾换行发生变化。'
      : !a.length && !b.length
        ? '空文件'
        : ''
  return { ...info, added: width - lcs[0][0], removed: height - lcs[0][0], limited: false, note }
}

const cache = new WeakMap<ChangedFile, ReturnType<typeof calculate>>()
function compare(file: ChangedFile) {
  const saved = cache.get(file)
  if (saved) return saved
  const result = calculate(file)
  cache.set(file, result)
  return result
}

function sum(parts: Counts[]) {
  return parts.reduce(
    (acc, part) => ({
      added: acc.added + part.added,
      removed: acc.removed + part.removed,
      limited: !!(acc.limited || part.limited),
    }),
    { added: 0, removed: 0 },
  )
}

export function stats(files: ChangedFile[]): Counts {
  return sum(files.map(compare))
}

function Delta({ added, removed, limited }: Counts) {
  if (limited) return <span className="hint">统计不完整</span>
  return (
    <span className="rv-delta">
      <span>+{added}</span>
      <span>−{removed}</span>
    </span>
  )
}

const token =
  /(\/\/.*|#.*|\/\*.*?\*\/|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\x60[^\x60]*\x60|@[\w.]+|\b(?:public|protected|private|static|final|class|def|package|func|import|from|extends|implements|new|export|default|const|let|var|if|then|else|end|return|switch|case|for|while|in|of|is|not|and|or|try|except|finally|catch|throw|throws|void|int|long|boolean|async|await|function|interface|type|yield|assert|select|where|set|update|delete|insert|into)\b|\b(?:true|false|null|none|undefined|\d+(?:\.\d+)?)\b|\b\w+(?=\s*\())/gi

function paint(text: string) {
  if (text.length > 1400) return text
  return text.split(token).map((part, i) => {
    if (!(i % 2)) return part
    const style = /^[/#]/.test(part)
      ? 'comment'
      : /^["'\x60]/.test(part)
        ? 'string'
        : /^(?:true|false|null|none|undefined|\d)/i.test(part)
          ? 'literal'
          : !/^(?:if|for|while|catch|switch)$/i.test(part) && text.includes(part + '(')
            ? 'method'
            : 'keyword'
    return (
      <span key={i} className={'rv-' + style}>
        {part}
      </span>
    )
  })
}

function Row({ row, side }: { row?: Line; side?: 'left' | 'right' }) {
  if (!row) return <div className="rv-empty-line" />
  return (
    <div className={'rv-line rv-' + row.kind}>
      <span className="rv-nums" aria-hidden="true">
        {side !== 'right' && <span>{row.left}</span>}
        {side !== 'left' && <span>{row.right}</span>}
        <span>{row.kind === 'add' ? '+' : row.kind === 'del' ? '−' : ' '}</span>
      </span>
      <span className="rv-text">{paint(row.text)}</span>
    </div>
  )
}

function FileName({ path }: { path: string }) {
  const start = Math.max(path.lastIndexOf('/'), path.lastIndexOf('\\')) + 1
  return (
    <span className="rv-filename" title={path}>
      {start > 0 && (
        <span className="rv-dir">
          <bdi dir="ltr">{path.slice(0, start)}</bdi>
        </span>
      )}
      <span className="rv-base">{path.slice(start)}</span>
    </span>
  )
}

function Action({
  label,
  click,
  children,
  active,
}: {
  label: string
  click: () => void
  children: React.ReactNode
  active?: boolean
}) {
  return (
    <button
      type="button"
      className="rv-action"
      title={label}
      aria-label={label}
      aria-pressed={active}
      onClick={click}
    >
      {children}
    </button>
  )
}

export default function Review({ files, onClose, onExpand, expanded, change, refresh, refreshing }: Props) {
  const data = useMemo(() => files.map(compare), [files])
  const totals = sum(data)
  const [split, setSplit] = useState(false)
  const [wrap, setWrap] = useState(true)
  const large = () => data.filter((f) => f.unified.length > 500).map((f) => f.path)
  const [folded, setFolded] = useState<string[]>(large)
  const [open, setOpen] = useState(false)
  const [copy, setCopy] = useState<{ path: string; ok: boolean }>()
  const chooser = useRef<HTMLDivElement>(null)
  const list = useRef<HTMLDivElement>(null)
  const signature = files.map((f) => f.path).join('\n')
  const allFolded = data.every((f) => folded.includes(f.path))

  useEffect(() => {
    setFolded(large())
    setOpen(false)
    if (list.current) list.current.scrollTop = 0
  }, [signature])

  useEffect(() => {
    if (!open) return
    function outside(e: PointerEvent) {
      if (!chooser.current?.contains(e.target as Node)) setOpen(false)
    }
    function escape(e: KeyboardEvent) {
      if (e.key === 'Escape') {
        e.stopPropagation()
        setOpen(false)
        chooser.current?.querySelector('button')?.focus()
      }
    }
    document.addEventListener('pointerdown', outside)
    document.addEventListener('keydown', escape, true)
    return () => {
      document.removeEventListener('pointerdown', outside)
      document.removeEventListener('keydown', escape, true)
    }
  }, [open])

  useEffect(() => {
    if (!copy) return
    const id = window.setTimeout(() => setCopy(undefined), 1600)
    return () => window.clearTimeout(id)
  }, [copy])

  async function copyPath(path: string) {
    try {
      await navigator.clipboard.writeText(path)
      setCopy({ path, ok: true })
    } catch {
      const box = document.createElement('textarea')
      box.value = path
      box.style.cssText = 'position:fixed;left:-9999px'
      document.body.appendChild(box)
      box.select()
      let ok = false
      try {
        ok = document.execCommand('copy')
      } finally {
        box.remove()
        setCopy({ path, ok })
      }
    }
  }

  function jump(index: number) {
    setOpen(false)
    setFolded((old) => old.filter((p) => p !== data[index].path))
    requestAnimationFrame(() => {
      const section = list.current?.children[index] as HTMLElement | undefined
      section?.querySelector('button')?.focus({ preventScroll: true })
      section?.scrollIntoView({ block: 'start', behavior: 'auto' })
    })
  }

  return (
    <aside className="rv-root" aria-label="审查本轮改动">
      <div className="rv-head">
        <span className="rv-title">审查</span>
        <div className="rv-spacer" />
        <div className="rv-modes">
          <Action label="合并视图" active={!split} click={() => setSplit(false)}>
            <Rows2 size={15} />
          </Action>
          <Action label="并排视图" active={split} click={() => setSplit(true)}>
            <Columns2 size={15} />
          </Action>
        </div>
        <Action label="自动换行" active={wrap} click={() => setWrap((v) => !v)}>
          <WrapText size={16} />
        </Action>
        <span className="rv-divider" />
        <Action label={expanded ? '还原面板' : '放大面板'} click={onExpand}>
          {expanded ? <Minimize2 size={16} /> : <Maximize2 size={16} />}
        </Action>
        <Action label="关闭审查" click={onClose}>
          <X size={17} />
        </Action>
      </div>
      <div className="rv-intro">
        <div>
          <strong>本轮工作区变化</strong>
          {refresh && (
            <button
              className="rv-action"
              title="刷新变化"
              aria-label="刷新变化"
              onClick={refresh}
              disabled={refreshing}
            >
              <RefreshCw className={refreshing ? 'spin' : ''} size={14} />
            </button>
          )}
        </div>
        包含发送后你或其他程序同期保存的修改。
        {change?.warnings.map((w, i) => (
          <div className="notice" key={i}>
            {w}
          </div>
        ))}
      </div>
      {data.length ? (
        <>
          <div className="rv-toolbar">
            <div className="rv-chooser" ref={chooser}>
              <button
                className="rv-jump"
                type="button"
                aria-expanded={open}
                onClick={() => setOpen((v) => !v)}
              >
                {data.length} 个文件 <ChevronDown size={13} />
              </button>
              {open && (
                <div className="rv-dropdown">
                  {data.map((file, i) => (
                    <button type="button" key={file.path} onClick={() => jump(i)}>
                      <FileCode2 size={15} />
                      <FileName path={file.path} />
                      <Delta {...file} />
                    </button>
                  ))}
                </div>
              )}
            </div>
            <Delta {...totals} />
            <div className="rv-spacer" />
            <Action
              label={allFolded ? '全部展开' : '全部折叠'}
              click={() => setFolded(allFolded ? [] : data.map((f) => f.path))}
            >
              {allFolded ? <ChevronsUpDown size={16} /> : <ChevronsDownUp size={16} />}
            </Action>
          </div>
          <div className="rv-list" ref={list}>
            {data.map((file) => {
              const path = file.path,
                hidden = folded.includes(path)
              return (
                <section className="rv-file" key={path}>
                  <div className="rv-filebar">
                    <button
                      type="button"
                      className="rv-toggle"
                      aria-expanded={!hidden}
                      title={path}
                      onClick={() =>
                        setFolded((old) => (hidden ? old.filter((p) => p !== path) : [...old, path]))
                      }
                    >
                      {hidden ? <ChevronRight size={14} /> : <ChevronDown size={14} />}
                      <FileName path={path} />
                      {file.status && (
                        <small>{{ added: '新增', deleted: '删除', modified: '修改' }[file.status]}</small>
                      )}
                    </button>
                    {copy?.path === path && (
                      <span role="status" className="rv-copy-msg">
                        {copy.ok ? '已复制' : '复制失败'}
                      </span>
                    )}
                    <Action label="复制文件路径" click={() => copyPath(path)}>
                      {copy?.path === path && copy.ok ? <Check size={14} /> : <Copy size={13} />}
                    </Action>
                    <Delta {...file} />
                  </div>
                  {!hidden && file.note && <p className="rv-intro">{file.note}</p>}
                  {!hidden && !file.limited && (
                    <div className={'rv-code' + (wrap ? ' rv-wrap' : '')} tabIndex={0} aria-label={path}>
                      {split ? (
                        <div className="rv-split">
                          {file.paired.map(([left, right], i) => (
                            <React.Fragment key={i}>
                              <Row row={left} side="left" />
                              <Row row={right} side="right" />
                            </React.Fragment>
                          ))}
                        </div>
                      ) : (
                        <div className="rv-unified">
                          {file.unified.map((row, i) => (
                            <Row key={i} row={row} />
                          ))}
                        </div>
                      )}
                    </div>
                  )}
                </section>
              )
            })}
          </div>
        </>
      ) : (
        <div className="rv-empty">
          <Files size={25} />
          {!change
            ? '正在获取本轮对比…'
            : change.unavailable ||
              (change.warnings.length ? '部分文件无法对比，当前没有可展示的变化' : '可比范围内暂无文件变化')}
        </div>
      )}
    </aside>
  )
}
