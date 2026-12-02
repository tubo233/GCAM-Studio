import React, { useState } from 'react'
import { Upload, message } from 'antd'
import { InboxOutlined } from '@ant-design/icons'

const ACCEPT = '.xlsx,.xlsm,.xls,.csv,.tsv,.docx,.pdf,.txt,.md'

type Props = {
  title: string
  description: React.ReactNode
  hint?: React.ReactNode
  endpoint: string
  buttonText: string
  onUploaded: (payload: any) => void
  disabled?: boolean
}

/**
 * A reusable drag-and-drop upload zone for the two agent libraries.
 *
 * The upload goes straight to the backend, which parses the file and reports
 * back how many rows it found; the parent then refreshes the list.
 */
export default function AssetDropzone({
  title, description, hint, endpoint, buttonText, onUploaded, disabled,
}: Props) {
  const [busy, setBusy] = useState(false)

  const upload = async (options: any) => {
    const file = options.file as File
    const formData = new FormData()
    formData.append('file', file)
    setBusy(true)
    try {
      const res = await fetch(endpoint, { method: 'POST', body: formData })
      let json: any = null
      try {
        json = await res.json()
      } catch {
        json = null
      }
      if (!res.ok) throw new Error(json?.detail || '上传失败')
      const notes: string[] = json?.data?.notes || []
      message.success(
        `已上传：${json?.data?.name || file.name}` +
          (json?.data?.rows ? `，解析出 ${json.data.rows} 条记录` : '') +
          (notes.length ? `（${notes[0]}）` : ''),
      )
      onUploaded(json?.data)
    } catch (err: any) {
      message.error(err?.message || '上传失败')
    } finally {
      setBusy(false)
    }
    return false
  }

  return (
    <div className="gs-agent-drop">
      <div className="gs-agent-drop__title">{title}</div>
      <Upload.Dragger
        accept={ACCEPT}
        multiple={false}
        showUploadList={false}
        disabled={disabled || busy}
        customRequest={upload}
      >
        <p className="gs-agent-drop__icon"><InboxOutlined /></p>
        <p className="gs-agent-drop__text">
          将文件拖到此处，或 <span className="gs-agent-drop__link">点击选择</span>
          {busy ? '（上传中…）' : ''}
        </p>
        <p className="gs-agent-drop__hint">支持 Excel / Word / CSV / PDF / TXT，单个文件不超过 20 MB</p>
      </Upload.Dragger>
      <div className="gs-agent-drop__desc">{description}</div>
      {hint && <div className="gs-agent-drop__tip">{hint}</div>}
    </div>
  )
}
