import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Button, Input, Modal, Select, message } from 'antd'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { apiGet, apiPut } from '../../api'
import { useProfiles } from '../../context/ProfileContext'
import { useFocusFlash } from '../../utils/useFocusFlash'
import '../../styles/flash.css'
import ComponentList from './config/ComponentList'
import ConfigSummaryModal from './config/ConfigSummaryModal'
import LineagePanel from './config/LineagePanel'
import SettingsEditor from './config/SettingsEditor'
import { fileNameOf, groupOfComponent, resolveGroup } from './config/configGrouping'
import type {
  CompFilter,
  CompRow,
  ComponentDetail,
  ConfigComponentEntry,
  ConfigData,
  SettingsPatch,
} from './config/types'
import type { XmlItem } from '../../types'
import './Config.css'

/** 组件明细（B6）对不回 config.components 时，按文件值把第 n 次出现配给第 n 个明细 */
function buildRows(config: ConfigData | null, detail: ComponentDetail[] | null): CompRow[] {
  const components: ConfigComponentEntry[] = Array.isArray(config?.components) ? config!.components : []

  if (!detail || !detail.length) {
    // 后端没有 B6：只有名字和文件；状态一律按基线，同名覆盖在前端算
    const ordinalsByName = new Map<string, number[]>()
    components.forEach((item, index) => {
      const list = ordinalsByName.get(item.name) || []
      list.push(index + 1)
      ordinalsByName.set(item.name, list)
    })
    return components.map((item, index) => ({
      key: `c${index}`,
      ordinal: index + 1,
      configIndex: index,
      name: item.name,
      file: item.value,
      group: groupOfComponent(item.name, item.value),
      status: 'baseline',
      exists: null,
      commented: false,
      duplicates: (ordinalsByName.get(item.name) || []).filter((ordinal) => ordinal !== index + 1),
    }))
  }

  const queues = new Map<string, number[]>()
  components.forEach((item, index) => {
    const list = queues.get(item.value) || []
    list.push(index)
    queues.set(item.value, list)
  })

  const rows: CompRow[] = detail.map((item, position) => {
    const file = String(item.file || '')
    const name = String(item.name || '')
    const status = String(item.status || 'baseline')
    const commented = !!item.commented
    const muted = commented || status === 'disabled'
    const queue = queues.get(file) || []
    const configIndex = muted ? null : queue.shift() ?? null
    return {
      key: `d${position}`,
      // 已注释 / 已停用的组件不加载，没有加载序号（记 0，列表显示「—」）；
      // 不能用它在明细里的位置，否则会和真正第 n 个加载的组件撞号
      ordinal: configIndex !== null ? configIndex + 1 : muted ? 0 : position + 1,
      configIndex,
      name,
      file,
      group: resolveGroup(item.group, name, file),
      status,
      exists: typeof item.exists === 'boolean' ? item.exists : null,
      commented,
      duplicates: [],
      size: typeof item.size === 'number' ? item.size : undefined,
      kind: item.kind,
    }
  })

  const ordinalByKey = new Map(rows.map((row) => [row.key, row.ordinal]))
  rows.forEach((row) => {
    // 同名只在真正加载的组件之间算：不加载的那一行自己不算，也不算进别人的同名列表
    if (!row.ordinal) return
    const source = detail[Number(row.key.slice(1))]
    const duplicateOf = Array.isArray(source?.duplicate_of) ? source!.duplicate_of! : []
    if (!duplicateOf.length) return
    row.duplicates = duplicateOf
      .map((index) => ordinalByKey.get(`d${index}`) ?? index + 1)
      .filter((ordinal) => ordinal > 0 && ordinal !== row.ordinal)
  })
  return rows
}

function prefixForKind(kind: string): string {
  if (kind === 'policy') return '../input/policy/'
  if (kind === 'extra') return '../input/extra/'
  return '../input/gcamdata/xml/'
}

