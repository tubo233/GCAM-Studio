import React, { useEffect, useState } from 'react'
import { Alert, Button, Modal, Space, Spin, Typography, message } from 'antd'
import { FolderOpenOutlined } from '@ant-design/icons'
import { apiGet } from '../../api'
import { errorText } from './shared'

export type BrowseMode = 'folder' | 'file'

type DirEntry = { name: string; path: string }

function parentOf(path: string): string {
  const trimmed = path.replace(/[\\/]+$/, '')
  const idx = Math.max(trimmed.lastIndexOf('\\'), trimmed.lastIndexOf('/'))
  if (idx <= 0) return ''
  if (trimmed.charAt(idx - 1) === ':') return trimmed.slice(0, idx + 1)
  return trimmed.slice(0, idx)
}

/** 沿用原设置页的目录/文件选择器：先看磁盘，再逐层进入。 */
export default function PathBrowser({
  mode,
  title,
  initial,
  onCancel,
  onSelect,
}: {
  mode: BrowseMode
  title: string
  initial: string
  onCancel: () => void
  onSelect: (path: string) => void
}) {
  const [current, setCurrent] = useState('')
  const [parent, setParent] = useState<string | null>(null)
  const [dirs, setDirs] = useState<DirEntry[]>([])
  const [files, setFiles] = useState<DirEntry[]>([])
  const [drives, setDrives] = useState<DirEntry[]>([])
  const [truncated, setTruncated] = useState(false)
  const [atDrives, setAtDrives] = useState(true)
  const [loading, setLoading] = useState(true)

  const loadDrives = async () => {
    setLoading(true)
    try {
      const list = await apiGet<DirEntry[]>('/api/fs/drives')
      setDrives(list || [])
      setAtDrives(true)
      setCurrent('')
      setParent(null)
      setDirs([])
      setFiles([])
      setTruncated(false)
    } catch (err: any) {
      message.error(errorText(err, '无法读取磁盘列表'))
    } finally {
      setLoading(false)
    }
  }

  const loadDir = async (path: string) => {
    setLoading(true)
    try {
      const listing = await apiGet<any>('/api/fs/list', { path })
      setAtDrives(false)
      setCurrent(listing.path || path)
      setParent(listing.parent ?? null)
      setDirs(listing.dirs || [])
      setFiles(listing.files || [])
      setTruncated(!!listing.truncated)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    const start = initial.trim()
    if (!start) {
      loadDrives()
      return
    }
    loadDir(start).catch(async () => {
      const parentPath = parentOf(start)
      if (!parentPath) {
        await loadDrives()
        return
      }
      try {
        await loadDir(parentPath)
      } catch (err: any) {
        message.error(errorText(err, '无法打开该路径'))
        await loadDrives()
      }
    })
    // 每次打开都重新挂载，初始路径只取一次。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  return (
    <Modal
      open
      title={title}
      width={720}
      onCancel={onCancel}
      onOk={() => {
        if (mode === 'folder' && current) onSelect(current)
      }}
      okText="使用当前文件夹"
      cancelText={mode === 'folder' ? '取消' : '关闭'}
      okButtonProps={{ disabled: mode !== 'folder' || !current, style: mode === 'folder' ? undefined : { display: 'none' } }}
    >
      <Space style={{ marginBottom: 8 }}>
        <Button disabled={loading || atDrives} onClick={() => (parent ? loadDir(parent).catch((err) => message.error(errorText(err, '无法打开上层目录'))) : loadDrives())}>
          向上
        </Button>
        <Typography.Text ellipsis style={{ maxWidth: 560 }}>{atDrives ? '此电脑' : current}</Typography.Text>
      </Space>
      <Spin spinning={loading}>
        <div style={{ maxHeight: 420, overflow: 'auto', border: '1px solid var(--gs-divider)', borderRadius: 6 }}>
          {atDrives && drives.map((drive) => (
            <Button key={drive.path} type="text" block style={{ textAlign: 'left' }} icon={<FolderOpenOutlined />} onClick={() => loadDir(drive.path).catch((err) => message.error(errorText(err, '无法打开磁盘')))}>
              {drive.name}
            </Button>
          ))}
          {!atDrives && dirs.map((dir) => (
            <Button key={dir.path} type="text" block style={{ textAlign: 'left' }} icon={<FolderOpenOutlined />} onClick={() => loadDir(dir.path).catch((err) => message.error(errorText(err, '无法打开文件夹')))}>
              {dir.name}
            </Button>
          ))}
          {!atDrives && mode === 'file' && files.map((file) => (
            <Button key={file.path} type="text" block style={{ textAlign: 'left' }} onClick={() => onSelect(file.path)}>
              {file.name}
            </Button>
          ))}
          {!atDrives && dirs.length === 0 && (mode !== 'file' || files.length === 0) && (
            <div style={{ padding: 12 }} className="muted">这个文件夹是空的</div>
          )}
        </div>
      </Spin>
      {truncated && <Alert style={{ marginTop: 8 }} type="warning" showIcon message="条目太多，只显示了一部分。" />}
      {mode === 'file' && <p className="page-sub">点文件名即可选中。点文件夹进入下一层。</p>}
    </Modal>
  )
}
