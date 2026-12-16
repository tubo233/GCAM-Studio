import React from 'react'
import { Navigate, Route, Routes, useSearchParams } from 'react-router-dom'
import AppLayout from './layout/AppLayout'
import { CapabilitiesProvider, useCapabilities } from './context/CapabilitiesContext'
import { ProfileProvider } from './context/ProfileContext'
import { WorkflowStatusProvider } from './context/WorkflowStatusContext'
import Dashboard from './pages/Dashboard'
import Nav from './pages/Nav'
import Profiles from './pages/Profiles'
import ParameterHub from './pages/ParameterHub'
import ConfigEditor from './pages/ConfigEditor'
import Runs from './pages/Runs'
import Results from './pages/Results'
import Settings from './pages/Settings'
import Agent from './pages/Agent'
import { isLocalConsole } from './localAccess'

function LegacyRedirect({
  target,
  preset,
}: {
  target: string
  preset?: Record<string, string> | ((params: URLSearchParams) => Record<string, string>)
}) {
  const [searchParams] = useSearchParams()
  const next = new URLSearchParams(searchParams)
  const extra = typeof preset === 'function' ? preset(searchParams) : preset
  if (extra) {
    Object.entries(extra).forEach(([k, v]) => next.set(k, v))
  }
  const qs = next.toString()
  return <Navigate to={qs ? `${target}?${qs}` : target} replace />
}

/**
 * `/agent` 的路由守卫：局域网同事也可以用智能体（`can_use_agent`）。
 * 能力还没读回来时先什么都不渲染，避免先闪一下再跳回首页。
 */
function AgentRoute() {
  const { loaded, canUseAgent } = useCapabilities()
  if (!loaded) return null
  return canUseAgent ? <Agent /> : <Navigate to="/overview" replace />
}

export default function App() {
  return (
    <ProfileProvider>
      <WorkflowStatusProvider>
        <CapabilitiesProvider>
          <Routes>
            {/* 导航大厅：全屏独立页，位于工作台总览之前 */}
            <Route path="/" element={<Nav />} />
            <Route path="/nav" element={<Nav />} />

            <Route element={<AppLayout />}>
              <Route path="/overview" element={<Dashboard />} />
              <Route path="/profiles" element={<Profiles />} />
              <Route path="/scenario" element={<ConfigEditor />} />
              <Route path="/model-config" element={<ConfigEditor />} />
              <Route path="/parameters" element={<ParameterHub />} />
              <Route path="/runs" element={<Runs />} />
              <Route path="/results" element={<Results />} />
              <Route path="/agent" element={<AgentRoute />} />
              <Route path="/settings" element={isLocalConsole() ? <Settings /> : <Navigate to="/overview" replace />} />

              {/* 无损兼容旧路径 */}
              <Route path="/chat" element={<LegacyRedirect target="/agent" />} />
              <Route path="/policy" element={<LegacyRedirect target="/scenario" preset={{ openPolicy: '1' }} />} />
              <Route
                path="/parameter-table"
                element={<LegacyRedirect target="/parameters" preset={(p) => ({ tab: p.has('file') ? 'csv' : 'xml' })} />}
              />
              <Route path="/data" element={<LegacyRedirect target="/parameters" preset={{ tab: 'csv' }} />} />
              <Route path="/xml" element={<LegacyRedirect target="/parameters" preset={{ tab: 'raw-xml' }} />} />
              <Route path="/compare" element={<LegacyRedirect target="/results" preset={{ tab: 'compare' }} />} />

              <Route path="*" element={<Navigate to="/overview" replace />} />
            </Route>
          </Routes>
        </CapabilitiesProvider>
      </WorkflowStatusProvider>
    </ProfileProvider>
  )
}
