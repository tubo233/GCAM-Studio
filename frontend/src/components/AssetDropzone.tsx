import React, { useState } from 'react'
import { Upload, message } from 'antd'
import { UploadOutlined } from '@ant-design/icons'

/**
 * 智能体资料卡底部的上传按钮（校正数据 / 报告模板各一个）。
 *
 * 0.3 去掉了原来「分析资料库」里的拖拽区与合并上传弹窗，改为每张卡片一个按钮；
 * 上传逻辑（multipart → 后端解析 → 回调刷新）沿用原来的 AssetDropzone，文件名保留不变。
 */
type Props = {
  endpoint: string
  accept: string
  label: string
  onUploaded: (payload: any) => void
  disabled?: boolean
}

export default function AssetUploadButton({
  endpoint, accept, label, onUploaded, disabled,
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
    <Upload
      accept={accept}
      multiple={false}
      showUploadList={false}
      disabled={disabled || busy}
      customRequest={upload}
    >
      <button type="button" className="gsagt-upload" disabled={disabled || busy}>
        <UploadOutlined />
        {busy ? '上传中…' : label}
      </button>
    </Upload>
  )
}
