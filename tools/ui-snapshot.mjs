#!/usr/bin/env node
/**
 * GCAM-Studio 离线界面快照工具
 *
 * 用无头 Edge（CDP）打开网页版的每一页，把整页 DOM + CSS 序列化成一个自包含的 HTML 文件：
 * 双击即可打开，不需要服务器、不需要网络，看起来和真实界面一样（只读、静态）。
 *
 * 用法：
 *   node tools/ui-snapshot.mjs --base http://localhost:5174 --version 0.3.0 \
 *        [--routes current] [--out <file>] [--label "说明"] [--browser <msedge.exe>]
 *
 * 零依赖：只用 Node 内置模块和全局 WebSocket / fetch。
 */
import { spawn, spawnSync } from 'node:child_process'
import fs from 'node:fs'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
export const REPO_ROOT = path.resolve(__dirname, '..')
export const ROUTES_FILE = path.join(__dirname, 'ui-snapshot-routes.json')

const EDGE_CANDIDATES = [
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  'C:/Program Files/Microsoft/Edge/Application/msedge.exe',
]

// ---------------------------------------------------------------- 基础工具

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

function sleepSync(ms) {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms)
}

/** 申请一个空闲端口 */
function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer()
    srv.unref()
    srv.on('error', reject)
    srv.listen(0, '127.0.0.1', () => {
      const port = srv.address().port
      srv.close(() => resolve(port))
    })
  })
}

/** 从 start 开始找第一个能监听的端口 */
export async function freePortFrom(start, tries = 40) {
  for (let p = start; p < start + tries; p++) {
    const ok = await new Promise((resolve) => {
      const srv = net.createServer()
      srv.unref()
      srv.once('error', () => resolve(false))
      srv.listen(p, '127.0.0.1', () => srv.close(() => resolve(true)))
    })
    if (ok) return p
  }
  throw new Error(`端口 ${start}-${start + tries - 1} 都不可用`)
}

/** 端口是否已经在应答（任何 HTTP 响应都算） */
export async function waitForHttp(url, timeoutMs = 60000, intervalMs = 400) {
  const deadline = Date.now() + timeoutMs
  let lastErr = 'timeout'
  while (Date.now() < deadline) {
    try {
      await fetch(url, { signal: AbortSignal.timeout(3000) })
      return true
    } catch (err) {
      lastErr = err && err.message ? err.message : String(err)
    }
    await sleep(intervalMs)
  }
  throw new Error(`等待 ${url} 超时（${Math.round(timeoutMs / 1000)}s）：${lastErr}`)
}

export function bytesText(n) {
  if (n >= 1024 * 1024) return `${(n / 1024 / 1024).toFixed(2)} MB`
  if (n >= 1024) return `${(n / 1024).toFixed(1)} KB`
  return `${n} B`
}

function escapeAttr(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

/** 去掉一切外部引用：@import、url(http://…)、url(//…) */
function stripExternalCss(css) {
  return String(css)
    .replace(/@import\s+(?:url\()?[^;]*;?/gi, '')
    .replace(/url\(\s*(['"]?)(?:https?:)?\/\/[^)]*\)/gi, 'none')
}

// ---------------------------------------------------------------- CDP 客户端

class CDP {
  constructor(ws) {
    this.ws = ws
    this.nextId = 0
    this.pending = new Map()
    this.listeners = new Map()
    ws.addEventListener('message', (ev) => {
      let msg
      try {
        msg = JSON.parse(ev.data)
      } catch {
        return
      }
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id)
        this.pending.delete(msg.id)
        if (msg.error) reject(new Error(`${msg.error.message || 'CDP error'}${msg.error.code ? ` (${msg.error.code})` : ''}`))
        else resolve(msg.result)
      } else if (msg.method) {
        const cbs = this.listeners.get(msg.method)
        if (cbs) for (const cb of [...cbs]) cb(msg.params)
      }
    })
    ws.addEventListener('close', () => {
      for (const { reject } of this.pending.values()) reject(new Error('CDP 连接已关闭'))
      this.pending.clear()
    })
  }

  static async connect(url, timeoutMs = 10000) {
    const ws = new WebSocket(url)
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('连接 CDP WebSocket 超时')), timeoutMs)
      ws.addEventListener('open', () => {
        clearTimeout(timer)
        resolve()
      })
      ws.addEventListener('error', () => {
        clearTimeout(timer)
        reject(new Error('连接 CDP WebSocket 失败'))
      })
    })
    return new CDP(ws)
  }

  send(method, params = {}) {
    const id = ++this.nextId
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject })
      try {
        this.ws.send(JSON.stringify({ id, method, params }))
      } catch (err) {
        this.pending.delete(id)
        reject(err)
      }
    })
  }

  on(method, cb) {
    if (!this.listeners.has(method)) this.listeners.set(method, new Set())
    this.listeners.get(method).add(cb)
    return () => this.listeners.get(method)?.delete(cb)
  }

  /** 等一个事件；超时不报错，返回 null */
  waitFor(method, timeoutMs) {
    return new Promise((resolve) => {
      const off = this.on(method, (params) => {
        clearTimeout(timer)
        off()
        resolve(params)
      })
      const timer = setTimeout(() => {
        off()
        resolve(null)
      }, timeoutMs)
    })
  }

  close() {
    try {
      this.ws.close()
    } catch {}
  }
}

