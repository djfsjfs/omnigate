<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import {
  api,
  type BillingRulePluginItem,
  type BillingRulePresetItem,
  type BillingSimulateResult,
} from '../api/client'

const props = defineProps<{
  billingMode: string
  billingConfig: Record<string, unknown>
  gatewayOrigin?: string
  modelName?: string
  priceIn: number
  priceOut: number
  priceCacheHit: number
  discountRate: number
  offPeakEnabled: boolean
  offPeakDiscount: number
  isAlwaysFree: boolean
}>()

const emit = defineEmits<{
  'update:billingMode': [val: string]
  'update:billingConfig': [val: Record<string, unknown>]
}>()

const BILLING_MODES = [
  { value: 'per_image', label: '按张计费（文生图）' },
  { value: 'per_10k_chars', label: '按万字计费（TTS）' },
  { value: 'per_minute', label: '按分钟计费（ASR / Whisper）' },
  { value: 'per_request', label: '按次计费（固定单次）' },
  { value: 'tiered_matrix', label: '分档单价矩阵 + 公式（视频 / 高清图）' },
  { value: 'custom_formula', label: '自定义字段 + 公式' },
  { value: 'realtime_ws', label: 'Realtime WebSocket 实时语音' },
  { value: 'plugin', label: '外部 Python 计费插件' },
]

const SOURCE_OPTIONS = [
  { value: 'response', label: '上游响应 (response)' },
  { value: 'request', label: '调用请求 (request)' },
  { value: 'ws', label: '实时语音 (ws)' },
  { value: 'ctx', label: '网关自动 (ctx)' },
]

const PIPE_OPTIONS = [
  { value: '', label: '原样' },
  { value: 'float', label: '小数' },
  { value: 'int', label: '整数' },
  { value: 'len', label: '长度 / 张数' },
  { value: 'lower', label: '转小写' },
  { value: 'upper', label: '转大写' },
  { value: 'ceil', label: '向上取整' },
  { value: 'floor', label: '向下取整' },
]

const FIELD_LABEL_MAP: Record<string, string> = {
  duration_sec: '时长(秒)',
  total_tokens: '总 Token',
  video_tokens: '视频 Token',
  prompt_tokens: '输入 Token',
  completion_tokens: '输出 Token',
  resolution: '分辨率',
  quality: '画质',
  image_count: '张数',
  char_count: '字数',
  fps: '帧率',
  request_count: '次数',
  input_text_tokens: '文本输入',
  output_text_tokens: '文本输出',
  input_audio_tokens: '音频输入',
  output_audio_tokens: '音频输出',
  cached_tokens: '缓存命中',
}

const RATE_LABEL_MAP: Record<string, string> = {
  price_per_sec: '每秒单价 (¥)',
  price_per_1m_tokens: 'Token 单价 (¥/1M)',
  price_per_1m_video_tokens: '视频 Token (¥/1M)',
  price_per_1m_in: '输入 (¥/1M)',
  price_per_1m_out: '输出 (¥/1M)',
  unit_price: '单价 (¥)',
  price_per_image: '每张 (¥)',
  base_fee: '基础费 (¥)',
}

interface ExtractorRow {
  varName: string
  source: 'response' | 'request' | 'ws' | 'ctx'
  path: string
  pipe: string
  fallbacks: string[]
  defaultVal: string
}

interface RateRow {
  key: string
  value: number
}

interface TierRow {
  name: string
  rates: Record<string, number>
}

interface PluginParamRow {
  key: string
  value: string
}

const BILLING_MODE_GROUPS = [
  {
    group: '按量单价',
    items: [
      { value: 'per_image', short: '按张(图)' },
      { value: 'per_10k_chars', short: '按万字(TTS)' },
      { value: 'per_minute', short: '按分钟(ASR)' },
      { value: 'per_request', short: '按次' },
    ],
  },
  {
    group: '复合规则',
    items: [
      { value: 'tiered_matrix', short: '分档矩阵' },
      { value: 'custom_formula', short: '自定义公式' },
    ],
  },
  {
    group: '实时流',
    items: [{ value: 'realtime_ws', short: 'Realtime WS' }],
  },
  {
    group: '扩展',
    items: [{ value: 'plugin', short: 'Python 插件' }],
  },
]

const plugins = ref<BillingRulePluginItem[]>([])
const presets = ref<BillingRulePresetItem[]>([])
const showPresetMenu = ref(false)
const appliedPresetName = ref('')
const expandedFallbackRows = ref<Record<number, boolean>>({})

// Visual Form State
const extractorRows = ref<ExtractorRow[]>([])
const rateRows = ref<RateRow[]>([])
const tierFieldsText = ref('resolution')
const tierSeparator = ref(':')
const defaultTierName = ref('default')
const tierColumns = ref<string[]>(['price_per_sec', 'price_per_1m_tokens', 'base_fee'])
const tierRows = ref<TierRow[]>([])
const newTierColName = ref('')
const pluginParamRows = ref<PluginParamRow[]>([])
const formulaInputRef = ref<HTMLTextAreaElement | null>(null)
const quickAddFieldKind = ref('')

const FORMULA_OPERATORS = [
  { label: '+', snippet: ' + ', title: '加法' },
  { label: '-', snippet: ' - ', title: '减法' },
  { label: '*', snippet: ' * ', title: '乘法' },
  { label: '( )', snippet: '()', title: '括号分组' },
  { label: '/ 1M', snippet: ' / 1000000', title: '按百万单位换算' },
  { label: 'max()', snippet: 'max(, )', title: '取最大值' },
]

const FORMULA_FUNC_CHIPS = [
  { label: 'ceil(x)', snippet: 'ceil(x)', title: '向上取整' },
  { label: 'floor(x)', snippet: 'floor(x)', title: '向下取整' },
  { label: 'max(a, b)', snippet: 'max(a, b)', title: '取较大值' },
  { label: 'round(x, 4)', snippet: 'round(x, 4)', title: '保留 4 位小数' },
  { label: 'a if cond else b', snippet: 'a if cond else b', title: '条件表达式' },
]

interface TierCompareRow {
  tierName: string
  matchedTier: string
  costCny: number
  baseCostCny: number
  discount: number
  inOffPeak: boolean
  summary: string
  isDefault: boolean
  error?: string
  raw?: BillingSimulateResult
}

const tierCompareLoading = ref(false)
const tierCompareError = ref('')
const tierCompareRows = ref<TierCompareRow[]>([])
const activeCompareTier = ref('')

function isDefaultTierRow(tr: TierRow): boolean {
  const def = (defaultTierName.value || '').trim().toLowerCase()
  return Boolean(def) && tr.name.trim().toLowerCase() === def
}

function extractorSourceBadgeClass(source: string): string {
  if (source === 'response') return 'og-badge-info'
  if (source === 'request') return 'og-badge-accent'
  if (source === 'ws') return 'og-badge-violet'
  if (source === 'ctx') return 'og-badge-success'
  return 'og-surface border og-muted'
}

function splitCostSixDecimals(cost: number): { main: string; tail: string } {
  const s = (Number(cost) || 0).toFixed(6)
  return { main: s.slice(0, -2), tail: s.slice(-2) }
}

// Progressive Disclosure Toggles (keeps screen calm & breathable!)
const showExtractorsPanel = ref(false)
const showMatrixMetaPanel = ref(false)
const showJsonPanel = ref(false)
const jsonEditMode = ref(false)
const configJsonText = ref('{}')
const jsonError = ref('')
const copiedCfg = ref(false)
const copiedWsUrl = ref(false)
let syncingFromForm = false
let syncingFromJson = false

function copyTextFallback(text: string): boolean {
  if (typeof document === 'undefined') return false
  try {
    const ta = document.createElement('textarea')
    ta.value = text
    ta.style.position = 'fixed'
    ta.style.left = '-9999px'
    ta.style.opacity = '0'
    document.body.appendChild(ta)
    ta.select()
    const ok = document.execCommand('copy')
    document.body.removeChild(ta)
    return ok
  } catch {
    return false
  }
}

async function copyWithFallback(text: string): Promise<boolean> {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      return copyTextFallback(text)
    }
  }
  return copyTextFallback(text)
}

