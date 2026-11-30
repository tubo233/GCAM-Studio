import React, { useEffect, useRef, useState } from 'react'
import {
  Alert, Button, Card, Collapse, Empty, Input, Modal, Space, Spin, Table, Tabs, Tag, Typography, Upload, message,
} from 'antd'
import {
  ArrowDownOutlined, ClearOutlined, MessageOutlined, SendOutlined, StopOutlined,
  UploadOutlined, FileTextOutlined, DeleteOutlined,
} from '@ant-design/icons'
import { Link } from 'react-router-dom'
import ReactECharts from 'echarts-for-react'
import { apiGet, apiStream, fmtSize } from '../api'
import { useProfiles } from '../context/ProfileContext'

const { Title, Text, Paragraph } = Typography

type Citation = { label: string; url: string; id?: string }
type Artifact =
  | { type: 'table'; title: string; columns: string[]; rows: any[]; citation?: Citation }
  | { type: 'chart'; title: string; option: any }

type ChatMessage = {
  id: string
  role: 'user' | 'assistant'
  content: string
  streaming?: boolean
  artifacts?: Artifact[]
  tools?: { name: string; label: string; args: any }[]
  status?: string
  error?: string
}

const SUGGESTIONS = [
  'gcam-china 模块里有哪些输入数据文件？',
  '帮我看看最近的模型运行结果有哪些',
  '能源相关的输出查询有哪些？',
  '对比一下两次运行的结果差异',
]

let seq = 0
const nextId = () => `m${Date.now()}-${seq++}`

export default function Chat() {
  const { activeId } = useProfiles()
  return <ChatSession key={activeId || "base"} activeId={activeId} />
}