// ---------------------------------------------------------------- 页面内序列化器

/**
 * 这个函数会被 toString() 后送进页面执行，不能引用外部作用域。
 * 1. 把 <canvas>（ECharts）换成 data URL 的 <img>；
 * 2. 收集所有样式表的规则文本；
 * 3. 克隆 documentElement，去掉脚本 / 样式链 / 内联事件 / iframe，并把 <a href> 改成 data-href。
 */
function pageSerializer() {
  const canvases = Array.prototype.slice.call(document.querySelectorAll('canvas'))
  for (const canvas of canvases) {
    try {
      const url = canvas.toDataURL('image/png')
      const cs = window.getComputedStyle(canvas)
      const img = document.createElement('img')
      img.setAttribute('src', url)
      img.setAttribute('alt', '')
      if (canvas.getAttribute('class')) img.setAttribute('class', canvas.getAttribute('class'))
      if (canvas.getAttribute('style')) img.setAttribute('style', canvas.getAttribute('style'))
      img.style.width = cs.width
      img.style.height = cs.height
      if (canvas.parentNode) canvas.parentNode.replaceChild(img, canvas)
    } catch (err) {
      // 被污染的 canvas 无法导出，原样保留
    }
  }

  const rules = []
  for (const sheet of Array.prototype.slice.call(document.styleSheets)) {
    let list = null
    try {
      list = sheet.cssRules
    } catch (err) {
      continue // 跨域样式表读不到规则，跳过
    }
    if (!list) continue
    for (const rule of Array.prototype.slice.call(list)) {
      if (rule && typeof rule.cssText === 'string') rules.push(rule.cssText)
    }
  }

  const clone = document.documentElement.cloneNode(true)
  const junk = clone.querySelectorAll(
    'script, noscript, iframe, link[rel="modulepreload"], link[rel="stylesheet"], link[rel="preload"]',
  )
  for (const el of Array.prototype.slice.call(junk)) el.remove()

  for (const el of Array.prototype.slice.call(clone.querySelectorAll('*'))) {
    for (const attr of Array.prototype.slice.call(el.attributes)) {
      if (/^on/i.test(attr.name)) el.removeAttribute(attr.name)
    }
  }

  for (const a of Array.prototype.slice.call(clone.querySelectorAll('a[href]'))) {
    a.setAttribute('data-href', a.getAttribute('href'))
    a.removeAttribute('href')
  }

  const body = clone.querySelector('body')
  const htmlAttrs = {}
  for (const attr of Array.prototype.slice.call(clone.attributes)) htmlAttrs[attr.name] = attr.value
  return {
    title: document.title || '',
    url: location.href,
    css: rules,
    bodyHtml: body ? body.innerHTML : '',
    bodyClass: body ? body.getAttribute('class') || '' : '',
    htmlAttrs: htmlAttrs,
  }
}

const SERIALIZER_SRC = `(${pageSerializer.toString()})()`

// ---------------------------------------------------------------- 页面等待

const QUIET_PROBE = `(() => {
  const count = performance.getEntriesByType('resource').length
  const busyNodes = document.querySelectorAll('.ant-spin-spinning, .ant-skeleton-active')
  let busy = false
  for (const el of busyNodes) {
    const cs = getComputedStyle(el)
    if (cs.display === 'none' || cs.visibility === 'hidden') continue
    if (el.getClientRects().length > 0) { busy = true; break }
  }
  return { count: count, busy: busy }
})()`

