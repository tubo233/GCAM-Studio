import React, { useState } from 'react'
import { apiGet, apiPost } from '../../api'
import type { HealthNetwork } from '../../types'
import {
  Note,
  UNSUPPORTED_TEXT,
  errorText,
  isBusy,
  isUnsupported,
  type InlineNoteState,
} from './shared'

interface Props {
  health: any
  canEdit: boolean
}

async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    try {
      const area = document.createElement('textarea')
      area.value = text
      document.body.appendChild(area)
      area.select()
      const ok = document.execCommand('copy')
      document.body.removeChild(area)
      return ok
    } catch {
      return false
    }
  }
}

export default function LanSection({ health, canEdit }: Props) {
  const [busy, setBusy] = useState<string | null>(null)
  const [note, setNote] = useState<InlineNoteState>(null)

  const network: HealthNetwork | undefined = health?.network
  const urls = Array.isArray(network?.lan_urls) ? network.lan_urls : []
  const ipv4 = Array.isArray(network?.local_ipv4) ? network.local_ipv4 : []
  const lanOpen = !!network?.lan_enabled && urls.length > 0
  const bindText =
    network && network.bind_host != null && network.bind_port != null
      ? `${network.bind_host}:${network.bind_port}`
      : '无法确认'

  const run = async (key: string, task: () => Promise<string>) => {
    setBusy(key)
    setNote(null)
    try {
      const text = await task()
      setNote({ text, tone: 'ok' })
    } catch (err) {
      setNote({
        text: isUnsupported(err) ? UNSUPPORTED_TEXT : errorText(err, '操作失败'),
        tone: isUnsupported(err) ? 'muted' : isBusy(err) ? 'warn' : 'err',
      })
    } finally {
      setBusy(null)
    }
  }

  const copyAddress = async (url: string) => {
    const ok = await copyText(url)
    setNote(ok ? { text: '已复制地址', tone: 'ok' } : { text: '复制失败，请手动选择地址复制', tone: 'err' })
  }

  return (
    <section id="lan" aria-labelledby="gs-set-lan-title" className="gs-card gs-card--lg gs-set-section">
      <h2 id="gs-set-lan-title" className="gs-set-section__title">局域网访问与维护</h2>

      {lanOpen ? (
        <div className="gs-set-lan-box">
          <span className="gs-set-lan-box__label">同事访问地址</span>
          <div className="gs-set-lan-list">
            {urls.map((url) => (
              <div key={url} className="gs-set-lan-url">
                <span className="gs-mono">{url}</span>
                <button type="button" className="gs-set-btn gs-set-btn--sm" onClick={() => void copyAddress(url)}>
                  复制
                </button>
              </div>
            ))}
          </div>
        </div>
      ) : network ? (
        <div className="gs-set-lan-box gs-set-lan-box--off">
          <span className="gs-set-lan-box__label">未开放局域网访问</span>
          <span className="gs-set-help">
            当前监听 <span className="gs-mono">{bindText}</span>
            {ipv4.length > 0 ? ` · 本机 IPv4 ${ipv4.join('、')}` : ''}
          </span>
        </div>
      ) : (
        <div className="gs-set-lan-box">
          <span className="gs-set-lan-box__label">同事访问地址</span>
          <span className="gs-set-lan-box__mono gs-mono">http://[本机局域网 IP]:[端口]</span>
        </div>
      )}

      <ul className="gs-set-lan-rules">
        <li>同事可以改情景参数、运行模型、看结果；不能改本页路径，也看不到 AI 智能体。</li>
        <li>
          程序更新由 <span className="gs-mono gs-set-inline-mono">启动.bat</span> 完成：等运行结束、关掉启动窗口再重新双击；只刷新网页不会更新。
        </li>
      </ul>

      <div className="gs-set-actions">
        <button
          type="button"
          className="gs-set-btn"
          disabled={!canEdit || busy === 'catalog'}
          onClick={() =>
            void run('catalog', async () => {
              await apiGet('/api/catalog?force=true')
              return '目录索引已重建'
            })
          }
        >
          {busy === 'catalog' ? '正在重建…' : '重建目录索引'}
        </button>
        <button
          type="button"
          className="gs-set-btn"
          disabled={!canEdit || busy === 'logs'}
          onClick={() =>
            void run('logs', async () => {
              await apiPost('/api/maintenance/open-logs', {})
              return '已打开日志文件夹'
            })
          }
        >
          {busy === 'logs' ? '正在打开…' : '打开日志文件夹'}
        </button>
        <a
          className={`gs-set-btn${canEdit ? '' : ' gs-set-btn--disabled'}`}
          href="/api/diagnostics/export"
          download
          aria-disabled={!canEdit}
          onClick={(event) => {
            if (!canEdit) {
              event.preventDefault()
              return
            }
            setNote({ text: '已开始下载诊断信息', tone: 'ok' })
          }}
        >
          导出诊断信息
        </a>
      </div>

      {note && <Note tone={note.tone}>{note.text}</Note>}

      <span className="gs-set-version gs-num">{`GCAM-China Studio ${health?.version || '0.3.0'}`}</span>
    </section>
  )
}
