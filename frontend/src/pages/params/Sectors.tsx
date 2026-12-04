import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Dropdown, Input, Select, message } from 'antd'
import { SearchOutlined } from '@ant-design/icons'
import { useSearchParams } from 'react-router-dom'
import { apiGet, apiPut } from '../../api'
import { changed, failure, filename, notifySaveFailure, useInputVersion } from '../../components/InputChanges'
import { PARAM_CATEGORIES } from './sectors/categories'
import { PROVINCES } from './sectors/regions'
import SectorTree, { findNodePath, type TreeState } from './sectors/SectorTree'
import RowsTable, { type BatchOp } from './sectors/RowsTable'
import RowChart from './sectors/RowChart'
import {
  PAGE_SIZE,
  formatNumberInput,
  isChanged,
  nodeFields,
  nodeSources,
  normalizeNodes,
  type ParamRow,
  type SectorNode,
} from './sectors/types'
import './Sectors.css'

/** 逐条轮流合并多个来源的行，让同一页里各文件的参数都露头 */
function interleave<T>(lists: T[][]): T[] {
  const out: T[] = []
  const longest = Math.max(0, ...lists.map((list) => list.length))
  for (let i = 0; i < longest; i += 1) {
    lists.forEach((list) => {
      if (i < list.length) out.push(list[i])
    })
  }
  return out
}

function firstLeafId(nodes: SectorNode[]): string {
  for (const node of nodes) {
    const children = node.children || []
    if (children.length) {
      const hit = firstLeafId(children)
      if (hit) return hit
    } else {
      return node.id
    }
  }
  return ''
}

/** 按节点读参数时后端只认叶节点（分组 ID 返回 400 invalid_node）：落在分组上时取它下面的第一个叶节点 */
function leafUnder(nodes: SectorNode[], id: string): string {
  const path = findNodePath(nodes, id)
  const hit = path ? path[path.length - 1] : null
  const children = hit?.children || []
  return children.length ? firstLeafId(children) || id : id
}

/** URL 的 `cat`：短键（cost/eff/shr/life/elas）与完整键都认，未知值不预选 */
const CAT_ALIASES: Record<string, string> = {
  cost: 'cost',
  eff: 'efficiency',
  efficiency: 'efficiency',
  shr: 'share',
  share: 'share',
  'share-weight': 'share',
  life: 'lifetime',
  lifetime: 'lifetime',
  elas: 'elasticity',
  elasticity: 'elasticity',
}

function categoryKeyFromParam(raw: string | null | undefined): string {
  const key = CAT_ALIASES[String(raw || '').trim().toLowerCase()] || ''
  return PARAM_CATEGORIES.some((item) => item.key === key) ? key : ''
}

const normText = (text: string) => text.trim().toLowerCase()

/** URL 的 `node` 是部门的顶层 id（如 electricity）：按 id / 名称找匹配的节点 */
function findNodeIdByHint(nodes: SectorNode[], hint: string): string {
  const want = normText(hint)
  if (!want) return ''
  const flat: SectorNode[] = []
  const walk = (list: SectorNode[]) => {
    list.forEach((item) => {
      flat.push(item)
      walk(item.children || [])
    })
  }
  walk(nodes)
  const exact = flat.find((item) => normText(item.id) === want)
  if (exact) return exact.id
  const byLabel = flat.find((item) => normText(item.label) === want)
  if (byLabel) return byLabel.id
  // 后端换了一套 id 时退一步：只在上层部门里按包含关系找，避免选到不相干的子部门
  const loose = nodes.find((item) => normText(item.id).includes(want) || normText(item.label).includes(want))
  return loose ? loose.id : ''
}