const realtimeWsUrl = computed(() => {
  const origin = (props.gatewayOrigin || (typeof window !== 'undefined' ? window.location.origin : 'http://127.0.0.1:8081')).replace(/\/+$/, '')
  const wsBase = origin.replace(/^https:\/\//i, 'wss://').replace(/^http:\/\//i, 'ws://')
  const model = (props.modelName || '').trim() || '<你的对外模型名>'
  return `${wsBase}/v1/realtime?model=${model}`
})

async function copyRealtimeWsUrl() {
  if (await copyWithFallback(realtimeWsUrl.value)) {
    copiedWsUrl.value = true
    setTimeout(() => {
      copiedWsUrl.value = false
    }, 1500)
  }
}

// Simulator State
const simInputMode = ref<'form' | 'json'>('form')
const simFormValues = ref<Record<string, string | number>>({
  resolution: '1080p',
  quality: 'hd',
  duration_sec: 5,
  video_tokens: 250000,
  total_tokens: 250000,
  image_count: 2,
  char_count: 1500,
  fps: 24,
  request_count: 1,
  input_text_tokens: 500,
  output_text_tokens: 200,
  input_audio_tokens: 1800,
  output_audio_tokens: 2400,
  cached_tokens: 0,
})
const simSampleText = ref(
  JSON.stringify(
    {
      request: { resolution: '1080p', duration: 5, n: 2, size: '1024x1024', quality: 'hd', input: '欢迎使用 OmniGate 多模态网关' },
      response: { video_meta: { resolution: '1080p', duration: 5 }, usage: { video_tokens: 250000, total_tokens: 250000 }, duration: 42.5, data: [{}, {}] },
      ws: { input_text_tokens: 500, output_text_tokens: 200, input_audio_tokens: 1800, output_audio_tokens: 2400, duration_sec: 30 },
    },
    null,
    2
  )
)
const simOffPeak = ref(false)
const simLoading = ref(false)
const simError = ref('')
const simResult = ref<BillingSimulateResult | null>(null)

const isStandardMode = computed(() =>
  ['per_image', 'per_10k_chars', 'per_minute', 'per_request'].includes(props.billingMode)
)
const isRealtimeMode = computed(() => props.billingMode === 'realtime_ws')
const isFormulaOrMatrixMode = computed(() =>
  ['tiered_matrix', 'custom_formula'].includes(props.billingMode)
)
const isPluginMode = computed(() => props.billingMode === 'plugin')
const cfg = computed(() => props.billingConfig || {})

const modeExampleHint = computed(() => {
  const mode = props.billingMode || 'per_image'
  if (mode === 'tiered_matrix') return '示例：按分辨率 (720p / 1080p) 区分每秒与 Token 单价的复合计费'
  if (mode === 'custom_formula') return '示例：起步价 + 时长 × 每秒单价 + Token × 百万 Token 单价'
  if (mode === 'per_image') return '示例：每生成 1 张图片固定收取 ¥0.14'
  if (mode === 'per_10k_chars') return '示例：每合成 10,000 字符收取 ¥1.20'
  if (mode === 'per_minute') return '示例：每分钟音频收取 ¥0.045，不足 1 秒按 1 秒计'
  if (mode === 'per_request') return '示例：每次调用固定收取 ¥0.05'
  if (mode === 'realtime_ws') return '示例：文本/音频 Token 分价 + 每分钟连接时长费'
  return '示例：绑定 plugins_ext/*.py 中注册的自定义计费插件并传入单价参数'
})

const availableFormulaVars = computed(() => {
  const vars: Array<{ name: string; label: string; kind: 'metric' | 'rate' }> = []
  const seen = new Set<string>()
  for (const r of extractorRows.value) {
    const k = r.varName.trim()
    if (k && !seen.has(k)) {
      seen.add(k)
      vars.push({ name: k, label: FIELD_LABEL_MAP[k] || k, kind: 'metric' })
    }
  }
  if (props.billingMode === 'custom_formula') {
    for (const r of rateRows.value) {
      const k = r.key.trim()
      if (k && !seen.has(k)) {
        seen.add(k)
        vars.push({ name: k, label: RATE_LABEL_MAP[k] || k, kind: 'rate' })
      }
    }
  } else if (props.billingMode === 'tiered_matrix') {
    for (const col of tierColumns.value) {
      const k = col.trim()
      if (k && !seen.has(k)) {
        seen.add(k)
        vars.push({ name: k, label: RATE_LABEL_MAP[k] || k, kind: 'rate' })
      }
    }
  }
  return vars
})

const simFormFields = computed(() => {
  const mode = props.billingMode || 'per_image'
  if (mode === 'per_image') {
    return [
      { key: 'image_count', label: '生成张数', type: 'number' as const },
      { key: 'resolution', label: '图片尺寸', type: 'text' as const },
    ]
  }
  if (mode === 'per_10k_chars') {
    return [{ key: 'char_count', label: '合成字数', type: 'number' as const }]
  }
  if (mode === 'per_minute') {
    return [{ key: 'duration_sec', label: '音频时长 (秒)', type: 'number' as const }]
  }
  if (mode === 'per_request') {
    return [{ key: 'request_count', label: '调用次数', type: 'number' as const }]
  }
  if (mode === 'realtime_ws') {
    return [
      { key: 'input_text_tokens', label: '文本输入 Token', type: 'number' as const },
      { key: 'output_text_tokens', label: '文本输出 Token', type: 'number' as const },
      { key: 'input_audio_tokens', label: '音频输入 Token', type: 'number' as const },
      { key: 'output_audio_tokens', label: '音频输出 Token', type: 'number' as const },
      { key: 'duration_sec', label: '连接时长 (秒)', type: 'number' as const },
    ]
  }
  const out: Array<{ key: string; label: string; type: 'text' | 'number' }> = []
  const seen = new Set<string>()
  const textKeys = new Set(['resolution', 'quality', 'voice', 'size'])
  for (const r of extractorRows.value) {
    const k = r.varName.trim()
    if (!k || seen.has(k)) continue
    seen.add(k)
    const isText = textKeys.has(k) || r.pipe === 'lower' || r.pipe === 'upper' || r.pipe === 'str'
    out.push({ key: k, label: FIELD_LABEL_MAP[k] || k, type: isText ? 'text' : 'number' })
  }
  if (!out.length) {
    return [
      { key: 'resolution', label: '分辨率', type: 'text' as const },
      { key: 'duration_sec', label: '时长 (秒)', type: 'number' as const },
      { key: 'total_tokens', label: '总 Token', type: 'number' as const },
    ]
  }
  return out
})

function parseExtractorSpec(varName: string, spec: unknown): ExtractorRow {
  const arr = Array.isArray(spec) ? spec : [spec]
  const prefixes = ['response.', 'request.', 'ws.', 'ctx.']
  const pathItems: string[] = []
  let defaultVal = '0'

  for (const item of arr) {
    if (typeof item === 'string' && prefixes.some((p) => item.trim().startsWith(p))) {
      pathItems.push(item.trim())
    } else if (item !== undefined && item !== null) {
      defaultVal = String(item)
    }
  }

  let source: 'response' | 'request' | 'ws' | 'ctx' = 'response'
  let path = varName
  let pipe = ''
  if (pathItems.length) {
    const first = pathItems[0]
    const [rawPath, ...pipes] = first.split('|')
    pipe = pipes.map((p) => p.trim()).filter(Boolean).join('|')
    const dotIdx = rawPath.indexOf('.')
    if (dotIdx > 0) {
      const s = rawPath.slice(0, dotIdx).trim()
      if (s === 'response' || s === 'request' || s === 'ws' || s === 'ctx') {
        source = s
      }
      path = rawPath.slice(dotIdx + 1).trim()
    }
  }

  return {
    varName,
    source,
    path,
    pipe,
    fallbacks: pathItems.slice(1),
    defaultVal,
  }
}

function hydrateFormFromConfig(rawCfg: Record<string, unknown>) {
  const extObj = rawCfg.extractors
  if (extObj && typeof extObj === 'object' && !Array.isArray(extObj)) {
    extractorRows.value = Object.entries(extObj as Record<string, unknown>).map(([k, v]) =>
      parseExtractorSpec(k, v)
    )
  } else {
    extractorRows.value = []
  }

  const ratesObj = rawCfg.rates
  if (ratesObj && typeof ratesObj === 'object' && !Array.isArray(ratesObj)) {
    rateRows.value = Object.entries(ratesObj as Record<string, unknown>).map(([k, v]) => ({
      key: k,
      value: Number(v) || 0,
    }))
  } else {
    rateRows.value = []
  }

  const tf = rawCfg.tier_fields
  if (Array.isArray(tf) && tf.length) {
    tierFieldsText.value = tf.map(String).join(', ')
  } else if (typeof rawCfg.tier_field === 'string' && rawCfg.tier_field) {
    tierFieldsText.value = rawCfg.tier_field
  } else {
    tierFieldsText.value = 'resolution'
  }
  tierSeparator.value = String(rawCfg.tier_separator || ':')
  defaultTierName.value = String(rawCfg.default_tier || 'default')

  const tiersObj = rawCfg.tiers
  if (tiersObj && typeof tiersObj === 'object' && !Array.isArray(tiersObj)) {
    const colSet = new Set<string>()
    const rows: TierRow[] = []
    for (const [tName, tRates] of Object.entries(tiersObj as Record<string, unknown>)) {
      const rateMap: Record<string, number> = {}
      if (tRates && typeof tRates === 'object' && !Array.isArray(tRates)) {
        for (const [rk, rv] of Object.entries(tRates as Record<string, unknown>)) {
          colSet.add(rk)
          rateMap[rk] = Number(rv) || 0
        }
      }
      rows.push({ name: tName, rates: rateMap })
    }
    tierColumns.value = colSet.size ? Array.from(colSet) : ['unit_price']
    tierRows.value = rows
  } else {
    tierRows.value = []
  }

  const reserved = new Set(['plugin', 'formula', 'extractors', 'rates', 'tiers', 'tier_fields', 'tier_field', 'tier_separator', 'default_tier', 'min_charge_cny'])
  pluginParamRows.value = Object.entries(rawCfg)
    .filter(([k]) => !reserved.has(k))
    .map(([k, v]) => ({ key: k, value: typeof v === 'object' ? JSON.stringify(v) : String(v ?? '') }))
}

function syncFromProps() {
  if (syncingFromJson) return
  const c = props.billingConfig || {}
  try {
    configJsonText.value = JSON.stringify(c, null, 2)
    jsonError.value = ''
  } catch {
    configJsonText.value = '{}'
  }
  if (!syncingFromForm) {
    hydrateFormFromConfig(c)
  }
}

function patchNumberField(key: string, ev: Event, commit = false) {
  const raw = (ev.target as HTMLInputElement).value.trim()
  if (raw === '' || raw === '-' || raw.endsWith('.')) {
    if (commit) patchConfig({ [key]: 0 })
    return
  }
  const num = Number(raw)
  if (Number.isFinite(num) && num >= 0) {
    patchConfig({ [key]: num })
  } else if (commit) {
    patchConfig({ [key]: 0 })
  }
}

function onPluginSelect(name: string) {
  const chosen = plugins.value.find((p) => p.name === name)
  const next = { plugin: name, ...(chosen?.default_config || {}) }
  simResult.value = null
  simError.value = ''
  hydrateFormFromConfig(next)
  emitBuiltConfig(next)
}

watch(() => props.billingConfig, syncFromProps, { deep: true, immediate: true })

function emitBuiltConfig(next: Record<string, unknown>) {
  syncingFromForm = true
  configJsonText.value = JSON.stringify(next, null, 2)
  jsonError.value = ''
  emit('update:billingConfig', next)
  setTimeout(() => {
    syncingFromForm = false
  }, 0)
}

function patchConfig(patch: Record<string, unknown>) {
  emitBuiltConfig({ ...(props.billingConfig || {}), ...patch })
}

function parseSmartValue(raw: string): unknown {
  const t = raw.trim()
  if (t === '') return ''
  if (t === 'true') return true
  if (t === 'false') return false
  if (t === 'null') return null
  if ((t.startsWith('{') && t.endsWith('}')) || (t.startsWith('[') && t.endsWith(']'))) {
    try {
      return JSON.parse(t)
    } catch {
      return t
    }
  }
  const n = Number(t)
  if (!Number.isNaN(n) && Number.isFinite(n)) return n
  return t
}

function buildExtractorsObject(): Record<string, unknown[]> {
  const out: Record<string, unknown[]> = {}
  for (const r of extractorRows.value) {
    const k = r.varName.trim()
    if (!k) continue
    const mainPath = r.path.trim()
      ? `${r.source}.${r.path.trim()}${r.pipe ? `|${r.pipe}` : ''}`
      : ''
    const chain: unknown[] = []
    if (mainPath) chain.push(mainPath)
    for (const fb of r.fallbacks) {
      if (fb.trim()) chain.push(fb.trim())
    }
    chain.push(parseSmartValue(r.defaultVal))
    out[k] = chain
  }
  return out
}

function syncFormToConfig() {
  const next: Record<string, unknown> = { ...(props.billingConfig || {}) }

  if (props.billingMode === 'custom_formula' || props.billingMode === 'tiered_matrix') {
    const ext = buildExtractorsObject()
    if (Object.keys(ext).length) next.extractors = ext
    else delete next.extractors
  }

  if (props.billingMode === 'custom_formula') {
    const rMap: Record<string, number> = {}
    for (const r of rateRows.value) {
      const k = r.key.trim()
      if (k) rMap[k] = Number(r.value) || 0
    }
    next.rates = rMap
    delete next.tiers
    delete next.tier_fields
    delete next.default_tier
  } else if (props.billingMode === 'tiered_matrix') {
    next.plugin = 'tiered_matrix'
    next.tier_fields = tierFieldsText.value
      .split(/[,，\s]+/)
      .map((s) => s.trim())
      .filter(Boolean)
    if (!Array.isArray(next.tier_fields) || !(next.tier_fields as string[]).length) {
      next.tier_fields = ['resolution']
    }
    next.tier_separator = tierSeparator.value || ':'
    next.default_tier = defaultTierName.value.trim() || 'default'
    const tMap: Record<string, Record<string, number>> = {}
    for (const tr of tierRows.value) {
      const tName = tr.name.trim()
      if (!tName) continue
      const rowRates: Record<string, number> = {}
      for (const col of tierColumns.value) {
        const ck = col.trim()
        if (ck) rowRates[ck] = Number(tr.rates[ck] ?? 0) || 0
      }
      tMap[tName] = rowRates
    }
    next.tiers = tMap
    delete next.rates
  } else if (props.billingMode === 'plugin') {
    // F-02: Preserve reserved structured keys (tiers/rates/extractors/min_charge_cny/etc.)
    // alongside user-edited custom pluginParamRows, and parse JSON objects/arrays safely.
    const reservedKeys = [
      'formula',
      'extractors',
      'rates',
      'tiers',
      'tier_fields',
      'tier_field',
      'tier_separator',
      'default_tier',
      'min_charge_cny',
    ]
    const clean: Record<string, unknown> = { plugin: String(next.plugin || '') }
    for (const rk of reservedKeys) {
      if (next[rk] !== undefined && next[rk] !== '') {
        clean[rk] = next[rk]
      }
    }
    for (const p of pluginParamRows.value) {
      const k = p.key.trim()
      if (!k) continue
      clean[k] = parseSmartValue(p.value)
    }
    emitBuiltConfig(clean)
    return
  }

  emitBuiltConfig(next)
}

function onQuickAddFieldSelect(kind: string) {
  if (!kind) return
  addQuickExtractor(kind as 'resolution' | 'duration' | 'tokens' | 'images' | 'chars' | 'custom')
  quickAddFieldKind.value = ''
}

function addQuickExtractor(kind: 'resolution' | 'duration' | 'tokens' | 'images' | 'chars' | 'custom') {
  const presetsMap: Record<string, ExtractorRow> = {
    resolution: {
      varName: 'resolution',
      source: 'response',
      path: 'video_meta.resolution',
      pipe: 'lower',
      fallbacks: ['request.resolution|lower', 'request.size|lower'],
      defaultVal: '720p',
    },
    duration: {
      varName: 'duration_sec',
      source: 'response',
      path: 'duration',
      pipe: 'float',
      fallbacks: ['request.duration|float', 'ctx.duration_sec|float'],
      defaultVal: '0',
    },
    tokens: {
      varName: 'total_tokens',
      source: 'response',
      path: 'usage.total_tokens',
      pipe: 'int',
      fallbacks: ['ctx.total_tokens|int'],
      defaultVal: '0',
    },
    images: {
      varName: 'image_count',
      source: 'response',
      path: 'data',
      pipe: 'len',
      fallbacks: ['request.n|int', 'ctx.image_count|int'],
      defaultVal: '1',
    },
    chars: {
      varName: 'char_count',
      source: 'request',
      path: 'input',
      pipe: 'len',
      fallbacks: ['ctx.char_count|int'],
      defaultVal: '0',
    },
    custom: {
      varName: `field_${extractorRows.value.length + 1}`,
      source: 'response',
      path: 'usage.custom_count',
      pipe: 'float',
      fallbacks: [],
      defaultVal: '0',
    },
  }
  extractorRows.value.push(presetsMap[kind])
  showExtractorsPanel.value = true
  syncFormToConfig()
}

function removeExtractorRow(idx: number) {
  extractorRows.value.splice(idx, 1)
  syncFormToConfig()
}

function addRateRow() {
  rateRows.value.push({ key: `rate_${rateRows.value.length + 1}`, value: 0.1 })
  syncFormToConfig()
}

function removeRateRow(idx: number) {
  rateRows.value.splice(idx, 1)
  syncFormToConfig()
}

function addTierRow() {
  const rates: Record<string, number> = {}
  for (const col of tierColumns.value) rates[col] = 0
  tierRows.value.push({ name: `tier_${tierRows.value.length + 1}`, rates })
  syncFormToConfig()
}

function removeTierRow(idx: number) {
  tierRows.value.splice(idx, 1)
  syncFormToConfig()
}

function duplicateTierRow(idx: number) {
  const src = tierRows.value[idx]
  if (!src) return
  const existing = new Set(tierRows.value.map((r) => r.name.trim().toLowerCase()))
  const base = (src.name || 'tier').trim()
  let candidate = `${base}_copy`
  let n = 2
  while (existing.has(candidate.toLowerCase())) {
    candidate = `${base}_copy${n}`
    n++
  }
  const clonedRates: Record<string, number> = {}
  for (const col of tierColumns.value) {
    clonedRates[col] = Number(src.rates[col] ?? 0) || 0
  }
  tierRows.value.splice(idx + 1, 0, { name: candidate, rates: clonedRates })
  syncFormToConfig()
}

function setDefaultTierRow(name: string) {
  const clean = name.trim()
  if (!clean) return
  defaultTierName.value = clean
  syncFormToConfig()
}

function addTierColumn() {
  const col = newTierColName.value.trim().replace(/[^A-Za-z0-9_]/g, '_')
  if (!col || tierColumns.value.includes(col)) return
  tierColumns.value.push(col)
  for (const r of tierRows.value) {
    if (r.rates[col] === undefined) r.rates[col] = 0
  }
  newTierColName.value = ''
  syncFormToConfig()
}

function removeTierColumn(col: string) {
  if (tierColumns.value.length <= 1) return
  tierColumns.value = tierColumns.value.filter((c) => c !== col)
  for (const r of tierRows.value) {
    delete r.rates[col]
  }
  syncFormToConfig()
}

function addPluginParamRow() {
  pluginParamRows.value.push({ key: `param_${pluginParamRows.value.length + 1}`, value: '0' })
  syncFormToConfig()
}

function removePluginParamRow(idx: number) {
  pluginParamRows.value.splice(idx, 1)
  syncFormToConfig()
}

function insertFormulaToken(token: string) {
  const cur = String(cfg.value.formula || '')
  const el = formulaInputRef.value
  if (el && typeof el.selectionStart === 'number') {
    const start = el.selectionStart
    const end = el.selectionEnd ?? start
    const next = cur.slice(0, start) + token + cur.slice(end)
    patchConfig({ formula: next })
    setTimeout(() => {
      el.focus()
      el.setSelectionRange(start + token.length, start + token.length)
    }, 0)
  } else {
    const sep = cur && !cur.endsWith(' ') && !cur.endsWith('(') ? ' + ' : ''
    patchConfig({ formula: `${cur}${sep}${token}` })
  }
}

function onModeChange(nextMode: string) {
  simResult.value = null
  simError.value = ''
  tierCompareRows.value = []
  tierCompareError.value = ''
  activeCompareTier.value = ''
  emit('update:billingMode', nextMode)
  const cur = props.billingConfig || {}
  if (['per_image', 'per_10k_chars', 'per_minute', 'per_request'].includes(nextMode)) {
    const defaults: Record<string, number> = {
      per_image: 0.14,
      per_10k_chars: 1.2,
      per_minute: 0.045,
      per_request: 0.05,
    }
    emitBuiltConfig({
      unit_price: cur.unit_price !== undefined ? Number(cur.unit_price) : (defaults[nextMode] ?? 0.1),
      min_charge_cny: Number(cur.min_charge_cny ?? 0),
      ...(nextMode === 'per_minute' ? { round_up_seconds: Number(cur.round_up_seconds ?? 1) } : {}),
    })
  } else if (nextMode === 'realtime_ws') {
    emitBuiltConfig({
      price_text_in_per_1m: Number(cur.price_text_in_per_1m ?? 35),
      price_text_out_per_1m: Number(cur.price_text_out_per_1m ?? 140),
      price_audio_in_per_1m: Number(cur.price_audio_in_per_1m ?? 280),
      price_audio_out_per_1m: Number(cur.price_audio_out_per_1m ?? 560),
      price_cache_hit_per_1m: Number(cur.price_cache_hit_per_1m ?? 17.5),
      price_per_minute: Number(cur.price_per_minute ?? 0.06),
    })
  } else if (nextMode === 'tiered_matrix') {
    if (!cur.tiers) {
      applyStandardExample('tiered_matrix')
    }
  } else if (nextMode === 'custom_formula') {
    if (!cur.formula || !cur.rates) {
      applyStandardExample('custom_formula')
    }
  } else if (nextMode === 'plugin') {
    const p = plugins.value.find((x) => x.external) || plugins.value[0]
    const def = { plugin: p?.name || '', ...(p?.default_config || {}) }
    hydrateFormFromConfig(def)
    emitBuiltConfig(def)
  }
}

function applyStandardExample(targetMode?: string) {
  const mode = targetMode || props.billingMode || 'tiered_matrix'
  showMatrixMetaPanel.value = false
  simResult.value = null
  simError.value = ''
  tierCompareRows.value = []
  tierCompareError.value = ''
  activeCompareTier.value = ''

  if (mode === 'tiered_matrix') {
    const ex = {
      plugin: 'tiered_matrix',
      tier_fields: ['resolution'],
      tier_separator: ':',
      default_tier: '720p',
      extractors: {
        resolution: ['response.resolution|lower', 'request.resolution|lower', '720p'],
        duration_sec: ['response.duration|float', 'request.duration|float', 5],
        total_tokens: ['response.usage.total_tokens|int', 'ctx.total_tokens|int', 0],
      },
      tiers: {
        '720p': { price_per_sec: 0.12, price_per_1m_tokens: 18, base_fee: 0 },
        '1080p': { price_per_sec: 0.24, price_per_1m_tokens: 36, base_fee: 0.05 },
      },
      formula: 'base_fee + duration_sec * price_per_sec + (total_tokens / 1000000) * price_per_1m_tokens',
    }
    hydrateFormFromConfig(ex)
    emitBuiltConfig(ex)
    simFormValues.value.resolution = '1080p'
    simFormValues.value.duration_sec = 5
    simFormValues.value.total_tokens = 250000
    simSampleText.value = JSON.stringify(buildSimPayloadFromForm(), null, 2)
    return
  }
  if (mode === 'custom_formula') {
    const ex = {
      extractors: {
        duration_sec: ['response.duration|float', 'request.duration|float', 'ctx.duration_sec|float', 0],
        total_tokens: ['response.usage.total_tokens|int', 'ctx.total_tokens|int', 0],
      },
      rates: { price_per_sec: 0.12, price_per_1m_tokens: 15, base_fee: 0 },
      formula: 'base_fee + duration_sec * price_per_sec + (total_tokens / 1000000) * price_per_1m_tokens',
    }
    hydrateFormFromConfig(ex)
    emitBuiltConfig(ex)
    simFormValues.value.duration_sec = 5
    simFormValues.value.total_tokens = 200000
    simSampleText.value = JSON.stringify(buildSimPayloadFromForm(), null, 2)
    return
  }
  if (mode === 'per_image') {
    emitBuiltConfig({ unit_price: 0.14, min_charge_cny: 0 })
    simFormValues.value.image_count = 2
    return
  }
  if (mode === 'per_10k_chars') {
    emitBuiltConfig({ unit_price: 1.2, min_charge_cny: 0 })
    simFormValues.value.char_count = 2500
    return
  }
  if (mode === 'per_minute') {
    emitBuiltConfig({ unit_price: 0.045, min_charge_cny: 0, round_up_seconds: 1 })
    simFormValues.value.duration_sec = 62
    return
  }
  if (mode === 'per_request') {
    emitBuiltConfig({ unit_price: 0.05, min_charge_cny: 0 })
    simFormValues.value.request_count = 1
    return
  }
  if (mode === 'realtime_ws') {
    emitBuiltConfig({
      price_text_in_per_1m: 35,
      price_text_out_per_1m: 140,
      price_audio_in_per_1m: 280,
      price_audio_out_per_1m: 560,
      price_cache_hit_per_1m: 17.5,
      price_per_minute: 0.06,
    })
    simFormValues.value.input_text_tokens = 500
    simFormValues.value.output_text_tokens = 200
    simFormValues.value.input_audio_tokens = 1800
    simFormValues.value.output_audio_tokens = 2400
    simFormValues.value.duration_sec = 30
    return
  }
  if (mode === 'plugin') {
    const p = plugins.value.find((x) => x.external) || plugins.value[0]
    const ex = { plugin: p?.name || '', rate_720p: 0.15, rate_1080p: 0.3 }
    hydrateFormFromConfig(ex)
    emitBuiltConfig(ex)
  }
}

function onConfigJsonInput(raw: string) {
  configJsonText.value = raw
  try {
    const parsed = JSON.parse(raw || '{}')
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      jsonError.value = '计费规则配置必须是 JSON 对象'
      return
    }
    jsonError.value = ''
    syncingFromJson = true
    hydrateFormFromConfig(parsed)
    emit('update:billingConfig', parsed)
    setTimeout(() => {
      syncingFromJson = false
    }, 0)
  } catch (e: unknown) {
    jsonError.value = `JSON 格式错误：${e instanceof Error ? e.message : String(e)}`
  }
}