function ChatSession({ activeId }: { activeId: string }) {
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [input, setInput] = useState('')
  const [busy, setBusy] = useState(false)
  const [status, setStatus] = useState('')
  const [chatStatus, setChatStatus] = useState<{ configured: boolean; model: string } | null>(null)
  const [loadError, setLoadError] = useState(false)
  const [template, setTemplate] = useState<{ exists: boolean; name: string; content: string; size: number } | null>(null)
  const [templateModal, setTemplateModal] = useState(false)
  const abortRef = useRef<AbortController | null>(null)
  const scrollRef = useRef<HTMLDivElement | null>(null)

  const loadStatus = async () => {
    const [s, t] = await Promise.all([
      apiGet<{ configured: boolean; model: string }>('/api/chat/status'),
      apiGet<{ exists: boolean; name: string; content: string; size: number }>('/api/chat/template'),
    ])
    setChatStatus(s)
    setTemplate(t)
    setLoadError(false)
  }

  useEffect(() => {
    loadStatus().catch(() => setLoadError(true))
    return () => abortRef.current?.abort()
  }, [])

  useEffect(() => {
    const el = scrollRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [messages, status])

  const updateAssistant = (id: string, patch: Partial<ChatMessage>) => {
    setMessages((prev) => prev.map((m) => (m.id === id ? { ...m, ...patch } : m)))
  }

  const send = async (text?: string) => {
    const question = (text ?? input).trim()
    if (!question || busy || abortRef.current) return
    if (!chatStatus?.configured) {
      message.warning('请先在「设置与诊断」配置大模型地址和模型，并设置环境变量 GCAM_STUDIO_LLM_API_KEY。')
      return
    }
    const userMsg: ChatMessage = { id: nextId(), role: 'user', content: question }
    const assistantId = nextId()
    const assistantMsg: ChatMessage = { id: assistantId, role: 'assistant', content: '', streaming: true, tools: [] }
    const history = messages
      .filter((m) => !m.error && m.content)
      .map((m) => ({ role: m.role, content: m.content }))
    setMessages((prev) => [...prev, userMsg, assistantMsg])
    setInput('')
    setBusy(true)
    setStatus('正在分析')
    const controller = new AbortController()
    abortRef.current = controller

    let acc = ''
    let finished = false
    const tools: { name: string; label: string; args: any }[] = []
    try {
      await apiStream(
        '/api/chat',
        { question, history, profile_id: activeId || '' },
        (evt) => {
          const d = evt.data || {}
          if (evt.event === 'status') {
            setStatus(d.message || '正在分析')
          } else if (evt.event === 'delta') {
            acc += d.text || ''
            updateAssistant(assistantId, { content: acc })
          } else if (evt.event === 'artifacts') {
            updateAssistant(assistantId, { artifacts: d.items || [] })
          } else if (evt.event === 'error') {
            finished = true
            updateAssistant(assistantId, { error: d.message || '发生错误', streaming: false })
            setStatus('')
          } else if (evt.event === 'done') {
            finished = true
            const toolsFromServer = d.tools || []
            if (toolsFromServer.length) {
              tools.push(...toolsFromServer.map((t: any) => ({ name: t.name, label: t.label || t.name, args: t.args })))
            }
            updateAssistant(assistantId, {
              content: d.answer || acc,
              artifacts: d.artifacts || [],
              tools: tools.length ? tools : undefined,
              streaming: false,
            })
            setStatus('')
          }
        },
        controller.signal,
      )
      if (!finished) throw new Error('连接提前结束，请重试。')
    } catch (err: any) {
      if (err?.name !== 'AbortError') {
        updateAssistant(assistantId, { error: err?.message || '连接失败', streaming: false })
      } else {
        updateAssistant(assistantId, { content: acc || '（已停止）', streaming: false })
      }
      setStatus('')
    } finally {
      abortRef.current = null
      setBusy(false)
    }
  }

  const stop = () => {
    abortRef.current?.abort()
    setStatus('')
  }

  const clear = () => {
    if (busy) return
    setMessages([])
  }

  const uploadTemplate = async (options: any) => {
    const file = options.file as File
    const formData = new FormData()
    formData.append('file', file)
    try {
      const res = await fetch('/api/chat/template', { method: 'POST', body: formData })
      const json = await res.json()
      if (!res.ok) throw new Error(json?.detail || '上传失败')
      message.success(`范例已上传：${json.data.chars} 字`)
      await loadStatus()
      setTemplateModal(true)
    } catch (err: any) {
      message.error(err?.message || '上传失败')
    }
    return false
  }

  const deleteTemplate = async () => {
    try {
      const res = await fetch('/api/chat/template', { method: 'DELETE' })
      if (!res.ok) throw new Error('删除失败')
      message.success('范例已删除')
      await loadStatus()
    } catch (err: any) {
      message.error(err?.message || '删除失败')
    }
  }

  const renderArtifact = (a: Artifact, idx: number) => {
    if (a.type === 'table') {
      const columns = (a.columns || []).map((c) => ({ title: c, dataIndex: c, key: c, ellipsis: true, width: 140 }))
      return (
        <div key={idx} style={{ marginTop: 12 }}>
          <div style={{ fontSize: 13, fontWeight: 500, marginBottom: 6 }}>
            <FileTextOutlined /> {a.title}
          </div>
          <Table
            size="small"
            rowKey={(_, i) => String(i)}
            columns={columns}
            dataSource={a.rows || []}
            pagination={(a.rows || []).length > 20 ? { pageSize: 20, size: 'small' } : false}
            scroll={{ x: 'max-content', y: 320 }}
          />
          {a.citation && (
            <div style={{ marginTop: 6 }}>
              <Text type="secondary" style={{ fontSize: 12 }}>来源：</Text>
              <Tag color="blue" onClick={() => window.location.assign(a.citation!.url)} style={{ cursor: 'pointer' }}>
                {a.citation.label}
              </Tag>
            </div>
          )}
        </div>
      )
    }
    if (a.type === 'chart') {
      return (
        <div key={idx} style={{ marginTop: 12 }}>
          <div style={{ fontSize: 13, fontWeight: 500, marginBottom: 6 }}>{a.title}</div>
          <ReactECharts option={a.option} style={{ height: 300 }} notMerge lazyUpdate />
        </div>
      )
    }
    return null
  }

  const renderMessage = (m: ChatMessage) => {
    if (m.role === 'user') {
      return (
        <div key={m.id} style={{ display: 'flex', justifyContent: 'flex-end', marginBottom: 16 }}>
          <div style={{
            maxWidth: '76%', background: '#1677ff', color: '#fff', padding: '10px 14px',
            borderRadius: '12px 12px 2px 12px', whiteSpace: 'pre-wrap', fontSize: 14, lineHeight: 1.6,
          }}>
            {m.content}
          </div>
        </div>
      )
    }
    const items: any[] = []
    if (m.tools && m.tools.length) {
      items.push({
        key: 'tools',
        label: `数据查证过程（${m.tools.length} 步）`,
        children: (
          <ol style={{ margin: 0, paddingLeft: 20, fontSize: 12 }}>
            {m.tools.map((t, i) => (
              <li key={i}>
                <Text type="secondary">{t.label}</Text>
                {Object.keys(t.args || {}).length > 0 && (
                  <Text type="secondary" code style={{ marginLeft: 8, fontSize: 11 }}>
                    {JSON.stringify(t.args)}
                  </Text>
                )}
              </li>
            ))}
          </ol>
        ),
      })
    }
    return (
      <div key={m.id} style={{ display: 'flex', justifyContent: 'flex-start', marginBottom: 20 }}>
        <div style={{
          maxWidth: '88%', background: '#fff', border: '1px solid #f0f0f0', padding: '12px 16px',
          borderRadius: '12px 12px 12px 2px', fontSize: 14, lineHeight: 1.7,
        }}>
          {m.status && !m.content && (
            <Space><Spin size="small" /><Text type="secondary">{m.status}</Text></Space>
          )}
          {m.content && <div style={{ whiteSpace: 'pre-wrap' }}>{m.content}{m.streaming && <span className="chat-cursor">▋</span>}</div>}
          {m.error && <Alert type="error" showIcon message={m.error} style={{ marginTop: 8 }} />}
          {!m.streaming && m.artifacts && m.artifacts.length > 0 && (
            <Tabs
              size="small"
              style={{ marginTop: 10 }}
              items={[
                {
                  key: 'answer',
                  label: '文字回答',
                  children: <div style={{ whiteSpace: 'pre-wrap', minHeight: 40 }}>{m.content}</div>,
                },
                {
                  key: 'data',
                  label: `数据与图表 (${m.artifacts.length})`,
                  children: <>{m.artifacts!.map((a, i) => renderArtifact(a, i))}</>,
                },
              ]}
            />
          )}
          {!m.streaming && items.length > 0 && (
            <Collapse ghost size="small" style={{ marginTop: 8 }} items={items} />
          )}
        </div>
      </div>
    )
  }

  return (
    <div>
      <Title level={3} className="page-title">数据对话</Title>
      <p className="page-sub">
        用自然语言询问 GCAM-CHINA 的模型输入数据与运行结果。助手会先查证真实数据再作答，全程只读，不会修改数据或触发模型计算。
      </p>

      {loadError && <Alert type="error" showIcon message="无法读取对话状态，请刷新页面重试。" />}
      {chatStatus && !chatStatus.configured && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message="尚未配置大模型"
          description="请到「环境设置与诊断」填写接口地址和模型名，设置 GCAM_STUDIO_LLM_API_KEY 后重启 Studio。"
        />
      )}

      {chatStatus?.configured && (
        <Alert type="info" showIcon style={{ marginBottom: 12 }}
          message={`发送时，问题和查证所需的数据片段会传给已配置的服务（${chatStatus.model}）。`}
          description="输入按当前情景读取，导出的结果可跨情景对比。" />
      )}
      <Card
        size="small"
        styles={{ body: { padding: 0 } }}
        extra={
          <Space size={4}>
            {!chatStatus?.configured && <Link to="/settings">配置模型</Link>}
            <Button size="small" icon={<FileTextOutlined />} onClick={() => setTemplateModal(true)}>
              回答范例 {template?.exists ? <Tag color="green" style={{ marginLeft: 4 }}>已设置</Tag> : null}
            </Button>
            <Button size="small" icon={<ClearOutlined />} onClick={clear} disabled={busy || messages.length === 0}>清空</Button>
          </Space>
        }
        title={<Space><MessageOutlined /><span>对话</span>{status && <Tag color="processing">{status}</Tag>}</Space>}
      >
        <div
          ref={scrollRef}
          style={{ height: 'min(62vh, 620px)', overflowY: 'auto', padding: '16px 20px', background: '#fafbfc' }}
        >
          {messages.length === 0 ? (
            <div style={{ textAlign: 'center', marginTop: 60 }}>
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={<Text type="secondary">试着问一个问题，或点击下方的示例</Text>}
              />
              <div style={{ marginTop: 16, display: 'flex', gap: 8, flexWrap: 'wrap', justifyContent: 'center' }}>
                {SUGGESTIONS.map((s) => (
                  <Tag key={s} color="blue" style={{ cursor: 'pointer', padding: '6px 10px' }} onClick={() => send(s)}>
                    {s}
                  </Tag>
                ))}
              </div>
            </div>
          ) : (
            messages.map(renderMessage)
          )}
        </div>
        <div style={{ padding: '12px 16px', borderTop: '1px solid #f0f0f0', background: '#fff' }}>
          <Space.Compact style={{ width: '100%' }}>
            <Input.TextArea
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onPressEnter={(e) => { if (!e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); send() } }}
              autoSize={{ minRows: 2, maxRows: 6 }}
              placeholder="输入你的问题，例如：四川省电力行业的输入参数有哪些？"
              maxLength={12000}
              disabled={busy}
            />
          </Space.Compact>
          <div style={{ display: 'flex', justifyContent: 'space-between', marginTop: 8 }}>
            <Text type="secondary" style={{ fontSize: 12 }}>Enter 发送，Shift+Enter 换行</Text>
            <Space>
              {busy && <Button icon={<StopOutlined />} danger onClick={stop}>停止</Button>}
              <Button type="primary" icon={<SendOutlined />} loading={busy} disabled={!chatStatus?.configured || !input.trim()} onClick={() => send()}>
                发送
              </Button>
            </Space>
          </div>
        </div>
      </Card>

      <Modal
        open={templateModal}
        title="回答范例模板"
        onCancel={() => setTemplateModal(false)}
        footer={null}
        width={720}
      >
        <Paragraph type="secondary">
          上传一份历史报告作为范例（.md / .txt / .docx），助手会模仿它的章节结构与用语风格来组织回答；数值仍来自当前查证的真实数据。
        </Paragraph>
        <Space style={{ marginBottom: 12 }}>
          <Upload accept=".md,.txt,.docx" showUploadList={false} customRequest={uploadTemplate}>
            <Button icon={<UploadOutlined />}>上传范例</Button>
          </Upload>
          {template?.exists && <Button danger icon={<DeleteOutlined />} onClick={deleteTemplate}>删除</Button>}
          {template?.exists && <Text type="secondary">{template.name} · {fmtSize(template.size || 0)}</Text>}
        </Space>
        <Input.TextArea
          value={template?.content || ''}
          autoSize={{ minRows: 8, maxRows: 20 }}
          placeholder="尚未上传范例。上传后可在此预览内容。"
          readOnly
        />
      </Modal>
    </div>
  )
}