/** 2.3 部门与技术：三栏工作台（左部门树、中参数表、右图表） */
export default function Sectors({ pid }: { pid: string }) {
  const version = useInputVersion()
  const [searchParams] = useSearchParams()

  // URL 的 `cat` / `node` 只在进入本页时读一次：2.1 类别行、2.2 模块面板跳过来时预选
  const fromUrl = useRef<{ cat: string; node: string } | null>(null)
  if (fromUrl.current === null) {
    fromUrl.current = {
      cat: categoryKeyFromParam(searchParams.get('cat')),
      node: String(searchParams.get('node') || '').trim(),
    }
  }

  const [treeState, setTreeState] = useState<TreeState>('loading')
  const [nodes, setNodes] = useState<SectorNode[]>([])
  const [selectedId, setSelectedId] = useState('')
  const [treeQuery, setTreeQuery] = useState('')

  const [catKey, setCatKey] = useState(() => fromUrl.current?.cat || PARAM_CATEGORIES[0].key)
  const [fileFilter, setFileFilter] = useState('')
  const [region, setRegion] = useState('')
  const [year, setYear] = useState('')
  const [search, setSearch] = useState('')
  const [draft, setDraft] = useState('')
  const [page, setPage] = useState(0)

  const [fbSources, setFbSources] = useState<string[]>([])
  const [rows, setRows] = useState<ParamRow[]>([])
  const [more, setMore] = useState(false)
  const [total, setTotal] = useState<number | null>(null)
  const [years, setYears] = useState<string[]>([])
  const [loading, setLoading] = useState(false)
  // 读参数超过 3 秒多半是这些文件第一次读、正在建立索引（实测每份 15–30 秒，几份同时读最慢约 3 分钟）
  const [slowLoad, setSlowLoad] = useState(false)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [selection, setSelection] = useState<React.Key[]>([])
  const [pickedRow, setPickedRow] = useState<ParamRow | null>(null)

  /* ---------- 部门树 ---------- */
  useEffect(() => {
    if (!pid) {
      setNodes([])
      setTreeState('unavailable')
      return
    }
    let live = true
    setTreeState('loading')
    apiGet<{ nodes: SectorNode[] }>(`/api/profiles/${pid}/sectors`)
      .then((res) => {
        if (!live) return
        const list = normalizeNodes(res?.nodes)
        setNodes(list)
        setTreeState(list.length ? 'ready' : 'unavailable')
      })
      .catch(() => {
        // 后端还没有 /sectors（404 / 405）：退回按来源文件浏览
        if (!live) return
        setNodes([])
        setTreeState('unavailable')
      })
    return () => {
      live = false
    }
  }, [pid])

  useEffect(() => {
    if (treeState !== 'ready') return
    setSelectedId((current) => {
      if (current && findNodePath(nodes, current)) return current
      // 带 `?node=` 进来时优先选它，找不到才退回第一个叶子节点
      const hint = fromUrl.current?.node || ''
      if (hint) {
        const hit = findNodeIdByHint(nodes, hint)
        if (hit) return leafUnder(nodes, hit)
      }
      return firstLeafId(nodes)
    })
  }, [nodes, treeState])

  const path = useMemo(() => (selectedId ? findNodePath(nodes, selectedId) : null), [nodes, selectedId])
  const node = path ? path[path.length - 1] : null

  /* ---------- 参数类别 ---------- */
  const fields = useMemo(() => nodeFields(node), [node])
  const categories = useMemo(() => {
    if (!fields.length) return PARAM_CATEGORIES
    const visible = PARAM_CATEGORIES.filter((c) => c.fields.some((f) => fields.includes(f)))
    return visible.length ? visible : PARAM_CATEGORIES
  }, [fields])
  const category = categories.find((c) => c.key === catKey) || categories[0]
  const fieldParam = category.fields.join(',')

  // 换节点 / 换类别 / 换文件后回到第一页，并清掉可能与新口径不符的筛选
  useEffect(() => {
    setPage(0)
    setYear('')
    setYears([])
    setSelection([])
    setPickedRow(null)
  }, [selectedId, catKey, fileFilter, treeState, fieldParam])

  /* ---------- 来源文件 ---------- */
  useEffect(() => {
    if (treeState !== 'unavailable' || !pid) {
      setFbSources([])
      return
    }
    let live = true
    apiGet<string[]>(`/api/profiles/${pid}/parameter-sources`, { fields: fieldParam })
      .then(async (list) => {
        if (!live) return
        let items = Array.isArray(list) ? list : []
        if (!items.length && fieldParam) {
          // 这个类别里的字段后端还不认识：退回列出全部来源文件
          const all = await apiGet<string[]>(`/api/profiles/${pid}/parameter-sources`, {})
          if (!live) return
          items = Array.isArray(all) ? all : []
        }
        setFbSources(items)
        setFileFilter('')
      })
      .catch((e) => {
        if (!live) return
        setFbSources([])
        setError(failure(e))
      })
    return () => {
      live = false
    }
  }, [pid, treeState, fieldParam])

  const sourceList = useMemo(
    () => (treeState === 'ready' ? nodeSources(node) : fbSources),
    [treeState, node, fbSources],
  )
  const activeSources = useMemo(() => {
    if (treeState === 'ready') {
      return fileFilter && sourceList.includes(fileFilter) ? [fileFilter] : sourceList
    }
    const chosen = fileFilter && sourceList.includes(fileFilter) ? fileFilter : sourceList[0]
    return chosen ? [chosen] : []
  }, [treeState, fileFilter, sourceList])
  const sourcesKey = activeSources.join('|')

  /* ---------- 参数行 ---------- */
  // 部门树可用时只按节点 id 筛行：后端用 /sectors 计数的同一套归类，行和 total 都与节点一致，
  // 前端不再按供给部门 / 子部门二次过滤（多值节点以前只能拿每个文件的前几行再筛，常常整页为空）
  const nodeId = treeState === 'ready' && node ? node.id : ''
  // 按节点读时：没选文件就一次跨全部来源分页（每行带 source），选了文件只读这一个；
  // 读不到部门树时照旧按来源文件逐个读（空字符串表示不传 source）
  const plan = useMemo(
    () => (nodeId ? [fileFilter && sourceList.includes(fileFilter) ? fileFilter : ''] : activeSources),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [nodeId, fileFilter, sourcesKey],
  )
  const planKey = plan.join('|')
  const perPage = Math.max(1, Math.floor(PAGE_SIZE / Math.max(1, plan.length)))

  useEffect(() => {
    if (!pid || !activeSources.length) {
      setRows([])
      setMore(false)
      setTotal(null)
      setError('')
      return
    }
    let live = true
    setLoading(true)
    setError('')
    const query = [year, search.trim()].filter(Boolean).join(' ')
    const exact: Record<string, string> = {}
    if (region) exact.region = region
    if (nodeId) exact.node = nodeId

    Promise.all(
      plan.map(async (source) => {
        try {
          const res = await apiGet<any>(`/api/profiles/${pid}/parameter-rows`, {
            ...(source ? { source } : {}),
            query,
            fields: fieldParam,
            offset: page * perPage,
            limit: perPage,
            ...exact,
          })
          const list: ParamRow[] = (Array.isArray(res?.rows) ? res.rows : []).map((row: ParamRow) => ({
            ...row,
            __source: String((row as any).source || source),
          }))
          return {
            list,
            more: !!res?.more,
            total: typeof res?.total === 'number' ? res.total : null,
            err: '',
          }
        } catch (e: any) {
          const err =
            e?.response?.data?.code === 'invalid_node'
              ? '这个部门节点在当前部门树里找不到了，请刷新页面重新读取部门树。'
              : failure(e)
          return { list: [] as ParamRow[], more: false, total: null, err }
        }
      }),
    )
      .then((parts) => {
        if (!live) return
        const failed = parts.find((part) => part.err)
        if (failed) {
          setRows([])
          setMore(false)
          setTotal(null)
          setError(failed.err)
          return
        }
        // 年份是按文字搜的（后端没有年份精确筛选），这里只把文字碰巧含这个数的其他年份去掉
        const merged = interleave(parts.map((part) => part.list)).filter(
          (row) => !year || row.year == null || String(row.year) === year,
        )
        setRows(merged)
        setMore(parts.some((part) => part.more))
        const totals = parts.map((part) => part.total)
        setTotal(totals.every((value) => typeof value === 'number') && totals.length > 0
          ? (totals as number[]).reduce((sum, value) => sum + value, 0)
          : null)
        const seen = Array.from(
          new Set(
            merged
              .map((row) => (row.year == null || row.year === '' ? '' : String(row.year)))
              .filter(Boolean),
          ),
        )
        if (seen.length) {
          setYears((prev) => Array.from(new Set([...prev, ...seen])).sort((a, b) => Number(a) - Number(b)))
        }
      })
      .finally(() => {
        if (live) setLoading(false)
      })
    return () => {
      live = false
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pid, planKey, fieldParam, nodeId, region, year, search, page, version])

  useEffect(() => {
    if (!loading) {
      setSlowLoad(false)
      return
    }
    const timer = window.setTimeout(() => setSlowLoad(true), 3000)
    return () => window.clearTimeout(timer)
  }, [loading])

  /* ---------- 保存 ---------- */
  /** 返回是否保存成功：失败时单元格要退回原值，不能留着没存上的数字 */
  const save = async (updates: { row: ParamRow; value: string }[]): Promise<boolean> => {
    const bySource = new Map<string, { id: string; before: string; value: string }[]>()
    updates.forEach((item) => {
      const source = String(item.row.__source || '')
      if (!source) return
      const list = bySource.get(source) || []
      list.push({ id: item.row.id, before: item.row.value, value: item.value })
      bySource.set(source, list)
    })
    if (!bySource.size) return false
    setBusy(true)
    try {
      for (const [source, list] of bySource) {
        await apiPut(`/api/profiles/${pid}/parameter-rows`, { source, updates: list })
      }
      changed()
      setSelection([])
      message.success('已保存到当前情景')
      return true
    } catch (e) {
      notifySaveFailure(e)
      return false
    } finally {
      setBusy(false)
    }
  }

  const saveRow = (row: ParamRow, value: string) => save([{ row, value }])

  const batch = (op: BatchOp, operand: string) => {
    const chosen = rows.filter((row) => selection.includes(row.id))
    if (!chosen.length) return
    if (op === 'set') {
      save(chosen.map((row) => ({ row, value: operand })))
      return
    }
    const factor = Number(operand)
    if (!Number.isFinite(factor)) {
      message.error('请输入数字')
      return
    }
    const updates = chosen
      .map((row) => {
        const current = Number(String(row.value).replace(/,/g, ''))
        if (!Number.isFinite(current)) return null
        const next = op === 'multiply' ? current * factor : current + factor
        return { row, value: formatNumberInput(next) }
      })
      .filter(Boolean) as { row: ParamRow; value: string }[]
    if (!updates.length) {
      message.error('所选行的当前值不是数字，无法批量计算')
      return
    }
    save(updates)
  }

  /* ---------- 展示值 ---------- */
  const chartRow = useMemo(() => {
    if (!pickedRow) return null
    return (
      rows.find((row) => row.id === pickedRow.id && row.__source === pickedRow.__source) || pickedRow
    )
  }, [rows, pickedRow])
  const chartSource = String(chartRow?.__source || activeSources[0] || '')

  const changedCount = rows.filter(isChanged).length
  // 行范围按画板写成「第 a–b 行 · 共 N 行」：总数未知时退回原有提示，总数是 0 时什么都不显示
  const rangeText = rows.length
    ? [
        `第 ${page * perPage + 1}–${page * perPage + rows.length} 行`,
        total != null && total > 0
          ? `共 ${total.toLocaleString()} 行`
          : total == null
            ? more
              ? '还有更多'
              : '已全部显示'
            : '',
      ]
        .filter(Boolean)
        .join(' · ')
    : ''

  const title =
    treeState === 'ready'
      ? node?.label || '部门与技术'
      : treeState === 'loading'
        ? '部门与技术'
        : activeSources[0]
          ? filename(activeSources[0])
          : '按来源文件浏览'
  const crumb =
    treeState === 'ready'
      ? [
          (path || []).map((item) => item.label).join(' › '),
          typeof node?.technologies === 'number' ? `${node.technologies.toLocaleString()} 项技术` : '',
          typeof node?.rows === 'number' ? `${node.rows.toLocaleString()} 行` : '',
        ]
          .filter(Boolean)
          .join(' · ')
      : treeState === 'loading'
        ? // 部门树按文件持久缓存：每个情景第一次打开要建立索引（实测 57–60 秒），之后包括重启后约 1 秒
          '正在读取部门树：这个情景第一次打开要建立索引，约需 1 分钟，之后 1 秒左右'
        : '部门树没有读到，先按来源文件浏览参数'

  const emptyText = !sourceList.length
    ? treeState === 'loading'
      ? '正在读取部门树…'
      : treeState === 'ready'
        ? '该节点在当前配置里没有可编辑的参数文件'
        : '没有读到可编辑的参数来源文件，请检查当前情景的配置'
    : '当前筛选下没有参数'

  if (!pid) {
    return (
      <section className="gs-card gs-sct__notice" aria-label="部门与技术">
        请先在侧栏顶部选择情景，再查看部门与技术参数。
      </section>
    )
  }

  return (
    <div className="gs-sct">
      <SectorTree
        nodes={nodes}
        state={treeState}
        selectedId={selectedId}
        onSelect={(id) => {
          // 分组行只负责展开收起（SectorTree 里已切换），参数表留在原来的叶节点上
          const hit = findNodePath(nodes, id)
          if ((hit?.[hit.length - 1]?.children || []).length) return
          setSelectedId(id)
        }}
        query={treeQuery}
        onQueryChange={setTreeQuery}
      />

      <section className="gs-card gs-sct__main" aria-label="参数表">
        <div className="gs-sct__head">
          <div className="gs-sct__headbox">
            <h2 className="gs-sct__title">{title}</h2>
            <span className="gs-sct__crumb">{crumb}</span>
          </div>
          {treeState === 'ready' ? (
            <Dropdown
              trigger={['click']}
              menu={{
                items: [
                  { key: '__all', label: `全部文件（${sourceList.length} 个）` },
                  ...sourceList.map((source) => ({
                    key: source,
                    label: (
                      <span title={source} className="gs-sct__fileitem">
                        {filename(source)}
                      </span>
                    ),
                  })),
                ],
                selectedKeys: [fileFilter || '__all'],
                onClick: ({ key }) => {
                  setFileFilter(key === '__all' ? '' : key)
                },
              }}
            >
              <button type="button" className="gs-sct__filebtn" aria-label="涉及文件">
                {fileFilter ? filename(fileFilter) : `涉及文件 ${sourceList.length} 个`}
                <span aria-hidden="true">▾</span>
              </button>
            </Dropdown>
          ) : (
            <div className="gs-sct__filepick">
              <span className="gs-sct__filecount">来源文件</span>
              <Select
                className="gs-sct__sel"
                showSearch
                optionFilterProp="label"
                placeholder="选择来源文件"
                style={{ width: 300 }}
                value={activeSources[0] || undefined}
                options={sourceList.map((source) => ({
                  value: source,
                  label: filename(source),
                  title: source,
                }))}
                onChange={(value: string) => setFileFilter(value)}
                aria-label="来源文件"
              />
            </div>
          )}
        </div>

        <div className="gs-sct__cats" role="tablist" aria-label="参数类别">
          {categories.map((item) => (
            <button
              key={item.key}
              type="button"
              role="tab"
              aria-selected={item.key === category.key}
              aria-pressed={item.key === category.key}
              className="gs-sct__cat"
              onClick={() => setCatKey(item.key)}
            >
              {item.label}
            </button>
          ))}
        </div>

        <div className="gs-sct__filters">
          <Select
            className="gs-sct__sel"
            style={{ width: 132 }}
            value={region}
            onChange={(value: string) => {
              setPage(0)
              setRegion(value)
            }}
            options={[
              { value: '', label: '地区：全部' },
              ...PROVINCES.map((province) => ({ value: province.code, label: `地区：${province.name}` })),
            ]}
            aria-label="地区筛选"
          />
          <Select
            className="gs-sct__sel"
            style={{ width: 124 }}
            value={year}
            onChange={(value: string) => {
              setPage(0)
              setYear(value)
            }}
            options={[
              { value: '', label: '年份：全部' },
              ...years.map((item) => ({ value: item, label: `年份：${item}` })),
            ]}
            aria-label="年份筛选"
          />
          <Input
            className="gs-sct__searchinput"
            allowClear
            placeholder="搜索技术…"
            value={draft}
            prefix={<SearchOutlined />}
            onChange={(e) => {
              const value = e.target.value
              setDraft(value)
              if (!value) {
                setPage(0)
                setSearch('')
              }
            }}
            onPressEnter={() => {
              setPage(0)
              setSearch(draft.trim())
            }}
            aria-label="搜索技术"
          />
          <span className={`gs-chip ${changedCount ? 'gs-chip--warn' : 'gs-chip--muted'} gs-sct__changed`}>
            已改 {changedCount} 处
          </span>
        </div>

        <RowsTable
          rows={rows}
          loading={loading}
          loadingTip={slowLoad ? '第一次读取这些文件要先建立索引，可能要半分钟到几分钟；之后会很快' : ''}
          error={error}
          emptyText={emptyText}
          selectedId={chartRow?.id || ''}
          selectedSource={String(chartRow?.__source || '')}
          selection={selection}
          onSelectionChange={setSelection}
          onSelectRow={setPickedRow}
          onSaveRow={saveRow}
          onBatch={batch}
          busy={busy}
          rangeText={rangeText}
          page={page}
          more={more}
          onPage={(next) => {
            setPage(next)
            setSelection([])
          }}
        />
      </section>

      <RowChart pid={pid} source={chartSource} row={chartRow} rows={rows} />
    </div>
  )
}
