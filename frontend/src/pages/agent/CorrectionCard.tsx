import React from 'react'
import AssetUploadButton from '../../components/AssetDropzone'
import { CorrectionItem, MoreMenu } from '../../components/AgentAssetLists'
import { cleanText, fmtInt, yearRange } from './format'

function subline(item: CorrectionItem): string {
  const coverage = item.coverage || {}
  const metrics = Number(coverage.metric_count ?? coverage.metrics?.length ?? 0)
  const years = yearRange(coverage.years)
  const parts: string[] = []
  if (item.rows) parts.push(`${fmtInt(item.rows)} 个真实值`)
  if (metrics > 0) parts.push(`${metrics} 个指标`)
  if (years) parts.push(years)
  return parts.join(' · ') || cleanText(item.source_file) || '未解析出记录'
}

/** 右栏卡 1「校正数据」（§8.4）：说明 + 每个校正集一行 + 上传与替换记录。 */
export default function CorrectionCard({
  items, busy, failed, canManage, onToggle, onPreview, onDelete, onUploaded, onOpenLog,
}: {
  items: CorrectionItem[]
  busy: boolean
  failed: boolean
  /** 局域网同事不能用上传和删除，只能看和开关 */
  canManage: boolean
  onToggle: (id: string, enabled: boolean) => void
  onPreview: (item: CorrectionItem) => void
  onDelete: (item: CorrectionItem) => void
  onUploaded: () => void
  onOpenLog: () => void
}) {
  const enabled = items.filter((item) => item.enabled).length

  return (
    <section className="gs-card gsagt-card" aria-labelledby="gsagt-corrections-title">
      <div className="gsagt-card__head">
        <h2 id="gsagt-corrections-title" className="gsagt-card__title">校正数据</h2>
        <span className="gs-chip gs-chip--muted">已启用 {enabled} / {items.length}</span>
      </div>

      <p className="gsagt-card__note">
        用已知的真实值替换模型的预测值。例如结果里有 1,000 个数，其中 100 个已有统计实绩，就用这 100 个实绩替换对应的预测值，其余保持模型结果。只影响智能体的分析和导出，不修改模型文件。
      </p>

      {items.length > 0 ? (
        <ul className="gsagt-list">
          {items.map((item) => {
            const name = cleanText(item.name)
            return (
              <li key={item.id} className={`gsagt-row${item.enabled ? '' : ' is-off'}`}>
                <button
                  type="button"
                  role="switch"
                  aria-checked={item.enabled}
                  aria-label={`${item.enabled ? '停用' : '启用'} ${name}`}
                  className="gs-agent-switch"
                  disabled={busy}
                  onClick={() => onToggle(item.id, !item.enabled)}
                />
                <span className="gsagt-row__main">
                  <span className="gsagt-row__name" title={name}>{name}</span>
                  <span className="gsagt-row__sub">{item.enabled ? subline(item) : `已停用 · ${subline(item)}`}</span>
                </span>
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
        <p className="gsagt-empty">尚未上传校正数据</p>
      )}

      {failed && <p className="gsagt-empty">读取校正数据失败（不影响继续提问），请稍后刷新重试。</p>}

      {canManage && (
        <AssetUploadButton
          endpoint="/api/agent/corrections"
          accept=".xlsx,.xlsm,.xls,.csv,.tsv,.docx"
          label="上传校正数据"
          onUploaded={onUploaded}
          disabled={busy}
        />
      )}
      <div className={`gsagt-foot${canManage ? '' : ' gsagt-foot--solo'}`}>
        {canManage && (
          <span className="gsagt-uploadhint">支持 Excel / CSV / Word 表格，表格须含「指标、年份、数值」三列（地区、单位可选）。</span>
        )}
        <button type="button" className="gsagt-textlink" onClick={onOpenLog}>替换记录</button>
      </div>
    </section>
  )
}