async function copyConfigJson() {
  if (await copyWithFallback(configJsonText.value || '{}')) {
    copiedCfg.value = true
    setTimeout(() => {
      copiedCfg.value = false
    }, 1500)
  }
}

function setNested(obj: Record<string, unknown>, dottedPath: string, value: unknown) {
  const segs = dottedPath.split('.').filter(Boolean)
  if (!segs.length) return
  let cur: Record<string, unknown> = obj
  for (let i = 0; i < segs.length - 1; i++) {
    const seg = segs[i]
    if (!cur[seg] || typeof cur[seg] !== 'object' || Array.isArray(cur[seg])) {
      cur[seg] = {}
    }
    cur = cur[seg] as Record<string, unknown>
  }
  cur[segs[segs.length - 1]] = value
}

function buildSimPayloadFromForm(): {
  request: Record<string, unknown>
  response: Record<string, unknown>
  ws: Record<string, unknown>
  ctx: Record<string, unknown>
} {
  const request: Record<string, unknown> = {}
  const response: Record<string, unknown> = {}
  const ws: Record<string, unknown> = {}
  const ctx: Record<string, unknown> = {}
  const fv = simFormValues.value

  const mode = props.billingMode || 'per_image'
  if (mode === 'per_image') {
    const n = Math.max(1, Number(fv.image_count ?? 1))
    request.n = n
    request.size = String(fv.resolution || '1024x1024')
    response.data = Array.from({ length: Math.min(20, Math.round(n)) }, () => ({}))
    ctx.image_count = n
  } else if (mode === 'per_10k_chars') {
    const c = Math.max(0, Number(fv.char_count ?? 0))
    ctx.char_count = c
    request.input = '测'.repeat(Math.min(5000, Math.round(c)))
  } else if (mode === 'per_minute') {
    const sec = Math.max(0, Number(fv.duration_sec ?? 0))
    response.duration = sec
    ctx.duration_sec = sec
  } else if (mode === 'per_request') {
    ctx.request_count = Math.max(1, Number(fv.request_count ?? 1))
  } else if (mode === 'realtime_ws') {
    ws.input_text_tokens = Math.max(0, Number(fv.input_text_tokens ?? 0))
    ws.output_text_tokens = Math.max(0, Number(fv.output_text_tokens ?? 0))
    ws.input_audio_tokens = Math.max(0, Number(fv.input_audio_tokens ?? 0))
    ws.output_audio_tokens = Math.max(0, Number(fv.output_audio_tokens ?? 0))
    ws.duration_sec = Math.max(0, Number(fv.duration_sec ?? 0))
  } else {
    for (const r of extractorRows.value) {
      const k = r.varName.trim()
      if (!k) continue
      const rawVal = fv[k] ?? r.defaultVal
      const val =
        r.pipe === 'len'
          ? r.path === 'data'
            ? Array.from({ length: Math.max(0, Math.min(20, Number(rawVal) || 0)) }, () => ({}))
            : 'x'.repeat(Math.max(0, Math.min(5000, Number(rawVal) || 0)))
          : parseSmartValue(String(rawVal ?? ''))
      const targetBucket = r.source === 'request' ? request : r.source === 'ws' ? ws : r.source === 'ctx' ? ctx : response
      if (r.path.trim()) setNested(targetBucket, r.path.trim(), val)
      ctx[k] = parseSmartValue(String(rawVal ?? ''))
    }
    if (!extractorRows.value.length) {
      request.resolution = String(fv.resolution || '1080p')
      response.resolution = String(fv.resolution || '1080p')
      response.duration = Number(fv.duration_sec ?? 5)
      response.usage = { total_tokens: Number(fv.total_tokens ?? 250000) }
      ctx.duration_sec = Number(fv.duration_sec ?? 5)
      ctx.total_tokens = Number(fv.total_tokens ?? 250000)
    }
  }
  return { request, response, ws, ctx }
}

