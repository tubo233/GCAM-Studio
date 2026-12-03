import React from 'react'
import ReactDOM from 'react-dom/client'
import { BrowserRouter } from 'react-router-dom'
import { ConfigProvider, App as AntApp, unstableSetRender } from 'antd'
import type { ThemeConfig } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import './monaco'
import App from './App'
import './styles.css'

// antd 5 的静态弹窗（message.xxx、Modal.confirm 等）默认用 React 18 的 render 挂载，
// 在 React 19 下不会显示，例如「取消运行」的确认框和「已排队」提示。这里改用 createRoot 挂载。
unstableSetRender((node, container) => {
  const host = container as (Element | DocumentFragment) & { _gsRoot?: ReactDOM.Root }
  host._gsRoot ||= ReactDOM.createRoot(host)
  const root = host._gsRoot
  root.render(node)
  return async () => {
    await new Promise((resolve) => setTimeout(resolve, 0))
    root.unmount()
  }
})

const THEME: ThemeConfig = {
  token: {
    colorPrimary: '#1F4E8C',
    colorSuccess: '#12805C',
    colorInfo: '#2B66C2',
    colorWarning: '#D97706',
    colorError: '#D92D20',
    colorLink: '#173A6A',
    colorText: '#111827',
    colorTextSecondary: '#3F4654',
    colorTextTertiary: '#5F6673',
    colorBorder: '#CDD5DF',
    colorBorderSecondary: '#E3E8EF',
    colorSplit: '#EDF1F5',
    colorBgLayout: '#F5F7FA',
    colorBgContainer: '#FFFFFF',
    borderRadius: 10,
    borderRadiusLG: 14,
    borderRadiusSM: 8,
    controlHeight: 40,
    controlHeightLG: 44,
    fontFamily: '"Segoe UI", "Microsoft YaHei UI", "Microsoft YaHei", sans-serif',
    fontSize: 14,
    boxShadowTertiary: '0 1px 2px rgba(16,24,40,.04)',
  },
  components: {
    Layout: {
      siderBg: '#FFFFFF',
      bodyBg: '#F5F7FA',
      headerBg: '#FFFFFF',
    },
    Card: {
      headerFontSize: 15,
    },
    Menu: {
      itemSelectedBg: '#EDF2FA',
      itemSelectedColor: '#173A6A',
      itemBorderRadius: 9,
    },
    Table: {
      headerBg: '#F9FAFB',
      headerColor: '#5F6673',
      borderColor: '#EDF1F5',
    },
    Button: {
      primaryShadow: 'none',
      defaultShadow: 'none',
      fontWeight: 500,
    },
    Alert: {
      withDescriptionPadding: '12px 16px',
    },
  },
}

// 静态弹窗不在组件树里，单独套上同一套主题和中文语言
ConfigProvider.config({
  holderRender: (children) => (
    <ConfigProvider locale={zhCN} theme={THEME}>
      {children}
    </ConfigProvider>
  ),
})

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <ConfigProvider locale={zhCN} theme={THEME}>
      <AntApp>
        <BrowserRouter>
          <App />
        </BrowserRouter>
      </AntApp>
    </ConfigProvider>
  </React.StrictMode>,
)
