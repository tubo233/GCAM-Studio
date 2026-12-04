import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Input } from 'antd'
import { PlusOutlined } from '@ant-design/icons'
import {
  deleteSession, groupSessions, isMissingEndpoint, MISSING_BACKEND_HINT, SessionSummary,
} from './sessions'
import { cleanText } from './format'

export type HistoryRailState = 'loading' | 'ok' | 'missing' | 'error'

type Props = {
  sessions: SessionSummary[]
  currentId: string
  state: HistoryRailState
  busy: boolean
  previews: Record<string, string>
  onNew: () => void
  onSelect: (id: string) => void
  onRename: (id: string, title: string) => void
  /**
   * 兼容旧接口：父组件仍会传进来。删除请求与二次确认都在本组件里完成，
   * 删掉当前对话时用 onSelect / onNew 让父组件跟着换到下一份对话，所以这里不再回调。
   */
  onDelete?: (id: string) => void
  variant?: 'rail' | 'drawer'
}

function TrashIcon() {
  return (
    <svg
      width="15"
      height="15"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={2}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      <path d="M3 6h18" />
      <path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" />
      <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6" />
      <path d="M10 11v6" />
      <path d="M14 11v6" />
    </svg>
  )
}

/**
 * 历史对话栏（§8.2）：一张卡、内部滚动、今天 / 昨天 / 7 天内 / 更早分组。
 * 每行右侧是红色垃圾桶按钮，点一下这一行就地变成删除确认块（不用弹窗）。
 * 窄屏时同一个组件放进抽屉里使用。
 */
