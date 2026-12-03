import { useEffect } from 'react'
import '../styles/flash.css'

const FLASH_CLASS = 'gs-flash'
const FLASH_MS = 2000
/** 目标区块可能是异步渲染出来的，找不到时短暂重试。 */
const RETRY_MS = 100
const RETRY_LIMIT = 30

const selectorFor = (key: string) => `[data-focus="${String(key).replace(/["\\]/g, '\\$&')}"]`

/**
 * 跳到带 `data-focus="<key>"` 的区块：滚动到视野中间并闪烁高亮 2 秒。
 * 页面用 URL 参数（如 `?focus=find-path`）调用即可，未传 key 时什么也不做。
 */
export function useFocusFlash(key: string | null | undefined, deps: unknown[] = []): void {
  let depsKey = ''
  try {
    depsKey = JSON.stringify(deps)
  } catch {
    depsKey = ''
  }

  useEffect(() => {
    const focusKey = key
    if (!focusKey) return
    let cancelled = false
    let attempts = 0
    let retry: ReturnType<typeof setTimeout> | undefined
    let clear: ReturnType<typeof setTimeout> | undefined
    let target: HTMLElement | null = null

    const run = () => {
      if (cancelled) return
      target = document.querySelector<HTMLElement>(selectorFor(focusKey))
      if (!target) {
        attempts += 1
        if (attempts < RETRY_LIMIT) retry = setTimeout(run, RETRY_MS)
        return
      }
      target.scrollIntoView({ behavior: 'smooth', block: 'center' })
      target.classList.remove(FLASH_CLASS)
      void target.offsetWidth
      target.classList.add(FLASH_CLASS)
      clear = setTimeout(() => {
        target?.classList.remove(FLASH_CLASS)
      }, FLASH_MS)
    }

    retry = setTimeout(run, 60)
    return () => {
      cancelled = true
      if (retry) clearTimeout(retry)
      if (clear) clearTimeout(clear)
      target?.classList.remove(FLASH_CLASS)
    }
    // depsKey 是调用方传进来的依赖序列化结果
  }, [key, depsKey])
}

export default useFocusFlash
