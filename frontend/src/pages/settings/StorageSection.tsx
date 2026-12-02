import React, { useState } from 'react'
import { Modal, message } from 'antd'
import { apiPost, fmtSize } from '../../api'
import type { StorageCleanupPreview, StorageInfo } from '../../types'
import PathBrowser from './PathBrowser'
import {
  Note,
  UNSUPPORTED_TEXT,
  errorCode,
  errorText,
  isBusy,
  isUnsupported,
  type Drafts,
  type InlineNoteState,
} from './shared'

interface Props {
  settings: any
  canEdit: boolean
  storage: StorageInfo | null
  storageUnsupported: boolean
  storageError: string
  drafts: Drafts
  onDraft: (patch: Partial<Drafts>) => void
  onPutSettings: (patch: any) => Promise<any>
  onReloadStorage: () => void
}

const toNumber = (value: string): number | undefined => {
  if (value.trim() === '') return undefined
  const number = Number(value)
  return Number.isFinite(number) ? number : undefined
}

export default function StorageSection({
  settings,
  canEdit,
  storage,
  storageUnsupported,
  storageError,
  drafts,
  onDraft,
  onPutSettings,
  onReloadStorage,
}: Props) {
  const [picker, setPicker] = useState(false)
  const [pendingDataDir, setPendingDataDir] = useState<string | null>(null)
  const [moveBusy, setMoveBusy] = useState(false)
  const [moveError, setMoveError] = useState<InlineNoteState>(null)
  const [previewing, setPreviewing] = useState(false)
  const [preview, setPreview] = useState<StorageCleanupPreview | null>(null)
  const [previewOpen, setPreviewOpen] = useState(false)
  const [cleanupBusy, setCleanupBusy] = useState(false)
  const [cleanupNote, setCleanupNote] = useState<InlineNoteState>(null)

  const usedBytes = storage?.used_bytes
  const runsBytes = storage?.runs_bytes ?? 0
  const buildsBytes = storage?.builds_bytes ?? 0
  const otherBytes = storage?.other_bytes ?? 0
  const totalBytes = usedBytes != null ? usedBytes : runsBytes + buildsBytes + otherBytes
  const reclaimable = storage?.reclaimable_bytes ?? 0
  const drive = /^([A-Za-z]):/.exec(String(settings?.data_dir || ''))?.[1]
  const overLimit = (storage?.profiles ?? []).filter((item) => (item.runs_over_limit ?? 0) > 0)

  const moveData = async () => {
    if (!pendingDataDir) return
    setMoveBusy(true)
    setMoveError(null)
    try {
      const saved = await onPutSettings({ data_dir: pendingDataDir })
      const migration = saved?.migration
      if (migration?.from && migration?.to) {
        message.success(`已将数据从 ${migration.from} 迁到 ${migration.to}`)
      } else {
        message.success('数据目录已更新')
      }
      setPendingDataDir(null)
      onReloadStorage()
    } catch (err) {
      setMoveError({
        text: errorText(err, '保存设置失败'),
        tone: isBusy(err) ? 'warn' : 'err',
      })
    } finally {
      setMoveBusy(false)
    }
  }

  const previewCleanup = async () => {
    setPreviewing(true)
    setCleanupNote(null)
    try {
      const result = await apiPost<StorageCleanupPreview>('/api/storage/cleanup', { dry_run: true })
      if (!result?.candidates?.length) {
        setCleanupNote({ text: '没有可以清理的构建', tone: 'muted' })
        return
      }
      setPreview(result)
      setPreviewOpen(true)
    } catch (err) {
      setCleanupNote({
        text: isUnsupported(err) ? UNSUPPORTED_TEXT : errorText(err, '无法预览要清理的构建'),
        tone: isUnsupported(err) ? 'muted' : isBusy(err) ? 'warn' : 'err',
      })
    } finally {
      setPreviewing(false)
    }
  }

  const runCleanup = async () => {
    if (!preview) return
    setCleanupBusy(true)
    try {
      const result = await apiPost<any>('/api/storage/cleanup', {
        dry_run: false,
        preview_id: preview.preview_id,
      })
      const freed = result?.freed_bytes
      let text = freed != null ? `已释放 ${fmtSize(freed)}` : '清理完成'
      if (Array.isArray(result?.failed) && result.failed.length) {
        const detail = result.failed
          .map((item: any) => `${item?.build_id || '构建'}${item?.reason ? `（${item.reason}）` : ''}`)
          .join('、')
        text += `；${result.failed.length} 项未能删除：${detail}`
      }
      if (result?.complete === false && Array.isArray(result?.warnings) && result.warnings.length) {
        text += `；${result.warnings.join('；')}`
      }
      setCleanupNote({ text, tone: result?.failed?.length || result?.complete === false ? 'warn' : 'ok' })
      setPreviewOpen(false)
      setPreview(null)
      onReloadStorage()
    } catch (err) {
      if (errorCode(err) === 'preview_stale') {
        setPreviewOpen(false)
        setPreview(null)
        message.warning(errorText(err, '内容或保留设置已变化，请重新预览。'))
        void previewCleanup()
        return
      }
      setCleanupNote({
        text: errorText(err, '清理失败'),
        tone: isBusy(err) ? 'warn' : isUnsupported(err) ? 'muted' : 'err',
      })
    } finally {
      setCleanupBusy(false)
    }
  }

  return (
    <section id="storage" aria-labelledby="gs-set-storage-title" className="gs-card gs-card--lg gs-set-section">
      <h2 id="gs-set-storage-title" className="gs-set-section__title">数据与存储</h2>

      <div className="gs-set-field-col">
        <label className="gs-set-label">Studio 数据目录（情景、构建、运行结果）</label>
        <div className="gs-set-inline">
          <input className="gs-set-field gs-set-field--mono" value={settings?.data_dir || ''} readOnly />
          <button
            type="button"
            className="gs-set-btn gs-set-btn--lg"
            disabled={!canEdit}
            onClick={() => setPicker(true)}
          >
            更改…
          </button>
        </div>
      </div>

      {pendingDataDir && (
        <div className="gs-set-move" role="alert">
          <span className="gs-set-move__title">保存时会把现有数据搬到新目录</span>
          <span className="gs-set-move__path gs-mono">
            {`${settings?.data_dir || ''} → ${pendingDataDir}`}
          </span>
          <ul className="gs-set-move__rules">
            <li>
              {usedBytes != null
                ? `情景、XML 构建、运行结果共 ${fmtSize(usedBytes)} 整体移动`
                : '情景、XML 构建、运行结果整体移动'}
              ，里面记录的路径一并更新；同盘移动很快，跨盘需要复制。
            </li>
            <li>中途失败会自动回滚，原目录保持不变。</li>
            <li>新目录必须是空的，且不能和原目录互相包含；有任务在排队或运行时不能迁移。</li>
          </ul>
          {moveError && <Note tone={moveError.tone}>{moveError.text}</Note>}
          <div className="gs-set-move__actions">
            <button type="button" className="gs-set-btn" disabled={moveBusy} onClick={() => setPendingDataDir(null)}>
              取消
            </button>
            <button
              type="button"
              className="gs-set-btn gs-set-btn--primary gs-set-btn--36"
              disabled={moveBusy}
              onClick={() => void moveData()}
            >
              {moveBusy ? '正在迁移…' : '迁移并保存'}
            </button>
          </div>
        </div>
      )}

      {storageUnsupported && <Note tone="muted">{UNSUPPORTED_TEXT}</Note>}
      {storageError && <Note tone="err">{storageError}</Note>}
      {!storageUnsupported && !storageError && !storage && <Note tone="muted">正在统计占用…</Note>}

      {storage && (
        <div className="gs-set-usage">
          <div className="gs-set-usage__head">
            <span>
              已用 <strong className="gs-num">{fmtSize(totalBytes)}</strong>
            </span>
            {storage.free_bytes != null && (
              <span className="gs-num">
                {drive ? `${drive} 盘剩余 ${fmtSize(storage.free_bytes)}` : `剩余空间 ${fmtSize(storage.free_bytes)}`}
              </span>
            )}
          </div>
          <div
            className="gs-set-usage__bar"
            role="img"
            aria-label={`运行结果 ${fmtSize(runsBytes)}，构建 ${fmtSize(buildsBytes)}，其他 ${fmtSize(otherBytes)}`}
          >
            {runsBytes > 0 && <span className="gs-set-usage__seg gs-set-usage__seg--runs" style={{ flexGrow: runsBytes }} />}
            {buildsBytes > 0 && <span className="gs-set-usage__seg gs-set-usage__seg--builds" style={{ flexGrow: buildsBytes }} />}
            {otherBytes > 0 && <span className="gs-set-usage__seg gs-set-usage__seg--other" style={{ flexGrow: otherBytes }} />}
          </div>
          <div className="gs-set-legend">
            <span>
              <i className="gs-set-legend__dot gs-set-legend__dot--runs" />
              运行结果 <b className="gs-num">{fmtSize(runsBytes)}</b>
            </span>
            <span>
              <i className="gs-set-legend__dot gs-set-legend__dot--builds" />
              XML 构建 <b className="gs-num">{fmtSize(buildsBytes)}</b>
            </span>
            <span>
              <i className="gs-set-legend__dot gs-set-legend__dot--other" />
              其他 <b className="gs-num">{fmtSize(otherBytes)}</b>
            </span>
          </div>
          {storage.complete === false && (
            <Note tone="warn">
              {storage.warnings?.length ? `统计不完整：${storage.warnings.join('；')}` : '统计不完整，部分目录无法读取。'}
            </Note>
          )}
        </div>
      )}

      <div className="gs-set-download-row">
        <div className="gs-set-field-col">
          <label className="gs-set-label">每个情景保留构建</label>
          <input
            type="number"
            min={1}
            max={20}
            className="gs-set-field gs-num"
            value={drafts.max_builds ?? ''}
            disabled={!canEdit}
            onChange={(event) => onDraft({ max_builds: toNumber(event.target.value) })}
          />
        </div>
        <div className="gs-set-field-col">
          <label className="gs-set-label">每个情景保留运行</label>
          <input
            type="number"
            min={1}
            className="gs-set-field gs-num"
            value={drafts.max_runs_kept ?? ''}
            disabled={!canEdit}
            onChange={(event) => onDraft({ max_runs_kept: toNumber(event.target.value) })}
          />
        </div>
        <button
          type="button"
          className="gs-set-btn gs-set-btn--lg"
          disabled={!canEdit || previewing}
          onClick={() => void previewCleanup()}
        >
          {previewing
            ? '正在预览…'
            : `清理旧构建${reclaimable > 0 ? ` · 可释放 ${fmtSize(reclaimable)}` : ''}`}
        </button>
      </div>

      {overLimit.length > 0 && (
        <Note tone="warn">
          {`${overLimit.length} 个情景的运行记录超过保留数量，可以在「检查与运行」页的运行历史里逐条删除`}
        </Note>
      )}
      {cleanupNote && <Note tone={cleanupNote.tone}>{cleanupNote.text}</Note>}

      <span className="gs-set-help">清理只删除超出保留数量的构建；被运行记录引用的构建和所有运行结果不会删除。</span>

      {picker && (
        <PathBrowser
          key={`data:${settings?.data_dir || ''}`}
          mode="folder"
          title="选择 Studio 数据目录"
          initial={settings?.data_dir || ''}
          onCancel={() => setPicker(false)}
          onSelect={(path) => {
            setPicker(false)
            setMoveError(null)
            if (path !== settings?.data_dir) setPendingDataDir(path)
          }}
        />
      )}

      <Modal
        open={previewOpen}
        title="清理旧构建"
        okText="清理"
        cancelText="取消"
        confirmLoading={cleanupBusy}
        onOk={() => void runCleanup()}
        onCancel={() => {
          if (!cleanupBusy) {
            setPreviewOpen(false)
            setPreview(null)
          }
        }}
      >
        <p className="gs-set-modal-lead">以下构建超出了每个情景的保留数量，清理后不能恢复。</p>
        <div className="gs-set-cleanup-list">
          {preview?.candidates?.map((candidate) => (
            <div key={`${candidate.profile_id}:${candidate.build_id}`} className="gs-set-cleanup-row">
              <span className="gs-set-cleanup-row__profile">{candidate.profile_id}</span>
              <span className="gs-set-cleanup-row__id gs-mono">{candidate.build_id}</span>
              <span className="gs-set-cleanup-row__size gs-num">{fmtSize(candidate.bytes ?? 0)}</span>
            </div>
          ))}
        </div>
        <p className="gs-set-modal-lead">
          预计释放 <strong className="gs-num">{fmtSize(preview?.estimated_bytes ?? 0)}</strong>
        </p>
        {!!preview?.warnings?.length && <Note tone="warn">{preview.warnings.join('；')}</Note>}
      </Modal>
    </section>
  )
}