export default function HistoryRail({
  sessions, currentId, state, busy, previews, onNew, onSelect, onRename, variant = 'rail',
}: Props) {
  const [confirmingId, setConfirmingId] = useState('')
  const [removingId, setRemovingId] = useState('')
  const [deleteError, setDeleteError] = useState('')
  /** 已经删掉、但父组件的列表还没刷新：本地先藏起来，不显示空行。 */
  const [gone, setGone] = useState<string[]>([])
  const [renamingId, setRenamingId] = useState('')
  const [renameValue, setRenameValue] = useState('')
  const cancelRef = useRef<HTMLButtonElement | null>(null)

  const visible = useMemo(
    () => sessions.filter((item) => !gone.includes(item.id)),
    [sessions, gone],
  )
  const groups = useMemo(() => groupSessions(visible), [visible])

  useEffect(() => {
    if (confirmingId) cancelRef.current?.focus()
  }, [confirmingId])

  const previewOf = (item: SessionSummary): string => {
    const preview = previews[item.id]
    if (preview) return preview
    if (item.message_count) return `${item.message_count} 条消息`
    return '没有消息'
  }

  const askDelete = (id: string) => {
    setRenamingId('')
    setDeleteError('')
    setConfirmingId(id)
  }

  const cancelDelete = () => {
    setConfirmingId('')
    setDeleteError('')
  }

  const removeSession = async (id: string) => {
    if (removingId) return
    setRemovingId(id)
    setDeleteError('')
    try {
      await deleteSession(id)
    } catch (err) {
      setRemovingId('')
      setDeleteError(
        isMissingEndpoint(err)
          ? `${MISSING_BACKEND_HINT}：当前后端还不支持删除对话，请更新后再试。`
          : '删除失败，请稍后重试。',
      )
      return
    }
    setRemovingId('')
    setConfirmingId('')
    setGone((prev) => (prev.includes(id) ? prev : [...prev, id]))
    if (id === currentId) {
      const rest = visible.filter((item) => item.id !== id)
      if (rest.length > 0) onSelect(rest[0].id)
      else onNew()
    }
  }

  const startRename = (id: string, title: string) => {
    setConfirmingId('')
    setDeleteError('')
    setRenamingId(id)
    setRenameValue(title)
  }

  const commitRename = () => {
    if (!renamingId) return
    const title = renameValue.trim().slice(0, 80)
    if (title) onRename(renamingId, title)
    setRenamingId('')
    setRenameValue('')
  }

  const cancelRename = () => {
    setRenamingId('')
    setRenameValue('')
  }

  return (
    <div className={`gsagt-history${variant === 'drawer' ? ' gsagt-history--drawer' : ''}`}>
      <button type="button" className="gsagt-history__new" onClick={onNew} disabled={busy}>
        <PlusOutlined />新对话
      </button>

      <div className="gsagt-history__scroll">
        {state === 'loading' && <p className="gsagt-history__empty">正在读取历史对话…</p>}

        {state === 'missing' && <p className="gsagt-history__empty">{MISSING_BACKEND_HINT}</p>}

        {state === 'error' && <p className="gsagt-history__empty">读取历史对话失败，稍后刷新重试。</p>}

        {state === 'ok' && groups.length === 0 && (
          <p className="gsagt-history__empty">还没有历史对话。提问一次就会自动保存在这里。</p>
        )}

        {state === 'ok' && groups.map((group) => (
          <div key={group.key} className="gsagt-history__group">
            <div className="gsagt-history__label">{group.label}</div>
            {group.items.map((item) => {
              const active = item.id === currentId
              const title = cleanText(item.title) || '新对话'
              const removing = removingId === item.id

              if (confirmingId === item.id) {
                return (
                  <div
                    key={item.id}
                    role="alertdialog"
                    aria-label="确认删除对话"
                    className="gsagt-history__confirm"
                    onKeyDown={(event) => {
                      if (event.key === 'Escape') {
                        event.preventDefault()
                        cancelDelete()
                      }
                    }}
                  >
                    <span className="gsagt-history__confirm-q">删除「{title}」？</span>
                    <span className="gsagt-history__confirm-warn">局域网同事共用这份记录，删除后所有人都看不到，且无法恢复。</span>
                    {deleteError && (
                      <span className="gsagt-history__confirm-err" role="alert">{deleteError}</span>
                    )}
                    <span className="gsagt-history__confirm-acts">
                      <button
                        type="button"
                        ref={cancelRef}
                        className="gsagt-history__confirm-cancel"
                        disabled={removing}
                        onClick={cancelDelete}
                      >
                        取消
                      </button>
                      <button
                        type="button"
                        className="gsagt-history__confirm-ok"
                        aria-busy={removing ? 'true' : undefined}
                        disabled={removing}
                        onClick={() => void removeSession(item.id)}
                      >
                        删除
                      </button>
                    </span>
                  </div>
                )
              }

              return (
                <div key={item.id} className={`gsagt-history__row${active ? ' is-on' : ''}`}>
                  {renamingId === item.id ? (
                    <Input
                      className="gsagt-history__rename"
                      size="small"
                      autoFocus
                      maxLength={80}
                      value={renameValue}
                      aria-label={`重命名对话：${title}`}
                      onChange={(event) => setRenameValue(event.target.value)}
                      onPressEnter={commitRename}
                      onBlur={cancelRename}
                      onKeyDown={(event) => {
                        if (event.key === 'Escape') {
                          event.preventDefault()
                          cancelRename()
                        }
                      }}
                    />
                  ) : (
                    <button
                      type="button"
                      className="gsagt-history__open"
                      aria-current={active ? 'true' : undefined}
                      title={title}
                      onClick={() => {
                        if (confirmingId) cancelDelete()
                        onSelect(item.id)
                      }}
                      onDoubleClick={() => startRename(item.id, title)}
                    >
                      <span className="gsagt-history__title">{title}</span>
                      <span className="gsagt-history__preview">{cleanText(previewOf(item))}</span>
                    </button>
                  )}
                  <button
                    type="button"
                    className="gsagt-history__del"
                    aria-label={`删除对话：${title}`}
                    title="删除对话"
                    onClick={() => askDelete(item.id)}
                  >
                    <TrashIcon />
                  </button>
                </div>
              )
            })}
          </div>
        ))}
      </div>
    </div>
  )
}
