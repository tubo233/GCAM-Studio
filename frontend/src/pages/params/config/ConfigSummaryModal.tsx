import React, { useMemo } from 'react'
import { Modal } from 'antd'
import { configLabel } from '../../../catalog/configLabels'
import type { CompRow, ConfigData } from './types'

function escapeXml(text: string): string {
  return String(text ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

/**
 * 后端没有返回 configuration.xml 原文的接口，这里按已加载的配置拼一份只读摘要：
 * 组件顺序就是加载顺序，被注释掉的组件写成 XML 注释。
 */
function buildSummary(config: ConfigData, rows: CompRow[], configFile: string): string {
  const lines: string[] = []
  const note = (label: string) => (label ? `<!-- ${escapeXml(label)} -->` : '')

  lines.push('<?xml version="1.0" encoding="UTF-8"?>')
  lines.push(`<!-- 只读摘要：按当前情景「${escapeXml(configFile)}」的配置生成，组件顺序即加载顺序 -->`)
  lines.push('<Configuration>')
  lines.push('  <Files>')
  ;(config.files || []).forEach((item) => {
    lines.push(`    <Value name="${escapeXml(item.name)}">${escapeXml(item.value)}</Value>${note(configLabel(item.name))}`)
  })
  lines.push('  </Files>')
  lines.push('  <ScenarioComponents>')

  if (rows.length) {
    rows.forEach((row) => {
      if (row.commented || row.configIndex === null) {
        lines.push(`    <!-- 已注释：${escapeXml(row.name)} → ${escapeXml(row.file)} -->`)
        return
      }
      lines.push(`    <Value name="${escapeXml(row.name)}">${escapeXml(row.file)}</Value>`)
    })
  } else {
    ;(config.components || []).forEach((item) => {
      lines.push(`    <Value name="${escapeXml(item.name)}">${escapeXml(item.value)}</Value>`)
    })
  }
  lines.push('  </ScenarioComponents>')

  const groups: { tag: string; items: { name: string; value: string }[] }[] = [
    { tag: 'Strings', items: config.strings },
    { tag: 'Bools', items: config.bools },
    { tag: 'Ints', items: config.ints },
    { tag: 'Doubles', items: config.doubles },
  ]
  groups.forEach(({ tag, items }) => {
    lines.push(`  <${tag}>`)
    ;(items || []).forEach((item) => {
      lines.push(
        `    <Value name="${escapeXml(item.name)}">${escapeXml(item.value)}</Value>${note(configLabel(item.name))}`,
      )
    })
    lines.push(`  </${tag}>`)
  })

  lines.push('</Configuration>')
  return lines.join('\n')
}

export default function ConfigSummaryModal({
  open,
  onClose,
  config,
  rows,
  configFile,
}: {
  open: boolean
  onClose: () => void
  config: ConfigData | null
  rows: CompRow[]
  configFile: string
}) {
  const text = useMemo(
    () => (config ? buildSummary(config, rows, configFile) : ''),
    [config, rows, configFile],
  )

  return (
    <Modal
      open={open}
      onCancel={onClose}
      footer={null}
      width={900}
      title="配置摘要（只读）"
      destroyOnClose
    >
      <p className="gs-cfg__modal-note">
        后端暂不提供 configuration.xml 原文，下面是按当前配置生成的只读摘要。需要改源码请到第 1 步「高级：主配置 XML」或 2.1 的原始 XML 源码。
      </p>
      <pre className="gs-cfg__xml gs-mono">{text}</pre>
    </Modal>
  )
}
