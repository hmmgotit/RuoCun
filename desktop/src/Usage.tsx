import { Pop } from './chat'
import type { Snapshot } from './model'

const missing = '暂无数据'
const count = new Intl.NumberFormat('zh-CN')
const ratio = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 })
const amount = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 6 })

function percent(value: number) {
  if (value > 0 && value < 0.1) return '<0.1%'
  if (value > 99.9 && value < 100) return '>99.9%'
  return ratio.format(value) + '%'
}

function cost(value: number) {
  return value > 0 && value < 0.000001 ? '< ¥0.000001' : '¥' + amount.format(value)
}

function UsageNote({ partial, settling }: { partial?: boolean; settling?: boolean }) {
  const note = [partial && '部分', settling && '结算中'].filter(Boolean).join(' · ')
  return note ? <small>{note}</small> : null
}

export function UsageRing({ usage }: { usage: Snapshot['desktop']['usage'] }) {
  const { contextUsed, contextWindow, costCNY, cachePercent, costPartial, cachePartial, settling } =
    usage ?? {}
  const context =
    contextUsed != null && contextWindow != null && contextWindow > 0
      ? {
          percent: (contextUsed / contextWindow) * 100,
          tokens: count.format(contextUsed) + ' / ' + count.format(contextWindow) + ' tokens',
        }
      : null
  const label = context
    ? '上下文已用 ' + percent(context.percent) + ' · ' + context.tokens
    : '当前上下文 · ' + missing
  return (
    <Pop
      cls="usageRing"
      label={label}
      dialogLabel="会话用量"
      up
      end
      width={284}
      button={
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" strokeWidth="1.75" aria-hidden="true">
          <circle cx="8" cy="8" r="6.5" stroke="#dcdcdc" strokeDasharray={context ? undefined : '2 1.4'} />
          {context && (
            <circle
              cx="8"
              cy="8"
              r="6.5"
              pathLength="100"
              stroke="currentColor"
              strokeDasharray={Math.min(100, context.percent) + ' 100'}
              transform="rotate(-90 8 8)"
            />
          )}
        </svg>
      }
    >
      <dl className="usageDetails">
        <div>
          <dt>当前上下文</dt>
          <dd>
            {context ? percent(context.percent) : missing}
            {context && <small>{context.tokens}</small>}
          </dd>
        </div>
        <div>
          <dt>累计预估费用</dt>
          <dd>
            {costCNY == null ? missing : cost(costCNY)}
            <UsageNote partial={costCNY != null && costPartial} settling={settling} />
          </dd>
        </div>
        <div>
          <dt>缓存命中率</dt>
          <dd>
            {cachePercent == null ? missing : percent(cachePercent)}
            <UsageNote partial={cachePercent != null && cachePartial} settling={settling} />
          </dd>
        </div>
      </dl>
    </Pop>
  )
}
