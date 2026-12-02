import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Dropdown, Input, Modal, message } from 'antd'
import { CloseOutlined, MoreOutlined, PlusOutlined, SearchOutlined, UploadOutlined } from '@ant-design/icons'
import { useNavigate } from 'react-router-dom'
import { apiDelete, apiPost } from '../api'
import { useProfiles } from '../context/ProfileContext'
import { useWorkflowStatus } from '../context/WorkflowStatusContext'
import { StepHeader } from '../components/WorkflowChrome'
import { describeRunStatus } from '../utils/runStatus'
import type { Profile, RunInfo } from '../types'

const TEMPLATES = [
  { value: 'configuration_china.xml', label: 'Reference（基准）', code: 'Reference', name: '基准' },
  { value: 'configuration_china_ssp1.xml', label: 'SSP1 可持续', code: 'SSP1', name: '可持续' },
  { value: 'configuration_china_ssp2.xml', label: 'SSP2 中间路线', code: 'SSP2', name: '中间路线' },
  { value: 'configuration_china_ssp3.xml', label: 'SSP3 区域竞争', code: 'SSP3', name: '区域竞争' },
  { value: 'configuration_china_ssp4.xml', label: 'SSP4 不平等', code: 'SSP4', name: '不平等' },
  { value: 'configuration_china_ssp5.xml', label: 'SSP5 化石燃料', code: 'SSP5', name: '化石燃料' },
]

const TEMPLATE_BY_VALUE = Object.fromEntries(TEMPLATES.map((t) => [t.value, t]))

type FilterKey = 'all' | 'pending' | 'running' | 'done'

const FILTERS: { key: FilterKey; label: string }[] = [
  { key: 'all', label: '全部' },
  { key: 'pending', label: '待运行' },
  { key: 'running', label: '运行中' },
  { key: 'done', label: '已运行' },
]

const pad = (n: number) => String(n).padStart(2, '0')

