import React from 'react'
import { fmtSize } from '../../api'
import type { ChatStatus, EnvDetect, StorageInfo } from '../../types'
import { samePath, type NoteTone } from './shared'

interface Props {
  health: any
  settings: any
  detect: EnvDetect | null
  storage: StorageInfo | null
  chatStatus: ChatStatus | null
  canEdit: boolean
  unsaved: number
  saving: boolean
  onSave: () => void
  onBack: () => void
  showSources: boolean
}

type Row = { key: string; name: string; value: string; tone: NoteTone }

export default function SidePanel({
  health,
  settings,
  detect,
  storage,
  chatStatus,
  canEdit,
  unsaved,
  saving,
  onSave,
  onBack,
  showSources,
}: Props) {
  const selectedJava =
    detect?.java?.find((item) => item.selected) ||
    detect?.java?.find((item) => samePath(item.path, settings?.java))
  const gcamUsable = detect ? detect.gcam?.usable : health?.gcam_root_exists
  const javaOk = health?.java_ok === true
  const rOk = health?.rscript_ok === true
  const keyState = String(chatStatus?.key?.state || '')
  const aiReady = keyState === 'set'
  const usedBytes = storage?.used_bytes

  const rows: Row[] = [
    {
      key: 'gcam',
      name: 'GCAM-China',
      value: gcamUsable === true ? '就绪' : gcamUsable === false ? '不可用' : '无法确认',
      tone: gcamUsable === true ? 'ok' : gcamUsable === false ? 'err' : 'muted',
    },
    {
      key: 'java',
      name: selectedJava?.version
        ? `Java ${selectedJava.version}${selectedJava.bits ? ` · ${selectedJava.bits} 位` : ''}`
        : 'Java',
      value: javaOk ? '就绪' : health ? '未就绪' : '无法确认',
      tone: javaOk ? 'ok' : health ? 'err' : 'muted',
    },
    {
      key: 'r',
      name: health?.r_version ? `R ${health.r_version}` : 'R',
      value: rOk ? '就绪' : health ? '未检测到' : '无法确认',
      tone: rOk ? 'ok' : health ? 'warn' : 'muted',
    },
    {
      key: 'ai',
      name: 'AI 模型',
      value:
        keyState === 'set'
          ? '已设置 Key'
          : keyState === 'unreadable'
            ? 'Key 无法读取'
            : chatStatus
              ? '未设置 Key'
              : '无法读取',
      tone: keyState === 'set' ? 'ok' : keyState === 'unreadable' ? 'err' : 'muted',
    },
    {
      key: 'storage',
      name: '存储',
      value: usedBytes != null ? `已用 ${fmtSize(usedBytes)}` : storage ? '无法统计' : '正在统计',
      tone: usedBytes != null ? 'plain' : 'muted',
    },
  ]

  const readyCount = [gcamUsable === true, javaOk, rOk, aiReady].filter(Boolean).length
  const pillText = readyCount === 4 ? '全部就绪' : `${readyCount} / 4 就绪`
  const pillClass = readyCount === 4 ? 'gs-chip--ok' : 'gs-chip--warn'
  const note =
    readyCount === 4
      ? '可以运行模型，也可以重新生成 XML。'
      : '缺 R 时仍可运行只改了政策的情景；改人口、GDP 等参数需要先装 R。'

  const toc = [
    { id: 'env', label: '运行环境' },
    ...(showSources ? [{ id: 'sources', label: '下载源' }] : []),
    { id: 'storage', label: '数据与存储' },
    { id: 'ai', label: 'AI 智能体模型' },
    { id: 'lan', label: '局域网访问与维护' },
  ]

  return (
    <aside aria-label="环境概览" className="gs-set-aside">
      <section aria-labelledby="gs-set-summary-title" className="gs-card gs-set-side-card">
        <div className="gs-set-side-head">
          <h2 id="gs-set-summary-title" className="gs-set-side-title">环境状态</h2>
          <span className={`gs-chip ${pillClass}`}>{pillText}</span>
        </div>
        <ul className="gs-set-summary">
          {rows.map((row) => (
            <li key={row.key} className="gs-set-summary__row">
              <span className={`gs-set-summary__dot gs-set-summary__dot--${row.tone}`} />
              <span className="gs-set-summary__name">{row.name}</span>
              <span className={`gs-set-summary__value gs-set-summary__value--${row.tone}`}>{row.value}</span>
            </li>
          ))}
        </ul>
        <span className="gs-set-side-note">{note}</span>
      </section>

      <nav aria-label="本页目录" className="gs-card gs-set-toc">
        <span className="gs-set-toc__title">本页</span>
        {toc.map((item) => (
          <a
            key={item.id}
            href={`#${item.id}`}
            onClick={(event) => {
              event.preventDefault()
              document.getElementById(item.id)?.scrollIntoView({ behavior: 'smooth', block: 'start' })
            }}
          >
            {item.label}
          </a>
        ))}
      </nav>

      <section aria-labelledby="gs-set-save-title" className="gs-card gs-set-side-card">
        <h2 id="gs-set-save-title" className="gs-set-side-title">保存</h2>
        <p className="gs-set-side-note">有任务在排队或运行时，不能改模型、Java、R 和数据目录。</p>
        {canEdit ? (
          unsaved > 0 ? (
            <>
              <span className="gs-set-unsaved">{`${unsaved} 处未保存`}</span>
              <button type="button" className="gs-set-save" disabled={saving} onClick={onSave}>
                {saving ? '正在保存…' : '保存设置'}
              </button>
            </>
          ) : (
            <span className="gs-set-saved">所有设置已保存</span>
          )
        ) : (
          <span className="gs-set-saved">只有运行模型的这台电脑可以修改设置</span>
        )}
        <button type="button" className="gs-set-linkbtn gs-set-back" onClick={onBack}>
          返回工作台总览
        </button>
      </section>
    </aside>
  )
}
