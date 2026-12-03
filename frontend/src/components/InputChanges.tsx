import React, { useEffect, useState } from 'react'
import { Alert, Button, Card, Space, Tag, Typography, message } from 'antd'
import { ArrowRightOutlined, DownOutlined, ReloadOutlined, UpOutlined } from '@ant-design/icons'
import { apiGet, apiPost } from '../api'

export const changed = () => window.dispatchEvent(new Event('scenario-input-saved'))
export const filename = (s: string) => s.split(/[\\/]/).pop() || s
export const failure = (e: any) => e.response?.data?.detail || e.message || '读取失败'
/**
 * 保存参数被拒绝时说明原因（琥珀提示，不算出错）：
 * - 403：后端区分「不是运行模型的电脑」和「浏览器来源不可信」，照后端原文显示；
 * - 409 带 code（如维护中 busy）：照后端原文；
 * - 409 不带 code：这个情景有任务在排队或运行。后端写「方案」，这里用界面上的「情景」。
 * 其他错误照原文显示。
 */
export const notifySaveFailure = (e: any) => {
  const status = e?.response?.status
  const detail = e?.response?.data?.detail
  const text = typeof detail === 'string' ? detail.trim() : ''
  if (status === 403) message.warning(text || '只能在本机修改参数：请在运行模型的那台电脑上操作。')
  else if (status === 409 && e?.response?.data?.code && text) message.warning(text)
  else if (status === 409) message.warning('情景正在运行，暂不能修改：等排队或运行结束后再保存。')
  else message.error(failure(e))
}
export const locationLabel = (r: any) =>
  [
    r.region === 'SC' ? '四川 (SC)' : r.region === 'CQ' ? '重庆 (CQ)' : r.region,
    r.market && `市场 ${r.market}`,
    r.sector,
    r.technology,
    r.input,
    r.policy,
    r.year,
    r.label,
  ]
    .filter(Boolean)
    .join(' · ')

export function useInputVersion() {
  const [version, setVersion] = useState(0)
  useEffect(() => {
    const update = () => setVersion((v) => v + 1)
    window.addEventListener('scenario-input-saved', update)
    window.addEventListener('focus', update)
    return () => {
      window.removeEventListener('scenario-input-saved', update)
      window.removeEventListener('focus', update)
    }
  }, [])
  return version
}

type Change = { single?: any; summary?: string; source: string; type: string; before?: string; after?: string }
type Report = {
  changes: Change[]
  reference: { run_id: string; status: string; created_at: string; model_started_at?: string } | null
  recorded: boolean
  custom?: string[]
  sources: string[]
  policy_summaries?: Record<string, string>
  pending?: boolean
}

const CHANGE_TONES: Record<string, string> = {
  新增: 'ok',
  修改: 'warn',
  停用: 'err',
  配置: 'run',
  调整: 'run',
}

const TONE_STYLE: Record<string, React.CSSProperties> = {
  ok: { background: 'var(--gs-ok-soft)', color: 'var(--gs-ok-ink)', borderColor: 'transparent' },
  run: { background: 'var(--gs-run-soft)', color: 'var(--gs-run-ink)', borderColor: 'transparent' },
  warn: { background: 'var(--gs-warn-soft)', color: 'var(--gs-warn-ink)', borderColor: 'transparent' },
  err: { background: 'var(--gs-err-soft)', color: 'var(--gs-err-ink)', borderColor: 'transparent' },
  muted: { background: 'var(--gs-muted-soft)', color: 'var(--gs-muted-ink)', borderColor: 'transparent' },
}

const STATUS_TEXT: Record<string, string> = {
  success: '成功',
  failed: '失败',
  running: '运行中',
  cancelled: '已取消',
  interrupted: '已中断',
}

const regionLabel = (region?: string) =>
  region === 'SC' ? '四川' : region === 'CQ' ? '重庆' : region || ''

