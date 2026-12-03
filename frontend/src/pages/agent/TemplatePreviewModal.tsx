import React, { useEffect, useState } from 'react'
import { Modal, Spin } from 'antd'
import { apiGet } from '../../api'
import { TemplateItem } from '../../components/AgentAssetLists'
import { isMissingEndpoint, serverError } from './sessions'
import { cleanText, docKind } from './format'

type TemplatePreview = {
  name?: string
  sections?: string[]
  columns?: string[]
  headings?: string[]
  text?: string
  content?: string
  chars?: number
}

const MISSING_TEMPLATE_NOTE = '需要后端 0.3 才能预览模板内容'

/** 报告模板预览（§8.4）：后端解析出的章节标题 + 前 4000 字文本。 */
export default function TemplatePreviewModal({
  open, item, onClose,
}: {
  open: boolean
  item: TemplateItem | null
  onClose: () => void
}) {
  const [state, setState] = useState<'loading' | 'ok' | 'missing' | 'error'>('loading')
  const [data, setData] = useState<TemplatePreview | null>(null)
  const [errorText, setErrorText] = useState('')

  const itemId = item?.id || ''

  useEffect(() => {
    if (!open || !itemId) return
    let alive = true
    setState('loading')
    setData(null)
    setErrorText('')
    apiGet<TemplatePreview>(`/api/agent/templates/${encodeURIComponent(itemId)}`)
      .then((payload) => {
        if (!alive) return
        setData(payload && typeof payload === 'object' ? payload : {})
        setState('ok')
      })
      .catch((err) => {
        if (!alive) return
        const known = serverError(err)
        if (known) {
          setErrorText(known.detail)
          setState('error')
          return
        }
        setState(isMissingEndpoint(err) ? 'missing' : 'error')
      })
    return () => { alive = false }
  }, [open, itemId])

  const sections = data?.sections || data?.headings || []
  const columns = data?.columns || []
  const text = data?.text ?? data?.content ?? ''
  const shown = Math.min(text.length, 4000)
  // 后端 `chars` 是全文字数；正文只返回前 4000 字
  const totalChars = Math.max(Number(data?.chars) || 0, text.length)

  return (
    <Modal
      open={open}
      title={`报告模板预览${item ? ` · ${cleanText(item.name)}` : ''}`}
      width={780}
      footer={null}
      onCancel={onClose}
      destroyOnHidden
    >
      <div className="gsagt-tpl">
        {item && (
          <p className="gsagt-tpl__meta">
            {docKind(item.source_file)}
            {sections.length > 0 && ` · ${sections.length} 个章节`}
            {text ? (totalChars > shown ? ` · 共 ${totalChars.toLocaleString('en-US')} 字，显示前 ${shown.toLocaleString('en-US')} 字` : ` · ${shown.toLocaleString('en-US')} 字`) : ''}
          </p>
        )}

        {state === 'loading' && (
          <div className="gsagt-preview__loading">
            <Spin size="small" />
            <span>正在读取模板…</span>
          </div>
        )}

        {state === 'missing' && <p className="gsagt-empty">{MISSING_TEMPLATE_NOTE}</p>}
        {state === 'error' && <p className="gsagt-empty">{errorText || '读取模板失败，请稍后重试。'}</p>}

        {state === 'ok' && (
          <>
            <div className="gsagt-tpl__block">
              <div className="gsagt-tpl__label">章节结构</div>
              {sections.length > 0 ? (
                <ol className="gsagt-tpl__sections">
                  {sections.map((section, index) => (
                    <li key={`${section}-${index}`}>{cleanText(section)}</li>
                  ))}
                </ol>
              ) : (
                <p className="gsagt-empty">这份模板没有解析出章节标题。</p>
              )}
            </div>

            {columns.length > 0 && (
              <div className="gsagt-tpl__block">
                <div className="gsagt-tpl__label">表格版式</div>
                <div className="gsagt-tpl__columns">
                  {columns.map((column, index) => (
                    <span key={`${column}-${index}`} className="gs-chip gs-chip--muted">{cleanText(column)}</span>
                  ))}
                </div>
              </div>
            )}

            <div className="gsagt-tpl__block">
              <div className="gsagt-tpl__label">正文（前 4000 字）</div>
              {text ? (
                <pre className="gsagt-tpl__text">{cleanText(text.slice(0, 4000))}</pre>
              ) : (
                <p className="gsagt-empty">这份模板没有可显示的文本内容。</p>
              )}
            </div>
          </>
        )}
      </div>
    </Modal>
  )
}