/** `updated_at` → 今天显示「今天 HH:mm」，否则 `MM-DD HH:mm` */
function formatUpdated(value?: string): string {
  if (!value) return '—'
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return String(value).replace('T', ' ').slice(5, 16)
  const time = `${pad(d.getHours())}:${pad(d.getMinutes())}`
  if (d.toDateString() === new Date().toDateString()) return `今天 ${time}`
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${time}`
}

function isQueryable(run: RunInfo): boolean {
  return run.results_available === true || run.status === 'success'
}

/** 情景卡片「最近结果」的胶囊文案与色调。 */
function lastResult(runs: RunInfo[] | undefined): { label: string; kind: 'ok' | 'warn' | 'muted' | 'none' } {
  const run = runs?.find(isQueryable)
  if (!run) return { label: '暂无', kind: 'none' }
  const view = describeRunStatus(run)
  if (!view.use) return { label: '状态未确认', kind: 'muted' }
  if (view.use.key === 'conclusive') return { label: view.target?.label || view.use.label, kind: 'ok' }
  if (view.use.key === 'diagnostic') {
    return { label: `${view.target?.label || '结果'} · 仅供诊断`, kind: 'warn' }
  }
  return { label: '状态未确认', kind: 'muted' }
}

export default function Profiles() {
  const nav = useNavigate()
  const { profiles, activeId, setActiveId, reload } = useProfiles()
  const fileRef = useRef<HTMLInputElement>(null)

  // 从备份 .zip 导入情景（原有功能，接口不变）
  const importZip = async (file: File) => {
    const fd = new FormData()
    fd.append('file', file)
    try {
      const response = await fetch('/api/profiles/import', { method: 'POST', body: fd })
      const result = await response.json()
      if (!response.ok) throw new Error(result.detail || '导入失败')
      await reload()
      setActiveId(result.data.id)
      message.success('已导入并选中情景')
    } catch (e: any) {
      message.error(e.message || '情景导入失败')
    }
  }
  const status = useWorkflowStatus()
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState<FilterKey>('all')
  const [creating, setCreating] = useState(false)
  const [name, setName] = useState('')
  const [template, setTemplate] = useState('configuration_china.xml')
  const [description, setDescription] = useState('')
  const [makeActive, setMakeActive] = useState(true)
  const [nameError, setNameError] = useState('')
  const [busy, setBusy] = useState(false)
  const [cloneTarget, setCloneTarget] = useState<Profile | null>(null)
  const [cloneName, setCloneName] = useState('')

  useEffect(() => {
    void reload()
  }, [])

  const runsByProfile = useMemo(() => {
    const sorted = [...status.runs].sort((a, b) =>
      String(b.created_at || '').localeCompare(String(a.created_at || '')),
    )
    const map = new Map<string, RunInfo[]>()
    sorted.forEach((run) => {
      const list = map.get(run.profile_id) || []
      list.push(run)
      map.set(run.profile_id, list)
    })
    return map
  }, [status.runs])

  /** 有运行中/排队的运行或任务的情景。 */
  const runningProfiles = useMemo(() => {
    const ids = new Set<string>()
    status.runs.forEach((run) => {
      if (run.status === 'running' || run.status === 'queued') ids.add(run.profile_id)
    })
    status.jobs.forEach((job) => {
      const profileId = (job as unknown as { profile_id?: string }).profile_id
      if (profileId && (job.status === 'running' || job.status === 'queued')) ids.add(profileId)
    })
    return ids
  }, [status.runs, status.jobs])

  /** 只有当前情景能拿到未运行改动数（其他情景没有对应接口数据）。 */
  const isPending = (p: Profile) => p.id === activeId && status.pendingChanges > 0

  const counts = useMemo(
    () => ({
      all: profiles.length,
      pending: profiles.filter((p) => p.id === activeId && status.pendingChanges > 0).length,
      running: profiles.filter((p) => runningProfiles.has(p.id)).length,
      done: profiles.filter((p) => (runsByProfile.get(p.id)?.length ?? 0) > 0).length,
    }),
    [profiles, activeId, status.pendingChanges, runningProfiles, runsByProfile],
  )

  const visibleProfiles = useMemo(() => {
    const q = search.trim().toLowerCase()
    return profiles.filter((p) => {
      if (q) {
        const haystack = `${p.name || ''}\n${p.description || ''}`.toLowerCase()
        if (!haystack.includes(q)) return false
      }
      if (filter === 'pending') return isPending(p)
      if (filter === 'running') return runningProfiles.has(p.id)
      if (filter === 'done') return (runsByProfile.get(p.id)?.length ?? 0) > 0
      return true
    })
  }, [profiles, search, filter, activeId, status.pendingChanges, runningProfiles, runsByProfile])

  const openCreate = () => {
    setName('')
    setTemplate('configuration_china.xml')
    setDescription('')
    setMakeActive(true)
    setNameError('')
    setCreating(true)
  }

  const closeCreate = () => {
    if (busy) return
    setCreating(false)
  }

  const create = async () => {
    const trimmed = name.trim()
    if (!trimmed) {
      setNameError('请输入名称')
      return
    }
    setBusy(true)
    try {
      const p = await apiPost<Profile>('/api/profiles', {
        name: trimmed,
        template,
        description: description.trim() || undefined,
      })
      message.success(
        p.config_repairs ? `情景已创建，配置副本已自动修正 ${p.config_repairs} 处 XML 拼写` : '情景已创建',
      )
      setCreating(false)
      await reload()
      if (makeActive) {
        setActiveId(p.id)
        nav('/scenario')
      }
    } catch (e: any) {
      message.error(e.response?.data?.detail || '创建情景失败')
    } finally {
      setBusy(false)
    }
  }

  const remove = async (p: Profile) => {
    try {
      await apiDelete(`/api/profiles/${p.id}`)
      message.success(`已删除情景「${p.name}」`)
      await reload()
    } catch (e: any) {
      message.error(e.response?.data?.detail || '删除失败')
    }
  }

  const confirmRemove = (p: Profile) => {
    Modal.confirm({
      title: `确认删除情景「${p.name}」？`,
      content: '会永久删除该情景的配置覆盖层、XML 构建产物和运行历史记录，不可恢复。',
      okText: '确认删除',
      okButtonProps: { danger: true },
      cancelText: '取消',
      onOk: () => remove(p),
    })
  }

  const clone = async () => {
    if (!cloneTarget || !cloneName.trim()) return
    await apiPost(`/api/profiles/${cloneTarget.id}/clone`, { name: cloneName.trim() })
    message.success('已克隆为新情景')
    setCloneTarget(null)
    setCloneName('')
    await reload()
  }

  const activate = (p: Profile) => {
    setActiveId(p.id)
    message.success(`已切换当前情景为「${p.name}」`)
  }

  const cardStatus = (p: Profile) => {
    const runs = runsByProfile.get(p.id)
    if (runningProfiles.has(p.id)) return { label: '正在运行', tone: 'run' }
    if (isPending(p)) return { label: `${status.pendingChanges} 项改动未运行`, tone: 'warn' }
    const latest = runs?.[0]
    if (latest) {
      const view = describeRunStatus(latest)
      const tone = view.run.tone === 'plain' ? (latest.status === 'success' ? 'ok' : 'muted') : view.run.tone
      return { label: view.run.label, tone }
    }
    return { label: '尚未运行', tone: 'muted' }
  }

  return (
    <div className="gs-page">
      <StepHeader
        eyebrow={`共 ${profiles.length} 套情景 · 每套只保存自己的改动，互不影响`}
        title="情景库"
        extra={
          <>
            <input
              ref={fileRef}
              type="file"
              accept=".zip"
              hidden
              onChange={(e) => {
                if (e.target.files?.[0]) void importZip(e.target.files[0])
                e.target.value = ''
              }}
            />
            <button type="button" className="gs-libpage__import" onClick={() => fileRef.current?.click()}>
              <UploadOutlined />
              从备份导入
            </button>
            <button type="button" className="gs-libpage__new" onClick={openCreate}>
              <PlusOutlined />
              新建情景
            </button>
          </>
        }
      />

      <div className="gs-libpage__toolbar">
        <div className="gs-libpage__search">
          <label htmlFor="lib-search" className="gs-sr">
            搜索情景
          </label>
          <SearchOutlined />
          <input
            id="lib-search"
            type="search"
            placeholder="按名称或说明搜索"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
        </div>
        <div className="gs-libpage__filters" role="group" aria-label="按状态筛选">
          {FILTERS.map((f) => (
            <button
              key={f.key}
              type="button"
              aria-pressed={filter === f.key}
              onClick={() => setFilter(f.key)}
            >
              {f.label}
              <span className="gs-num gs-libpage__count">{counts[f.key]}</span>
            </button>
          ))}
        </div>
      </div>

      <div className="gs-libpage__body">
        <div className="gs-libpage__grid">
          {visibleProfiles.map((p) => {
            const current = p.id === activeId
            const tpl = p.base_config ? TEMPLATE_BY_VALUE[p.base_config] : undefined
            const statusView = cardStatus(p)
            const last = lastResult(runsByProfile.get(p.id))
            return (
              <article key={p.id} className={`gs-libcard${current ? ' gs-libcard--current' : ''}`}>
                <div className="gs-libcard__head">
                  <div className="gs-libcard__main">
                    <div className="gs-libcard__titlerow">
                      <h2 className="gs-libcard__name">{p.name}</h2>
                      {current && <span className="gs-libcard__current">当前</span>}
                    </div>
                    <p className={`gs-libcard__desc${p.description ? '' : ' gs-libcard__desc--empty'}`}>
                      {p.description || '没有说明'}
                    </p>
                  </div>
                  <Dropdown
                    trigger={['click']}
                    menu={{
                      items: [
                        {
                          key: 'activate',
                          label: '设为当前',
                          disabled: current,
                          onClick: () => activate(p),
                        },
                        {
                          key: 'clone',
                          label: '克隆',
                          onClick: () => {
                            setCloneTarget(p)
                            setCloneName(`${p.name} 副本`)
                          },
                        },
                        {
                          key: 'export',
                          label: (
                            <a href={`/api/profiles/${p.id}/export`} download>
                              备份导出 (.zip)
                            </a>
                          ),
                        },
                        { type: 'divider' },
                        {
                          key: 'delete',
                          danger: true,
                          label: '删除',
                          onClick: () => confirmRemove(p),
                        },
                      ],
                    }}
                  >
                    <button
                      type="button"
                      className="gs-libcard__more"
                      aria-label={`${p.name} 的更多操作`}
                    >
                      <MoreOutlined />
                    </button>
                  </Dropdown>
                </div>

                <div className="gs-libcard__tags">
                  {tpl && tpl.code !== 'Reference' && (
                    <span className="gs-libcard__tag">{tpl.label}</span>
                  )}
                  <span className="gs-libcard__tag">
                    {p.overlay_files ? `${p.overlay_files} 项覆盖` : '无覆盖'}
                  </span>
                  {(p.tags || []).map((tag) => (
                    <span key={tag} className="gs-libcard__tag">
                      {tag}
                    </span>
                  ))}
                </div>

                <div className="gs-libcard__status">
                  <div className="gs-libcard__statusline">
                    <span className={`gs-status gs-status--${statusView.tone}`}>
                      <span className="gs-status__dot" />
                      {statusView.label}
                    </span>
                    <span className="gs-num">
                      构建 {p.builds || 0} · 运行 {p.runs || 0}
                    </span>
                  </div>
                  <div className="gs-libcard__last">
                    最近结果
                    {last.kind === 'none' ? (
                      <span className="gs-libcard__last-none">{last.label}</span>
                    ) : (
                      <span className={`gs-chip gs-chip--${last.kind}`}>{last.label}</span>
                    )}
                  </div>
                </div>

                <div className="gs-libcard__foot">
                  <span className="gs-num gs-libcard__updated">更新于 {formatUpdated(p.updated_at)}</span>
                  <div className="gs-libcard__actions">
                    <button
                      type="button"
                      className="gs-libcard__clone"
                      onClick={() => {
                        setCloneTarget(p)
                        setCloneName(`${p.name} 副本`)
                      }}
                    >
                      克隆
                    </button>
                    <button
                      type="button"
                      className={`gs-libcard__open${current ? ' gs-libcard__open--current' : ''}`}
                      onClick={() => {
                        if (!current) setActiveId(p.id)
                        nav('/scenario')
                      }}
                    >
                      {current ? '继续设定' : '切换并设定'}
                    </button>
                  </div>
                </div>
              </article>
            )
          })}

          {!visibleProfiles.length && (
            <div className="gs-libpage__empty">这个分类下暂时没有情景。</div>
          )}
        </div>

        {creating && (
          <aside className="gs-libpanel" aria-labelledby="lib-new-title">
            <div className="gs-libpanel__head">
              <div className="gs-libpanel__titles">
                <h2 id="lib-new-title" className="gs-libpanel__title">
                  新建情景
                </h2>
                <p className="gs-libpanel__desc">只保存你之后改动的部分，模型基线数据不会被改写。</p>
              </div>
              <button
                type="button"
                className="gs-libpanel__close"
                aria-label="关闭新建面板"
                onClick={closeCreate}
              >
                <CloseOutlined />
              </button>
            </div>

            <div className="gs-libpanel__field">
              <label htmlFor="lib-new-name" className="gs-libpanel__label">
                情景名称
              </label>
              <input
                id="lib-new-name"
                type="text"
                className="gs-libpanel__input"
                placeholder="例如：SSP2 + 碳税 25"
                value={name}
                onChange={(e) => {
                  setName(e.target.value)
                  if (nameError) setNameError('')
                }}
              />
              {nameError && <span className="gs-libpanel__error">{nameError}</span>}
            </div>

            <fieldset className="gs-libpanel__routes">
              <legend className="gs-libpanel__legend">从哪条路线开始</legend>
              <div className="gs-libpanel__routegrid">
                {TEMPLATES.map((t) => (
                  <button
                    key={t.value}
                    type="button"
                    className="gs-libpanel__route"
                    aria-pressed={template === t.value}
                    onClick={() => setTemplate(t.value)}
                  >
                    <span className="gs-libpanel__radio" />
                    <span className="gs-libpanel__routebody">
                      <span className="gs-libpanel__code">{t.code}</span>
                      <span className="gs-libpanel__routename">{t.name}</span>
                    </span>
                  </button>
                ))}
              </div>
            </fieldset>

            <div className="gs-libpanel__field">
              <label htmlFor="lib-new-desc" className="gs-libpanel__label">
                研究说明 <span>（可选）</span>
              </label>
              <textarea
                id="lib-new-desc"
                className="gs-libpanel__textarea"
                rows={3}
                placeholder="记录这个情景的假设背景，方便同事理解"
                value={description}
                onChange={(e) => setDescription(e.target.value)}
              />
            </div>

            <label className="gs-libpanel__check">
              <input
                type="checkbox"
                checked={makeActive}
                onChange={(e) => setMakeActive(e.target.checked)}
              />
              <span>
                创建后设为当前情景
                <br />
                <span className="gs-libpanel__checksub">侧栏和各步骤会切换到这个情景</span>
              </span>
            </label>

            <div className="gs-libpanel__actions">
              <button type="button" className="gs-libpanel__cancel" onClick={closeCreate} disabled={busy}>
                取消
              </button>
              <button type="button" className="gs-libpanel__submit" onClick={create} disabled={busy}>
                {busy ? '创建中…' : makeActive ? '创建并去设定' : '创建'}
              </button>
            </div>
          </aside>
        )}
      </div>

      <Modal
        rootClassName="gs-libmodal"
        title={`克隆情景：${cloneTarget?.name || ''}`}
        open={!!cloneTarget}
        onOk={clone}
        onCancel={() => {
          setCloneTarget(null)
          setCloneName('')
        }}
        okText="确认克隆"
        cancelText="取消"
        okButtonProps={{ disabled: !cloneName.trim() }}
      >
        <Input
          value={cloneName}
          onChange={(e) => setCloneName(e.target.value)}
          placeholder="新情景名称"
          onPressEnter={clone}
        />
      </Modal>
    </div>
  )
}