function switchSimInputMode(mode: 'form' | 'json') {
  if (mode === 'json' && simInputMode.value !== 'json') {
    simSampleText.value = JSON.stringify(buildSimPayloadFromForm(), null, 2)
  }
  simInputMode.value = mode
}

async function runSimulation() {
  simError.value = ''
  simResult.value = null
  if (jsonError.value) {
    simError.value = jsonError.value
    return
  }
  let sampleObj: {
    request: Record<string, unknown>
    response: Record<string, unknown>
    ws: Record<string, unknown>
    ctx: Record<string, unknown>
  }
  if (simInputMode.value === 'form') {
    sampleObj = buildSimPayloadFromForm()
    simSampleText.value = JSON.stringify(sampleObj, null, 2)
  } else {
    try {
      const parsed = JSON.parse(simSampleText.value || '{}')
      sampleObj = {
        request: (parsed.request as Record<string, unknown>) || {},
        response: (parsed.response as Record<string, unknown>) || {},
        ws: (parsed.ws as Record<string, unknown>) || {},
        ctx: (parsed.ctx as Record<string, unknown>) || {},
      }
    } catch (e: unknown) {
      simError.value = `模拟样本 JSON 格式错误：${e instanceof Error ? e.message : String(e)}`
      return
    }
  }

  simLoading.value = true
  try {
    simResult.value = await api.simulateBillingRule({
      billing_mode: props.billingMode || 'per_image',
      billing_config: props.billingConfig || {},
      price_in_per_1m: props.priceIn,
      price_out_per_1m: props.priceOut,
      price_cache_hit_per_1m: props.priceCacheHit,
      discount_rate: props.discountRate,
      off_peak_enabled: props.offPeakEnabled,
      off_peak_discount: props.offPeakDiscount,
      simulate_off_peak: simOffPeak.value,
      is_always_free: props.isAlwaysFree,
      prompt_tokens: Number(sampleObj.ctx?.prompt_tokens ?? 1000) || 0,
      completion_tokens: Number(sampleObj.ctx?.completion_tokens ?? 200) || 0,
      request: sampleObj.request,
      response: sampleObj.response,
      ws: sampleObj.ws,
      ctx: sampleObj.ctx,
    })
  } catch (e: unknown) {
    simError.value = e instanceof Error ? e.message : String(e)
  } finally {
    simLoading.value = false
  }
}

function buildTierSamplePayload(
  base: {
    request: Record<string, unknown>
    response: Record<string, unknown>
    ws: Record<string, unknown>
    ctx: Record<string, unknown>
  },
  tierName: string
) {
  const cloned = JSON.parse(JSON.stringify(base)) as {
    request: Record<string, unknown>
    response: Record<string, unknown>
    ws: Record<string, unknown>
    ctx: Record<string, unknown>
  }
  const fields = tierFieldList.value.length ? tierFieldList.value : ['resolution']
  const sep = tierSeparator.value || ':'
  const parts = fields.length > 1 ? tierName.split(sep).map((s) => s.trim()) : [tierName.trim()]
  for (let i = 0; i < fields.length; i++) {
    const field = fields[i]
    const rawVal = parts[i] ?? parts[parts.length - 1] ?? tierName.trim()
    const parsedVal = parseSmartValue(rawVal)
    cloned.ctx[field] = parsedVal
    cloned.request[field] = parsedVal
    cloned.response[field] = parsedVal
    const ext = extractorRows.value.find((r) => r.varName.trim() === field)
    if (ext && ext.path.trim()) {
      const targetBucket =
        ext.source === 'request'
          ? cloned.request
          : ext.source === 'ws'
            ? cloned.ws
            : ext.source === 'ctx'
              ? cloned.ctx
              : cloned.response
      setNested(targetBucket, ext.path.trim(), parsedVal)
    }
  }
  return cloned
}

async function runAllTiersComparison() {
  if (tierCompareLoading.value || props.billingMode !== 'tiered_matrix' || tierRows.value.length < 2) return
  tierCompareError.value = ''
  tierCompareRows.value = []
  activeCompareTier.value = ''
  if (jsonError.value) {
    tierCompareError.value = jsonError.value
    return
  }
  let baseSample: {
    request: Record<string, unknown>
    response: Record<string, unknown>
    ws: Record<string, unknown>
    ctx: Record<string, unknown>
  }
  if (simInputMode.value === 'form') {
    baseSample = buildSimPayloadFromForm()
  } else {
    try {
      const parsed = JSON.parse(simSampleText.value || '{}')
      baseSample = {
        request: (parsed.request as Record<string, unknown>) || {},
        response: (parsed.response as Record<string, unknown>) || {},
        ws: (parsed.ws as Record<string, unknown>) || {},
        ctx: (parsed.ctx as Record<string, unknown>) || {},
      }
    } catch (e: unknown) {
      tierCompareError.value = `模拟样本 JSON 格式错误：${e instanceof Error ? e.message : String(e)}`
      return
    }
  }

  tierCompareLoading.value = true
  try {
    const validRows = tierRows.value.filter((tr) => tr.name.trim())
    const results = await Promise.all(
      validRows.map(async (tr): Promise<TierCompareRow> => {
        const tierName = tr.name.trim()
        const payload = buildTierSamplePayload(baseSample, tierName)
        try {
          const res = await api.simulateBillingRule({
            billing_mode: props.billingMode || 'tiered_matrix',
            billing_config: props.billingConfig || {},
            price_in_per_1m: props.priceIn,
            price_out_per_1m: props.priceOut,
            price_cache_hit_per_1m: props.priceCacheHit,
            discount_rate: props.discountRate,
            off_peak_enabled: props.offPeakEnabled,
            off_peak_discount: props.offPeakDiscount,
            simulate_off_peak: simOffPeak.value,
            is_always_free: props.isAlwaysFree,
            prompt_tokens: Number(payload.ctx?.prompt_tokens ?? 1000) || 0,
            completion_tokens: Number(payload.ctx?.completion_tokens ?? 200) || 0,
            request: payload.request,
            response: payload.response,
            ws: payload.ws,
            ctx: payload.ctx,
          })
          return {
            tierName,
            matchedTier: res.matched_tier || tierName,
            costCny: res.cost_cny,
            baseCostCny: res.base_cost_cny,
            discount: res.applied_discount,
            inOffPeak: res.in_off_peak,
            summary: res.summary,
            isDefault: isDefaultTierRow(tr),
            raw: res,
          }
        } catch (e: unknown) {
          return {
            tierName,
            matchedTier: '',
            costCny: 0,
            baseCostCny: 0,
            discount: 1,
            inOffPeak: false,
            summary: '',
            isDefault: isDefaultTierRow(tr),
            error: e instanceof Error ? e.message : String(e),
          }
        }
      })
    )
    tierCompareRows.value = results
  } finally {
    tierCompareLoading.value = false
  }
}

function selectComparedTier(row: TierCompareRow) {
  if (!row.raw) return
  activeCompareTier.value = row.tierName
  simResult.value = row.raw
  simError.value = ''
  const fields = tierFieldList.value.length ? tierFieldList.value : ['resolution']
  const sep = tierSeparator.value || ':'
  const parts = fields.length > 1 ? row.tierName.split(sep).map((s) => s.trim()) : [row.tierName.trim()]
  for (let i = 0; i < fields.length; i++) {
    const val = parts[i] ?? parts[parts.length - 1]
    if (val !== undefined) simFormValues.value[fields[i]] = val
  }
}

const tierFieldList = computed(() =>
  tierFieldsText.value
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean)
)

const tierKeyFormatPreview = computed(() => {
  const fields = tierFieldList.value
  if (fields.length <= 1) return fields[0] || 'resolution'
  return fields.join(tierSeparator.value || ':')
})

const groupedPresets = computed(() => {
  const map = new Map<string, BillingRulePresetItem[]>()
  for (const p of presets.value) {
    const cat = p.category || '通用模板'
    if (!map.has(cat)) map.set(cat, [])
    map.get(cat)!.push(p)
  }
  return Array.from(map.entries()).map(([category, items]) => ({ category, items }))
})

function toggleFallbackRow(idx: number) {
  expandedFallbackRows.value = { ...expandedFallbackRows.value, [idx]: !expandedFallbackRows.value[idx] }
}

function addExtractorFallback(idx: number) {
  const row = extractorRows.value[idx]
  if (!row) return
  row.fallbacks.push('request.')
  expandedFallbackRows.value = { ...expandedFallbackRows.value, [idx]: true }
  syncFormToConfig()
}

function removeExtractorFallback(rowIdx: number, fbIdx: number) {
  const row = extractorRows.value[rowIdx]
  if (!row) return
  row.fallbacks.splice(fbIdx, 1)
  syncFormToConfig()
}

function applyPresetTemplate(preset: BillingRulePresetItem) {
  showPresetMenu.value = false
  simResult.value = null
  simError.value = ''
  tierCompareRows.value = []
  tierCompareError.value = ''
  activeCompareTier.value = ''
  const clonedCfg = JSON.parse(JSON.stringify(preset.billing_config || {})) as Record<string, unknown>
  emit('update:billingMode', preset.billing_mode)
  hydrateFormFromConfig(clonedCfg)
  emitBuiltConfig(clonedCfg)
  if (preset.sample_input && typeof preset.sample_input === 'object') {
    const s = preset.sample_input as Record<string, unknown>
    const sampleObj = {
      request: (s.request as Record<string, unknown>) || {},
      response: (s.response as Record<string, unknown>) || {},
      ws: (s.ws as Record<string, unknown>) || {},
      ctx: (s.ctx as Record<string, unknown>) || {},
    }
    simSampleText.value = JSON.stringify(sampleObj, null, 2)
    // Hydrate quick form fields from sample_input when possible
    const merged: Record<string, unknown> = {
      ...sampleObj.ctx,
      ...sampleObj.request,
      ...sampleObj.ws,
    }
    if (sampleObj.response && typeof sampleObj.response === 'object') {
      const resp = sampleObj.response as Record<string, unknown>
      if (resp.duration !== undefined) merged.duration_sec = resp.duration
      if (Array.isArray(resp.data)) merged.image_count = resp.data.length
      const vm = resp.video_meta as Record<string, unknown> | undefined
      if (vm?.resolution) merged.resolution = vm.resolution
      if (vm?.duration !== undefined) merged.duration_sec = vm.duration
      const usage = resp.usage as Record<string, unknown> | undefined
      if (usage?.total_tokens !== undefined) merged.total_tokens = usage.total_tokens
      if (usage?.video_tokens !== undefined) merged.video_tokens = usage.video_tokens
    }
    for (const [k, v] of Object.entries(merged)) {
      if (typeof v === 'string' || typeof v === 'number') {
        simFormValues.value[k] = v
      }
    }
    // Complex vendor presets often nest fields uniquely; switch to JSON mode if sample_input has nested response objects
    if (preset.billing_mode === 'tiered_matrix' || preset.billing_mode === 'custom_formula') {
      simInputMode.value = 'json'
    }
  }
  appliedPresetName.value = preset.name
}

