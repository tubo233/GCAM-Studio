import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Button } from 'antd'
import { configLabel } from '../../../data/configLabels'
import type { ConfigData, ConfigSetting, SettingsPatch } from './types'

type Draft = SettingsPatch

const GROUPS: { key: keyof Draft; title: string; unit: string }[] = [
  { key: 'bools', title: '开关（Bools）', unit: '开关' },
  { key: 'ints', title: '整数（Ints）', unit: '整数' },
  { key: 'doubles', title: '小数（Doubles）', unit: '小数' },
  { key: 'strings', title: '文本（Strings）', unit: '文本' },
  { key: 'files', title: '文件（Files）', unit: '文件' },
]

const SUMMARY_ORDER: { key: keyof Draft; unit: string }[] = [
  { key: 'files', unit: '文件' },
  { key: 'strings', unit: '文本' },
  { key: 'bools', unit: '开关' },
  { key: 'ints', unit: '整数' },
  { key: 'doubles', unit: '小数' },
]

const ON_VALUES = new Set(['1', 'true', 'yes', 'on'])

function boolIsOn(value: string): boolean {
  return ON_VALUES.has(String(value ?? '').trim().toLowerCase())
}

/** 保留原来的写法：原来是 true/false 就写 true/false，否则写 1/0 */
function boolValue(previous: string, on: boolean): string {
  const text = String(previous ?? '').trim().toLowerCase()
  if (text === 'true' || text === 'false') return on ? 'true' : 'false'
  return on ? '1' : '0'
}

function cloneSettings(config: ConfigData): Draft {
  const copy = (list?: ConfigSetting[]) => (Array.isArray(list) ? list.map((item) => ({ ...item })) : [])
  return {
    files: Array.isArray(config?.files) ? config.files.map((item) => ({ ...item })) : [],
    strings: copy(config?.strings),
    bools: copy(config?.bools),
    ints: copy(config?.ints),
    doubles: copy(config?.doubles),
  }
}

function signature(draft: Draft): string {
  return JSON.stringify([draft.files, draft.strings, draft.bools, draft.ints, draft.doubles])
}

function changedCount(draft: Draft, base: Draft): number {
  let count = 0
  GROUPS.forEach(({ key }) => {
    const before = new Map<string, string>()
    ;(base[key] as { name: string; value: string }[]).forEach((item) => {
      before.set(item.name, item.value)
    })
    const seen = new Set<string>()
    ;(draft[key] as { name: string; value: string }[]).forEach((item) => {
      seen.add(item.name)
      if (before.get(item.name) !== item.value) count += 1
    })
    before.forEach((_, name) => {
      if (!seen.has(name)) count += 1
    })
  })
  return count
}

export default function SettingsEditor({
  config,
  saving,
  onSave,
}: {
  config: ConfigData
  saving: boolean
  onSave: (patch: Draft) => Promise<boolean>
}) {
  const base = useMemo(() => cloneSettings(config), [config])
  const [draft, setDraft] = useState<Draft>(base)
  const [openKeys, setOpenKeys] = useState<string[]>(['bools', 'ints', 'files'])

  // 只有配置里的设置真的变了（保存成功 / 换情景）才覆盖草稿；
  // 只改组件引起的重新加载不应该丢掉还没保存的设置改动。
  const baseSignature = signature(base)
  const lastBase = useRef(baseSignature)
  useEffect(() => {
    if (lastBase.current === baseSignature) return
    lastBase.current = baseSignature
    setDraft(base)
  }, [baseSignature, base])

  const dirty = signature(draft) !== signature(base)
  const diff = dirty ? changedCount(draft, base) : 0

  const setValue = (group: keyof Draft, name: string, value: string) => {
    setDraft((current) => ({
      ...current,
      [group]: current[group].map((item) => (item.name === name ? { ...item, value } : item)),
    }))
  }

  const toggleGroup = (key: string) => {
    setOpenKeys((current) =>
      current.includes(key) ? current.filter((item) => item !== key) : [...current, key],
    )
  }

  const summary = SUMMARY_ORDER.filter((entry) => draft[entry.key].length > 0)
    .map((entry) => `${entry.unit} ${draft[entry.key].length}`)
    .join(' · ')

  return (
    <section className="gs-card gs-cfg__settings" aria-labelledby="cfg-settings-title">
      <div className="gs-cfg__settings-head">
        <h2 id="cfg-settings-title" className="gs-cfg__comps-title">
          全部运行设置
        </h2>
        <span className="gs-cfg__settings-summary gs-num">{summary}</span>
      </div>

      {GROUPS.map(({ key, title }) => {
        const items = draft[key]
        const open = openKeys.includes(key)
        return (
          <div className="gs-cfg__setgroup" key={key}>
            <button
              type="button"
              className="gs-cfg__setgroup-head"
              aria-expanded={open}
              onClick={() => toggleGroup(key)}
            >
              <span className="gs-cfg__caret" aria-hidden="true">
                {open ? '▾' : '▸'}
              </span>
              <strong className="gs-cfg__setgroup-name">{title}</strong>
              <span className="gs-cfg__group-count gs-num">{items.length}</span>
            </button>

            {open &&
              (items.length ? (
                items.map((item, index) => {
                  const label = configLabel(item.name)
                  return (
                    <div className="gs-cfg__set" key={`${key}-${item.name}-${index}`}>
                      <span className="gs-cfg__set-label">
                        {label ? (
                          <>
                            <span className="gs-cfg__set-name">{label}</span>
                            <span className="gs-cfg__set-key gs-mono">{item.name}</span>
                          </>
                        ) : (
                          <span className="gs-cfg__set-key gs-mono gs-cfg__set-key--solo">{item.name}</span>
                        )}
                      </span>
                      <span className="gs-cfg__set-control">
                        {key === 'bools' ? (
                          <button
                            type="button"
                            role="switch"
                            aria-checked={boolIsOn(item.value)}
                            aria-label={label || item.name}
                            className={`gs-cfg__switch${boolIsOn(item.value) ? ' is-on' : ''}`}
                            onClick={() => setValue('bools', item.name, boolValue(item.value, !boolIsOn(item.value)))}
                          >
                            <span className="gs-cfg__knob" />
                          </button>
                        ) : (
                          <input
                            className={`gs-cfg__inp${
                              key === 'ints' || key === 'doubles' ? ' gs-cfg__inp--num gs-num' : ''
                            }${key === 'files' ? ' gs-cfg__inp--mono gs-mono' : ''}`}
                            aria-label={label || item.name}
                            inputMode={key === 'ints' || key === 'doubles' ? 'decimal' : undefined}
                            value={item.value}
                            onChange={(event) => setValue(key, item.name, event.target.value)}
                          />
                        )}
                      </span>
                    </div>
                  )
                })
              ) : (
                <p className="gs-cfg__empty">配置里没有这一类设置。</p>
              ))}
          </div>
        )
      })}

      {dirty && (
        <div className="gs-cfg__savebar">
          <span className="gs-cfg__savebar-text">已改动 {diff} 项设置，尚未保存</span>
          <Button type="primary" size="small" loading={saving} onClick={() => onSave(draft)}>
            保存设置
          </Button>
        </div>
      )}
    </section>
  )
}
