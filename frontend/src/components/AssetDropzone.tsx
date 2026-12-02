import React, { useState } from 'react'
import { Alert, Button, Space, Tag, Typography, Upload, message } from 'antd'
import { InboxOutlined, UploadOutlined } from '@ant-design/icons'

const { Text } = Typography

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
    <div>
      <div style={{ fontSize: 13, fontWeight: 600, marginBottom: 6 }}>{title}</div>
      <Upload.Dragger
        accept={ACCEPT}
        multiple={false}
        showUploadList={false}
        disabled={disabled || busy}
        customRequest={upload}
        style={{ padding: '10px 0', background: '#fafbfc' }}
      >
        <p style={{ margin: 0 }}>
          <InboxOutlined style={{ fontSize: 26, color: '#1677ff' }} />
        </p>
        <p style={{ margin: '6px 0 2px', fontSize: 13 }}>
          将文件拖到此处，或 <a>点击选择</a>
        </p>
        <p style={{ margin: 0, fontSize: 12, color: '#8c8c8c' }}>
          支持 Excel / Word / CSV / PDF / TXT，单个文件不超过 20 MB
        </p>
      </Upload.Dragger>
      <div style={{ fontSize: 12, color: '#595959', marginTop: 8, lineHeight: 1.7 }}>
        {description}
      </div>
      {hint && (
        <Alert
          type="info"
          showIcon
          style={{ marginTop: 8, fontSize: 12 }}
          message={<Text style={{ fontSize: 12 }}>{hint}</Text>}
        />
      )}
    </div>
  )
}