const _FORMULA_BUILTINS = new Set([
  'min', 'max', 'round', 'abs', 'ceil', 'floor',
  'if', 'else', 'and', 'or', 'not', 'in', 'True', 'False',
  'price_in_per_1m', 'price_out_per_1m', 'price_cache_hit_per_1m', 'price_cache_write_per_1m',
  'matched_tier', 'prompt_tokens', 'completion_tokens', 'total_tokens', 'cached_tokens',
  'duration_sec', 'image_count', 'char_count', 'request_count',
])

const ruleValidationWarnings = computed<string[]>(() => {
  const warnings: string[] = []
  if (!isFormulaOrMatrixMode.value) return warnings

  const formula = String(cfg.value.formula ?? '').trim()
  if (props.billingMode === 'custom_formula' && !formula) {
    warnings.push('自定义公式模式需要填写非空的计费公式')
  }
  if (formula) {
    let depth = 0
    let unbalanced = false
    for (const ch of formula) {
      if (ch === '(') depth++
      else if (ch === ')') {
        depth--
        if (depth < 0) unbalanced = true
      }
    }
    if (unbalanced || depth !== 0) {
      warnings.push('计费公式括号未成对闭合，请检查 ( 与 )')
    }
    const knownVars = new Set<string>([
      ..._FORMULA_BUILTINS,
      ...availableFormulaVars.value.map((v) => v.name),
    ])
    // Strip string literals before scanning identifiers
    const stripped = formula.replace(/'[^']*'|"[^"]*"/g, ' ')
    // F-04: Warn explicitly on unsupported calls int()/float() and JS-style lowercase true/false
    const disallowedCalls = stripped.match(/\b(int|float)\s*\(/g)
    if (disallowedCalls) {
      warnings.push('后端安全公式引擎禁止调用 int() / float()，请改用 floor() / ceil() / round() 或在步骤 2 设置类型转换')
    }
    if (/\b(true|false)\b/.test(stripped)) {
      warnings.push('计费公式采用 Python 布尔字面量，请将小写的 true / false 改为大写的 True / False')
    }
    const ids = stripped.match(/\b[a-zA-Z_][a-zA-Z0-9_]*\b/g) || []
    const unknown = Array.from(
      new Set(ids.filter((id) => !knownVars.has(id) && !['int', 'float', 'true', 'false'].includes(id)))
    )
    if (unknown.length) {
      warnings.push(`公式中包含未声明的变量：${unknown.join(', ')}（运行时将默认按 0 计算）`)
    }
  }

  if (props.billingMode === 'tiered_matrix') {
    if (!tierRows.value.length) {
      warnings.push('分档单价表为空，请至少新增 1 个档位')
    } else {
      const names = tierRows.value.map((r) => r.name.trim().toLowerCase()).filter(Boolean)
      const dupTiers = names.filter((n, i) => names.indexOf(n) !== i)
      if (dupTiers.length) {
        warnings.push(`存在重复的档位名称：${Array.from(new Set(dupTiers)).join(', ')}`)
      }
      const def = (defaultTierName.value || '').trim().toLowerCase()
      if (def && !names.includes(def)) {
        warnings.push(`默认兜底档位「${defaultTierName.value}」不在当前档位列表中`)
      }
    }
    const extractorNames = new Set(extractorRows.value.map((r) => r.varName.trim()).filter(Boolean))
    const defaultKnownDims = new Set(['resolution', 'quality', 'size'])
    const missingDims = tierFieldList.value.filter(
      (f) => !extractorNames.has(f) && !defaultKnownDims.has(f)
    )
    if (missingDims.length) {
      warnings.push(`分档维度「${missingDims.join(', ')}」尚未在步骤 2 配置提取规则`)
    }
  }

  if (props.billingMode === 'custom_formula') {
    const rNames = rateRows.value.map((r) => r.key.trim()).filter(Boolean)
    const dupRates = rNames.filter((n, i) => rNames.indexOf(n) !== i)
    if (dupRates.length) {
      warnings.push(`存在重复的单价变量名：${Array.from(new Set(dupRates)).join(', ')}`)
    }
  }
  return warnings
})

const simMetricEntries = computed(() => {
  const m = simResult.value?.extracted_metrics
  if (!m || typeof m !== 'object') return []
  const sources = simResult.value?.extracted_sources || {}
  return Object.entries(m).map(([k, v]) => {
    const src = sources[k] || ''
    const isDefault = src === 'default'
    const isZeroOrEmpty = v === 0 || v === '' || v === null || v === undefined
    return { key: k, value: v, source: src, isDefault, isZeroOrEmpty }
  })
})

function handlePresetKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && showPresetMenu.value) {
    showPresetMenu.value = false
    e.stopPropagation()
  }
}

onMounted(async () => {
  window.addEventListener('keydown', handlePresetKeydown, true)
  try {
    const res = await api.getBillingRulePlugins()
    plugins.value = res.plugins || []
    presets.value = res.presets || []
  } catch {
    // Non-blocking fallback
  }
})

onUnmounted(() => {
  window.removeEventListener('keydown', handlePresetKeydown, true)
})
</script>

