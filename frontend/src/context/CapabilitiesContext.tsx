import React, { createContext, useContext, useEffect, useState } from 'react'
import { apiGet } from '../api'
import { isLocalConsole } from '../localAccess'

/**
 * 这台机器 / 这台浏览器能做什么（后端 B8 在 `/api/health` 里给出）。
 *
 * - `canEditSettings`：沿用 0.2 的 `can_edit_settings`，只在本机可改环境设置。
 * - `canUseAgent`：本机与局域网同事都能用 AI 智能体（新字段 `can_use_agent`）。
 * - `canConfigureAgent`：只有本机可以配置 AI 服务（新字段 `can_configure_agent`）。
 *
 * 旧后端没有这两个新字段、或健康检查还没回来时，按「是不是本机」兜底；
 * `loaded` 用来区分「还在读」和「读到了」。
 */
export interface Capabilities {
  loaded: boolean
  canEditSettings: boolean
  canUseAgent: boolean
  canConfigureAgent: boolean
}

function localFallback(loaded: boolean): Capabilities {
  const local = isLocalConsole()
  return { loaded, canEditSettings: local, canUseAgent: local, canConfigureAgent: local }
}

/** 后端给了布尔值就用它，否则按本机兜底。 */
function flag(value: unknown, local: boolean): boolean {
  return typeof value === 'boolean' ? value : local
}

const Ctx = createContext<Capabilities>(localFallback(false))

export function CapabilitiesProvider({ children }: { children: React.ReactNode }) {
  const [caps, setCaps] = useState<Capabilities>(() => localFallback(false))

  useEffect(() => {
    let live = true
    apiGet<any>('/api/health')
      .then((health) => {
        if (!live) return
        const local = isLocalConsole()
        setCaps({
          loaded: true,
          canEditSettings: flag(health?.can_edit_settings, local),
          canUseAgent: flag(health?.can_use_agent, local),
          canConfigureAgent: flag(health?.can_configure_agent, local),
        })
      })
      .catch(() => {
        // 健康检查失败时按本机兜底，免得好端端的局域网同事被挡在门外
        if (!live) return
        setCaps(localFallback(true))
      })
    return () => {
      live = false
    }
  }, [])

  return <Ctx.Provider value={caps}>{children}</Ctx.Provider>
}

export function useCapabilities(): Capabilities {
  return useContext(Ctx)
}