const formatWhen = (value?: string) => {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function Details({ pid, source }: { pid: string; source: string }) {
  const [offset, setOffset] = useState(0)
  const [data, setData] = useState<{ rows: any[]; more: boolean }>()
  const [error, setError] = useState('')
  useEffect(() => {
    let live = true
    setData(undefined)
    setError('')
    apiGet(`/api/profiles/${pid}/input-changes/detail`, { source, offset, limit: 30 })
      .then((v) => {
        if (live) setData(v)
      })
      .catch((e) => {
        if (live) setError(failure(e))
      })
    return () => {
      live = false
    }
  }, [pid, source, offset])
  return (
    <div style={{ padding: '6px 12px', background: 'var(--gs-subtle)', border: '1px solid var(--gs-divider)', borderRadius: 6, marginTop: 4 }}>
      {error ||
        (!data ? (
          <span className="muted">读取改动明细…</span>
        ) : (
          <>
            {!data.rows.length && <span className="muted">文件内容或结构已变更</span>}
            {data.rows.map((r, i) => (
              <div key={i} style={{ fontSize: 12, lineHeight: 1.7 }}>
                {locationLabel(r)}　{r.before ?? '—'} → {r.after ?? '—'} {r.unit}
              </div>
            ))}
            <Space style={{ marginTop: 4 }}>
              {offset > 0 && (
                <Button size="small" onClick={() => setOffset(offset - 30)}>
                  上一页
                </Button>
              )}
              {data.more && (
                <Button size="small" onClick={() => setOffset(offset + 30)}>
                  下一页
                </Button>
              )}
            </Space>
          </>
        ))}
    </div>
  )
}

function ChangeLine({ pid, c, version }: { pid: string; c: Change; version: number }) {
  const [open, setOpen] = useState(false)
  return (
    <div style={{ marginTop: 6 }}>
      <Tag style={TONE_STYLE[CHANGE_TONES[c.type] || 'muted']}>{c.type}</Tag>
      {['配置', '调整'].includes(c.type) ? (
        <span style={{ fontSize: 13 }}>
          {c.source}　<Typography.Text type="secondary">{c.before || '—'} → {c.after || '—'}</Typography.Text>
        </span>
      ) : (
        <Button type="link" title={c.source} size="small" style={{ paddingInline: 4 }} onClick={() => setOpen((v) => !v)}>
          {filename(c.source)}
          {c.single
            ? `${locationLabel(c.single)}　${c.single.before ?? '—'} → ${c.single.after ?? '—'}`
            : c.summary}{' '}
          ({open ? '收起' : '查看改动'})
        </Button>
      )}
      {open && <Details key={`${version}/${c.source}`} pid={pid} source={c.source} />}
    </div>
  )
}

function AsideItem({ c }: { c: Change }) {
  if (c.type === '新增' || c.type === '停用') {
    return (
      <li className="gs-change__item">
        <span className="gs-change__meta">{c.type}</span>
        <span className={`gs-change__${c.type === '新增' ? 'plus' : 'minus'}`}>
          {c.type === '新增' ? '+' : '−'} {filename(c.source)}
        </span>
      </li>
    )
  }

  const single = c.single
  const meta = [c.type, single ? regionLabel(single.region) : '', single?.year].filter(Boolean).join(' · ')
  const name = single ? `${single.label || filename(c.source)}${single.unit ? `（${single.unit}）` : ''}` : filename(c.source)
  return (
    <li className="gs-change__item">
      <span className="gs-change__meta">{meta}</span>
      <span className="gs-change__name">{name}</span>
      {single ? (
        <span className="gs-change__value">
          <span className="gs-change__old">{single.before ?? '—'}</span>
          <ArrowRightOutlined style={{ fontSize: 14, color: 'var(--gs-text-3)' }} />
          <strong className="gs-change__new">{single.after ?? '—'}</strong>
        </span>
      ) : ['配置', '调整'].includes(c.type) ? (
        <span className="gs-change__value">
          <span className="gs-change__old">{c.before || '—'}</span>
          <ArrowRightOutlined style={{ fontSize: 14, color: 'var(--gs-text-3)' }} />
          <strong className="gs-change__new">{c.after || '—'}</strong>
        </span>
      ) : (
        <span className="gs-change__summary">{c.summary || '文件内容或结构已变更'}</span>
      )}
    </li>
  )
}

export default function InputChanges({
  pid,
  defaultExpanded = false,
  title = '相比上次运行',
  variant = 'default',
  footer,
}: {
  pid: string
  defaultExpanded?: boolean
  title?: string
  variant?: 'default' | 'aside'
  /** aside 卡片底部内容；不传时显示默认说明文字 */
  footer?: React.ReactNode
}) {
  const version = useInputVersion()
  const [data, setData] = useState<Report>()
  const [job, setJob] = useState('')
  const [starting, setStarting] = useState(false)
  const [expanded, setExpanded] = useState(defaultExpanded)
  const [showAll, setShowAll] = useState(false)
  const [showSources, setShowSources] = useState(false)
  const [error, setError] = useState('')

  const build = async () => {
    setStarting(true)
    try {
      const r = await apiPost(`/api/profiles/${pid}/build`)
      setJob(r.id)
    } catch (e) {
      setError(failure(e))
    } finally {
      setStarting(false)
    }
  }

  useEffect(() => {
    if (!job) return
    let live = true
    const timer = setInterval(async () => {
      try {
        const r = await apiGet(`/api/jobs/${job}`)
        if (live && ['success', 'failed', 'cancelled'].includes(r.status)) {
          setJob('')
          if (r.status === 'success') changed()
          else setError(r.error || '生成失败')
        }
      } catch (e) {
        if (live) {
          setJob('')
          setError(failure(e))
        }
      }
    }, 3000)
    return () => {
      live = false
      clearInterval(timer)
    }
  }, [job])

  useEffect(() => {
    let live = true
    setError('')
    apiGet(`/api/profiles/${pid}/input-changes`)
      .then((v) => {
        if (live) setData(v)
      })
      .catch((e) => {
        if (live) setError(failure(e))
      })
    return () => {
      live = false
    }
  }, [pid, version])

  const renderStatusBadge = () => {
    if (error) return <Tag style={TONE_STYLE.err}>读取失败</Tag>
    if (!data) return <Tag style={TONE_STYLE.muted}>读取中…</Tag>
    if (!data.recorded) {
      return (
        <Tag style={TONE_STYLE[data.reference ? 'muted' : 'run']}>
          {data.reference ? '上次值未记录' : '尚无实际运行记录'}
        </Tag>
      )
    }
    if (!data.changes.length) return <Tag style={TONE_STYLE.ok}>与上次运行一致</Tag>
    return <Tag style={TONE_STYLE.warn}>共 {data.changes.length} 项改动</Tag>
  }

  const refSummary = data?.reference
    ? `${new Date(data.reference.model_started_at || data.reference.created_at).toLocaleString()} · ${data.reference.run_id} · ${
        STATUS_TEXT[data.reference.status] || data.reference.status
      }`
    : ''

  if (variant === 'aside') {
    const changes = data?.changes || []
    const visible = showAll ? changes : changes.slice(0, 6)
    const lastRun = data?.reference
      ? formatWhen(data.reference.model_started_at || data.reference.created_at)
      : ''
    return (
      <section className="gs-card gs-side-card gs-change-card" aria-labelledby="gs-diff-title">
        <div className="gs-change__head">
          <div className="gs-change__title-row">
            <h2 id="gs-diff-title" className="gs-change__title">{title}</h2>
            {data && data.recorded && changes.length > 0 && (
              <span className="gs-change__badge">{changes.length} 项改动</span>
            )}
            {error && <span className="gs-chip gs-chip--err">读取失败</span>}
          </div>
          {lastRun && <span className="gs-change__time">上次运行 {lastRun}</span>}
        </div>

        {error ? (
          <p className="gs-change__note">{error}</p>
        ) : !data ? (
          <p className="gs-change__note">正在读取情景对照…</p>
        ) : !data.recorded ? (
          <p className="gs-change__note">
            {data.reference
              ? '该运行记录缺少输入快照，以下列出当前生效的政策与自定义文件。'
              : '此情景尚未启动过模型运行，首次运行后将自动保存输入快照作为对照基准。'}
          </p>
        ) : !changes.length ? (
          <p className="gs-change__note">当前保存的配置与输入数据和上次运行完全一致。</p>
        ) : (
          <>
            <ul className="gs-change__list">
              {visible.map((c, index) => (
                <AsideItem key={`${c.source}/${c.type}/${index}`} c={c} />
              ))}
            </ul>
            {changes.length > 6 && (
              <button type="button" className="gs-linkbtn" onClick={() => setShowAll((v) => !v)}>
                {showAll ? '收起' : '展开全部'}
              </button>
            )}
          </>
        )}

        {data?.pending && (
          <div className="gs-change__pending">
            <span>底层源数据（CSV）已修改，尚未生成派生 XML。</span>
            <Button size="small" type="primary" loading={starting || !!job} onClick={build}>
              生成并查看派生值
            </Button>
          </div>
        )}

        {footer ?? <span className="gs-change__foot">运行前会在「检查与运行」再核对一次。</span>}
      </section>
    )
  }

  if (!expanded) {
    return (
      <div className="change-bar">
        <Space wrap size={8}>
          <Typography.Text strong style={{ fontSize: 13 }}>{title}</Typography.Text>
          {renderStatusBadge()}
          {refSummary && <Typography.Text type="secondary" style={{ fontSize: 12 }}>{refSummary}</Typography.Text>}
          {data?.pending && (
            <>
              <Tag style={{ ...TONE_STYLE.warn, marginInlineEnd: 0 }}>CSV 已改，待生成 XML</Tag>
              <Button size="small" type="primary" ghost loading={starting || !!job} onClick={build}>
                生成并查看派生值
              </Button>
            </>
          )}
          {error && <Typography.Text type="danger" style={{ fontSize: 12 }}>{error}</Typography.Text>}
        </Space>
        <Space size={6}>
          <Button size="small" type="text" icon={<ReloadOutlined />} onClick={changed}>
            刷新
          </Button>
          <Button size="small" icon={<DownOutlined />} onClick={() => setExpanded(true)}>
            展开明细
          </Button>
        </Space>
      </div>
    )
  }

  return (
    <Card
      size="small"
      title={
        <Space wrap size={8}>
          <span>{title}</span>
          {renderStatusBadge()}
        </Space>
      }
      extra={
        <Space size={6}>
          <Button size="small" type="text" icon={<ReloadOutlined />} onClick={changed}>
            刷新
          </Button>
          <Button size="small" icon={<UpOutlined />} onClick={() => setExpanded(false)}>
            收起
          </Button>
        </Space>
      }
      style={{ margin: '10px 0 14px' }}
    >
      {error && <Alert type="warning" showIcon message={error} style={{ marginBottom: 8 }} />}
      {data ? (
        <Space direction="vertical" size={6} style={{ width: '100%' }}>
          {data.reference && (
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              对照基准：{refSummary}
            </Typography.Text>
          )}
          {data.pending && (
            <Alert
              type="warning"
              showIcon
              message="底层源数据（CSV）已修改，尚未通过 R 重新生成派生 XML。"
              action={
                <Button size="small" type="primary" loading={starting || !!job} onClick={build}>
                  生成并查看派生值
                </Button>
              }
            />
          )}
          {!data.recorded ? (
            <>
              <Typography.Text type="secondary" style={{ fontSize: 13 }}>
                {data.reference
                  ? '该运行记录缺少输入快照，以下列出当前生效的政策与自定义文件。'
                  : '此情景尚未启动过模型运行，首次运行后将自动保存输入快照作为对照基准。'}
              </Typography.Text>
              {Object.entries(data.policy_summaries || {}).map(([k, v]) => (
                <div key={k} style={{ fontSize: 13 }}>
                  <Tag style={TONE_STYLE.run}>政策</Tag>
                  <Typography.Text strong>{filename(k)}</Typography.Text>　{v}
                </div>
              ))}
              {!!data.custom?.length && (
                <div style={{ fontSize: 13 }}>
                  <Tag style={TONE_STYLE.warn}>自定义输入</Tag>
                  {data.custom.join('、')}
                </div>
              )}
              <div>
                <Button size="small" type="link" style={{ paddingInline: 0 }} onClick={() => setShowSources((v) => !v)}>
                  {showSources ? '收起' : '查看'}当前启用的输入文件（{data.sources.length} 个）
                </Button>
                {showSources && (
                  <div style={{ maxHeight: 180, overflow: 'auto', background: 'var(--gs-subtle)', padding: 8, borderRadius: 6, fontSize: 12 }}>
                    {data.sources.map((s) => (
                      <div key={s}>{s}</div>
                    ))}
                  </div>
                )}
              </div>
            </>
          ) : (
            <>
              {!data.changes.length && (
                <Typography.Text type="secondary">当前保存的配置与输入数据和上次运行完全一致。</Typography.Text>
              )}
              {data.changes.map((c) => (
                <ChangeLine key={c.source} pid={pid} c={c} version={version} />
              ))}
            </>
          )}
        </Space>
      ) : (
        !error && <span className="muted">正在读取情景对照…</span>
      )}
    </Card>
  )
}
