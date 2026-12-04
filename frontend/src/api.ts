import axios from 'axios'

export const http = axios.create({ baseURL: '', timeout: 600000 })

// An older backend answers unknown /api paths with its HTML fallback page (200).
// Treat that as "endpoint not available" so pages can fall back gracefully.
http.interceptors.response.use((res) => {
  const url = String(res.config?.url || '')
  const contentType = String(res.headers?.['content-type'] || '')
  const binary = res.config?.responseType === 'blob' || res.config?.responseType === 'arraybuffer'
  if (url.startsWith('/api/') && !binary && contentType.includes('text/html')) {
    const err: any = new Error(`接口不存在：${url}`)
    err.isAxiosError = true
    err.config = res.config
    err.response = { ...res, status: 404, data: { detail: '接口不存在' } }
    return Promise.reject(err)
  }
  return res
})

export type ApiResult<T = any> = { ok: boolean; data: T; [k: string]: any }

export async function apiGet<T = any>(url: string, params?: any): Promise<T> {
  const r = await http.get<ApiResult<T>>(url, { params })
  return r.data.data
}

export async function apiPost<T = any>(url: string, body?: any): Promise<T> {
  const r = await http.post<ApiResult<T>>(url, body ?? {})
  return r.data.data
}

export async function apiPut<T = any>(url: string, body?: any): Promise<T> {
  const r = await http.put<ApiResult<T>>(url, body ?? {})
  return r.data.data
}

export async function apiPatch<T = any>(url: string, body?: any): Promise<T> {
  const r = await http.patch<ApiResult<T>>(url, body ?? {})
  return r.data.data
}

export async function apiDelete<T = any>(url: string): Promise<T> {
  const r = await http.delete<ApiResult<T>>(url)
  return r.data.data
}

export function fmtSize(n: number): string {
  if (!n) return '0 B'
  const units = ['B', 'KB', 'MB', 'GB', 'TB']
  let i = 0
  let v = n
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024
    i++
  }
  return `${v.toFixed(i === 0 ? 0 : 1)} ${units[i]}`
}

export type StreamEvent = { event: string; data: any }

export async function apiStream(
  url: string,
  body: any,
  onEvent: (evt: StreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body ?? {}),
    signal,
  })
  if (!res.ok || !res.body) {
    let detail = `HTTP ${res.status}`
    try {
      const j = await res.json()
      if (j?.detail) detail = j.detail
    } catch { /* ignore */ }
    throw new Error(detail)
  }
  const reader = res.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  let currentEvent = 'message'
  const flush = () => {
    const idx = buffer.indexOf('\n\n')
    if (idx < 0) return false
    const frame = buffer.slice(0, idx)
    buffer = buffer.slice(idx + 2)
    let dataText = ''
    for (const line of frame.split('\n')) {
      if (line.startsWith('event:')) currentEvent = line.slice(6).trim()
      else if (line.startsWith('data:')) dataText += line.slice(5).trim()
    }
    if (dataText) {
      onEvent({ event: currentEvent, data: JSON.parse(dataText) })
    }
    currentEvent = 'message'
    return true
  }
  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    while (flush()) { /* drain */ }
  }
  buffer += decoder.decode()
  while (flush()) { /* drain */ }
}
