import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Alert, Button, Modal, Select, message } from 'antd'
import { apiPost, apiPut } from '../api'
import { changed } from './InputChanges'
import type { ProvincialCoverage } from '../types'

const EMPTY_COUNTS = { expected: 0, direct: 0, indirect: 0, covered: 0, missing: 0, uncertain: 0 }

function detailText(error: any, fallback: string) {
  const detail = error?.response?.data?.detail
  if (typeof detail === 'string') return detail
  if (detail?.message) return String(detail.message)
  return error?.message || fallback
}

function showError(error: any, fallback: string) {
  if (error?.response?.data?.code === 'busy') {
    message.warning(error.response?.data?.detail || '系统正忙，请稍后再试')
    return
  }
  message.error(detailText(error, fallback))
}

export default function ProvincialCoveragePanel({
  profileId,
  config,
  setConfig,
  coverage,
  refreshPolicies,
}: {
  profileId: string
  config: any
  setConfig: React.Dispatch<React.SetStateAction<any>>
  coverage?: ProvincialCoverage | null
  refreshPolicies: () => Promise<void>
}) {
  const [mode, setMode] = useState<'custom' | 'national_uniform'>('custom')
  const [startYear, setStartYear] = useState<number | undefined>()
  const [preview, setPreview] = useState<ProvincialCoverage | null>(null)
  const [loading, setLoading] = useState(false)
  const [applying, setApplying] = useState(false)
  const [modalOpen, setModalOpen] = useState(false)
  const [checkedSignature, setCheckedSignature] = useState('')
  const touched = useRef(false)
  const autoLoaded = useRef(false)

  const signature = useMemo(
    () => JSON.stringify([config.components, config.files, config.bools, config.ints]),
    [config.components, config.files, config.bools, config.ints],
  )

  useEffect(() => {
    if (touched.current) return
    if (coverage?.mode) setMode(coverage.mode)
    if (coverage?.target_year) setStartYear(coverage.target_year)
  }, [coverage?.mode, coverage?.target_year])

  const loadPreview = async (nextMode = mode, nextYear = startYear) => {
    setLoading(true)
    try {
      const result = await apiPost<ProvincialCoverage>(
        `/api/profiles/${profileId}/provincial-coverage/preview`,
        { config, mode: nextMode, start_year: nextYear },
      )
      setPreview(result)
      setCheckedSignature(signature)
      if (result.target_year) setStartYear(result.target_year)
      if (!touched.current) {
        setMode(result.mode || nextMode)
      }
      return result
    } catch (error: any) {
      showError(error, '省级覆盖检查失败')
      return null
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    if (!coverage?.applicable || autoLoaded.current) return
    autoLoaded.current = true
    void loadPreview(coverage.mode || 'custom', coverage.target_year)
    // The explicit check runs once when the panel becomes applicable. Later
    // edits are marked stale instead of triggering a scan on every UI refresh.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [coverage?.applicable])

  if (!coverage?.applicable) return null

  const stale = !!preview && !!checkedSignature && checkedSignature !== signature
  const active = stale && coverage?.assessed ? coverage : preview || coverage
  const counts = active?.counts || EMPTY_COUNTS
  const targetYear = active?.target_year || coverage.target_year || startYear || 2025
  const options = active?.start_year_options || coverage.start_year_options || [2025]
  const locked = active?.start_year_locked ?? coverage.start_year_locked ?? options.length === 1
  const missing = active?.missing || []
  const unknown = active?.unknown || []
  const sourceLabel = preview?.source?.label || coverage.source?.label || ''
  const sourceName = sourceLabel ? sourceLabel.split(/[\\/]/).pop() : ''
  const market = active?.scope?.market || 'CO2_LTG'
  const covered = counts.covered || counts.direct + counts.indirect
  const expected = counts.expected || active?.province_count || coverage.province_count || 0
  const total = expected || counts.direct + counts.indirect + counts.uncertain + counts.missing
  const pct = (value: number) => (total > 0 ? `${(value / total) * 100}%` : '0%')

  const changeMode = async (value: 'custom' | 'national_uniform') => {
    touched.current = true
    setMode(value)
    setPreview(null)
    setCheckedSignature('')
    try {
      await apiPut(`/api/profiles/${profileId}/provincial-coverage`, {
        mode: value,
        start_year: startYear,
      })
      changed()
      await loadPreview(value, startYear)
    } catch (error: any) {
      showError(error, '保存省级覆盖模式失败')
    }
  }

  const changeYear = async (value: number) => {
    touched.current = true
    setStartYear(value)
    setPreview(null)
    setCheckedSignature('')
    try {
      await apiPut(`/api/profiles/${profileId}/provincial-coverage`, {
        mode,
        start_year: value,
      })
      changed()
      await loadPreview(mode, value)
    } catch (error: any) {
      showError(error, '保存起始年失败')
    }
  }

  const openPreview = async () => {
    if (!preview || stale) {
      const result = await loadPreview(mode, startYear)
      if (!result) return
    }
    setModalOpen(true)
  }

  const apply = async () => {
    setApplying(true)
    try {
      const result = await apiPost<any>(`/api/profiles/${profileId}/provincial-coverage/apply`, {
        config,
        revision: config.revision,
        mode,
        start_year: preview?.target_year || startYear,
      })
      if (result?.applied && result.component) {
        setConfig((current: any) => ({
          ...current,
          components: [...current.components, result.component],
          revision: result.revision,
        }))
        message.success(result.message || '已加入当前情景（实验候选，尚未经真实运行验证）')
        setModalOpen(false)
        changed()
        await refreshPolicies()
      } else {
        message.info(
          result?.message ||
            (result?.reason === 'already_covered'
              ? '当前省级覆盖已完整，无需再加入连接。'
              : '当前没有需要加入的省级连接。'),
        )
        setModalOpen(false)
      }
    } catch (error: any) {
      showError(error, '加入当前情景失败')
    } finally {
      setApplying(false)
    }
  }

  return (
    <section className="gs-card gs-sec gs-sec--cov" aria-labelledby="cov-title">
      <div className="gs-cov__head">
        <div className="gs-sec__head" style={{ flex: '1 1 320px' }}>
          <div className="gs-sec__title-row">
            <h2 id="cov-title" className="gs-section-title gs-sec__title">
              省级碳价连接
            </h2>
            <span className="gs-cov__exp">实验</span>
          </div>
          <p className="gs-sec__desc">
            「全国固定碳价」启用后检查：{expected} 个省的能源 CO₂ 是否都连到了碳市场{' '}
            <span className="gs-mono">{market}</span>。
          </p>
        </div>
        <span role="group" aria-label="连接方式" className="gs-cov__mode">
          <button
            type="button"
            aria-pressed={mode === 'custom'}
            onClick={() => void changeMode('custom')}
          >
            自定义 / 试点
          </button>
          <button
            type="button"
            aria-pressed={mode === 'national_uniform'}
            onClick={() => void changeMode('national_uniform')}
          >
            全国统一碳价
          </button>
        </span>
      </div>

      <div className="gs-cov__summary">
        <div className="gs-cov__numbers">
          <span className="gs-cov__num">
            <strong className="gs-num">{covered}</strong>
            <span className="gs-cov__sub"> / {expected} 省已覆盖</span>
          </span>
          <span className="gs-cov__year">
            目标年 <span className="gs-num">{targetYear}</span>
          </span>
        </div>
        <span role="img" className="gs-cov__bar" aria-label={`直接连接 ${counts.direct} 省，间接 ${counts.indirect} 省，不确定 ${counts.uncertain} 省，缺失 ${counts.missing} 省`}>
          {counts.direct > 0 && <span className="gs-cov__seg--direct" style={{ width: pct(counts.direct) }} />}
          {counts.indirect > 0 && <span className="gs-cov__seg--indirect" style={{ width: pct(counts.indirect) }} />}
          {counts.uncertain > 0 && <span className="gs-cov__seg--uncertain" style={{ width: pct(counts.uncertain) }} />}
          {counts.missing > 0 && <span className="gs-cov__seg--missing" style={{ width: pct(counts.missing) }} />}
        </span>
        <span className="gs-cov__legend">
          <span>
            <span className="gs-cov__swatch gs-cov__seg--direct" />
            直接 <span className="gs-num">{counts.direct}</span>
          </span>
          <span>
            <span className="gs-cov__swatch gs-cov__seg--indirect" />
            间接 <span className="gs-num">{counts.indirect}</span>
          </span>
          <span className="gs-cov__legend-item">
            <span className="gs-cov__swatch gs-cov__seg--uncertain" />
            不确定 <span className="gs-num">{counts.uncertain}</span>
          </span>
          <span className="gs-cov__legend-item--warn">
            <span className="gs-cov__swatch gs-cov__seg--missing" />
            缺失 <span className="gs-num">{counts.missing}</span>
          </span>
        </span>
      </div>

      {mode === 'custom' ? (
        missing.length > 0 ? (
          <div className="gs-cov__note gs-cov__note--warn">
            <span className="gs-cov__note-title">以下省份未连接（试点模式只提醒）：</span>
            {missing.map((province) => (
              <span className="gs-cov__tag gs-cov__tag--err" key={province}>
                {province}
              </span>
            ))}
          </div>
        ) : (
          <div className="gs-cov__note gs-cov__note--warn">
            <span className="gs-cov__note-title">
              当前为自定义 / 试点模式：省级缺失只提醒、不强制 31 省，也不会阻止 /run。
            </span>
          </div>
        )
      ) : missing.length > 0 ? (
        <div className="gs-cov__note gs-cov__note--err">
          <span className="gs-cov__note-title">
            全国统一碳价要求全部覆盖，以下省份未连接，会阻止运行：
          </span>
          {missing.map((province) => (
            <span className="gs-cov__tag gs-cov__tag--err" key={province}>
              {province}
            </span>
          ))}
        </div>
      ) : (
        <div className="gs-cov__note gs-cov__note--ok">
          <span className="gs-cov__note-title">全国统一省级能源CO2碳价模式：当前没有已确认缺失的省级地区。</span>
        </div>
      )}

      {unknown.length > 0 && (
        <div className="gs-cov__note gs-cov__note--warn">
          <span className="gs-cov__note-title">
            以下地区无法确认（未知不等同于缺失，不会阻止运行）：
          </span>
          {unknown.map((province) => (
            <span className="gs-cov__tag gs-cov__tag--warn" key={province}>
              {province} · 不确定
            </span>
          ))}
        </div>
      )}

      {stale && (
        <div className="gs-cov__note gs-cov__note--warn">
          <span className="gs-cov__note-title">
            配置已更改，下面的覆盖结果来自上一次检查。点击「重新检查」后再预览或加入。
          </span>
        </div>
      )}

      <div className="gs-cov__bottom">
        <div className="gs-cov__field">
          <label htmlFor="cov-start" className="gs-field__label">
            起征年份
          </label>
          <Select
            id="cov-start"
            style={{ width: 120, height: 40 }}
            value={startYear || targetYear}
            disabled={locked || loading}
            onChange={(value) => void changeYear(value)}
            options={options.map((year) => ({ value: year, label: `${year} 年起` }))}
          />
        </div>
        <span className="gs-cov__source">
          来源：<span className="gs-mono">{sourceName || '当前有效配置'}</span> · 只做静态检查，不校验经济合理性
          {locked ? ` · 目标文件/标准连接只支持 ${options[0]} 起` : ''}
        </span>
        <Button
          style={{ height: 40, borderRadius: 10, fontSize: 13.5, fontWeight: 500 }}
          loading={loading}
          onClick={() => void loadPreview(mode, startYear)}
        >
          重新检查
        </Button>
        <Button
          type="primary"
          style={{ height: 40, borderRadius: 10, fontSize: 13.5, fontWeight: 600 }}
          loading={loading}
          onClick={() => void openPreview()}
        >
          预览省级连接 XML
        </Button>
      </div>

      <Modal
        open={modalOpen}
        width={880}
        title={`预览 ${targetYear} 省级连接（实验候选）`}
        onCancel={() => setModalOpen(false)}
        footer={[
          <Button key="cancel" onClick={() => setModalOpen(false)}>取消</Button>,
          <Button
            key="apply"
            type="primary"
            loading={applying}
            disabled={!preview?.preview_xml || stale}
            onClick={() => void apply()}
          >
            加入当前情景
          </Button>,
        ]}
      >
        <div className="gs-cov__modal">
          <Alert
            type="warning"
            showIcon
            message="实验候选：不会自动应用，也不修改 GCAM 安装目录；加入后仅写当前 Profile 的覆盖文件。省级连接尚未经真实 GCAM 运行验证，不声称减排效果成立。"
          />
          <span className="gs-cov__legend">
            <span className="gs-cov__legend-item--ok">已确认 {counts.direct}</span>
            <span className="gs-cov__legend-item--warn">预期 {counts.indirect}</span>
            <span className="gs-cov__legend-item--err">缺失 {counts.missing}</span>
            <span className="gs-cov__legend-item--warn">未知 {counts.uncertain}</span>
            <span className="gs-cov__tag">{preview?.preview_filename || `${targetYear} 省级连接`}</span>
          </span>
          {preview?.preview_xml ? (
            <pre className="gs-cov__pre">{preview.preview_xml}</pre>
          ) : (
            <Alert
              type="success"
              showIcon
              message={loading ? '正在生成预览…' : '当前没有需要生成的新省级连接。'}
            />
          )}
          {(preview?.generation_notes || []).length > 0 && (
            <Alert
              type="info"
              showIcon
              message="生成说明"
              description={
                <ul style={{ margin: 0, paddingInlineStart: 18 }}>
                  {preview?.generation_notes?.map((note, index) => <li key={index}>{note}</li>)}
                </ul>
              }
            />
          )}
        </div>
      </Modal>
    </section>
  )
}