export default function Config({ pid }: { pid: string }) {
  const nav = useNavigate()
  const { active } = useProfiles()
  const [searchParams] = useSearchParams()

  const [config, setConfig] = useState<ConfigData | null>(null)
  const [detail, setDetail] = useState<ComponentDetail[] | null>(null)
  const [catalog, setCatalog] = useState<XmlItem[]>([])
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)

  const [filter, setFilter] = useState<CompFilter>('all')
  const [query, setQuery] = useState('')
  const [openGroups, setOpenGroups] = useState<string[]>([])
  const [selectedKey, setSelectedKey] = useState('')
  const [flashKey, setFlashKey] = useState('')

  const [summaryOpen, setSummaryOpen] = useState(false)
  const [replaceRow, setReplaceRow] = useState<CompRow | null>(null)
  const [replaceValue, setReplaceValue] = useState('')

  const pendingSelect = useRef<{ name: string; file: string } | null>(null)
  const openedOnce = useRef('')
  const deepDone = useRef('')

  const load = useCallback(async () => {
    if (!pid) {
      setConfig(null)
      setDetail(null)
      return
    }
    const [cfg, det] = await Promise.all([
      apiGet<ConfigData>(`/api/profiles/${pid}/config`),
      apiGet<{ items?: ComponentDetail[] }>(`/api/profiles/${pid}/config/components/detail`).catch(() => null),
    ])
    setConfig(cfg)
    const items = det && Array.isArray(det.items) ? det.items : null
    setDetail(items && items.length ? items : null)
    setError('')
  }, [pid])

  useEffect(() => {
    load().catch((err) => {
      setConfig(null)
      setError(err?.response?.data?.detail || '配置加载失败')
    })
  }, [load])

  // 替换文件的可选列表（沿用 1.5 / 情景设定里的 XML 目录）
  useEffect(() => {
    if (!pid) {
      setCatalog([])
      return
    }
    let live = true
    apiGet<XmlItem[]>('/api/catalog/xml', { profile_id: pid })
      .then((list) => {
        if (live) setCatalog(Array.isArray(list) ? list : [])
      })
      .catch(() => {
        if (live) setCatalog([])
      })
    return () => {
      live = false
    }
  }, [pid])

  const rows = useMemo(() => buildRows(config, detail), [config, detail])
  const components = useMemo<ConfigComponentEntry[]>(
    () => (Array.isArray(config?.components) ? config!.components : []),
    [config],
  )
  const selected = useMemo(() => rows.find((row) => row.key === selectedKey) || null, [rows, selectedKey])
  const configFile = fileNameOf(active?.base_config || '') || 'configuration.xml'

  const stats = useMemo(() => {
    const changed = rows.filter((row) => row.status === 'overlay').length
    const added = rows.filter((row) => row.status === 'added').length
    const commented = rows.filter((row) => row.commented || row.status === 'disabled').length
    const names = new Map<string, number>()
    rows.forEach((row) => names.set(row.name, (names.get(row.name) || 0) + 1))
    const duplicateGroups = [...names.values()].filter((count) => count > 1).length
    return { changed, added, commented, duplicateGroups }
  }, [rows])

  // 首次载入：默认展开有问题 / 有改动的组，并选中第一行
  useEffect(() => {
    if (!rows.length || openedOnce.current === pid) return
    openedOnce.current = pid
    const flagged = rows.filter(
      (row) =>
        row.status === 'overlay' ||
        row.status === 'added' ||
        row.commented ||
        row.exists === false ||
        row.duplicates.length > 0,
    )
    const groups = [...new Set(flagged.map((row) => row.group))]
    setOpenGroups(groups.length ? groups : [rows[0].group])
  }, [rows, pid])

  useEffect(() => {
    if (!rows.length) {
      setSelectedKey('')
      return
    }
    const pending = pendingSelect.current
    if (pending) {
      const hit = rows.find((row) => row.name === pending.name && row.file === pending.file)
      if (hit) {
        pendingSelect.current = null
        setSelectedKey(hit.key)
        return
      }
    }
    setSelectedKey((current) => (rows.some((row) => row.key === current) ? current : rows[0].key))
  }, [rows])

  // 深链 ?component=&file=：展开所属组、选中并闪烁
  useEffect(() => {
    const wantName = searchParams.get('component') || ''
    const wantFile = searchParams.get('file') || ''
    if ((!wantName && !wantFile) || !rows.length) return
    const signature = `${wantName}|${wantFile}`
    if (deepDone.current === signature) return
    const hit =
      rows.find((row) => (!wantName || row.name === wantName) && (!wantFile || row.file === wantFile)) ||
      rows.find((row) => wantName && row.name === wantName) ||
      rows.find((row) => wantFile && row.file.endsWith(wantFile))
    if (!hit) return
    deepDone.current = signature
    setOpenGroups((current) => (current.includes(hit.group) ? current : [...current, hit.group]))
    setSelectedKey(hit.key)
    setFlashKey(`cfg-${hit.key}`)
  }, [rows, searchParams])

  useFocusFlash(flashKey || null, [flashKey])

  const saveComponents = async (next: ConfigComponentEntry[], okText: string) => {
    if (!config || !pid) return false
    setSaving(true)
    try {
      await apiPut(`/api/profiles/${pid}/config`, { ...config, components: next })
      await load()
      message.success(okText)
      return true
    } catch (err: any) {
      message.error(err?.response?.data?.detail || '保存配置失败')
      return false
    } finally {
      setSaving(false)
    }
  }

  const saveSettings = async (patch: SettingsPatch) => {
    if (!config || !pid) return false
    setSaving(true)
    try {
      await apiPut(`/api/profiles/${pid}/config`, { ...config, ...patch })
      await load()
      message.success('运行设置已保存')
      return true
    } catch (err: any) {
      message.error(err?.response?.data?.detail || '保存设置失败')
      return false
    } finally {
      setSaving(false)
    }
  }

  const moveRow = (row: CompRow, step: -1 | 1) => {
    const index = row.configIndex
    if (index === null || !components.length) return
    const target = index + step
    if (target < 0 || target >= components.length) return
    const next = [...components]
    const [moved] = next.splice(index, 1)
    next.splice(target, 0, moved)
    pendingSelect.current = { name: row.name, file: row.file }
    void saveComponents(next, step < 0 ? `已上移「${row.name}」` : `已下移「${row.name}」`)
  }

  const disableRow = (row: CompRow) => {
    const index = row.configIndex
    if (index === null) return
    Modal.confirm({
      title: '停用组件',
      content: `将从本情景的加载列表里移除「${row.name}」，只影响当前情景，不改动模型文件与其他情景。`,
      okText: '停用',
      cancelText: '取消',
      okButtonProps: { danger: true },
      onOk: async () => {
        const next = components.filter((_, position) => position !== index)
        await saveComponents(next, `已停用「${row.name}」（仅本情景）`)
      },
    })
  }

  /** 已注释 / 已停用的组件重新加入加载列表（追加到末尾） */
  const enableRow = (row: CompRow) => {
    if (row.configIndex !== null) return
    if (!row.file) {
      message.warning('这个组件没有文件路径，无法启用')
      return
    }
    pendingSelect.current = { name: row.name, file: row.file }
    void saveComponents([...components, { name: row.name, value: row.file }], `已启用「${row.name}」（仅本情景）`)
  }

  const openReplace = (row: CompRow) => {
    setReplaceRow(row)
    setReplaceValue(row.file)
  }

  const applyReplace = async () => {
    const row = replaceRow
    const index = row?.configIndex ?? null
    if (!row || index === null) return
    const value = replaceValue.trim()
    if (!value) {
      message.warning('请选择或填写要替换成的文件路径')
      return
    }
    const next = components.map((item, position) => (position === index ? { ...item, value } : item))
    pendingSelect.current = { name: row.name, file: value }
    const ok = await saveComponents(next, `已替换「${row.name}」的文件`)
    if (ok) setReplaceRow(null)
  }

  const openXml = (row: CompRow) => {
    nav(`/parameters?view=quick&tab=raw-xml&file=${encodeURIComponent(row.file || '')}`)
  }

  const replaceOptions = useMemo(
    () =>
      catalog.map((item) => ({
        value: `${prefixForKind(item.kind)}${item.path}`,
        label: `${item.name} · ${item.category}`,
      })),
    [catalog],
  )

  if (!pid) {
    return (
      <section className="gs-card gs-cfg__placeholder" aria-label="配置文件与关联">
        <p className="gs-cfg__placeholder-text">请先在侧栏顶部选择情景，或到情景库新建一个。</p>
        <Button size="small" onClick={() => nav('/profiles')}>
          打开情景库
        </Button>
      </section>
    )
  }

  return (
    <div className="gs-cfg">
      <section className="gs-card gs-cfg__head" aria-label="配置文件摘要">
        <span className="gs-cfg__head-main">
          <span className="gs-cfg__head-name gs-mono">{configFile}</span>
          <span className="gs-cfg__head-meta gs-num">
            {rows.length} 个组件 · <em className="gs-cfg__meta-warn">{stats.changed} 个已改动</em> ·{' '}
            <em className="gs-cfg__meta-accent">{stats.added} 个本情景新增</em> · {stats.duplicateGroups} 组同名覆盖
            {stats.commented > 0 && ` · ${stats.commented} 个已注释`}
          </span>
        </span>
        <button
          type="button"
          className="gs-cfg__btn"
          disabled={!config}
          onClick={() => setSummaryOpen(true)}
        >
          查看完整 configuration.xml
        </button>
      </section>

      {!config ? (
        <section className="gs-card gs-cfg__placeholder" aria-label="正在加载配置">
          <p className="gs-cfg__placeholder-text">{error || '正在加载当前情景的配置…'}</p>
        </section>
      ) : (
        <div className="gs-cfg__cols">
          <div className="gs-cfg__main">
            <ComponentList
              rows={rows}
              selectedKey={selectedKey}
              onSelect={(row) => setSelectedKey(row.key)}
              filter={filter}
              onFilterChange={setFilter}
              query={query}
              onQueryChange={setQuery}
              openGroups={openGroups}
              onToggleGroup={(group) =>
                setOpenGroups((current) =>
                  current.includes(group) ? current.filter((item) => item !== group) : [...current, group],
                )
              }
              componentCount={components.length}
              busy={saving}
              onDisable={disableRow}
              onEnable={enableRow}
              onMove={moveRow}
              onReplace={openReplace}
              onOpenXml={openXml}
            />

            <SettingsEditor config={config} saving={saving} onSave={saveSettings} />
          </div>

          <LineagePanel
            pid={pid}
            row={selected}
            configFile={configFile}
            busy={saving}
            onOpenXml={openXml}
            onReplace={openReplace}
            onDisable={disableRow}
            onEnable={enableRow}
          />
        </div>
      )}

      <ConfigSummaryModal
        open={summaryOpen}
        onClose={() => setSummaryOpen(false)}
        config={config}
        rows={rows}
        configFile={configFile}
      />

      <Modal
        open={!!replaceRow}
        title={replaceRow ? `替换「${replaceRow.name}」的文件` : '替换文件'}
        okText="保存"
        cancelText="取消"
        confirmLoading={saving}
        onOk={applyReplace}
        onCancel={() => setReplaceRow(null)}
        destroyOnClose
      >
        <p className="gs-cfg__modal-note">
          只改当前情景里这个组件指向的文件，不影响模型文件与其他情景；组件名与加载顺序保持不变。
        </p>
        <Select
          showSearch
          allowClear
          optionFilterProp="label"
          style={{ width: '100%', marginBottom: 10 }}
          placeholder="从模型里已有的 XML 中选择…"
          value={replaceOptions.some((option) => option.value === replaceValue) ? replaceValue : undefined}
          onChange={(value) => setReplaceValue(String(value || ''))}
          options={replaceOptions}
        />
        <Input
          value={replaceValue}
          className="gs-mono"
          placeholder="或直接填写相对路径，例如 ../input/gcamdata/xml/elec_segments_CHINA.xml"
          onChange={(event) => setReplaceValue(event.target.value)}
        />
      </Modal>
    </div>
  )
}
