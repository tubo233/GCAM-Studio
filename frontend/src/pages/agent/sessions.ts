import { apiDelete, apiGet, apiPatch, apiPut } from '../../api'

/**
 * AI 智能体历史对话（后端约定 B1）。
 *
 * - id 由前端生成：`crypto.randomUUID()` 去掉横线后取前 24 位（局域网 http 下用随机字节兜底）。
 * - messages 对后端是不透明 JSON，所以这里用宽松类型，只校验数组。
 */

export type SessionSummary = {
  id: string
  title: string
  created_at?: string
  updated_at?: string
  message_count?: number
}

export type SessionDetail = SessionSummary & { messages?: unknown[] }

export type SessionGroup = {
  key: 'today' | 'yesterday' | 'week' | 'older'
  label: string
  items: SessionSummary[]
}

export const SESSION_LIMIT_DETAIL = '会话已达 300 个上限，请先删除旧会话'
export const SESSION_CONFLICT_DETAIL = '该对话已被他人更新，请刷新后再继续'
export const MISSING_BACKEND_HINT = '需要后端 0.3'

export function createSessionId(): string {
  const cryptoObj = (globalThis as any).crypto
  if (cryptoObj && typeof cryptoObj.randomUUID === 'function') {
    return String(cryptoObj.randomUUID()).replace(/-/g, '').slice(0, 24)
  }
  // 局域网通过 http 访问时没有 randomUUID，用随机字节拼一个同样可用的 id
  const bytes = new Uint8Array(12)
  if (cryptoObj && typeof cryptoObj.getRandomValues === 'function') cryptoObj.getRandomValues(bytes)
  else for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256)
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('')
}

/** 标题默认取第一条问题的前 30 个字；后端上限 80 字。 */
export function titleFromQuestion(question: string): string {
  const text = String(question || '').replace(/\s+/g, ' ').trim()
  return text.slice(0, 30).trim()
}

function startOfDay(date: Date): number {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime()
}

function updatedAt(item: SessionSummary): number {
  const raw = item.updated_at || item.created_at
  const time = raw ? new Date(raw).getTime() : NaN
  return Number.isFinite(time) ? time : 0
}

/** 「今天 / 昨天 / 7 天内 / 更早」分组，保持后端给的排序（updated_at 倒序）。 */
export function groupSessions(items: SessionSummary[], now: Date = new Date()): SessionGroup[] {
  const today = startOfDay(now)
  const day = 86400000
  const buckets: SessionGroup[] = [
    { key: 'today', label: '今天', items: [] },
    { key: 'yesterday', label: '昨天', items: [] },
    { key: 'week', label: '7 天内', items: [] },
    { key: 'older', label: '更早', items: [] },
  ]
  items.forEach((item) => {
    const time = updatedAt(item)
    if (!time) {
      buckets[3].items.push(item)
      return
    }
    const diff = Math.floor((today - startOfDay(new Date(time))) / day)
    if (diff <= 0) buckets[0].items.push(item)
    else if (diff === 1) buckets[1].items.push(item)
    else if (diff < 7) buckets[2].items.push(item)
    else buckets[3].items.push(item)
  })
  return buckets.filter((bucket) => bucket.items.length > 0)
}

export function isMissingEndpoint(error: any): boolean {
  const status = error?.response?.status
  return status === 404 || status === 405
}

/**
 * 后端主动说明的错误（响应体 `{detail, code?}`，如「运行记录不存在」「该运行没有已归档的查询结果」）。
 * 路由不存在时的通用 404（`Not Found` / 旧后端 HTML 兜底页）返回 null，交给 isMissingEndpoint 处理。
 */
export function serverError(error: any): { code: string; detail: string } | null {
  const body = error?.response?.data
  if (!body || typeof body !== 'object') return null
  const detail = typeof body.detail === 'string' ? body.detail.trim() : ''
  if (!detail || detail === 'Not Found' || detail === '接口不存在') return null
  return { code: String(body.code || ''), detail }
}

/** 409 + `code: "session_limit"`（与 0.2 里 `code: "busy"` 的读法一致）。 */
export function sessionLimitDetail(error: any): string | null {
  const body = error?.response?.data
  if (!body || typeof body !== 'object') return null
  if (String(body.code || '') !== 'session_limit') return null
  const detail = typeof body.detail === 'string' ? body.detail.trim() : ''
  return detail || SESSION_LIMIT_DETAIL
}

/**
 * 409 + `code: "session_conflict"`：同事同时改了同一份对话（B8 并发校验）。
 * 返回提示文案（后端 `detail` 优先），不是该错误时返回 null。
 */
export function sessionConflictDetail(error: any): string | null {
  const body = error?.response?.data
  if (!body || typeof body !== 'object') return null
  if (String(body.code || '') !== 'session_conflict') return null
  const detail = typeof body.detail === 'string' ? body.detail.trim() : ''
  return detail || SESSION_CONFLICT_DETAIL
}

function toSummary(raw: any): SessionSummary | null {
  if (!raw || typeof raw !== 'object') return null
  if (typeof raw.id !== 'string' || !raw.id) return null
  return {
    id: raw.id,
    title: typeof raw.title === 'string' ? raw.title : '新对话',
    created_at: raw.created_at,
    updated_at: raw.updated_at,
    message_count: typeof raw.message_count === 'number' ? raw.message_count : undefined,
  }
}

function toDetail(raw: any): SessionDetail {
  const summary = toSummary(raw)
  if (!summary) throw new Error('会话数据格式不正确')
  const messages = Array.isArray(raw?.messages) ? raw.messages : Array.isArray(raw?.data?.messages) ? raw.data.messages : []
  return { ...summary, messages }
}

export async function listSessions(): Promise<SessionSummary[]> {
  const raw = await apiGet<any>('/api/agent/sessions')
  const items = Array.isArray(raw) ? raw : Array.isArray(raw?.items) ? raw.items : []
  return items.map(toSummary).filter(Boolean) as SessionSummary[]
}

export async function fetchSession(id: string): Promise<SessionDetail> {
  const raw = await apiGet<any>(`/api/agent/sessions/${encodeURIComponent(id)}`)
  return toDetail(raw && typeof raw === 'object' && raw.data && typeof raw.data === 'object' && !raw.id ? raw.data : raw)
}

/**
 * 整份保存对话。`baseUpdatedAt` 是本地记得的服务端版本时间，后端拿它做并发校验
 * （不一致返回 409 `session_conflict`）；没有版本时不带这个字段，按旧行为整份覆盖。
 */
export async function saveSession(
  id: string,
  title: string,
  messages: unknown[],
  baseUpdatedAt?: string,
): Promise<SessionSummary | null> {
  const body: Record<string, unknown> = { title, messages }
  if (baseUpdatedAt) body.base_updated_at = baseUpdatedAt
  const raw = await apiPut<any>(`/api/agent/sessions/${encodeURIComponent(id)}`, body)
  const detail = raw && typeof raw === 'object' ? toSummary(raw.id ? raw : raw.data) : null
  return detail
}

/** 只改标题；后端要是顺带回了会话信息，用它同步版本时间。 */
export async function renameSession(id: string, title: string): Promise<SessionSummary | null> {
  const raw = await apiPatch<any>(`/api/agent/sessions/${encodeURIComponent(id)}`, { title })
  return raw && typeof raw === 'object' ? toSummary(raw.id ? raw : raw.data) : null
}

export async function deleteSession(id: string): Promise<void> {
  await apiDelete(`/api/agent/sessions/${encodeURIComponent(id)}`)
}
