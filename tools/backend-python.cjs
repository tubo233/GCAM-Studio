// 解析本机可用的后端 Python 环境。
//
// 为什么需要它：package.json 里原本写死了 runtime\venv\Scripts\python.exe，
// 但 runtime/ 下的虚拟环境经常是从别的电脑整包拷来的——解释器路径仍然指向
// 原主机，文件确实在，却根本跑不起来。这里只认「能不能真正执行」，
// 不认「文件在不在」。
//
// 候选顺序与 tools/start_source.py 的 backend_python() 保持一致：
// venv-source -> venv-local -> venv，最后回落到系统 PATH 上的 Python。

const { spawnSync } = require('node:child_process')
const fs = require('node:fs')
const path = require('node:path')

const root = path.resolve(__dirname, '..')
const isWindows = process.platform === 'win32'

const VENV_NAMES = ['venv-source', 'venv-local', 'venv']

// 应用运行时依赖（与 start_source.py 的 PROBE 对齐）。
const APP_PACKAGES = ['fastapi', 'uvicorn', 'httpx']
// 测试额外需要 pytest。
const TEST_PACKAGES = ['pytest']
// tools/package_source.py 只用标准库与本仓库模块，不需要第三方依赖。
const PACKAGE_PACKAGES = []
// 打包后端还需要 PyInstaller。
const BUILD_PACKAGES = [...APP_PACKAGES, 'PyInstaller']

function venvPython(name) {
  const base = path.join(root, 'runtime', name)
  return isWindows
    ? path.join(base, 'Scripts', 'python.exe')
    : path.join(base, 'bin', 'python')
}

function runProbe(python, code) {
  if (python.includes(path.sep) && !fs.existsSync(python)) {
    return { ok: false, reason: '文件不存在' }
  }
  let result
  try {
    result = spawnSync(python, ['-X', 'utf8', '-c', code], {
      encoding: 'utf8',
      timeout: 60000,
      windowsHide: true,
    })
  } catch (error) {
    return { ok: false, reason: error.message }
  }
  if (result.error) {
    const reason = result.error.code === 'ENOENT'
      ? '解释器无法启动（虚拟环境可能整包拷自别的电脑）'
      : result.error.message
    return { ok: false, reason }
  }
  if (result.status !== 0) {
    const stderr = (result.stderr || '').trim()
    const last = stderr.split('\n').filter(Boolean).slice(-1)[0] || `退出码 ${result.status}`
    return { ok: false, reason: last }
  }
  return { ok: true }
}

// 返回 { python, label, tried }；找不到可用解释器时 python 为 null。
function resolveBackendPython(options = {}) {
  const packages = [...(options.packages || APP_PACKAGES)]
  const importCode = packages.length ? `import ${packages.join(', ')}` : 'pass'

  const candidates = VENV_NAMES.map(name => ({
    label: `runtime/${name}`,
    python: venvPython(name),
  }))
  for (const exe of isWindows ? ['python', 'python3', 'py'] : ['python3', 'python']) {
    candidates.push({ label: `系统 PATH (${exe})`, python: exe })
  }

  const tried = []
  for (const candidate of candidates) {
    const alive = runProbe(candidate.python, 'import sys; print(sys.version_info[:2])')
    if (!alive.ok) {
      tried.push({ label: candidate.label, ok: false, reason: alive.reason })
      continue
    }
    const hasPackages = runProbe(candidate.python, importCode)
    if (!hasPackages.ok) {
      tried.push({ label: candidate.label, ok: false, reason: `缺少依赖：${hasPackages.reason}` })
      continue
    }
    tried.push({ label: candidate.label, ok: true, reason: '可用' })
    return { python: candidate.python, label: candidate.label, tried }
  }
  return { python: null, label: null, tried }
}

function failWithGuidance(options) {
  console.error('[环境] 未找到可用的后端 Python 环境。')
  console.error('已尝试：')
  for (const item of options.tried) {
    console.error(`  - ${item.label}：${item.reason}`)
  }
  console.error('')
  console.error('修复方式（任选其一）：')
  console.error('  1) 双击 启动.bat，它会自动准备 runtime/venv-source 并装好运行依赖。')
  console.error('  2) 手动安装开发依赖：')
  console.error('     runtime/venv-source/Scripts/python.exe -m pip install -r backend/requirements-dev.txt')
  process.exit(1)
}

// pytest 的位置参数是测试路径；其余（含 -k/-m 的表达式）都是选项。
// 只有看起来像路径的实参才当目标，避免把 -k 的表达式误当成测试目录。
function splitTestArgs(argv) {
  const targets = []
  const flags = []
  for (const arg of argv) {
    if (arg.startsWith('-') || !(arg.includes('/') || arg.includes('\\') || arg.endsWith('.py'))) {
      flags.push(arg)
    } else {
      targets.push(arg)
    }
  }
  return { targets, flags }
}

function run(command, args) {
  const packages = command === 'test'
    ? [...APP_PACKAGES, ...TEST_PACKAGES]
    : command === 'package' ? PACKAGE_PACKAGES
      : command === 'build' ? BUILD_PACKAGES : APP_PACKAGES
  const resolved = resolveBackendPython({ packages })
  if (!resolved.python) {
    failWithGuidance(resolved)
    return
  }
  console.log(`[环境] 使用 ${resolved.label}：${resolved.python}`)

  let finalArgs
  if (command === 'test') {
    const { targets, flags } = splitTestArgs(args)
    finalArgs = ['-m', 'pytest', ...(targets.length ? targets : ['backend/tests']), '-q', ...flags]
  } else if (command === 'package') {
    finalArgs = [path.join(root, 'tools', 'package_source.py'), ...args]
  } else if (command === 'build') {
    finalArgs = ['-m', 'PyInstaller', '--noconfirm',
      '--distpath', path.join(root, 'build', 'backend-dist'),
      '--workpath', path.join(root, 'build', 'pyinstaller-work'),
      path.join(root, 'build', 'backend.spec'), ...args]
  } else {
    // uvicorn / pyinstaller 的选项与其值必须保持原有先后顺序，故原样透传。
    finalArgs = ['-m', 'uvicorn', 'backend.app.main:app', '--host', '127.0.0.1', '--port', '8765',
      '--reload', ...args]
  }
  const result = spawnSync(resolved.python, finalArgs, {
    cwd: root,
    stdio: 'inherit',
    windowsHide: true,
  })
  process.exit(result.status === null ? 1 : result.status)
}

if (require.main === module) {
  const [command = 'test', ...args] = process.argv.slice(2)
  if (!['test', 'dev', 'package', 'build'].includes(command)) {
    console.error(`用法：node tools/backend-python.cjs [test|dev|package|build] [参数...]`)
    process.exit(2)
  }
  run(command, args)
}

module.exports = { resolveBackendPython, venvPython, root }
