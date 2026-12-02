import React from 'react'
import ReactDOM from 'react-dom/client'
import { BrowserRouter } from 'react-router-dom'
import { ConfigProvider, App as AntApp } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import './monaco'
import App from './App'
import './styles.css'

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <ConfigProvider
      locale={zhCN}
      theme={{
        token: {
          colorPrimary: '#0E7C6B',
          colorSuccess: '#0E7C6B',
          colorInfo: '#2563EB',
          colorWarning: '#D97706',
          colorError: '#D92D20',
          colorLink: '#0B5D50',
          colorText: '#111827',
          colorTextSecondary: '#3F4654',
          colorTextTertiary: '#5F6673',
          colorBorder: '#D0D5DD',
          colorBorderSecondary: '#E5E7EB',
          colorSplit: '#EEF0F3',
          colorBgLayout: '#F4F5F7',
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
            bodyBg: '#F4F5F7',
            headerBg: '#FFFFFF',
          },
          Card: {
            headerFontSize: 15,
          },
          Menu: {
            itemSelectedBg: '#E7F2F0',
            itemSelectedColor: '#0B5D50',
            itemBorderRadius: 9,
          },
          Table: {
            headerBg: '#F8F9FB',
            headerColor: '#5F6673',
            borderColor: '#EEF0F3',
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
      }}
    >
      <AntApp>
        <BrowserRouter>
          <App />
        </BrowserRouter>
      </AntApp>
    </ConfigProvider>
  </React.StrictMode>,
)