async function evaluate(cdp, expression) {
  const res = await cdp.send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true })
  if (res && res.exceptionDetails) {
    const text = res.exceptionDetails.exception?.description || res.exceptionDetails.text || '页面脚本异常'
    throw new Error(text.split('\n')[0])
  }
  return res ? res.result?.value : undefined
}

async function waitQuiet(cdp, { maxMs = 20000, stableMs = 1500, intervalMs = 250 } = {}) {
  const start = Date.now()
  let lastCount = null
  let lastChange = Date.now()
  while (Date.now() - start < maxMs) {
    let state = { count: -1, busy: false }
    try {
      const value = await evaluate(cdp, QUIET_PROBE)
      if (value && typeof value.count === 'number') state = value
    } catch {
      // 导航过程中执行上下文会被销毁，忽略后重试
    }
    if (state.count !== lastCount) {
      lastCount = state.count
      lastChange = Date.now()
    }
    if (!state.busy && Date.now() - lastChange >= stableMs) return
    await sleep(intervalMs)
  }
}

// ---------------------------------------------------------------- Edge 进程

export function resolveBrowserPath(explicit) {
  if (explicit) {
    if (!fs.existsSync(explicit)) throw new Error(`找不到浏览器：${explicit}`)
    return explicit
  }
  for (const candidate of EDGE_CANDIDATES) {
    try {
      if (fs.existsSync(candidate)) return candidate
    } catch {}
  }
  throw new Error('找不到 Microsoft Edge，请用 --browser 指定 msedge.exe 路径')
}

/**
 * 结束我们自己的子进程树。
 * 只认还没退出的子进程：进程一旦退出，PID 会被系统复用，
 * 这时再 taskkill 会误杀别人的进程（例如同事正在跑的本地后端）。
 */
export function killChildTree(child) {
  if (!child || !child.pid) return
  if (child.exitCode !== null || child.signalCode !== null) return
  try {
    if (process.platform === 'win32') spawnSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], { stdio: 'ignore' })
    else child.kill('SIGKILL')
  } catch {}
}

function removeDirRetry(dir) {
  for (let i = 0; i < 15; i++) {
    try {
      fs.rmSync(dir, { recursive: true, force: true })
      return true
    } catch {
      sleepSync(500)
    }
  }
  return false
}

/**
 * 只杀使用这个临时 profile 的 Edge 进程（绝不碰用户自己开的浏览器）。
 * Edge 无头模式有时会把自己重启成不在 taskkill 树里的进程，所以按命令行再收一次尾。
 */
function killEdgeByProfile(profileDir) {
  if (process.platform !== 'win32') return
  const needle = path.basename(profileDir)
  const script =
    `Get-CimInstance Win32_Process -Filter "Name='msedge.exe'" | ` +
    `Where-Object { $_.CommandLine -like '*${needle}*' } | ` +
    `ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }`
  try {
    spawnSync('powershell', ['-NoProfile', '-NonInteractive', '-Command', script], {
      stdio: 'ignore',
      windowsHide: true,
    })
  } catch {}
}

/** 关闭 Edge 临时配置目录：先杀进程，再删目录。 */
export async function cleanupProfileDir(profileDir) {
  killEdgeByProfile(profileDir)
  await sleep(500)
  if (removeDirRetry(profileDir)) return true
  killEdgeByProfile(profileDir)
  await sleep(800)
  return removeDirRetry(profileDir)
}

async function findPageWebSocket(port) {
  const listUrl = `http://127.0.0.1:${port}/json/list`
  const readList = async () => {
    const res = await fetch(listUrl, { signal: AbortSignal.timeout(5000) })
    return await res.json()
  }
  let targets = await readList()
  let page = targets.find((t) => t.type === 'page' && t.webSocketDebuggerUrl)
  if (page) return page.webSocketDebuggerUrl

  const verRes = await fetch(`http://127.0.0.1:${port}/json/version`, { signal: AbortSignal.timeout(5000) })
  const version = await verRes.json()
  if (!version.webSocketDebuggerUrl) throw new Error('CDP 没有返回页面 target，也没有浏览器 WebSocket')
  const browser = await CDP.connect(version.webSocketDebuggerUrl)
  try {
    await browser.send('Target.createTarget', { url: 'about:blank' })
  } finally {
    browser.close()
  }
  for (let i = 0; i < 20; i++) {
    await sleep(250)
    targets = await readList()
    page = targets.find((t) => t.type === 'page' && t.webSocketDebuggerUrl)
    if (page) return page.webSocketDebuggerUrl
  }
  throw new Error('无法创建页面 target')
}

// ---------------------------------------------------------------- 输出 HTML

