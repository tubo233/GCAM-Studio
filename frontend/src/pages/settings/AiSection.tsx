import React, { useState } from 'react'
import { Modal } from 'antd'
import { apiDelete, apiPost, apiPut } from '../../api'
import type { ChatStatus } from '../../types'
import {
  Note,
  UNSUPPORTED_TEXT,
  errorText,
  isBusy,
  isUnsupported,
  llmSettingsPatch,
  type Drafts,
  type InlineNoteState,
  type NoteTone,
} from './shared'

interface Props {
  settings: any
  canEdit: boolean
  chatStatus: ChatStatus | null
  chatUnsupported: boolean
  chatError: string
  aiForbidden: boolean
  onForbidden: () => void
  onReloadChat: () => void
  drafts: Drafts
  onDraft: (patch: Partial<Drafts>) => void
  onPutSettings: (patch: any) => Promise<any>
}

export default function AiSection({
  settings,
  canEdit,
  chatStatus,
  chatUnsupported,
  chatError,
  aiForbidden,
  onForbidden,
  onReloadChat,
  drafts,
  onDraft,
  onPutSettings,
}: Props) {
  const [keyInput, setKeyInput] = useState('')
  const [keyBusy, setKeyBusy] = useState(false)
  const [keyNote, setKeyNote] = useState<InlineNoteState>(null)
  const [models, setModels] = useState<string[] | null>(null)
  const [modelsOpen, setModelsOpen] = useState(false)
  const [modelsLoading, setModelsLoading] = useState(false)
  const [modelsError, setModelsError] = useState('')
  const [modelsFetched, setModelsFetched] = useState(false)
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<any>(null)
  const [testError, setTestError] = useState<InlineNoteState>(null)

  const key = chatStatus?.key
  const keyState = String(key?.state || '')
  const isForbidden = (err: any) => err?.response?.status === 403
  const numberOrUndefined = (value: string) => {
    if (value.trim() === '') return undefined
    const number = Number(value)
    return Number.isFinite(number) ? number : undefined
  }

  let keyTone: NoteTone = 'muted'
  let keyText = '正在读取 Key 状态…'
  if (keyState === 'set') {
    keyTone = 'ok'
    keyText =
      key?.source === 'environment'
        ? '使用环境变量 GCAM_STUDIO_LLM_API_KEY'
        : key?.message || `已设置${key?.last4 ? ` · ${key.last4}` : ''}`
  } else if (keyState === 'unreadable') {
    keyTone = 'err'
    keyText = '已保存的 Key 无法读取，请重新填写'
  } else if (keyState === 'unset' || keyState === 'none') {
    keyTone = 'muted'
    keyText = '未设置'
  } else if (chatStatus) {
    keyTone = 'muted'
    keyText = '未设置'
  } else if (chatUnsupported) {
    keyTone = 'muted'
    keyText = UNSUPPORTED_TEXT
  } else if (chatError) {
    keyTone = 'err'
    keyText = '无法读取 Key 状态'
  }

  const headerTone: NoteTone = testResult?.ok
    ? 'ok'
    : keyState === 'set'
      ? 'ok'
      : keyState === 'unreadable'
        ? 'err'
        : 'muted'
  const headerText = testResult?.ok
    ? '连接正常'
    : keyState === 'set'
      ? '已配置'
      : keyState === 'unreadable'
        ? 'Key 无法读取'
        : '未配置'

  const baseUrl = drafts.llm_base_url.trim().replace(/\/+$/, '')

  const saveKey = async () => {
    if (!keyInput.trim()) return
    setKeyBusy(true)
    setKeyNote(null)
    try {
      await apiPut('/api/chat/key', { api_key: keyInput })
      setKeyInput('')
      setKeyNote({ text: 'Key 已保存', tone: 'ok' })
      onReloadChat()
    } catch (err) {
      if (isForbidden(err)) {
        onForbidden()
        return
      }
      setKeyNote({
        text: errorText(err, '保存 Key 失败'),
        tone: isUnsupported(err) ? 'muted' : isBusy(err) ? 'warn' : 'err',
      })
    } finally {
      setKeyBusy(false)
    }
  }

  const deleteKey = () => {
    Modal.confirm({
      title: '删除已保存的 Key？',
      content: '删除后会改用环境变量里的 Key（如果设置了的话）。',
      okText: '删除',
      cancelText: '取消',
      okButtonProps: { danger: true },
      onOk: async () => {
        setKeyNote(null)
        try {
          await apiDelete('/api/chat/key')
          setKeyNote({ text: '已删除保存的 Key', tone: 'ok' })
          onReloadChat()
        } catch (err) {
          if (isForbidden(err)) {
            onForbidden()
            return
          }
          setKeyNote({
            text: errorText(err, '删除 Key 失败'),
            tone: isUnsupported(err) ? 'muted' : isBusy(err) ? 'warn' : 'err',
          })
        }
      },
    })
  }

  const fetchModels = async () => {
    setModelsLoading(true)
    setModelsError('')
    setModelsFetched(false)
    setModelsOpen(true)
    try {
      const result = await apiPost<any>('/api/chat/models', {})
      const list = Array.isArray(result?.models)
        ? result.models.map((item: any) => String(item?.id || '')).filter(Boolean)
        : []
      setModels(list)
      setModelsFetched(true)
    } catch (err) {
      if (isForbidden(err)) {
        onForbidden()
        return
      }
      setModels(null)
      setModelsError(errorText(err, '获取模型列表失败'))
    } finally {
      setModelsLoading(false)
    }
  }

  const testConnection = async () => {
    setTesting(true)
    setTestResult(null)
    setTestError(null)
    try {
      const patch = llmSettingsPatch(drafts, settings)
      if (Object.keys(patch).length) await onPutSettings(patch)
      const result = await apiPost<any>('/api/chat/test', {})
      setTestResult(result)
    } catch (err) {
      if (isForbidden(err)) {
        onForbidden()
        return
      }
      setTestError({
        text: errorText(err, '测试失败，请检查接口地址与模型名。'),
        tone: isBusy(err) ? 'warn' : 'err',
      })
    } finally {
      setTesting(false)
    }
  }

  if (aiForbidden) {
    return (
      <section id="ai" aria-labelledby="gs-set-ai-title" className="gs-card gs-card--lg gs-set-section">
        <h2 id="gs-set-ai-title" className="gs-set-section__title">AI 智能体模型</h2>
        <Note tone="muted">AI 智能体只在模型主机的本地网页开放。</Note>
      </section>
    )
  }

  return (
    <section id="ai" aria-labelledby="gs-set-ai-title" className="gs-card gs-card--lg gs-set-section">
      <div className="gs-set-section__head">
        <h2 id="gs-set-ai-title" className="gs-set-section__title">AI 智能体模型</h2>
        <span className={`gs-set-status gs-set-status--${headerTone}`}>
          <span className="gs-set-status__dot" />
          {headerText}
        </span>
      </div>

      <div className="gs-set-field-row">
        <div className="gs-set-field-col gs-set-field-col--protocol">
          <label className="gs-set-label">接口协议</label>
          <select className="gs-set-field" value="openai" disabled>
            <option value="openai">OpenAI 兼容 · Chat Completions</option>
          </select>
          <span className="gs-set-help">
            请求 <span className="gs-mono">{`${baseUrl || '{API 地址}'}/chat/completions`}</span>
            ，Key 放在 Authorization: Bearer 头里
          </span>
        </div>
        <div className="gs-set-field-col gs-set-field-col--url">
          <label className="gs-set-label">API 地址</label>
          <input
            className="gs-set-field gs-set-field--mono"
            placeholder="https://provider.example/v1"
            value={drafts.llm_base_url}
            disabled={!canEdit}
            onChange={(event) => onDraft({ llm_base_url: event.target.value })}
          />
          <span className="gs-set-help">填到 API 根路径，一般以 /v1 结尾。</span>
        </div>
      </div>

      <div className="gs-set-field-col">
        <label className="gs-set-label">API Key</label>
        <div className="gs-set-inline">
          <input
            className="gs-set-field gs-set-field--mono"
            type="password"
            autoComplete="new-password"
            value={keyInput}
            disabled={!canEdit}
            onChange={(event) => setKeyInput(event.target.value)}
            placeholder="粘贴 Key 后保存"
          />
          <button
            type="button"
            className="gs-set-btn gs-set-btn--lg"
            disabled={!canEdit || keyBusy || !keyInput.trim()}
            onClick={() => void saveKey()}
          >
            {keyBusy ? '正在保存…' : '保存 Key'}
          </button>
        </div>
        <div className="gs-set-keyline">
          <span className={`gs-set-status gs-set-status--${keyTone}`}>
            <span className="gs-set-status__dot" />
            {keyText}
          </span>
          {key?.source === 'saved' && (
            <button type="button" className="gs-set-linkbtn" disabled={!canEdit} onClick={deleteKey}>
              删除已保存的 Key
            </button>
          )}
        </div>
        {chatError && !chatUnsupported && <Note tone="err">{chatError}</Note>}
        {keyNote && <Note tone={keyNote.tone}>{keyNote.text}</Note>}
        <span className="gs-set-help">
          Key 用 Windows 账户加密保存在本机，不写进设置文件；保存后立即生效，不用重启。
        </span>
      </div>

      <div className="gs-set-field-col">
        <label className="gs-set-label">模型名</label>
        <div className="gs-set-inline">
          <input
            className="gs-set-field gs-set-field--mono"
            placeholder="先填地址和 Key，再点获取"
            value={drafts.llm_model}
            disabled={!canEdit}
            onChange={(event) => onDraft({ llm_model: event.target.value })}
          />
          <button
            type="button"
            className="gs-set-btn gs-set-btn--lg"
            aria-expanded={modelsOpen}
            disabled={!canEdit || modelsLoading}
            onClick={() => void fetchModels()}
          >
            {modelsLoading ? '正在获取…' : '获取模型列表'}
          </button>
        </div>
        <span className="gs-set-help">获取列表用的是已保存的地址和 Key，改了地址要先保存。</span>
        {modelsError && <Note tone="err">{modelsError}</Note>}
        {modelsOpen && (
          <div className="gs-set-models" role="listbox" aria-label="可用模型">
            <span className="gs-set-models__head">
              {modelsFetched && models?.length
                ? `这个 Key 可用的 ${models.length} 个模型，点一下填入`
                : modelsLoading
                  ? '正在获取模型列表…'
                  : '模型列表'}
            </span>
            {modelsFetched && models && models.length === 0 && (
              <span className="gs-set-models__empty">服务没有返回任何模型</span>
            )}
            {models?.map((id) => {
              const on = drafts.llm_model === id
              return (
                <button
                  key={id}
                  type="button"
                  role="option"
                  aria-selected={on}
                  className={`gs-set-model-btn gs-mono${on ? ' gs-set-model-btn--on' : ''}`}
                  onClick={() => onDraft({ llm_model: id })}
                >
                  {id}
                </button>
              )
            })}
          </div>
        )}
      </div>

      <div className="gs-set-testline">
        <button
          type="button"
          className="gs-set-btn"
          disabled={!canEdit || testing}
          onClick={() => void testConnection()}
        >
          {testing ? '正在测试…' : '测试连接'}
        </button>
        {testResult && (
          <span className={`gs-set-testline__result gs-set-status--${testResult.ok ? 'ok' : 'err'}`}>
            {testResult.ok
              ? `上次测试：${testResult.message || '连接正常'}${
                  testResult.available_models?.length ? `，返回 ${testResult.available_models.length} 个模型` : ''
                }`
              : `上次测试：${testResult.message || '连接失败'}`}
          </span>
        )}
        {testError && (
          <span className={`gs-set-testline__result gs-set-status--${testError.tone === 'warn' ? 'warn' : 'err'}`}>
            {testError.text}
          </span>
        )}
      </div>

      <details className="gs-set-advanced">
        <summary>高级参数</summary>
        <div className="gs-set-field-row gs-set-advanced__fields">
          <div className="gs-set-field-col gs-set-field-col--third">
            <label className="gs-set-label">温度</label>
            <input
              type="number"
              className="gs-set-field gs-num"
              step={0.1}
              min={0}
              max={2}
              value={drafts.llm_temperature ?? ''}
              disabled={!canEdit}
              onChange={(event) =>
                onDraft({ llm_temperature: numberOrUndefined(event.target.value) })
              }
            />
            <span className="gs-set-help">0–2，越低越稳定</span>
          </div>
          <div className="gs-set-field-col gs-set-field-col--third">
            <label className="gs-set-label">最多查证轮数</label>
            <input
              type="number"
              className="gs-set-field gs-num"
              min={1}
              max={8}
              value={drafts.llm_max_tool_rounds ?? ''}
              disabled={!canEdit}
              onChange={(event) =>
                onDraft({ llm_max_tool_rounds: numberOrUndefined(event.target.value) })
              }
            />
            <span className="gs-set-help">1–8</span>
          </div>
          <div className="gs-set-field-col gs-set-field-col--third">
            <label className="gs-set-label">每次最多读取行数</label>
            <input
              type="number"
              className="gs-set-field gs-num"
              min={20}
              max={200}
              value={drafts.llm_max_rows ?? ''}
              disabled={!canEdit}
              onChange={(event) =>
                onDraft({ llm_max_rows: numberOrUndefined(event.target.value) })
              }
            />
            <span className="gs-set-help">20–200，越多越慢</span>
          </div>
        </div>
      </details>
    </section>
  )
}
