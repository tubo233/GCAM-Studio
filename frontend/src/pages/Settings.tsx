import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { message } from 'antd'
import { DesktopOutlined, ReloadOutlined } from '@ant-design/icons'
import { useNavigate } from 'react-router-dom'
import { apiGet, apiPut } from '../api'
import { StepHeader } from '../components/WorkflowChrome'
import { useWorkflowStatus } from '../context/WorkflowStatusContext'
import type { ChatStatus, EnvDetect, StorageInfo } from '../types'
import EnvSection from './settings/EnvSection'
import SourcesSection from './settings/SourcesSection'
import StorageSection from './settings/StorageSection'
import AiSection from './settings/AiSection'
import LanSection from './settings/LanSection'
import SidePanel from './settings/SidePanel'
import {
  Note,
  buildSettingsPatch,
  draftsFromSettings,
  errorText,
  isBusy,
  isUnsupported,
  type Drafts,
} from './settings/shared'
import './Settings.css'

export default function Settings() {
  const nav = useNavigate()
  const { health, refresh } = useWorkflowStatus()

  const [settings, setSettings] = useState<any | null>(null)
  const [settingsError, setSettingsError] = useState('')
  const [detect, setDetect] = useState<EnvDetect | null>(null)
  const [detectUnsupported, setDetectUnsupported] = useState(false)
  const [detectError, setDetectError] = useState('')
  const [detecting, setDetecting] = useState(false)
  const [storage, setStorage] = useState<StorageInfo | null>(null)
  const [storageUnsupported, setStorageUnsupported] = useState(false)
  const [storageError, setStorageError] = useState('')
  const [chatStatus, setChatStatus] = useState<ChatStatus | null>(null)
  const [chatUnsupported, setChatUnsupported] = useState(false)
  const [chatError, setChatError] = useState('')
  const [aiForbidden, setAiForbidden] = useState(false)
  const [drafts, setDrafts] = useState<Drafts>(() => draftsFromSettings(null))
  const draftsInit = useRef(false)
  const [saving, setSaving] = useState(false)

  const canEdit = health?.can_edit_settings === true

  const loadSettings = useCallback(async () => {
    try {
      const saved = await apiGet<any>('/api/settings')
      setSettings(saved)
      setSettingsError('')
      if (!draftsInit.current) {
        setDrafts(draftsFromSettings(saved))
        draftsInit.current = true
      }
      return saved
    } catch (err) {
      setSettingsError(errorText(err, '无法读取设置'))
      return null
    }
  }, [])

  const loadDetect = useCallback(async (refreshScan = false) => {
    setDetecting(refreshScan)
    try {
      const result = await apiGet<EnvDetect>('/api/env/detect', refreshScan ? { refresh: true } : undefined)
      setDetect(result)
      setDetectUnsupported(false)
      setDetectError('')
    } catch (err) {
      setDetect(null)
      if (isUnsupported(err)) {
        setDetectUnsupported(true)
        setDetectError('')
      } else {
        setDetectUnsupported(false)
        setDetectError(errorText(err, '环境检测失败'))
      }
    } finally {
      setDetecting(false)
    }
  }, [])

  const loadStorage = useCallback(async () => {
    try {
      const result = await apiGet<StorageInfo>('/api/storage')
      setStorage(result)
      setStorageUnsupported(false)
      setStorageError('')
    } catch (err) {
      setStorage(null)
      if (isUnsupported(err)) {
        setStorageUnsupported(true)
        setStorageError('')
      } else {
        setStorageUnsupported(false)
        setStorageError(errorText(err, '无法统计存储占用'))
      }
    }
  }, [])

  const loadChat = useCallback(async () => {
    try {
      const result = await apiGet<ChatStatus>('/api/chat/status')
      setChatStatus(result)
      setChatUnsupported(false)
      setChatError('')
      setAiForbidden(false)
    } catch (err) {
      setChatStatus(null)
      setChatError('')
      if (err?.response?.status === 403) {
        setAiForbidden(true)
        setChatUnsupported(false)
      } else if (isUnsupported(err)) {
        setChatUnsupported(true)
        setAiForbidden(false)
      } else {
        setChatUnsupported(false)
        setChatError(errorText(err, '无法读取 AI 配置'))
      }
    }
  }, [])

  useEffect(() => {
    void loadSettings()
    void loadDetect(false)
    void loadStorage()
    void loadChat()
  }, [loadSettings, loadDetect, loadStorage, loadChat])

  const putSettings = useCallback(
    async (patch: any) => {
      const saved = await apiPut<any>('/api/settings', patch)
      if (saved && typeof saved === 'object') {
        setSettings((prev: any) => (prev ? { ...prev, ...saved } : saved))
      }
      refresh()
      return saved
    },
    [refresh],
  )

  const updateDrafts = useCallback((patch: Partial<Drafts>) => {
    setDrafts((prev) => ({ ...prev, ...patch }))
  }, [])

  const patch = useMemo(() => buildSettingsPatch(drafts, settings), [drafts, settings])
  const unsaved = Object.keys(patch).length

  const saveDrafts = async () => {
    if (!canEdit || unsaved === 0) return
    setSaving(true)
    try {
      const saved = await putSettings(patch)
      const migration = saved?.migration
      if (migration?.from && migration?.to) {
        message.success(`已将数据从 ${migration.from} 迁到 ${migration.to}`)
      } else {
        message.success('设置已保存')
      }
      const next = { ...(settings || {}), ...(saved && typeof saved === 'object' ? saved : {}) }
      setDrafts(draftsFromSettings(next))
    } catch (err) {
      const text = errorText(err, '保存设置失败')
      if (isBusy(err)) message.warning(text)
      else message.error(text)
    } finally {
      setSaving(false)
    }
  }

  const afterJob = useCallback(() => {
    void loadDetect(false)
    void loadSettings()
    void loadStorage()
    void loadChat()
    refresh()
  }, [loadDetect, loadSettings, loadStorage, loadChat, refresh])

  const refreshAll = async () => {
    await Promise.all([loadDetect(true), loadSettings(), loadStorage(), loadChat()])
    refresh()
    message.success('已重新检测')
  }

  const showSources = useMemo(() => {
    if (!settings) return false
    return ['download_strategy', 'download_mirrors', 'download_custom_urls', 'download_cache_dir', 'download_proxy'].some(
      (key) => settings[key] !== undefined,
    )
  }, [settings])

  return (
    <div className="gs-page">
      <StepHeader
        eyebrow={
          <span className="gs-set-eyebrow">
            <DesktopOutlined aria-hidden="true" />
            只在运行模型的这台电脑上可修改 · 局域网同事只能查看
          </span>
        }
        title="环境设置"
        description="准备好 GCAM-China、Java 和 R 就能运行模型。没装的可以在这里一键下载，已装的会自动找到。"
        extra={
          <button
            type="button"
            className="gs-set-btn"
            style={{ height: 40 }}
            disabled={!canEdit || detecting}
            onClick={() => void refreshAll()}
          >
            <ReloadOutlined spin={detecting} />
            重新检测全部
          </button>
        }
      />

      {health && !canEdit && (
        <div className="gs-set-readonly">JDK / GCAM 路径属于运行模型的电脑，请在那台电脑上修改。</div>
      )}
      {settingsError && <Note tone="err">{settingsError}</Note>}

      <div className="gs-set-layout">
        <div className="gs-set-main">
          <EnvSection
            settings={settings}
            health={health}
            detect={detect}
            detectUnsupported={detectUnsupported}
            detectError={detectError}
            canEdit={canEdit}
            onPutSettings={putSettings}
            onReloadDetect={() => void loadDetect(false)}
            onAfterJob={afterJob}
          />
          {showSources && (
            <SourcesSection
              settings={settings}
              detect={detect}
              detectUnsupported={detectUnsupported}
              canEdit={canEdit}
              drafts={drafts}
              onDraft={updateDrafts}
            />
          )}
          <StorageSection
            settings={settings}
            canEdit={canEdit}
            storage={storage}
            storageUnsupported={storageUnsupported}
            storageError={storageError}
            drafts={drafts}
            onDraft={updateDrafts}
            onPutSettings={putSettings}
            onReloadStorage={() => void loadStorage()}
          />
          <AiSection
            settings={settings}
            canEdit={canEdit}
            chatStatus={chatStatus}
            chatUnsupported={chatUnsupported}
            chatError={chatError}
            aiForbidden={aiForbidden}
            onForbidden={() => setAiForbidden(true)}
            onReloadChat={() => void loadChat()}
            drafts={drafts}
            onDraft={updateDrafts}
            onPutSettings={putSettings}
          />
          <LanSection health={health} canEdit={canEdit} />
        </div>

        <SidePanel
          health={health}
          settings={settings}
          detect={detect}
          storage={storage}
          chatStatus={chatStatus}
          canEdit={canEdit}
          unsaved={unsaved}
          saving={saving}
          onSave={() => void saveDrafts()}
          onBack={() => nav('/overview')}
          showSources={showSources}
        />
      </div>
    </div>
  )
}
