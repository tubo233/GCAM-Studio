/** B5 政策与碳市场接口的数据结构（见《0.3-后端接口约定》B5）。 */

export type PolicyMarketDecl = { name: string; kind?: string; gas?: string }

export type PolicyItem = {
  id: string
  path: string
  name: string
  type: string
  type_label?: string
  enabled: boolean
  component?: string
  markets: PolicyMarketDecl[]
  regions: string[]
  years: number[]
  overlay?: boolean
}

export type FindPathInfo = { enabled?: boolean; target_file?: string; market?: string }

export type PoliciesResponse = { items?: any[]; find_path?: FindPathInfo }

export type PolicySeriesPoint = { year: number; value: number | null }

export type PolicySeriesMarket = {
  name: string
  kind?: string
  unit?: string
  points?: PolicySeriesPoint[]
}

export type MarketConsumer = { region?: string; via?: string; file?: string }

export type MarketItem = {
  name: string
  declared_in?: string[]
  consumers?: MarketConsumer[]
  linked_regions?: string[]
  unlinked_provinces?: string[]
  status?: 'linked' | 'partial' | 'unlinked' | string
}

export type MarketStatus = 'linked' | 'partial' | 'unlinked'
