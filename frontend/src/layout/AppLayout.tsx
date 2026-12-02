import React from 'react'
import { Layout } from 'antd'
import { Outlet } from 'react-router-dom'
import Sidebar from '../components/Sidebar'

const { Content } = Layout

/**
 * 新布局：左侧常驻侧栏（情景切换、工作流程、工具、运行中卡片），右侧内容区。
 * 顶部 Header 与 流程导航条 已经取消，相关信息都搬进了侧栏。
 */
export default function AppLayout() {
  return (
    <Layout hasSider style={{ minHeight: '100vh' }}>
      <Sidebar />
      <Content style={{ background: 'var(--gs-bg)', padding: '32px 40px 56px', minWidth: 0 }}>
        <Outlet />
      </Content>
    </Layout>
  )
}