const SHELL_CSS = `
#gs-snapbar{position:fixed;top:0;left:0;right:0;height:44px;box-sizing:border-box;padding:0 14px;
  display:flex;align-items:center;justify-content:space-between;gap:12px;background:#fff;
  border-bottom:1px solid #E5E7EB;font-family:system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
  font-size:13px;color:#374151;z-index:2147483647}
#gs-snapbar .gs-left{display:flex;align-items:center;gap:10px;flex:0 1 auto;max-width:45%;min-width:0;white-space:nowrap;overflow:hidden}
#gs-snapbar .gs-left>*{flex:none}
#gs-snapbar .gs-left>.gs-meta{flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis}
#gs-snapbar .gs-title{font-weight:600;color:#111827}
#gs-snapbar .gs-meta{color:#6B7280;font-size:12px}
#gs-snapbar .gs-fail{color:#B91C1C;font-size:12px}
#gs-snapbar .gs-right{display:flex;align-items:center;gap:6px;flex:1 1 auto;min-width:0;justify-content:flex-end;flex-wrap:nowrap;overflow-x:auto}
#gs-snapbar .gs-right button{flex:none}
#gs-snapbar .gs-right button{font:inherit;font-size:12px;line-height:1;padding:6px 10px;border:1px solid #E5E7EB;
  background:#fff;color:#374151;border-radius:6px;cursor:pointer;white-space:nowrap}
#gs-snapbar .gs-right button.on{background:#111827;border-color:#111827;color:#fff}
.snap-page{padding-top:44px;min-height:100vh}
.snap-page[hidden]{display:none!important}
`

const SWITCHER_JS = `<script>
(function(){
  var bar=document.getElementById('gs-snapbar');
  var pages=[].slice.call(document.querySelectorAll('.snap-page'));
  var btns=[].slice.call(bar.querySelectorAll('.gs-right button'));
  function show(i){
    pages.forEach(function(p,j){ if(j===i){p.removeAttribute('hidden')}else{p.setAttribute('hidden','')} });
    btns.forEach(function(b,j){ b.className=j===i?'on':'' });
    window.scrollTo(0,0);
  }
  btns.forEach(function(b,i){ b.addEventListener('click',function(){ show(i); }); });
  if(pages.length) show(0);
})();
</script>`

