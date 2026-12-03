#!/usr/bin/env node
/**
 * 修补已经生成的离线界面快照。
 *
 * 快照生成后，页内左侧导航是静态 HTML，原本没有点击行为；旧版本抓取时
 * 品牌副标题还会显示本机后端的版本。这里把 tools/ui-snapshot.mjs 里最新的
 * 页内导航脚本和版本统一逻辑应用到现有文件，避免为了改一段脚本重新抓图。
 *
 * 用法：
 *   node tools/ui-snapshot-polish.mjs [目录]
 */
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { SNAP_NAV_JS, normalizeVersionText } from './ui-snapshot.mjs'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const DEFAULT_DIR = path.resolve(__dirname, '..', '..', 'GCAM-Studio-UI重设计', '离线界面')

function versionOf(file) {
  let m = /^GCAM-Studio-UI-v(.+)\.html$/i.exec(file)
  if (!m) m = /^GCAM-Studio-设计稿-v(.+)\.html$/i.exec(file)
  if (!m) return null
  let version = m[1]
  // 设计稿文件名用 v0.3，正文和 package.json 用三位版本号
  if (/^\d+\.\d+$/.test(version)) version += '.0'
  return version
}

function patchFile(dir, file) {
  const version = versionOf(file)
  if (!version) return { file, skipped: '不是版本快照' }
  const full = path.join(dir, file)
  const before = fs.readFileSync(full, 'utf8')
  const scriptRe = /<script>\s*\(function\(\)\{[\s\S]*?\}\)\(\);\s*<\/script>\s*<\/body>/g
  if (!scriptRe.test(before)) return { file, skipped: '找不到页内脚本' }
  scriptRe.lastIndex = 0
  let after = before.replace(scriptRe, `${SNAP_NAV_JS}\n</body>`)
  after = normalizeVersionText(after, version)
  if (after === before) return { file, version, unchanged: true }
  fs.writeFileSync(full, after, 'utf8')
  return { file, version, bytes: Buffer.byteLength(after, 'utf8') }
}

const dir = process.argv[2] ? path.resolve(process.argv[2]) : DEFAULT_DIR
if (!fs.existsSync(dir)) {
  console.error(`目录不存在：${dir}`)
  process.exit(2)
}

const files = fs
  .readdirSync(dir)
  .filter((name) => name.toLowerCase().endsWith('.html'))
  .sort()

let changed = 0
for (const file of files) {
  const result = patchFile(dir, file)
  if (result.skipped) {
    console.log(`- ${file}：${result.skipped}`)
    continue
  }
  if (result.unchanged) {
    console.log(`= ${file}：已是最新`)
    continue
  }
  changed++
  console.log(`✓ ${file}：v${result.version}，${(result.bytes / 1024).toFixed(1)} KB`)
}
console.log(`\n完成：${changed} 个文件已更新。`)
