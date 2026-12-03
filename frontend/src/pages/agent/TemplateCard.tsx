import React from 'react'
import AssetUploadButton from '../../components/AssetDropzone'
import { DocIcon, MoreMenu, TemplateItem } from '../../components/AgentAssetLists'
import { cleanText, docKind } from './format'

function subline(item: TemplateItem): string {
  const parts: string[] = [docKind(item.source_file)]
  const sections = item.sections?.length || 0
  const columns = item.columns?.length || 0
  if (sections) parts.push(`${sections} 个章节`)
  else if (columns) parts.push(`${columns} 列表头`)
  else if (item.modes?.length) parts.push(item.modes.join(' / '))
  return parts.join(' · ')
}

/** 右栏卡 2「报告模板」（§8.4）：只决定回答与导出的样式，不改变数值。 */
export default function TemplateCard({
  items, activeId, busy, failed, canManage, onPreview, onDelete, onUploaded,
}: {
  items: TemplateItem[]
  activeId: string
  busy: boolean
  failed: boolean
  /** 局域网同事不能用上传和删除，只能预览 */
  canManage: boolean
  onPreview: (item: TemplateItem) => void
  onDelete: (item: TemplateItem) => void
  onUploaded: () => void
}) {
  return (
    <section className="gs-card gsagt-card" aria-labelledby="gsagt-templates-title">
      <div className="gsagt-card__head">
        <h2 id="gsagt-templates-title" className="gsagt-card__title">报告模板</h2>
        <span className="gs-chip gs-chip--muted">{items.length} 份</span>
      </div>

      <p className="gsagt-card__note">只决定回答和导出报告的样式：章节结构、表格版式和用语。不改变任何数值。</p>

      {items.length > 0 ? (
        <ul className="gsagt-list">
          {items.map((item) => {
            const name = cleanText(item.name)
            const active = item.id === activeId
            return (
              <li key={item.id} className={`gsagt-row gsagt-row--doc${active ? ' is-on' : ''}`}>
                <DocIcon />
                <span className="gsagt-row__main">
                  <span className="gsagt-row__name" title={name}>{name}</span>
                  <span className="gsagt-row__sub">{subline(item)}</span>
                </span>
                {active && <span className="gsagt-row__badge">使用中</span>}
                <MoreMenu
                  label={`${name} 的更多操作`}
                  disabled={busy}
                  items={
                    canManage
                      ? [{ key: 'preview', label: '预览' }, { key: 'delete', label: '删除', danger: true }]
                      : [{ key: 'preview', label: '预览' }]
                  }
                  onSelect={(key) => (key === 'preview' ? onPreview(item) : onDelete(item))}
                />
              </li>
            )
          })}
        </ul>
      ) : (
        <p className="gsagt-empty">尚未上传报告模板</p>
      )}

      {failed && <p className="gsagt-empty">读取报告模板失败（不影响继续提问），请稍后刷新重试。</p>}

      {canManage && (
        <>
          <AssetUploadButton
            endpoint="/api/agent/templates"
            accept=".docx,.xlsx,.md,.txt"
            label="上传报告模板"
            onUploaded={onUploaded}
            disabled={busy}
          />
          <p className="gsagt-uploadhint">支持 .docx / .xlsx / .md / .txt。</p>
        </>
      )}
    </section>
  )
}