<template>
  <div class="space-y-5 text-xs">
    <!-- Clean Top Bar: Grouped Mode Rail (sm+) + Vendor Preset Library Selector (UE-01 + UI-01) -->
    <div class="space-y-2.5 pt-1">
      <div class="flex flex-wrap items-center justify-between gap-2.5">
        <div class="flex items-center gap-2 min-w-0">
          <label class="og-muted font-medium shrink-0">计费规则类型</label>
          <span class="og-muted text-[11px] truncate">{{ modeExampleHint }}</span>
        </div>
        <div class="flex items-center gap-2 shrink-0 relative">
          <!-- Vendor Preset Library Dropdown (UE-01) -->
          <div v-if="presets.length" class="relative">
            <button
              type="button"
              @click="showPresetMenu = !showPresetMenu"
              class="og-badge-accent px-3 py-1.5 rounded-lg font-medium cursor-pointer inline-flex items-center gap-1"
            >
              <span>场景模板库 ({{ presets.length }})</span>
              <span>{{ showPresetMenu ? '▴' : '▾' }}</span>
            </button>
            <div
              v-if="showPresetMenu"
              @click="showPresetMenu = false"
              class="fixed inset-0 z-[35]"
              aria-hidden="true"
            />
            <div
              v-if="showPresetMenu"
              class="og-card og-modal-panel border rounded-xl p-2 left-0 sm:left-auto sm:right-0 w-[min(20rem,calc(100vw-3rem))] max-h-80 overflow-y-auto absolute top-full mt-1.5 z-40 space-y-2"
            >
              <div class="flex items-center justify-between px-2 pt-1">
                <span class="font-semibold text-[11px]">选择厂商 / 模态开箱模板</span>
                <button type="button" @click="showPresetMenu = false" class="og-icon-btn !w-5 !h-5">✕</button>
              </div>
              <div v-for="grp in groupedPresets" :key="grp.category" class="space-y-1">
                <div class="px-2 text-[10px] font-semibold uppercase tracking-wide og-muted">{{ grp.category }}</div>
                <button
                  v-for="p in grp.items"
                  :key="p.id"
                  type="button"
                  @click="applyPresetTemplate(p)"
                  class="w-full text-left px-2.5 py-2 rounded-lg og-row-hover border border-transparent hover:border-[var(--og-border)] cursor-pointer transition space-y-0.5"
                >
                  <div class="flex items-center justify-between gap-1.5">
                    <span class="font-medium">{{ p.name }}</span>
                    <span class="og-surface border px-1.5 py-0 rounded font-mono text-[10px] og-muted shrink-0">{{ p.billing_mode }}</span>
                  </div>
                  <div class="og-muted text-[10px] leading-snug">{{ p.description }}</div>
                </button>
              </div>
            </div>
          </div>
          <button
            type="button"
            @click="applyStandardExample()"
            class="og-btn-ghost border px-3 py-1.5 rounded-lg font-medium shrink-0 cursor-pointer"
            title="按当前计费规则类型一键填入标准参考配置，照着改单价即可"
          >
            填入标准示例
          </button>
        </div>
      </div>

      <!-- Mobile fallback select (< sm) -->
      <select
        :value="billingMode || 'per_image'"
        @change="onModeChange(($event.target as HTMLSelectElement).value)"
        aria-label="选择计费规则类型"
        class="sm:hidden og-input border rounded-lg px-3 py-1.5 font-medium cursor-pointer w-full"
      >
        <option v-for="m in BILLING_MODES" :key="m.value" :value="m.value">
          {{ m.label }}
        </option>
      </select>

      <!-- Desktop grouped pill rail (sm+, UI-01) -->
      <div class="hidden sm:flex flex-wrap items-center gap-2 og-surface border rounded-xl p-2">
        <div
          v-for="grp in BILLING_MODE_GROUPS"
          :key="grp.group"
          class="flex items-center gap-1 pr-2 border-r og-border last:border-r-0 last:pr-0"
        >
          <span class="og-muted text-[10px] font-medium px-1">{{ grp.group }}</span>
          <button
            v-for="item in grp.items"
            :key="item.value"
            type="button"
            @click="onModeChange(item.value)"
            :class="(billingMode || 'per_image') === item.value ? 'og-seg-active' : 'og-card border hover:border-[var(--og-border-strong)] og-muted'"
            class="px-2.5 py-1 rounded-lg text-[11px] font-medium cursor-pointer transition"
          >
            {{ item.short }}
          </button>
        </div>
      </div>

      <div v-if="appliedPresetName" class="og-callout-info rounded-xl px-3 py-2 text-[11px] flex items-center justify-between gap-2">
        <span>已套用场景模板「<strong>{{ appliedPresetName }}</strong>」并同步填充测试样本，点击下方「试算费用」即可验证。</span>
        <button type="button" @click="appliedPresetName = ''" class="og-muted hover:opacity-100 cursor-pointer">✕</button>
      </div>
    </div>

    <!-- MODE GROUP A: Standard Multimodal (per_image / per_10k_chars / per_minute / per_request) -->
    <div v-if="isStandardMode" class="grid grid-cols-1 sm:grid-cols-3 gap-4 pt-1">
      <div>
        <label class="block og-muted mb-1.5 font-medium">
          单位单价 (¥ /
          {{
            billingMode === 'per_image'
              ? '张'
              : billingMode === 'per_10k_chars'
                ? '万字符'
                : billingMode === 'per_minute'
                  ? '分钟'
                  : '次'
          }})
        </label>
        <input
          type="number"
          step="0.001"
          min="0"
          :value="cfg.unit_price ?? 0"
          @input="patchNumberField('unit_price', $event)"
          @blur="patchNumberField('unit_price', $event, true)"
          class="og-input w-full border rounded-lg px-3 py-2 font-mono og-tabular"
        />
      </div>
      <div>
        <label class="block og-muted mb-1.5 font-medium">最低消费 (¥，选填)</label>
        <input
          type="number"
          step="0.001"
          min="0"
          :value="cfg.min_charge_cny ?? 0"
          @input="patchNumberField('min_charge_cny', $event)"
          @blur="patchNumberField('min_charge_cny', $event, true)"
          class="og-input w-full border rounded-lg px-3 py-2 font-mono og-tabular"
        />
      </div>
      <div v-if="billingMode === 'per_minute'">
        <label class="block og-muted mb-1.5 font-medium">计费步长 (秒，0=精确)</label>
        <input
          type="number"
          step="1"
          min="0"
          :value="cfg.round_up_seconds ?? 0"
          @input="patchNumberField('round_up_seconds', $event)"
          @blur="patchNumberField('round_up_seconds', $event, true)"
          class="og-input w-full border rounded-lg px-3 py-2 font-mono og-tabular"
        />
      </div>
    </div>

    <!-- MODE GROUP B: Realtime WS -->
    <div v-if="isRealtimeMode" class="space-y-4 pt-1">
      <!-- Live Copyable WebSocket Connection Endpoint -->
      <div class="og-surface border rounded-xl p-3.5 space-y-2">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="font-semibold">客户端 WebSocket 接入地址</span>
          <button
            type="button"
            @click="copyRealtimeWsUrl"
            class="og-btn-ghost border px-2.5 py-1 rounded-lg text-[11px] cursor-pointer"
          >
            {{ copiedWsUrl ? '✓ 已复制地址' : '复制 WS 地址' }}
          </button>
        </div>
        <div class="og-code border rounded-lg px-3 py-2 font-mono text-xs break-all select-all">
          {{ realtimeWsUrl }}
        </div>
        <div class="og-muted text-[11px] leading-relaxed">
          鉴权支持 3 种方式：请求头 <code class="font-mono">Authorization: Bearer &lt;App Key&gt;</code>、查询参数
          <code class="font-mono">&amp;api_key=&lt;App Key&gt;</code>，或浏览器子协议
          <code class="font-mono">Sec-WebSocket-Protocol: realtime, openai-insecure-api-key.&lt;App Key&gt;</code>（也可在「应用管理 → 接入代码」一键复制完整 Python 示例）。
        </div>
      </div>

      <!-- 3 Labeled Mini-Panels for Realtime WS Rates (UI-02) -->
      <div class="grid grid-cols-1 md:grid-cols-3 gap-3">
        <div class="og-surface border rounded-xl p-3 space-y-2.5">
          <div class="font-semibold text-[11px] flex items-center justify-between">
            <span>文本 Token 单价</span>
            <span class="og-muted font-mono">¥ / 1M</span>
          </div>
          <div class="grid grid-cols-2 gap-2.5">
            <div>
              <label class="block og-muted mb-1 text-[11px]">文本输入</label>
              <input
                type="number"
                step="0.1"
                min="0"
                :value="cfg.price_text_in_per_1m ?? 35"
                @input="patchNumberField('price_text_in_per_1m', $event)"
                @blur="patchNumberField('price_text_in_per_1m', $event, true)"
                class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono og-tabular text-right"
              />
            </div>
            <div>
              <label class="block og-muted mb-1 text-[11px]">文本输出</label>
              <input
                type="number"
                step="0.1"
                min="0"
                :value="cfg.price_text_out_per_1m ?? 140"
                @input="patchNumberField('price_text_out_per_1m', $event)"
                @blur="patchNumberField('price_text_out_per_1m', $event, true)"
                class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono og-tabular text-right"
              />
            </div>
          </div>
        </div>

        <div class="og-surface border rounded-xl p-3 space-y-2.5">
          <div class="font-semibold text-[11px] flex items-center justify-between">
            <span>音频 Token 单价</span>
            <span class="og-muted font-mono">¥ / 1M</span>
          </div>
          <div class="grid grid-cols-2 gap-2.5">
            <div>
              <label class="block og-muted mb-1 text-[11px]">音频输入</label>
              <input
                type="number"
                step="0.1"
                min="0"
                :value="cfg.price_audio_in_per_1m ?? 280"
                @input="patchNumberField('price_audio_in_per_1m', $event)"
                @blur="patchNumberField('price_audio_in_per_1m', $event, true)"
                class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono og-tabular text-right"
              />
            </div>
            <div>
              <label class="block og-muted mb-1 text-[11px]">音频输出</label>
              <input
                type="number"
                step="0.1"
                min="0"
                :value="cfg.price_audio_out_per_1m ?? 560"
                @input="patchNumberField('price_audio_out_per_1m', $event)"
                @blur="patchNumberField('price_audio_out_per_1m', $event, true)"
                class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono og-tabular text-right"
              />
            </div>
          </div>
        </div>

        <div class="og-surface border rounded-xl p-3 space-y-2.5">
          <div class="font-semibold text-[11px] flex items-center justify-between">
            <span>缓存与连接时长</span>
            <span class="og-muted font-mono">附加费</span>
          </div>
          <div class="grid grid-cols-2 gap-2.5">
            <div>
              <label class="block og-muted mb-1 text-[11px]">缓存命中 (¥/1M)</label>
              <input
                type="number"
                step="0.1"
                min="0"
                :value="cfg.price_cache_hit_per_1m ?? 17.5"
                @input="patchNumberField('price_cache_hit_per_1m', $event)"
                @blur="patchNumberField('price_cache_hit_per_1m', $event, true)"
                class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono og-tabular text-right"
              />
            </div>
            <div>
              <label class="block og-muted mb-1 text-[11px]">时长费 (¥/分钟)</label>
              <input
                type="number"
                step="0.01"
                min="0"
                :value="cfg.price_per_minute ?? 0"
                @input="patchNumberField('price_per_minute', $event)"
                @blur="patchNumberField('price_per_minute', $event, true)"
                class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono og-tabular text-right"
              />
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- MODE GROUP C: Tiered Matrix & Custom Formula (Vertical Stepper Rail UI-02 + UE-02) -->
    <div v-if="isFormulaOrMatrixMode" class="space-y-5 pt-1">
      <!-- Step 1: Tiered Matrix Prices -->
      <div v-if="billingMode === 'tiered_matrix'" class="og-step-item space-y-3">
        <span class="og-step-dot font-mono">1</span>
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2 flex-wrap">
            <span class="font-semibold text-sm">单价配置（分档单价表）</span>
            <span class="og-muted text-[11px]">
              档位键格式 <code class="og-badge-info px-1.5 py-0 rounded font-mono">{{ tierKeyFormatPreview }}</code>
              · 兜底 <code class="font-mono">{{ defaultTierName || 'default' }}</code>
            </span>
          </div>
          <div class="flex items-center gap-2">
            <button
              type="button"
              @click="showMatrixMetaPanel = !showMatrixMetaPanel"
              class="og-btn-ghost border px-2.5 py-1 rounded-lg text-[11px] cursor-pointer"
            >
              {{ showMatrixMetaPanel ? '收起维度与列' : '调整维度 / 加列' }}
            </button>
            <button type="button" @click="addTierRow" class="og-badge-accent px-2.5 py-1 rounded-lg font-medium cursor-pointer">
              + 新增档位
            </button>
          </div>
        </div>

        <!-- Optional Matrix Meta Settings (now exposes tier_separator UE-02!) -->
        <div v-if="showMatrixMetaPanel" class="og-surface border rounded-xl p-3.5 grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
          <div>
            <label class="block og-muted mb-1">分档维度字段（逗号分隔）</label>
            <input
              v-model="tierFieldsText"
              @input="syncFormToConfig"
              placeholder="resolution, quality"
              class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono"
            />
          </div>
          <div>
            <label class="block og-muted mb-1">多维拼接分隔符</label>
            <input
              v-model="tierSeparator"
              @input="syncFormToConfig"
              placeholder=":"
              class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono"
            />
          </div>
          <div>
            <label class="block og-muted mb-1">默认兜底档位</label>
            <input
              v-model="defaultTierName"
              @input="syncFormToConfig"
              placeholder="720p"
              class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono"
            />
          </div>
          <div>
            <label class="block og-muted mb-1">新增单价列</label>
            <div class="flex gap-1.5">
              <input
                v-model="newTierColName"
                @keydown.enter.prevent="addTierColumn"
                placeholder="如 price_per_sec"
                class="og-input flex-1 min-w-0 border rounded-lg px-2.5 py-1.5 font-mono"
              />
              <button type="button" @click="addTierColumn" class="og-btn-ghost border px-2.5 py-1.5 rounded-lg shrink-0 cursor-pointer">
                添加
              </button>
            </div>
          </div>
        </div>

        <!-- Clean Hairline Table with sticky left column, default tier highlight & row actions (R3-UI-05 + R3-UE-06) -->
        <div class="overflow-x-auto border og-border rounded-xl">
          <table class="w-full text-left">
            <thead class="og-surface og-muted border-b og-border">
              <tr>
                <th class="px-3.5 py-2.5 font-medium sticky left-0 z-[3] og-surface border-r og-border shadow-[2px_0_6px_-2px_rgba(15,23,42,0.08)]">档位名称</th>
                <th v-for="col in tierColumns" :key="col" class="px-3.5 py-2.5 font-medium text-right">
                  <div class="inline-flex items-center justify-end gap-1">
                    <span>{{ RATE_LABEL_MAP[col] || col }}</span>
                    <button
                      v-if="showMatrixMetaPanel && tierColumns.length > 1"
                      type="button"
                      title="删除此列"
                      @click="removeTierColumn(col)"
                      class="og-muted hover:text-[var(--og-danger-text)] cursor-pointer"
                    >
                      ×
                    </button>
                  </div>
                </th>
                <th class="px-3 py-2.5 font-medium text-right whitespace-nowrap">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y og-border">
              <tr v-if="!tierRows.length">
                <td :colspan="tierColumns.length + 2" class="px-4 py-6 text-center og-muted">
                  暂无档位，点击右上角「+ 新增档位」
                </td>
              </tr>
              <tr
                v-for="(tr, rIdx) in tierRows"
                :key="'tr-' + rIdx"
                :class="isDefaultTierRow(tr) ? 'og-tier-default-row' : 'group og-row-hover'"
              >
                <td
                  class="px-3 py-2.5 sticky left-0 z-[2] border-r og-border transition-colors shadow-[2px_0_6px_-2px_rgba(15,23,42,0.08)]"
                  :class="isDefaultTierRow(tr) ? 'og-tier-default-row' : 'bg-[var(--og-card)] group-hover:bg-[var(--og-surface)]'"
                >
                  <div class="flex items-center gap-1.5">
                    <input
                      v-model="tr.name"
                      @input="syncFormToConfig"
                      placeholder="如 1080p"
                      class="og-input w-36 border rounded-lg px-2.5 py-1.5 font-mono font-medium"
                    />
                    <span
                      v-if="isDefaultTierRow(tr)"
                      class="og-seg-active px-1.5 py-0.5 rounded text-[10px] font-medium shrink-0"
                    >
                      兜底
                    </span>
                  </div>
                </td>
                <td v-for="col in tierColumns" :key="col" class="px-3 py-2.5 text-right">
                  <div class="inline-flex items-center og-input border rounded-lg px-2 py-1 w-28 focus-within:border-[var(--og-accent)]">
                    <span class="og-muted font-mono text-[11px] mr-1">¥</span>
                    <input
                      v-model.number="tr.rates[col]"
                      type="number"
                      step="0.01"
                      min="0"
                      @input="syncFormToConfig"
                      class="w-full bg-transparent font-mono og-tabular text-right focus:outline-none"
                    />
                  </div>
                </td>
                <td class="px-2.5 py-2.5 text-right whitespace-nowrap">
                  <div class="inline-flex items-center justify-end gap-1">
                    <button
                      v-if="!isDefaultTierRow(tr) && tr.name.trim()"
                      type="button"
                      @click="setDefaultTierRow(tr.name)"
                      class="og-action-link text-[11px]"
                      style="color: var(--og-accent-text)"
                      title="将该档位设为默认兜底档位"
                    >
                      设为兜底
                    </button>
                    <button
                      type="button"
                      @click="duplicateTierRow(rIdx)"
                      class="og-action-link text-[11px] og-muted"
                      title="复制当前档位及其单价"
                    >
                      复制
                    </button>
                    <button
                      type="button"
                      aria-label="删除此档位"
                      title="删除此档位"
                      @click="removeTierRow(rIdx)"
                      class="og-icon-btn hover:!text-[var(--og-danger-text)]"
                    >
                      <svg class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14H6L5 6"/></svg>
                    </button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- Step 1: Rates List (custom_formula) -->
      <div v-if="billingMode === 'custom_formula'" class="og-step-item space-y-3">
        <span class="og-step-dot font-mono">1</span>
        <div class="flex items-center justify-between gap-2">
          <span class="font-semibold text-sm">单价配置项</span>
          <button type="button" @click="addRateRow" class="og-badge-accent px-2.5 py-1 rounded-lg font-medium cursor-pointer">
            + 添加单价项
          </button>
        </div>

        <div v-if="!rateRows.length" class="og-surface border rounded-xl px-4 py-5 text-center og-muted">
          暂无单价项，点击右上角「+ 添加单价项」
        </div>
        <div v-else class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
          <div
            v-for="(r, idx) in rateRows"
            :key="'rate-' + idx"
            class="og-input border rounded-xl flex items-center overflow-hidden focus-within:border-[var(--og-accent)] transition"
          >
            <input
              v-model="r.key"
              @input="syncFormToConfig"
              placeholder="变量名"
              :title="RATE_LABEL_MAP[r.key] || r.key"
              class="flex-1 min-w-0 bg-transparent px-3 py-2 font-mono text-xs focus:outline-none"
            />
            <span class="self-stretch border-l og-border" />
            <div class="flex items-center gap-1 px-2.5 py-1.5 og-surface shrink-0">
              <span class="og-muted font-mono">¥</span>
              <input
                v-model.number="r.value"
                type="number"
                step="0.01"
                min="0"
                @input="syncFormToConfig"
                class="w-16 bg-transparent font-mono og-tabular text-xs text-right focus:outline-none"
              />
            </div>
            <button
              type="button"
              aria-label="删除单价项"
              title="删除"
              @click="removeRateRow(idx)"
              class="px-2 py-2 og-muted hover:text-[var(--og-danger-text)] cursor-pointer transition shrink-0"
            >
              ×
            </button>
          </div>
        </div>
      </div>

      <!-- Step 2: Field Extractors with Inline Fallback Path Editor (UE-02 + UI-02) -->
      <div class="og-step-item space-y-2.5">
        <span class="og-step-dot font-mono">2</span>
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2 flex-wrap">
            <span class="font-semibold text-sm">计费字段提取</span>
            <span class="og-muted text-[11px]">
              {{ extractorRows.length ? `已映射 ${extractorRows.length} 个字段` : '使用默认提取规则' }}
            </span>
          </div>
          <div class="flex items-center gap-2">
            <select
              v-if="showExtractorsPanel"
              :value="quickAddFieldKind"
              @change="onQuickAddFieldSelect(($event.target as HTMLSelectElement).value)"
              aria-label="快捷添加字段"
              class="og-input border rounded-lg px-2.5 py-1 text-[11px] cursor-pointer"
            >
              <option value="">+ 添加字段...</option>
              <option value="resolution">视频/图像分辨率 (resolution)</option>
              <option value="duration">时长秒数 (duration_sec)</option>
              <option value="tokens">总 Token 数 (total_tokens)</option>
              <option value="images">出图张数 (image_count)</option>
              <option value="chars">输入字符数 (char_count)</option>
              <option value="custom">自定义字段</option>
            </select>
            <button
              type="button"
              @click="showExtractorsPanel = !showExtractorsPanel"
              class="og-btn-ghost border px-2.5 py-1 rounded-lg text-[11px] cursor-pointer"
            >
              {{ showExtractorsPanel ? '收起规则 ▴' : '展开编辑 ▾' }}
            </button>
          </div>
        </div>

        <div v-if="!showExtractorsPanel" class="flex flex-wrap items-center gap-2">
          <button
            v-for="(row, idx) in extractorRows"
            :key="'sum-' + idx"
            type="button"
            @click="showExtractorsPanel = true"
            class="og-surface hover:opacity-90 border rounded-lg px-2.5 py-1.5 font-mono text-[11px] inline-flex items-center gap-1.5 cursor-pointer transition"
          >
            <span class="font-medium">{{ row.varName }}</span>
            <span :class="extractorSourceBadgeClass(row.source)" class="px-1.5 py-0 rounded text-[10px]">
              {{ row.source }}
            </span>
            <span class="og-muted">.{{ row.path }}<template v-if="row.pipe">|{{ row.pipe }}</template></span>
            <span v-if="row.fallbacks.length" class="og-badge-info px-1 py-0 rounded text-[10px]">+{{ row.fallbacks.length }} 回退</span>
          </button>
          <span v-if="!extractorRows.length" class="og-muted text-[11px]">
            默认自动识别时长、分辨率、出图张数与 Token，如需自定义点击右侧「展开编辑」
          </span>
        </div>

        <div v-else class="overflow-x-auto border og-border rounded-xl">
          <table class="w-full text-left">
            <thead class="og-surface og-muted border-b og-border">
              <tr>
                <th class="px-3 py-2 font-medium">变量名</th>
                <th class="px-2.5 py-2 font-medium">主来源</th>
                <th class="px-2.5 py-2 font-medium">字段路径</th>
                <th class="px-2.5 py-2 font-medium">转换</th>
                <th class="px-2.5 py-2 font-medium">默认值</th>
                <th class="px-2.5 py-2 font-medium">回退路径</th>
                <th class="px-2 py-2 w-9" />
              </tr>
            </thead>
            <tbody class="divide-y og-border">
              <tr v-if="!extractorRows.length">
                <td colspan="7" class="px-4 py-5 text-center og-muted">
                  暂无自定义提取字段，可通过右上角「+ 添加字段」新增。
                </td>
              </tr>
              <template v-for="(row, idx) in extractorRows" :key="'ext-' + idx">
                <tr class="og-row-hover">
                  <td class="px-3 py-2">
                    <input
                      v-model="row.varName"
                      @input="syncFormToConfig"
                      placeholder="变量名"
                      class="og-input w-28 border rounded-lg px-2 py-1 font-mono text-[11px]"
                    />
                  </td>
                  <td class="px-2.5 py-2">
                    <select
                      v-model="row.source"
                      @change="syncFormToConfig"
                      class="og-input w-32 border rounded-lg px-2 py-1 text-[11px] cursor-pointer"
                    >
                      <option v-for="s in SOURCE_OPTIONS" :key="s.value" :value="s.value">{{ s.label }}</option>
                    </select>
                  </td>
                  <td class="px-2.5 py-2">
                    <input
                      v-model="row.path"
                      @input="syncFormToConfig"
                      placeholder="如 usage.total_tokens"
                      class="og-input w-40 border rounded-lg px-2 py-1 font-mono text-[11px]"
                    />
                  </td>
                  <td class="px-2.5 py-2">
                    <select
                      v-model="row.pipe"
                      @change="syncFormToConfig"
                      class="og-input w-24 border rounded-lg px-2 py-1 text-[11px] cursor-pointer"
                    >
                      <option v-for="p in PIPE_OPTIONS" :key="p.value" :value="p.value">{{ p.label }}</option>
                      <option v-if="row.pipe && !PIPE_OPTIONS.some((p) => p.value === row.pipe)" :value="row.pipe">
                        {{ row.pipe }}
                      </option>
                    </select>
                  </td>
                  <td class="px-2.5 py-2">
                    <input
                      v-model="row.defaultVal"
                      @input="syncFormToConfig"
                      placeholder="0"
                      class="og-input w-16 border rounded-lg px-2 py-1 font-mono text-[11px]"
                    />
                  </td>
                  <td class="px-2.5 py-2">
                    <button
                      type="button"
                      @click="toggleFallbackRow(idx)"
                      :class="row.fallbacks.length ? 'og-badge-info' : 'og-btn-ghost border'"
                      class="px-2 py-0.5 rounded-md font-mono text-[10px] cursor-pointer whitespace-nowrap"
                    >
                      回退 ({{ row.fallbacks.length }}) {{ expandedFallbackRows[idx] ? '▴' : '▾' }}
                    </button>
                  </td>
                  <td class="px-2 py-2 text-right">
                    <button
                      type="button"
                      aria-label="删除此字段"
                      title="删除"
                      @click="removeExtractorRow(idx)"
                      class="og-icon-btn hover:!text-[var(--og-danger-text)]"
                    >
                      <svg class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14H6L5 6"/></svg>
                    </button>
                  </td>
                </tr>
                <!-- Inline Fallback Chain Sub-Row (UE-02) -->
                <tr v-if="expandedFallbackRows[idx]" class="og-surface">
                  <td colspan="7" class="px-3.5 py-2.5 space-y-2">
                    <div class="flex items-center justify-between gap-2">
                      <span class="og-muted text-[11px]">
                        备选回退路径（主路径为空时依次尝试，格式如 <code class="font-mono">request.resolution|lower</code> 或 <code class="font-mono">ctx.duration_sec|float</code>）
                      </span>
                      <button
                        type="button"
                        @click="addExtractorFallback(idx)"
                        class="og-badge-accent px-2 py-0.5 rounded text-[10px] cursor-pointer shrink-0"
                      >
                        + 添加回退路径
                      </button>
                    </div>
                    <div v-if="!row.fallbacks.length" class="og-muted text-[11px]">暂无备选路径，主路径未命中时将直接使用默认值。</div>
                    <div v-else class="space-y-1.5">
                      <div v-for="(_fb, fbIdx) in row.fallbacks" :key="'fb-' + fbIdx" class="flex items-center gap-2">
                        <span class="font-mono text-[10px] og-muted w-6 text-right">#{{ fbIdx + 2 }}</span>
                        <input
                          v-model="row.fallbacks[fbIdx]"
                          @input="syncFormToConfig"
                          placeholder="request.duration|float"
                          class="og-input flex-1 border rounded-lg px-2.5 py-1 font-mono text-[11px]"
                        />
                        <button
                          type="button"
                          aria-label="删除备选路径"
                          @click="removeExtractorFallback(idx, fbIdx)"
                          class="og-icon-btn !w-6 !h-6 hover:!text-[var(--og-danger-text)]"
                        >
                          ×
                        </button>
                      </div>
                    </div>
                  </td>
                </tr>
              </template>
            </tbody>
          </table>
        </div>
      </div>

      <!-- Step 3: Billing Formula with Semantic Variable Chips, Affix & Static Self-Check (UI-01 + UE-02) -->
      <div class="og-step-item space-y-2.5">
        <span class="og-step-dot font-mono">3</span>
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <label class="font-semibold text-sm">计费公式（CNY）</label>
            <span class="og-muted text-[10px] inline-flex items-center gap-1.5">
              <span class="og-badge-info px-1 py-0 rounded">量</span>提取指标
              <span class="og-badge-accent px-1 py-0 rounded">价</span>单价变量
            </span>
          </div>
          <div v-if="availableFormulaVars.length" class="flex flex-wrap items-center gap-1.5">
            <button
              v-for="v in availableFormulaVars"
              :key="v.name"
              type="button"
              @click="insertFormulaToken(v.name)"
              :class="v.kind === 'metric' ? 'og-badge-info' : 'og-badge-accent'"
              class="px-2 py-0.5 rounded-md font-mono text-[11px] cursor-pointer transition inline-flex items-center gap-1"
              :title="`${v.label} (${v.name})`"
            >
              <span class="text-[9px] opacity-80">{{ v.kind === 'metric' ? '量' : '价' }}</span>
              <span>{{ v.name }}</span>
            </button>
          </div>
        </div>
        <div class="og-code-frame focus-within:border-[var(--og-accent)] transition">
          <div class="og-code-frame-bar flex-wrap">
            <div class="flex flex-wrap items-center gap-1.5">
              <span class="font-mono font-semibold text-[11px]" style="color: var(--og-accent-text)">CNY =</span>
              <span class="og-muted text-[10px] ml-1">运算符：</span>
              <button
                v-for="op in FORMULA_OPERATORS"
                :key="op.label"
                type="button"
                @click="insertFormulaToken(op.snippet)"
                :title="op.title"
                class="og-btn-ghost border px-1.5 py-0.5 rounded font-mono text-[10px] cursor-pointer"
              >
                {{ op.label }}
              </button>
            </div>
            <div class="flex flex-wrap items-center gap-1">
              <span class="og-muted text-[10px]">安全函数：</span>
              <button
                v-for="fn in FORMULA_FUNC_CHIPS"
                :key="fn.label"
                type="button"
                @click="insertFormulaToken(fn.snippet)"
                :title="fn.title"
                class="og-card border hover:border-[var(--og-accent-border)] px-1.5 py-0.5 rounded font-mono text-[10px] og-muted hover:text-[var(--og-text)] cursor-pointer transition"
              >
                {{ fn.label }}
              </button>
            </div>
          </div>
          <textarea
            ref="formulaInputRef"
            rows="2"
            spellcheck="false"
            :value="String(cfg.formula ?? '')"
            @input="patchConfig({ formula: ($event.target as HTMLTextAreaElement).value })"
            placeholder="例如：base_fee + duration_sec * price_per_sec + (total_tokens / 1000000) * price_per_1m_tokens"
            class="w-full bg-transparent px-3 py-2.5 font-mono text-xs leading-relaxed focus:outline-none resize-y"
          />
        </div>

        <!-- Real-time Static Rule Self-Check Strip (UE-02) -->
        <div v-if="ruleValidationWarnings.length" class="og-badge-warn rounded-xl px-3 py-2 space-y-1 text-[11px]">
          <div class="font-semibold">规则静态自检提醒（{{ ruleValidationWarnings.length }}）</div>
          <ul class="list-disc pl-4 space-y-0.5">
            <li v-for="(w, i) in ruleValidationWarnings" :key="i">{{ w }}</li>
          </ul>
        </div>
      </div>
    </div>

    <!-- MODE GROUP D: External Python Billing Plugin -->
    <div v-if="isPluginMode" class="space-y-3 pt-1">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex flex-wrap items-center gap-2.5">
          <label class="font-medium og-muted">绑定计费插件</label>
          <select
            :value="String(cfg.plugin || '')"
            @change="onPluginSelect(($event.target as HTMLSelectElement).value)"
            class="og-input border rounded-lg px-3 py-1.5 font-mono cursor-pointer"
          >
            <option value="" disabled>请选择插件</option>
            <option v-for="pl in plugins" :key="pl.name" :value="pl.name">
              {{ pl.title }} ({{ pl.name }}{{ pl.external ? ' · 外部' : '' }})
            </option>
          </select>
        </div>
        <button type="button" @click="addPluginParamRow" class="og-badge-accent px-2.5 py-1 rounded-lg cursor-pointer">
          + 添加参数
        </button>
      </div>

      <div v-if="pluginParamRows.length" class="grid grid-cols-1 sm:grid-cols-2 gap-3">
        <div
          v-for="(p, idx) in pluginParamRows"
          :key="'pp-' + idx"
          class="og-surface border rounded-xl px-3 py-2 flex items-center gap-2"
        >
          <input
            v-model="p.key"
            @input="syncFormToConfig"
            placeholder="参数名"
            class="og-input flex-1 min-w-0 border rounded-lg px-2 py-1 font-mono"
          />
          <input
            v-model="p.value"
            @input="syncFormToConfig"
            placeholder="参数值"
            class="og-input flex-1 min-w-0 border rounded-lg px-2 py-1 font-mono"
          />
          <button type="button" aria-label="删除参数" @click="removePluginParamRow(idx)" class="og-icon-btn shrink-0 hover:!text-[var(--og-danger-text)]">×</button>
        </div>
      </div>
    </div>

    <!-- Calm Footer Area: Step 4 Online Simulation Sandbox + Collapsible JSON Preview (R3-UI-06 + R3-UE-06) -->
    <div class="pt-4 border-t og-border space-y-4">
      <!-- Simulator Sandbox -->
      <div :class="isFormulaOrMatrixMode ? 'og-step-item' : ''" class="space-y-3">
        <span v-if="isFormulaOrMatrixMode" class="og-step-dot font-mono">4</span>
        <div class="og-surface-subtle border og-border rounded-xl p-3.5 space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2.5 flex-wrap">
              <span class="font-semibold text-sm">在线试算沙盒</span>
              <div class="flex p-0.5 rounded-lg og-card border text-[11px]">
                <button
                  type="button"
                  @click="switchSimInputMode('form')"
                  :class="simInputMode === 'form' ? 'og-seg-active' : 'og-muted'"
                  class="px-2 py-0.5 rounded cursor-pointer transition"
                >
                  表单填值
                </button>
                <button
                  type="button"
                  @click="switchSimInputMode('json')"
                  :class="simInputMode === 'json' ? 'og-seg-active' : 'og-muted'"
                  class="px-2 py-0.5 rounded cursor-pointer transition"
                >
                  原始 JSON
                </button>
              </div>
            </div>
            <div class="flex flex-wrap items-center gap-2">
              <label v-if="offPeakEnabled" class="inline-flex items-center gap-1.5 og-muted cursor-pointer mr-1">
                <input v-model="simOffPeak" type="checkbox" />
                <span>模拟低谷</span>
              </label>
              <button
                v-if="billingMode === 'tiered_matrix' && tierRows.length >= 2"
                type="button"
                :disabled="tierCompareLoading || simLoading"
                @click="runAllTiersComparison"
                class="og-badge-accent px-3 py-1.5 rounded-lg font-medium cursor-pointer disabled:opacity-50"
              >
                {{ tierCompareLoading ? '全档位试算中...' : '全档位对比' }}
              </button>
              <button
                type="button"
                :disabled="simLoading"
                @click="runSimulation"
                class="og-btn-primary px-3.5 py-1.5 rounded-lg font-medium cursor-pointer disabled:opacity-50"
              >
                {{ simLoading ? '试算中...' : '▶ 试算费用' }}
              </button>
            </div>
          </div>

          <div v-if="simInputMode === 'form'" class="grid grid-cols-2 sm:grid-cols-4 gap-3">
            <div v-for="f in simFormFields" :key="f.key">
              <label class="block og-muted mb-1 text-[11px]">{{ f.label }}</label>
              <input
                v-if="f.type === 'number'"
                v-model.number="simFormValues[f.key]"
                type="number"
                step="any"
                class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono og-tabular"
              />
              <input
                v-else
                v-model="simFormValues[f.key]"
                type="text"
                class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono"
              />
            </div>
          </div>
          <textarea
            v-else
            v-model="simSampleText"
            rows="4"
            spellcheck="false"
            class="og-input w-full border rounded-xl p-3 font-mono text-[11px]"
          />

          <div v-if="simError" class="og-badge-danger px-3 py-2 rounded-lg">{{ simError }}</div>
          <div v-if="tierCompareError" class="og-badge-danger px-3 py-2 rounded-lg">{{ tierCompareError }}</div>

          <!-- All-Tiers Comparison Table (R3-UE-06) -->
          <div v-if="tierCompareRows.length" class="og-card border rounded-xl overflow-hidden">
            <div class="px-3.5 py-2 og-surface border-b og-border flex items-center justify-between gap-2 text-[11px]">
              <span class="font-semibold">全档位费用对比（点击任意行查看该档位试算明细）</span>
              <button type="button" @click="tierCompareRows = []" class="og-muted hover:text-[var(--og-text)] cursor-pointer">收起</button>
            </div>
            <div class="overflow-x-auto">
              <table class="w-full text-left og-tabular text-[11px]">
                <thead class="og-surface-subtle og-muted border-b og-border">
                  <tr>
                    <th class="px-3 py-2 font-medium">档位</th>
                    <th class="px-3 py-2 font-medium">命中档位</th>
                    <th class="px-3 py-2 font-medium text-right">原价 (CNY)</th>
                    <th class="px-3 py-2 font-medium text-right">折后实付 (CNY)</th>
                  </tr>
                </thead>
                <tbody class="divide-y og-border">
                  <tr
                    v-for="row in tierCompareRows"
                    :key="row.tierName"
                    @click="selectComparedTier(row)"
                    :class="
                      activeCompareTier === row.tierName
                        ? 'og-tier-default-row cursor-pointer'
                        : row.raw
                          ? 'og-row-hover cursor-pointer'
                          : ''
                    "
                  >
                    <td class="px-3 py-2 font-mono font-medium">
                      <div class="inline-flex items-center gap-1.5">
                        <span>{{ row.tierName }}</span>
                        <span v-if="row.isDefault" class="og-seg-active px-1 py-0 rounded text-[9px]">兜底</span>
                      </div>
                    </td>
                    <td class="px-3 py-2 font-mono">
                      <span v-if="row.error" style="color: var(--og-danger-text)">{{ row.error }}</span>
                      <span v-else class="og-badge-accent px-1.5 py-0 rounded text-[10px]">{{ row.matchedTier }}</span>
                    </td>
                    <td class="px-3 py-2 text-right font-mono og-muted">
                      {{ row.error ? '—' : `¥${row.baseCostCny.toFixed(6)}` }}
                    </td>
                    <td class="px-3 py-2 text-right font-mono">
                      <template v-if="row.error">—</template>
                      <template v-else>
                        <span class="font-bold" style="color: var(--og-accent-text)">¥{{ splitCostSixDecimals(row.costCny).main }}</span><span class="text-[10px] og-muted opacity-75">{{ splitCostSixDecimals(row.costCny).tail }}</span>
                      </template>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>

          <!-- 2-Zone Receipt Card + Diagnostic Breakdown (R3-UI-06) -->
          <div
            v-if="simResult"
            class="og-card border rounded-xl overflow-hidden"
            style="border-left: 3px solid var(--og-accent)"
          >
            <div class="px-4 py-3 flex flex-wrap items-center justify-between gap-3">
              <div class="flex items-baseline gap-3 flex-wrap">
                <div>
                  <div class="og-muted text-[10px]">试算实付金额</div>
                  <div class="text-lg font-mono og-tabular" style="color: var(--og-accent-text)">
                    <span class="font-bold">¥{{ splitCostSixDecimals(simResult.cost_cny).main }}</span><span class="text-xs font-normal og-muted opacity-75">{{ splitCostSixDecimals(simResult.cost_cny).tail }}</span>
                  </div>
                </div>
                <div class="og-muted font-mono text-[11px] og-tabular flex items-center gap-1.5 flex-wrap">
                  <span>原价 ¥{{ simResult.base_cost_cny.toFixed(6) }}</span>
                  <span>×</span>
                  <span>折率 {{ simResult.applied_discount }}</span>
                  <span v-if="simResult.in_off_peak" class="og-badge-success px-1.5 py-0 rounded text-[10px]">低谷</span>
                </div>
              </div>
              <div class="flex flex-wrap items-center gap-1.5 font-mono text-[11px]">
                <span v-if="simResult.matched_tier" class="og-badge-accent px-2 py-0.5 rounded-md font-semibold">
                  命中档位：{{ simResult.matched_tier }}
                </span>
                <span v-if="simResult.plugin_name" class="og-surface border px-2 py-0.5 rounded-md og-muted">
                  插件：{{ simResult.plugin_name }}
                </span>
              </div>
            </div>
            <!-- Diagnostic Breakdown: Extracted Metrics + Source Trace + Formula Used -->
            <div class="px-4 py-2.5 border-t og-border og-surface space-y-2 text-[11px]">
              <div class="og-muted">{{ simResult.summary }}</div>
              <div v-if="simMetricEntries.length" class="flex flex-wrap items-center gap-1.5">
                <span class="og-muted text-[10px] mr-0.5">提取变量：</span>
                <span
                  v-for="m in simMetricEntries"
                  :key="m.key"
                  :class="m.isDefault ? 'og-badge-warn' : 'og-card border'"
                  class="px-2 py-0.5 rounded-md font-mono text-[10px] og-tabular inline-flex items-center gap-1"
                  :title="m.source ? `来源：${m.source}` : ''"
                >
                  <span class="opacity-75">{{ m.key }}=</span>
                  <strong>{{ m.value }}</strong>
                  <span v-if="m.source" class="opacity-70 text-[9px]">
                    ({{ m.source === 'default' ? '默认值' : m.source }})
                  </span>
                </span>
              </div>
              <div v-if="simResult.formula_used" class="font-mono text-[10px] og-muted break-all">
                执行公式：<span class="og-code border px-1.5 py-0.5 rounded">{{ simResult.formula_used }}</span>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- Quiet Collapsible JSON Preview Strip -->
      <div class="border og-border rounded-xl overflow-hidden">
        <div class="px-4 py-2 og-surface flex flex-wrap items-center justify-between gap-2">
          <button
            type="button"
            @click="showJsonPanel = !showJsonPanel"
            class="og-muted hover:text-[var(--og-text)] flex items-center gap-1.5 cursor-pointer transition"
          >
            <span>{{ showJsonPanel ? '▾' : '▸' }}</span>
            <span>查看生成的规则 JSON</span>
          </button>
          <div class="flex items-center gap-2">
            <span v-if="jsonError" class="text-[11px]" style="color: var(--og-danger-text)">{{ jsonError }}</span>
            <button
              v-if="showJsonPanel"
              type="button"
              @click="jsonEditMode = !jsonEditMode"
              class="og-action-link text-[11px] og-muted"
            >
              {{ jsonEditMode ? '返回预览' : '手动编辑' }}
            </button>
            <button type="button" @click="copyConfigJson" class="og-action-link text-[11px] og-muted">
              {{ copiedCfg ? '✓ 已复制' : '复制 JSON' }}
            </button>
          </div>
        </div>
        <div v-if="showJsonPanel" class="p-3 border-t og-border">
          <textarea
            v-if="jsonEditMode"
            :value="configJsonText"
            @input="onConfigJsonInput(($event.target as HTMLTextAreaElement).value)"
            rows="8"
            spellcheck="false"
            :class="jsonError ? 'og-input-error' : ''"
            class="og-input w-full border rounded-lg p-2.5 font-mono text-[11px] leading-relaxed"
          />
          <pre v-else class="og-code border rounded-lg p-3 font-mono text-[11px] overflow-x-auto leading-relaxed max-h-60">{{ configJsonText }}</pre>
        </div>
      </div>
    </div>
  </div>
</template>