function stampText(date) {
  const pad = (n) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

export function buildSnapshotHtml({ version, label, pages, failures, base, generatedAt = new Date() }) {
  const seenRules = new Set()
  const cssParts = []
  const bodyClasses = new Set()
  const htmlClass = new Set()
  const htmlAttrs = {}

  for (const page of pages) {
    for (const rule of page.css || []) {
      if (!rule || seenRules.has(rule)) continue
      seenRules.add(rule)
      const cleaned = stripExternalCss(rule).trim()
      if (cleaned) cssParts.push(cleaned)
    }
    for (const cls of String(page.bodyClass || '').split(/\s+/)) if (cls) bodyClasses.add(cls)
    for (const [name, value] of Object.entries(page.htmlAttrs || {})) {
      if (name === 'class') {
        for (const cls of String(value || '').split(/\s+/)) if (cls) htmlClass.add(cls)
      } else if (!(name in htmlAttrs)) {
        htmlAttrs[name] = value
      }
    }
  }
  if (htmlClass.size) htmlAttrs.class = [...htmlClass].join(' ')

  const title = `GCAM-China Studio v${version} · 离线界面快照`
  const htmlAttrText = Object.entries(htmlAttrs)
    .filter(([name]) => name !== 'style')
    .map(([name, value]) => ` ${name}="${escapeAttr(value)}"`)
    .join('')

  const barLeft = [
    `<span class="gs-title">${escapeAttr(`GCAM-China Studio v${version} · 离线界面快照`)}</span>`,
    `<span class="gs-meta">${escapeAttr(`生成于 ${stampText(generatedAt)}`)}</span>`,
    label ? `<span class="gs-meta">${escapeAttr(label)}</span>` : '',
    `<span class="gs-meta">${escapeAttr(`${pages.length} 页`)}</span>`,
    failures.length
      ? `<span class="gs-fail">${escapeAttr(`失败 ${failures.length} 页：${failures.map((f) => f.title || f.path).join('、')}`)}</span>`
      : '',
  ]
    .filter(Boolean)
    .join('\n    ')

  const buttons = pages
    .map((page, i) => `<button type="button" data-i="${i}"${i === 0 ? ' class="on"' : ''}>${escapeAttr(page.title || page.path)}</button>`)
    .join('')

  const sections = pages
    .map((page, i) => {
      const hidden = i === 0 ? '' : ' hidden'
      return `<section class="snap-page" data-title="${escapeAttr(page.title || page.path)}" data-path="${escapeAttr(page.path)}"${hidden}>\n${page.bodyHtml}\n</section>`
    })
    .join('\n')

  return `<!doctype html>
<html${htmlAttrText}>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="generator" content="tools/ui-snapshot.mjs">
<title>${escapeAttr(title)}</title>
<style>
${cssParts.join('\n')}
</style>
<style>${SHELL_CSS}</style>
</head>
<body${bodyClasses.size ? ` class="${escapeAttr([...bodyClasses].join(' '))}"` : ''}>
<div id="gs-snapbar">
    ${barLeft}
  <div class="gs-right">${buttons}</div>
</div>
${sections}
${SWITCHER_JS}
</body>
</html>
`
}

// ---------------------------------------------------------------- 主流程

export function loadRoutes(key) {
  const data = JSON.parse(fs.readFileSync(ROUTES_FILE, 'utf8'))
  const routes = data[key]
  if (!routes) throw new Error(`路由表里没有 "${key}"，可选：${Object.keys(data).join('、')}`)
  return routes
}

export function defaultOutPath(version) {
  return path.resolve(REPO_ROOT, '..', 'GCAM-Studio-UI重设计', '离线界面', `GCAM-Studio-UI-v${version}.html`)
}

/**
 * 抓取一组路由，写成一个离线 HTML 文件。
 * @returns {{outPath:string, pages:Array, failures:Array, totalBytes:number}}
 */
export async function captureSnapshot({
  base,
  version,
  routes,
  label = '',
  out,
  browserPath,
  log = () => {},
}) {
  if (!base) throw new Error('缺少 --base')
  if (!version) throw new Error('缺少 --version')
  if (!Array.isArray(routes) || routes.length === 0) throw new Error('没有要抓取的路由')

  const edgePath = resolveBrowserPath(browserPath)
  const port = await freePort()
  const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), 'gcam-ui-snap-'))
  const outPath = out ? path.resolve(out) : defaultOutPath(version)
  const failures = []
  const pages = []
  let child = null
  let cdp = null

  try {
    log(`浏览器：${edgePath}`)
    log(`调试端口：${port}  临时配置：${profileDir}`)
    child = spawn(
      edgePath,
      [
        '--headless=new',
        `--remote-debugging-port=${port}`,
        `--user-data-dir=${profileDir}`,
        '--window-size=1440,1000',
        '--hide-scrollbars',
        '--no-first-run',
        '--no-default-browser-check',
        'about:blank',
      ],
      { stdio: 'ignore', windowsHide: true },
    )
    child.on('error', () => {})

    const deadline = Date.now() + 20000
    let versionInfo = null
    while (Date.now() < deadline) {
      try {
        const res = await fetch(`http://127.0.0.1:${port}/json/version`, { signal: AbortSignal.timeout(2000) })
        versionInfo = await res.json()
        break
      } catch {
        await sleep(300)
      }
    }
    if (!versionInfo) throw new Error('20s 内连不上 Edge 的调试端口')
    log(`Edge：${versionInfo['Browser'] || 'ok'}`)

    const wsUrl = await findPageWebSocket(port)
    cdp = await CDP.connect(wsUrl)
    await cdp.send('Page.enable')
    await cdp.send('Runtime.enable')

    const baseUrl = String(base).replace(/\/+$/, '')

    /** 导航 + 等 load + 等页面安静 */
    const loadPage = async (url) => {
      const loaded = cdp.waitFor('Page.loadEventFired', 45000)
      await cdp.send('Page.navigate', { url })
      await loaded
      await waitQuiet(cdp)
      await sleep(600)
    }

    // 预热：Vite 首次访问会现场编译依赖并自动刷新一次页面，
    // 先把首页加载一遍，免得第一页抓到还在重载的空壳。
    try {
      log('预热首页…')
      await loadPage(`${baseUrl}/`)
    } catch (err) {
      log(`预热失败（继续）：${err && err.message ? err.message : err}`)
    }

    for (const route of routes) {
      const url = `${baseUrl}${route.path}`
      const started = Date.now()
      try {
        let value = null
        for (let attempt = 1; attempt <= 2; attempt++) {
          await loadPage(url)
          value = await evaluate(cdp, SERIALIZER_SRC)
          const length = value && typeof value.bodyHtml === 'string' ? value.bodyHtml.trim().length : 0
          if (length >= 200) break
          value = null
          if (attempt === 1) log(`  … ${route.title || route.path} 内容为空，重试一次`)
        }
        if (!value || typeof value.bodyHtml !== 'string' || value.bodyHtml.trim().length < 200) {
          throw new Error('页面内容为空（可能是渲染报错）')
        }
        pages.push({
          path: route.path,
          title: route.title || route.path,
          bodyHtml: value.bodyHtml,
          bodyClass: value.bodyClass,
          htmlAttrs: value.htmlAttrs,
          css: Array.isArray(value.css) ? value.css : [],
          url: value.url,
        })
        const size = Buffer.byteLength(value.bodyHtml, 'utf8')
        log(`  ✓ ${route.title || route.path}  ${bytesText(size)}  ${((Date.now() - started) / 1000).toFixed(1)}s`)
      } catch (err) {
        const message = err && err.message ? err.message : String(err)
        failures.push({ path: route.path, title: route.title || route.path, error: message })
        log(`  ✗ ${route.title || route.path}  ${message}`)
      }
    }

    if (!pages.length) throw new Error('所有页面都抓取失败，没有写出文件')
  } finally {
    if (cdp) cdp.close()
    killChildTree(child)
    if (child) await sleep(300)
    if (!(await cleanupProfileDir(profileDir))) log(`警告：临时浏览器配置没能删除：${profileDir}`)
  }

  const html = buildSnapshotHtml({ version, label, pages, failures, base })
  fs.mkdirSync(path.dirname(outPath), { recursive: true })
  fs.writeFileSync(outPath, html, 'utf8')

  return {
    outPath,
    pages: pages.map((p) => ({ path: p.path, title: p.title, bytes: Buffer.byteLength(p.bodyHtml, 'utf8') })),
    failures,
    totalBytes: Buffer.byteLength(html, 'utf8'),
  }
}

