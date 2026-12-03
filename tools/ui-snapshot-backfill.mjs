#!/usr/bin/env node
/**
 * 给历史版本补做离线界面快照。
 *
 * 每个老版本：git worktree 检出该提交 → 用 junction 把本仓库的 node_modules 借给 worktree
 * （不用重新安装依赖）→ 起一个该版本的 Vite dev server → 抓取界面 → 清理。
 *
 * 用法：
 *   node tools/ui-snapshot-backfill.mjs            # 全部四个历史版本
 *   node tools/ui-snapshot-backfill.mjs --only v0.1.4
 */
import { spawn, spawnSync } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'

import {
  REPO_ROOT,
  bytesText,
  captureSnapshot,
  freePortFrom,
  killChildTree,
  loadRoutes,
  waitForHttp,
} from './ui-snapshot.mjs'

const VERSIONS = [
  { key: 'v0.1.1', commit: '889a935', version: '0.1.1', label: '首个可运行版本' },
  { key: 'v0.1.4', commit: '034c2c1', version: '0.1.4', label: '参数中心版' },
  { key: 'v0.1.5', commit: '7cf6de7', version: '0.1.5', label: 'AI 智能体首版' },
  { key: 'v0.2.0', commit: '587d008', version: '0.2.0', label: '四步流程重设计' },
]

const SNAP_ROOT = path.join(REPO_ROOT, 'build', 'ui-snap')
const NODE_MODULES = path.join(REPO_ROOT, 'node_modules')
const VITE_BIN = path.join(REPO_ROOT, 'node_modules', 'vite', 'bin', 'vite.js')

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

function parseArgs(argv) {
  const out = {}
  for (let i = 0; i < argv.length; i++) {
    const item = argv[i]
    if (!item.startsWith('--')) continue
    const key = item.slice(2)
    const next = argv[i + 1]
    if (next === undefined || next.startsWith('--')) out[key] = true
    else {
      out[key] = next
      i++
    }
  }
  return out
}

function run(cmd, args, options = {}) {
  const res = spawnSync(cmd, args, { cwd: REPO_ROOT, encoding: 'utf8', ...options })
  if (res.error) throw res.error
  if (res.status !== 0) {
    const detail = `${res.stdout || ''}${res.stderr || ''}`.trim()
    throw new Error(`${cmd} ${args.join(' ')} 失败（${res.status}）${detail ? `：${detail.split('\n')[0]}` : ''}`)
  }
  return res.stdout || ''
}

function ensureWorktree(worktreeDir, commit) {
  if (fs.existsSync(worktreeDir)) {
    console.log(`  · worktree 已存在，跳过创建：${path.relative(REPO_ROOT, worktreeDir)}`)
    return
  }
  const rel = path.relative(REPO_ROOT, worktreeDir).replace(/\\/g, '/')
  run('git', ['worktree', 'add', '--detach', rel, commit])
  console.log(`  · worktree：${rel} @ ${commit}`)
}

function linkNodeModules(worktreeDir) {
  // 注意：junction 放在 <worktree>/frontend/node_modules，而不是 <worktree>/node_modules。
  // Vite 的依赖缓存目录是 <vite root>/../node_modules/.vite，如果 junction 在 worktree 根，
  // 缓存会被写进本仓库真实的 node_modules/.vite（还会打乱正在运行的 dev server 的缓存）。
  // 放在 frontend 下面既能借到依赖，又让缓存落在 worktree 自己的 node_modules 里。
  const link = path.join(worktreeDir, 'frontend', 'node_modules')
  if (fs.existsSync(link)) return link
  // junction 不会物理复制，指向真实的 node_modules
  const res = spawnSync('cmd', ['/c', 'mklink', '/J', link, NODE_MODULES], { encoding: 'utf8' })
  if (res.status !== 0 || !fs.existsSync(link)) {
    throw new Error(`创建 node_modules junction 失败：${`${res.stdout || ''}${res.stderr || ''}`.trim() || res.status}`)
  }
  console.log('  · frontend/node_modules → 本仓库 node_modules（junction）')
  return link
}