// ---------------------------------------------------------------- CLI

function parseArgs(argv) {
  const out = {}
  for (let i = 0; i < argv.length; i++) {
    const item = argv[i]
    if (!item.startsWith('--')) continue
    const key = item.slice(2)
    const next = argv[i + 1]
    if (next === undefined || next.startsWith('--')) {
      out[key] = true
    } else {
      out[key] = next
      i++
    }
  }
  return out
}

function printSummary(result, version, label) {
  const lines = []
  lines.push('')
  lines.push(`版本 v${version}${label ? `（${label}）` : ''}：共 ${result.pages.length} 页`)
  for (const page of result.pages) {
    lines.push(`  ${page.path.padEnd(24)} ${page.title.padEnd(14)} ${bytesText(page.bytes)}`)
  }
  if (result.failures.length) {
    lines.push(`失败 ${result.failures.length} 页：`)
    for (const f of result.failures) lines.push(`  ${f.path}  ${f.title}  ${f.error}`)
  }
  lines.push(`文件大小：${bytesText(result.totalBytes)}`)
  lines.push(`输出：${result.outPath}`)
  return lines.join('\n')
}

async function main() {
  const args = parseArgs(process.argv.slice(2))
  const base = args.base || 'http://localhost:5174'
  const version = args.version
  if (!version) {
    console.error('用法：node tools/ui-snapshot.mjs --base http://localhost:5174 --version 0.3.0 [--routes current] [--out <file>] [--label "说明"] [--browser <msedge.exe>]')
    process.exit(2)
  }
  const allRoutes = JSON.parse(fs.readFileSync(ROUTES_FILE, 'utf8'))
  let routesKey = args.routes
  if (!routesKey) routesKey = allRoutes[version] ? version : 'current'
  const routes = loadRoutes(routesKey)

  const result = await captureSnapshot({
    base,
    version,
    routes,
    label: args.label === undefined || args.label === true ? '' : String(args.label),
    out: args.out && args.out !== true ? String(args.out) : undefined,
    browserPath: args.browser && args.browser !== true ? String(args.browser) : undefined,
    log: (line) => console.log(line),
  })
  console.log(printSummary(result, version, typeof args.label === 'string' ? args.label : ''))
  process.exitCode = result.failures.length ? 1 : 0
}

const invokedDirectly =
  process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url
if (invokedDirectly) {
  main().catch((err) => {
    console.error(`失败：${err && err.message ? err.message : err}`)
    process.exit(1)
  })
}