function unlinkNodeModules(worktreeDir) {
  const link = path.join(worktreeDir, 'frontend', 'node_modules')
  if (!fs.existsSync(link)) return true
  // rmdir 只删除 junction 本身，绝不进入真实 node_modules
  spawnSync('cmd', ['/c', 'rmdir', link], { encoding: 'utf8' })
  if (!fs.existsSync(link)) return true
  try {
    fs.rmSync(link, { recursive: false, force: true })
  } catch {}
  return !fs.existsSync(link)
}

async function startVite(worktreeDir, port) {
  const args = [
    VITE_BIN,
    '--config',
    'frontend/vite.config.ts',
    '--port',
    String(port),
    '--strictPort',
  ]
  const child = spawn(process.execPath, args, { cwd: worktreeDir, stdio: ['ignore', 'pipe', 'pipe'] })
  const logChunks = []
  const keep = (chunk) => {
    logChunks.push(String(chunk))
    if (logChunks.length > 200) logChunks.shift()
  }
  child.stdout.on('data', keep)
  child.stderr.on('data', keep)
  child.on('error', (err) => keep(`spawn error: ${err.message}`))
  const logText = () => logChunks.join('').trim()
  return { child, logText }
}

async function captureVersion(item) {
  const worktreeDir = path.join(SNAP_ROOT, item.key)
  let vite = null
  let port = null

  console.log(`\n=== ${item.key}（${item.label}，commit ${item.commit}）===`)
  fs.mkdirSync(SNAP_ROOT, { recursive: true })
  ensureWorktree(worktreeDir, item.commit)
  linkNodeModules(worktreeDir)

  try {
    port = await freePortFrom(5180)
    vite = await startVite(worktreeDir, port)
    console.log(`  · dev server：http://127.0.0.1:${port}`)
    try {
      // dev server 起不来时立刻报错，不要干等 60 秒（旧版本代码可能编译不过）
      await Promise.race([
        waitForHttp(`http://127.0.0.1:${port}/`, 60000),
        new Promise((resolve, reject) => {
          vite.child.once('exit', (code) => reject(new Error(`dev server 启动后立即退出（code ${code}）`)))
        }),
      ])
    } catch (err) {
      throw new Error(`dev server 没能就绪：${err.message}\n${vite.logText()}`)
    }

    const routes = loadRoutes(item.key)
    const result = await captureSnapshot({
      base: `http://127.0.0.1:${port}`,
      version: item.version,
      routes,
      label: item.label,
      log: (line) => console.log(`  ${line}`),
    })
    return result
  } finally {
    if (vite) {
      killChildTree(vite.child)
      await sleep(800)
    }
    const unlinking = unlinkNodeModules(worktreeDir)
    if (!unlinking) {
      console.log(`  ! junction 没能删除，保留 worktree 不清理：${path.relative(REPO_ROOT, worktreeDir)}`)
    } else {
      try {
        run('git', ['worktree', 'remove', '--force', path.relative(REPO_ROOT, worktreeDir).replace(/\\/g, '/')])
        console.log('  · worktree 已清理')
      } catch (err) {
        console.log(`  ! worktree 清理失败：${err.message}`)
      }
    }
  }
}

async function main() {
  const args = parseArgs(process.argv.slice(2))
  const only = args.only && args.only !== true ? String(args.only) : null
  const list = only ? VERSIONS.filter((v) => v.key === only) : VERSIONS
  if (!list.length) {
    console.error(`没有匹配的版本：${only}，可选：${VERSIONS.map((v) => v.key).join('、')}`)
    process.exit(2)
  }
  if (!fs.existsSync(VITE_BIN)) {
    console.error(`缺少 ${VITE_BIN}，请先在本仓库安装依赖`)
    process.exit(2)
  }

  const summary = []
  let failed = 0
  for (const item of list) {
    try {
      const result = await captureVersion(item)
      summary.push(
        `${item.key} ${item.label}：${result.pages.length} 页 / ${bytesText(result.totalBytes)}${
          result.failures.length ? ` / 失败 ${result.failures.length} 页` : ''
        } → ${result.outPath}`,
      )
      if (result.failures.length) failed++
    } catch (err) {
      failed++
      summary.push(`${item.key} ${item.label}：失败 — ${err && err.message ? err.message.split('\n')[0] : err}`)
    }
  }

  console.log('\n===== 汇总 =====')
  for (const line of summary) console.log(line)
  process.exitCode = failed ? 1 : 0
}

main().catch((err) => {
  console.error(`失败：${err && err.message ? err.message : err}`)
  process.exit(1)
})
