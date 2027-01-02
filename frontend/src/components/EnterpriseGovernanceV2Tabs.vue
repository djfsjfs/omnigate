<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import {
  api,
  authFetch,
  parseErrorResponse,
  triggerBlobDownload,
  type AdaptiveNodeMetric,
  type BatchJobItem,
  type BatchJobResultItem,
  type ConfigSnapshotDiffChange,
  type ConfigSnapshotItem,
  type CostTagBucket,
  type CostUserBucket,
  type EndUserQuotaItem,
  type ModelSummaryItem,
  type ProviderInvoiceItem,
  type ProviderItem,
  type ReconciliationPreview,
  type ReplayCaptureConfig,
  type ShadowCompareItem,
  type ShadowConfigItem,
  type ShadowPairSummary,
  type VirtualKeyItem,
} from '../api/client'

export type V2Tab = 'adaptive_shadow' | 'users_invoice' | 'batches' | 'snapshots'

const props = defineProps<{
  tab: V2Tab
  apps: VirtualKeyItem[]
  models: ModelSummaryItem[]
  providers: ProviderItem[]
  canManagePlugins: boolean
  canManageApps: boolean
  canManageBatches?: boolean
  canPreviewInvoices?: boolean
  canDiffSnapshots?: boolean
  canRollbackSnapshots?: boolean
  formatTime: (iso: string | null) => string
  hideGuides?: boolean
  confirmAction?: (opts: {
    title: string
    message: string
    detail?: string
    confirmText?: string
    tone?: 'danger' | 'warn' | 'primary'
  }) => Promise<boolean>
}>()

const allowBatches = computed(() => props.canManageBatches ?? props.canManageApps)
const allowInvoicePreview = computed(() => props.canPreviewInvoices ?? props.canManageApps)
const allowDiffSnapshots = computed(() => props.canDiffSnapshots ?? true)
const allowRollbackSnapshots = computed(() => props.canRollbackSnapshots ?? props.canManagePlugins)

const emit = defineEmits<{
  (e: 'toast', msg: string, tone?: 'success' | 'error' | 'warn' | 'info'): void
  (e: 'refresh-all'): void
  (e: 'dirty-change', dirty: boolean): void
}>()

const loadingTab = ref(false)
const BATCH_STATUS_LABELS: Record<string, string> = {
  queued: '排队中',
  running: '运行中',
  paused_peak: '高峰暂停',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
}

async function askV2Confirm(opts: {
  title: string
  message: string
  detail?: string
  confirmText?: string
  tone?: 'danger' | 'warn' | 'primary'
}): Promise<boolean> {
  if (props.confirmAction) return await props.confirmAction(opts)
  emit('toast', `操作已取消：${opts.title}（未挂载应用内确认框）`, 'warn')
  return false
}

function batchProgressPct(b: BatchJobItem): number {
  if (!b.total_items || b.total_items <= 0) return 0
  return Math.min(100, Math.round(((b.completed_items + b.failed_items) / b.total_items) * 100))
}

function batchSuccessPct(b: BatchJobItem): number {
  if (!b.total_items || b.total_items <= 0) return 0
  return Math.min(100, (b.completed_items / b.total_items) * 100)
}

function batchFailedPct(b: BatchJobItem): number {
  if (!b.total_items || b.total_items <= 0) return 0
  const okPct = batchSuccessPct(b)
  return Math.min(Math.max(0, 100 - okPct), (b.failed_items / b.total_items) * 100)
}

function quotaPct(used: number, limit: number): number {
  if (!limit || limit <= 0) return 0
  return Math.min(100, Math.round((used / limit) * 100))
}

function quotaBarClass(used: number, limit: number): string {
  const pct = quotaPct(used, limit)
  if (pct >= 90) return 'bg-rose-500'
  if (pct >= 70) return 'bg-amber-500'
  return 'bg-indigo-500'
}

function healthScoreBadgeClass(score: number): string {
  if (score >= 0.8) return 'og-badge-success'
  if (score >= 0.5) return 'og-badge-warn'
  return 'og-badge-danger'
}

function healthBarColor(score: number): string {
  if (score >= 0.8) return 'var(--og-success-text)'
  if (score >= 0.5) return 'var(--og-warn-text)'
  return 'var(--og-danger-text)'
}

// #1 Adaptive Routing & #2 Shadow Traffic
const adaptiveNodes = ref<AdaptiveNodeMetric[]>([])
const adaptiveTotalHealthScore = computed(() =>
  adaptiveNodes.value.reduce((sum, n) => sum + Math.max(0, Number(n.health_score) || 0), 0)
)
function adaptiveRelativeWeightPct(score: number): number {
  const total = adaptiveTotalHealthScore.value
  if (total <= 0) return adaptiveNodes.value.length ? Math.round(100 / adaptiveNodes.value.length) : 0
  return Math.round((Math.max(0, Number(score) || 0) / total) * 100)
}
const shadowItems = ref<ShadowCompareItem[]>([])
const shadowByPair = ref<ShadowPairSummary[]>([])
const shadowCfg = ref<ShadowConfigItem>({
  enabled: false,
  source_model: 'chat-smart',
  target_model: 'chat-fast',
  sample_rate: 0.1,
})
const shadowCfgLoaded = ref(false)
const shadowCfgSaved = ref('')
const replayCfgSaved = ref('')
const SHADOW_RATE_CHIPS = [
  { label: '5%', value: 0.05 },
  { label: '10%', value: 0.1 },
  { label: '25%', value: 0.25 },
  { label: '100%', value: 1 },
]
const selectedShadowPair = ref<string | null>(null)
const shadowRowFilter = ref<'all' | 'error' | 'degraded'>('all')

const shadowSameModelError = computed(() => {
  const src = (shadowCfg.value.source_model || '').trim()
  const tgt = (shadowCfg.value.target_model || '').trim()
  return Boolean(src) && src === tgt
})

function swapShadowModels() {
  if (!props.canManagePlugins) return
  const src = shadowCfg.value.source_model
  shadowCfg.value.source_model = shadowCfg.value.target_model
  shadowCfg.value.target_model = src
}

function shadowPairKey(primary: string, shadow: string): string {
  return `${primary}->${shadow}`
}

function toggleShadowPairFilter(p: ShadowPairSummary) {
  const key = shadowPairKey(p.primary_model, p.shadow_model)
  selectedShadowPair.value = selectedShadowPair.value === key ? null : key
}

function shadowLatencyDeltaPct(primaryMs: number, shadowMs: number): number | null {
  if (!primaryMs || primaryMs <= 0) return null
  return Math.round(((shadowMs - primaryMs) / primaryMs) * 100)
}

function shadowScoreDiff(primaryScore: number, shadowScore: number): number {
  return Number((shadowScore - primaryScore).toFixed(2))
}

function shadowPairWinStats(primary: string, shadow: string): { win: number; tie: number; lose: number } {
  let win = 0
  let tie = 0
  let lose = 0
  for (const it of shadowItems.value) {
    if (it.primary_model === primary && it.shadow_model === shadow) {
      if (it.shadow_score > it.primary_score) win++
      else if (it.shadow_score < it.primary_score) lose++
      else tie++
    }
  }
  return { win, tie, lose }
}

const shadowItemsByPairFiltered = computed(() => {
  if (!selectedShadowPair.value) return shadowItems.value
  return shadowItems.value.filter(
    (it) => shadowPairKey(it.primary_model, it.shadow_model) === selectedShadowPair.value
  )
})

const shadowRowFilterCounts = computed(() => {
  const base = shadowItemsByPairFiltered.value
  let error = 0
  let degraded = 0
  for (const it of base) {
    if ((it.shadow_status || 200) !== 200) error++
    if (it.shadow_score < it.primary_score) degraded++
  }
  return { all: base.length, error, degraded }
})

const filteredShadowItems = computed(() => {
  return shadowItemsByPairFiltered.value.filter((it) => {
    if (shadowRowFilter.value === 'error') return (it.shadow_status || 200) !== 200
    if (shadowRowFilter.value === 'degraded') return it.shadow_score < it.primary_score
    return true
  })
})

function shadowMsDelta(it: ShadowCompareItem): number {
  return Math.round((it.shadow_ms || 0) - (it.primary_ms || 0))
}

function shadowCostDelta(it: ShadowCompareItem): number {
  return (it.shadow_cost_cny || 0) - (it.primary_cost_cny || 0)
}

// #6 End-User Quota & Cost Tags + #7 Invoice Reconciliation
const endUsers = ref<EndUserQuotaItem[]>([])
const costTags = ref<CostTagBucket[]>([])
const costUsers = ref<CostUserBucket[]>([])
const endUserForm = ref({
  user_id: '',
  display_name: '',
  department: '',
  daily_budget_cny: 10,
  monthly_budget_cny: 200,
  rpm_limit: 30,
})
const invoices = ref<ProviderInvoiceItem[]>([])
function _localDateIso(d = new Date()): string {
  const y = d.getFullYear()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}
const todayStr = _localDateIso()
const monthStartStr = `${todayStr.slice(0, 7)}-01`
const invoiceForm = ref({
  provider_name: '',
  period_start: monthStartStr,
  period_end: todayStr,
  official_cost_cny: 0,
  note: '',
})
const invoicePreview = ref<ReconciliationPreview | null>(null)
let invoicePreviewSeq = 0
let diffSeq = 0
watch(
  () => [
    invoiceForm.value.provider_name,
    invoiceForm.value.period_start,
    invoiceForm.value.period_end,
    invoiceForm.value.official_cost_cny,
  ],
  () => {
    invoicePreviewSeq++
    invoicePreview.value = null
  }
)

// #9 Offline Batches
const batches = ref<BatchJobItem[]>([])
const submittingBatch = ref(false)
const v2Busy = ref<string | null>(null)
const batchFormRef = ref<HTMLDivElement | null>(null)
const batchStatusFilter = ref<'all' | 'active' | 'completed' | 'failed'>('all')
const batchAutoRefresh = ref(true)
const expandedBatchId = ref<string | null>(null)
const loadingBatchResultId = ref<string | null>(null)
const batchResultsMap = ref<Record<string, BatchJobResultItem[]>>({})
const batchResultFilter = ref<'all' | 'failed'>('all')
const batchForm = ref({
  name: '',
  app_id: 0,
  model_name: '',
  off_peak_only: false,
  concurrency: 2,
  prompts_text: '请总结一下 FastAPI 的三大优势。\n请用一句话解释什么是 OpenTelemetry。',
})

const batchStatusCounts = computed(() => {
  let active = 0
  let completed = 0
  let failed = 0
  for (const b of batches.value) {
    if (b.status === 'queued' || b.status === 'running' || b.status === 'paused_peak') active++
    else if (b.status === 'completed') completed++
    else if (b.status === 'failed' || b.status === 'cancelled') failed++
  }
  return { all: batches.value.length, active, completed, failed }
})

const filteredBatches = computed(() => {
  return batches.value.filter((b) => {
    if (batchStatusFilter.value === 'active') {
      return b.status === 'queued' || b.status === 'running' || b.status === 'paused_peak'
    }
    if (batchStatusFilter.value === 'completed') return b.status === 'completed'
    if (batchStatusFilter.value === 'failed') return b.status === 'failed' || b.status === 'cancelled'
    return true
  })
})

function batchAllResults(batchId: string): BatchJobResultItem[] {
  return batchResultsMap.value[batchId] || []
}

function batchFailedResultsCount(batchId: string): number {
  return batchAllResults(batchId).filter((r) => r.status !== 'ok').length
}

function batchPreviewRows(batchId: string): BatchJobResultItem[] {
  const rows = batchAllResults(batchId)
  const filtered = batchResultFilter.value === 'failed' ? rows.filter((r) => r.status !== 'ok') : rows
  return filtered.slice(0, 50)
}

function batchFilteredTotalCount(batchId: string): number {
  const rows = batchAllResults(batchId)
  return batchResultFilter.value === 'failed' ? rows.filter((r) => r.status !== 'ok').length : rows.length
}

// #10 Snapshots & #8 Replay Capture
const snapshots = ref<ConfigSnapshotItem[]>([])
const snapSummary = ref('')
const activeDiff = ref<{ snapshotId: number; version: string; changed_count: number; changes: ConfigSnapshotDiffChange[] } | null>(null)
const diffSectionFilter = ref<'all' | 'plugin' | 'routing_rule' | 'prompt'>('all')
const replayCfg = ref<ReplayCaptureConfig>({ enabled: true, max_bytes: 16384, mask_pii: true })
const replayCfgLoaded = ref(false)
const expandedShadowIds = ref<Record<number, boolean>>({})

function normalizeDiffSection(section: string): 'plugin' | 'routing_rule' | 'prompt' | 'other' {
  const s = (section || '').toLowerCase()
  if (s === 'plugin' || s === 'plugins') return 'plugin'
  if (s === 'routing_rule' || s === 'routing_rules' || s === 'rule' || s === 'rules') return 'routing_rule'
  if (s === 'prompt' || s === 'prompts') return 'prompt'
  return 'other'
}

function diffSectionLabel(section: string): string {
  const norm = normalizeDiffSection(section)
  if (norm === 'plugin') return '插件'
  if (norm === 'routing_rule') return '路由'
  if (norm === 'prompt') return '模板'
  return section
}

const diffSectionCounts = computed(() => {
  const changes = activeDiff.value?.changes || []
  let plugin = 0
  let routing_rule = 0
  let prompt = 0
  for (const c of changes) {
    const norm = normalizeDiffSection(c.section)
    if (norm === 'plugin') plugin++
    else if (norm === 'routing_rule') routing_rule++
    else if (norm === 'prompt') prompt++
  }
  return { all: changes.length, plugin, routing_rule, prompt }
})

const filteredDiffChanges = computed(() => {
  const changes = activeDiff.value?.changes || []
  if (diffSectionFilter.value === 'all') return changes
  return changes.filter((c) => normalizeDiffSection(c.section) === diffSectionFilter.value)
})

function applyInvoiceRange(preset: 'this_month' | 'last_month' | '7d' | '30d') {
  const now = new Date()
  if (preset === 'this_month') {
    const end = _localDateIso(now)
    invoiceForm.value.period_start = `${end.slice(0, 7)}-01`
    invoiceForm.value.period_end = end
  } else if (preset === 'last_month') {
    const firstOfLast = new Date(now.getFullYear(), now.getMonth() - 1, 1)
    const lastOfLast = new Date(now.getFullYear(), now.getMonth(), 0)
    invoiceForm.value.period_start = _localDateIso(firstOfLast)
    invoiceForm.value.period_end = _localDateIso(lastOfLast)
  } else if (preset === '7d') {
    const start = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 6)
    invoiceForm.value.period_start = _localDateIso(start)
    invoiceForm.value.period_end = _localDateIso(now)
  } else if (preset === '30d') {
    const start = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 29)
    invoiceForm.value.period_start = _localDateIso(start)
    invoiceForm.value.period_end = _localDateIso(now)
  }
}

function escapeCsvCell(val: unknown): string {
  let s = val === null || val === undefined ? '' : String(val)
  if (/^[=+\-@\t\r]/.test(s)) {
    s = `'${s}`
  }
  if (/[",\r\n]/.test(s)) {
    return `"${s.replace(/"/g, '""')}"`
  }
  return s
}

function exportInvoicesCsv() {
  if (!invoices.value.length) return
  const headers = [
    '供应商',
    '账期开始',
    '账期结束',
    '网关统计(CNY)',
    '官方实付(CNY)',
    '差额(CNY)',
    '偏差率(%)',
    '请求次数',
    '总Token',
    '诊断结论',
    '备注',
    '归档人',
    '归档时间',
  ]
  const rows = invoices.value.map((inv) =>
    [
      inv.provider_name,
      inv.period_start,
      inv.period_end,
      inv.gateway_cost_cny.toFixed(4),
      inv.official_cost_cny.toFixed(4),
      inv.diff_cny.toFixed(4),
      inv.diff_pct,
      inv.gateway_requests,
      inv.gateway_tokens,
      inv.diagnosis || '',
      inv.note || '',
      inv.created_by || '',
      inv.created_at || '',
    ]
      .map(escapeCsvCell)
      .join(',')
  )
  const csv = '\uFEFF' + [headers.map(escapeCsvCell).join(','), ...rows].join('\r\n')
  triggerBlobDownload(new Blob([csv], { type: 'text/csv;charset=utf-8;' }), `omnigate_invoices_${_localDateIso()}.csv`)
  emit('toast', `已导出 ${invoices.value.length} 条账单对账汇总 CSV`, 'success')
}

async function copyResultText(text: string, label: string) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
    } else {
      const ta = document.createElement('textarea')
      ta.value = text
      ta.style.position = 'fixed'
      ta.style.left = '-9999px'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      document.body.removeChild(ta)
    }
    emit('toast', `已复制 ${label}`, 'success')
  } catch {
    emit('toast', `复制 ${label} 失败`, 'error')
  }
}

const batchPromptCount = computed(
  () =>
    batchForm.value.prompts_text
      .split(/\r?\n/)
      .map((s) => s.trim())
      .filter(Boolean).length
)

function toggleShadowExpand(id: number) {
  expandedShadowIds.value = { ...expandedShadowIds.value, [id]: !expandedShadowIds.value[id] }
}

function handleBatchFileUpload(ev: Event) {
  const input = ev.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  const reader = new FileReader()
  reader.onload = () => {
    const text = String(reader.result || '')
    batchForm.value.prompts_text = text.trim()
  }
  reader.readAsText(file, 'utf-8')
  input.value = ''
}

function diffChangeKind(c: ConfigSnapshotDiffChange): 'added' | 'removed' | 'changed' {
  if (c.current == null && c.snapshot != null) return 'removed'
  if (c.snapshot == null && c.current != null) return 'added'
  return 'changed'
}

function formatDiffVal(v: unknown): string {
  if (v === null || v === undefined) return '（无）'
  try {
    return JSON.stringify(v, null, 2)
  } catch {
    return String(v)
  }
}

function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

let loadSeq = 0
let batchRefreshTimer: ReturnType<typeof setTimeout> | null = null

function syncDefaultSelects() {
  if (props.providers.length && !props.providers.some((p) => p.name === invoiceForm.value.provider_name)) {
    invoiceForm.value.provider_name = props.providers[0].name
  }
  if (props.apps.length && !props.apps.some((a) => a.id === batchForm.value.app_id)) {
    batchForm.value.app_id = props.apps[0].id
  } else if (!props.apps.length) {
    batchForm.value.app_id = 0
  }
  if (props.models.length && !props.models.some((m) => m.model === batchForm.value.model_name)) {
    batchForm.value.model_name = props.models[0].model
  }
}

watch(() => [props.apps, props.models, props.providers], syncDefaultSelects, { immediate: true })

async function loadTab(t: V2Tab) {
  const seq = ++loadSeq
  loadingTab.value = true
  if (batchRefreshTimer) {
    clearTimeout(batchRefreshTimer)
    batchRefreshTimer = null
  }
  syncDefaultSelects()
  try {
    if (t === 'adaptive_shadow') {
      const [aRes, sRes] = await Promise.allSettled([api.getAdaptiveRoutingMetrics(), api.getShadowCompares(30)])
      if (seq !== loadSeq) return
      if (aRes.status === 'fulfilled') adaptiveNodes.value = aRes.value.items || []
      else emit('toast', `加载动态延迟路由失败：${errMsg(aRes.reason)}`, 'error')
      if (sRes.status === 'fulfilled') {
        shadowItems.value = sRes.value.items || []
        shadowByPair.value = sRes.value.by_pair || []
        if (sRes.value.config) {
          shadowCfg.value = { ...sRes.value.config }
          shadowCfgSaved.value = JSON.stringify(shadowCfg.value)
          shadowCfgLoaded.value = true
        }
      } else {
        emit('toast', `加载影子流量配置失败：${errMsg(sRes.reason)}`, 'error')
      }
    } else if (t === 'users_invoice') {
      const [uRes, tagRes, invRes] = await Promise.allSettled([
        api.getEndUserQuotas(),
        api.getCostAllocationByTags(30),
        api.getReconciliations(),
      ])
      if (seq !== loadSeq) return
      if (uRes.status === 'fulfilled') endUsers.value = uRes.value.items || []
      if (tagRes.status === 'fulfilled') {
        costTags.value = tagRes.value.by_tag || []
        costUsers.value = tagRes.value.by_user || []
      }
      if (invRes.status === 'fulfilled') invoices.value = invRes.value.items || []
      syncDefaultSelects()
      const failedMsgs: string[] = []
      if (uRes.status === 'rejected') failedMsgs.push(`终端用户限额(${errMsg(uRes.reason)})`)
      if (tagRes.status === 'rejected') failedMsgs.push(`成本标签分摊(${errMsg(tagRes.reason)})`)
      if (invRes.status === 'rejected') failedMsgs.push(`账单对账(${errMsg(invRes.reason)})`)
      if (failedMsgs.length) {
        emit('toast', `部分数据加载失败：${failedMsgs.join('；')}`, 'warn')
      }
    } else if (t === 'batches') {
      const res = await api.getBatchJobs()
      if (seq !== loadSeq) return
      batches.value = res.items || []
      syncDefaultSelects()
      if (batchAutoRefresh.value && batches.value.some((b) => b.status === 'queued' || b.status === 'running')) {
        batchRefreshTimer = setTimeout(() => {
          batchRefreshTimer = null
          if (props.tab === 'batches' && batchAutoRefresh.value) loadTab('batches')
        }, 3000)
      }
    } else if (t === 'snapshots') {
      const [snRes, rpRes] = await Promise.allSettled([api.getConfigSnapshots(), api.getReplayCaptureSettings()])
      if (seq !== loadSeq) return
      if (snRes.status === 'fulfilled') snapshots.value = snRes.value.items || []
      else emit('toast', `加载配置快照失败：${errMsg(snRes.reason)}`, 'error')
      if (rpRes.status === 'fulfilled' && rpRes.value.config) {
        replayCfg.value = { ...rpRes.value.config }
        replayCfgSaved.value = JSON.stringify(replayCfg.value)
        replayCfgLoaded.value = true
      } else if (rpRes.status === 'rejected') {
        emit('toast', `加载重放捕获策略失败：${errMsg(rpRes.reason)}`, 'error')
      }
    }
  } catch (e) {
    if (seq === loadSeq) emit('toast', `加载失败：${errMsg(e)}`, 'error')
  } finally {
    if (seq === loadSeq) loadingTab.value = false
  }
}

watch(
  () => props.tab,
  (t) => loadTab(t)
)
watch(batchAutoRefresh, (enabled) => {
  if (!enabled && batchRefreshTimer) {
    clearTimeout(batchRefreshTimer)
    batchRefreshTimer = null
  } else if (
    enabled &&
    props.tab === 'batches' &&
    !batchRefreshTimer &&
    batches.value.some((b) => b.status === 'queued' || b.status === 'running')
  ) {
    batchRefreshTimer = setTimeout(() => {
      batchRefreshTimer = null
      if (props.tab === 'batches' && batchAutoRefresh.value) loadTab('batches')
    }, 3000)
  }
})
onMounted(() => loadTab(props.tab))
onUnmounted(() => {
  loadSeq++
  if (batchRefreshTimer) {
    clearTimeout(batchRefreshTimer)
    batchRefreshTimer = null
  }
})

// ---------- #1 & #2 Actions ----------
async function resetAdaptive() {
  if (v2Busy.value) return
  v2Busy.value = 'resetAdaptive'
  try {
    await api.resetAdaptiveRoutingMetrics()
    emit('toast', '已清空动态延迟路由滑窗统计', 'success')
    await loadTab('adaptive_shadow')
  } catch (e) {
    emit('toast', `重置失败：${errMsg(e)}`, 'error')
  } finally {
    v2Busy.value = null
  }
}

async function saveShadowConfig() {
  if (v2Busy.value) return
  if (!shadowCfgLoaded.value) {
    emit('toast', '影子流量配置尚未加载成功，已阻止保存以防覆盖已有线上配置', 'warn')
    return
  }
  if (shadowSameModelError.value) {
    emit('toast', '源模型与目标对比模型不能相同，请修改后再保存', 'warn')
    return
  }
  const sr = Number(shadowCfg.value.sample_rate)
  if (!Number.isFinite(sr) || sr < 0 || sr > 1) {
    emit('toast', '采样比例必须在 0 ~ 1 之间', 'warn')
    return
  }
  v2Busy.value = 'saveShadow'
  try {
    await api.updateShadowConfig({ ...shadowCfg.value, sample_rate: sr })
    emit('toast', '影子流量镜像配置已生效', 'success')
    await loadTab('adaptive_shadow')
  } catch (e) {
    emit('toast', `保存失败：${errMsg(e)}`, 'error')
  } finally {
    v2Busy.value = null
  }
}

// ---------- #6 & #7 Actions ----------
const editingEndUserId = ref<number | null>(null)

function startEditEndUser(u: EndUserQuotaItem) {
  editingEndUserId.value = u.id
  endUserForm.value = {
    user_id: u.user_id,
    display_name: u.display_name || '',
    department: u.department || '默认部门',
    daily_budget_cny: u.daily_budget_cny || 0,
    monthly_budget_cny: u.monthly_budget_cny || 0,
    rpm_limit: u.rpm_limit || 0,
  }
}

function cancelEditEndUser() {
  editingEndUserId.value = null
  endUserForm.value = {
    user_id: '',
    display_name: '',
    department: '默认部门',
    daily_budget_cny: 10,
    monthly_budget_cny: 200,
    rpm_limit: 30,
  }
}

async function createEndUser() {
  if (v2Busy.value) return
  if (!endUserForm.value.user_id.trim()) {
    emit('toast', '请输入终端用户 ID（对应 X-OmniGate-User 请求头）', 'warn')
    return
  }
  const payload = {
    display_name: endUserForm.value.display_name.trim(),
    department: endUserForm.value.department.trim() || '默认部门',
    daily_budget_cny: Math.max(0, Number(endUserForm.value.daily_budget_cny) || 0),
    monthly_budget_cny: Math.max(0, Number(endUserForm.value.monthly_budget_cny) || 0),
    rpm_limit: Math.max(0, Math.trunc(Number(endUserForm.value.rpm_limit) || 0)),
  }
  v2Busy.value = 'createEndUser'
  try {
    if (editingEndUserId.value !== null) {
      await api.updateEndUserQuota(editingEndUserId.value, payload)
      cancelEditEndUser()
      emit('toast', '终端用户限额已更新', 'success')
    } else {
      await api.createEndUserQuota({
        user_id: endUserForm.value.user_id.trim(),
        ...payload,
      })
      cancelEditEndUser()
      emit('toast', '终端用户限额已创建', 'success')
    }
    await loadTab('users_invoice')
  } catch (e) {
    emit('toast', `${editingEndUserId.value !== null ? '更新' : '创建'}失败：${errMsg(e)}`, 'error')
  } finally {
    v2Busy.value = null
  }
}

async function toggleEndUserEnabled(u: EndUserQuotaItem) {
  if (v2Busy.value) return
  v2Busy.value = `toggleUser:${u.id}`
  try {
    await api.updateEndUserQuota(u.id, { enabled: !u.enabled })
    emit('toast', `终端用户「${u.display_name || u.user_id}」限额已${!u.enabled ? '启用' : '停用'}`, 'success')
    await loadTab('users_invoice')
  } catch (e) {
    emit('toast', `操作失败：${errMsg(e)}`, 'error')
  } finally {
    v2Busy.value = null
  }
}

async function resetEndUserUsage(u: EndUserQuotaItem) {
  if (v2Busy.value) return
  v2Busy.value = `resetUser:${u.id}`
  try {
    await api.updateEndUserQuota(u.id, { used_daily_cny: 0, used_monthly_cny: 0 })
    emit('toast', `已清零「${u.display_name || u.user_id}」今日/本月已用金额`, 'success')
    await loadTab('users_invoice')
  } catch (e) {
    emit('toast', `清零失败：${errMsg(e)}`, 'error')
  } finally {
    v2Busy.value = null
  }
}

async function deleteEndUser(id: number) {
  if (v2Busy.value) return
  const ok = await askV2Confirm({
    title: '删除终端用户限额',
    message: '确定删除该终端用户的独立限额规则吗？',
    detail: '删除后该用户将不再受个人日/月预算和独立 RPM 限制。',
    confirmText: '确认删除',
    tone: 'danger',
  })
  if (!ok) return
  v2Busy.value = `delUser:${id}`
  try {
    await api.deleteEndUserQuota(id)
    if (editingEndUserId.value === id) cancelEditEndUser()
    emit('toast', '已删除该终端用户限额', 'success')
    await loadTab('users_invoice')
  } catch (e) {
    emit('toast', `删除失败：${errMsg(e)}`, 'error')
  } finally {
    v2Busy.value = null
  }
}

async function runInvoicePreview() {
  if (v2Busy.value) return
  if (!invoiceForm.value.provider_name.trim()) {
    emit('toast', '请选择或填写供应商名称', 'warn')
    return
  }
  if (!invoiceForm.value.period_start || !invoiceForm.value.period_end) {
    emit('toast', '请完整选择账单开始与结束日期', 'warn')
    return
  }
  if (invoiceForm.value.period_start > invoiceForm.value.period_end) {
    emit('toast', '账单开始日期不能晚于结束日期', 'warn')
    return
  }
  const seq = ++invoicePreviewSeq
  v2Busy.value = 'previewInvoice'
  try {
    const res = await api.previewReconciliation({
      provider_name: invoiceForm.value.provider_name.trim(),
      period_start: invoiceForm.value.period_start,
      period_end: invoiceForm.value.period_end,
      official_cost_cny: Math.max(0, Number(invoiceForm.value.official_cost_cny) || 0),
    })
    if (seq === invoicePreviewSeq) {
      invoicePreview.value = res.preview
    }
  } catch (e) {
    if (seq === invoicePreviewSeq) {
      emit('toast', `预览失败：${errMsg(e)}`, 'error')
    }
  } finally {
    if (v2Busy.value === 'previewInvoice') v2Busy.value = null
  }
}

async function saveInvoice() {
  if (v2Busy.value) return
  if (!invoiceForm.value.provider_name.trim()) {
    emit('toast', '请先选择供应商名称', 'warn')
    return
  }
  if (!invoiceForm.value.period_start || !invoiceForm.value.period_end) {
    emit('toast', '请完整选择账单开始与结束日期', 'warn')
    return
  }
  if (invoiceForm.value.period_start > invoiceForm.value.period_end) {
    emit('toast', '账单开始日期不能晚于结束日期', 'warn')
    return
  }
  v2Busy.value = 'saveInvoice'
  try {
    await api.createReconciliation({
      provider_name: invoiceForm.value.provider_name.trim(),
      period_start: invoiceForm.value.period_start,
      period_end: invoiceForm.value.period_end,
      official_cost_cny: Math.max(0, Number(invoiceForm.value.official_cost_cny) || 0),
      note: invoiceForm.value.note.trim(),
    })
    invoicePreview.value = null
    invoiceForm.value.note = ''
    emit('toast', '供应商账单对账记录已归档', 'success')
    await loadTab('users_invoice')
  } catch (e) {
    emit('toast', `保存失败：${errMsg(e)}`, 'error')
  } finally {
    v2Busy.value = null
  }
}

async function removeInvoice(id: number) {
  if (v2Busy.value) return
  const ok = await askV2Confirm({
    title: '删除账单对账记录',
    message: '确定删除该条供应商账单对账记录吗？',
    detail: '删除后无法恢复该账期的历史偏差核对归档。',
    confirmText: '确认删除',
    tone: 'danger',
  })
  if (!ok) return
  v2Busy.value = `delInv:${id}`
  try {
    await api.deleteReconciliation(id)
    emit('toast', '已删除对账记录', 'success')
    await loadTab('users_invoice')
  } catch (e) {
    emit('toast', `删除失败：${errMsg(e)}`, 'error')
  } finally {
    v2Busy.value = null
  }
}

// ---------- #9 Batch Actions ----------
async function createBatch() {
  if (submittingBatch.value) return
  const lines = batchForm.value.prompts_text
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean)
  if (!batchForm.value.app_id || !batchForm.value.model_name.trim() || !lines.length) {
    emit('toast', '请选择应用、模型并填写至少一行批量 Prompt', 'warn')
    return
  }
  if (lines.length > 200) {
    emit('toast', `单次离线批量任务最多支持 200 条 Prompt（当前 ${lines.length} 条），请分批提交`, 'warn')
    return
  }
  const safeConcurrency = Math.max(1, Math.min(8, Math.trunc(Number(batchForm.value.concurrency) || 2)))
  batchForm.value.concurrency = safeConcurrency
  submittingBatch.value = true
  try {
    await api.createBatchJob({
      name: batchForm.value.name.trim() || `批量任务 (${lines.length}条)`,
      app_id: batchForm.value.app_id,
      model_name: batchForm.value.model_name.trim(),
      off_peak_only: batchForm.value.off_peak_only,
      concurrency: safeConcurrency,
      items: lines.map((p, idx) => ({ custom_id: `row-${idx + 1}`, prompt: p })),
      run_immediately: true,
    })
    batchForm.value.name = ''
    emit('toast', `已提交批量任务（共 ${lines.length} 条），后台异步执行中`, 'success')
    if (batchRefreshTimer) clearTimeout(batchRefreshTimer)
    batchRefreshTimer = setTimeout(() => {
      batchRefreshTimer = null
      if (props.tab === 'batches') loadTab('batches')
    }, 900)
  } catch (e) {
    emit('toast', `提交失败：${errMsg(e)}`, 'error')
  } finally {
    submittingBatch.value = false
  }
}

async function runBatchNow(batchId: string) {
  if (v2Busy.value) return
  v2Busy.value = `runBatch:${batchId}`
  try {
    const res = await api.runBatchJobNow(batchId)
    const st = res.item?.status
    if (st === 'paused_peak') {
      emit('toast', '当前处于高峰时段，任务已暂停并等待低谷折扣窗口自动继续', 'warn')
    } else if (st === 'failed') {
      emit('toast', `批量任务执行失败（失败 ${res.item?.failed_items ?? 0} 条），请下载结果查看详情`, 'error')
    } else if (st === 'cancelled') {
      emit('toast', '批量任务已被取消', 'info')
    } else if (st === 'completed') {
      emit('toast', `批量任务已完成（成功 ${res.item?.completed_items ?? 0} / 失败 ${res.item?.failed_items ?? 0}）`, 'success')
    } else {
      emit('toast', `批量任务状态已更新：${st || '已触发执行'}`, 'info')
    }
    await loadTab('batches')
  } catch (e) {
    emit('toast', `执行失败：${errMsg(e)}`, 'error')
  } finally {
    v2Busy.value = null
  }
}

async function cancelBatch(batchId: string) {
  if (v2Busy.value) return
  v2Busy.value = `cancelBatch:${batchId}`
  try {
    await api.cancelBatchJob(batchId)
    emit('toast', '已发送取消信号', 'info')
    await loadTab('batches')
  } catch (e) {
    emit('toast', `取消失败：${errMsg(e)}`, 'error')
  } finally {
    v2Busy.value = null
  }
}

async function removeBatch(batchId: string) {
  if (v2Busy.value) return
  const ok = await askV2Confirm({
    title: '删除离线批量任务',
    message: `确定删除批量任务 ${batchId} 及其结果吗？`,
    detail: '删除后将无法再下载该任务的 JSONL 结果文件。',
    confirmText: '确认删除',
    tone: 'danger',
  })
  if (!ok) return
  v2Busy.value = `delBatch:${batchId}`
  try {
    await api.deleteBatchJob(batchId)
    emit('toast', '已删除该批量任务', 'success')
    await loadTab('batches')
  } catch (e) {
    emit('toast', `删除失败：${errMsg(e)}`, 'error')
  } finally {
    v2Busy.value = null
  }
}

async function downloadBatchJsonl(batchId: string) {
  try {
    const res = await authFetch(`/api/batches/${encodeURIComponent(batchId)}/results`)
    if (!res.ok) throw new Error(await parseErrorResponse(res))
    const blob = await res.blob()
    triggerBlobDownload(blob, `${batchId}_results.jsonl`)
  } catch (e) {
    emit('toast', `下载失败：${errMsg(e)}`, 'error')
  }
}

async function togglePreviewBatchResults(b: BatchJobItem) {
  if (expandedBatchId.value === b.batch_id) {
    expandedBatchId.value = null
    return
  }
  expandedBatchId.value = b.batch_id
  batchResultFilter.value = 'all'
  loadingBatchResultId.value = b.batch_id
  try {
    const res = await api.getBatchJob(b.batch_id)
    batchResultsMap.value = {
      ...batchResultsMap.value,
      [b.batch_id]: Array.isArray(res.item?.results) ? res.item.results : [],
    }
  } catch (e) {
    emit('toast', `加载批量结果失败：${errMsg(e)}`, 'error')
  } finally {
    if (loadingBatchResultId.value === b.batch_id) {
      loadingBatchResultId.value = null
    }
  }
}

function reuseBatchConfig(b: BatchJobItem) {
  batchForm.value.name = `${b.name} (复用)`
  if (props.apps.some((a) => a.id === b.app_id)) {
    batchForm.value.app_id = b.app_id
  }
  batchForm.value.model_name = b.model_name
  batchForm.value.off_peak_only = Boolean(b.off_peak_only)
  batchForm.value.concurrency = Math.max(1, Math.min(8, Number(b.concurrency) || 2))
  batchFormRef.value?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  emit('toast', `已复用「${b.name}」配置到新建表单，可直接修改 Prompt 后提交`, 'info')
}

// ---------- #10 Snapshot & #8 Replay Capture ----------
async function createSnapshot() {
  if (v2Busy.value) return
  v2Busy.value = 'createSnapshot'
  try {
    await api.createConfigSnapshot(snapSummary.value.trim() || '手动保存配置快照')
    snapSummary.value = ''
    emit('toast', '已生成新的配置版本快照', 'success')
    await loadTab('snapshots')
  } catch (e) {
    emit('toast', `创建快照失败：${errMsg(e)}`, 'error')
  } finally {
    v2Busy.value = null
  }
}

async function viewDiff(s: ConfigSnapshotItem) {
  if (activeDiff.value?.snapshotId === s.id) {
    diffSeq++
    activeDiff.value = null
    return
  }
  const seq = ++diffSeq
  try {
    const res = await api.diffConfigSnapshot(s.id)
    if (seq !== diffSeq) return
    diffSectionFilter.value = 'all'
    activeDiff.value = {
      snapshotId: s.id,
      version: s.version_tag,
      changed_count: res.diff.changed_count,
      changes: res.diff.changes,
    }
  } catch (e) {
    if (seq === diffSeq) {
      emit('toast', `加载 Diff 失败：${errMsg(e)}`, 'error')
    }
  }
}

async function rollbackSnap(s: ConfigSnapshotItem) {
  if (v2Busy.value) return
  v2Busy.value = `rollbackCheck:${s.id}`
  let diffRes: { snapshot: ConfigSnapshotItem; diff: { changed_count: number; changes: ConfigSnapshotDiffChange[] } }
  try {
    diffRes = await api.diffConfigSnapshot(s.id)
  } catch (e) {
    v2Busy.value = null
    emit('toast', `预检快照差异失败：${errMsg(e)}`, 'error')
    return
  }
  v2Busy.value = null

  if (diffRes.diff.changed_count === 0) {
    emit('toast', '当前线上配置与该快照完全一致，无需回滚', 'info')
    return
  }

  diffSeq++
  diffSectionFilter.value = 'all'
  activeDiff.value = {
    snapshotId: s.id,
    version: s.version_tag,
    changed_count: diffRes.diff.changed_count,
    changes: diffRes.diff.changes,
  }

  let pluginDiffs = 0
  let ruleDiffs = 0
  let promptDiffs = 0
  for (const c of diffRes.diff.changes) {
    const norm = normalizeDiffSection(c.section)
    if (norm === 'plugin') pluginDiffs++
    else if (norm === 'routing_rule') ruleDiffs++
    else if (norm === 'prompt') promptDiffs++
  }

  const ok = await askV2Confirm({
    title: `高危确认：回滚至 ${s.version_tag}`,
    message: `确定将当前全平台配置回滚到快照 ${s.version_tag}（${s.change_summary || '历史版本'}）吗？`,
    detail: `本次回滚共涉及 ${diffRes.diff.changed_count} 处变更（插件 ${pluginDiffs} 处、路由规则 ${ruleDiffs} 处、Prompt 模板 ${promptDiffs} 处），确认后将覆盖线上配置并即时热生效。`,
    confirmText: '确认一键回滚',
    tone: 'warn',
  })
  if (!ok) return
  diffSeq++
  activeDiff.value = null
  v2Busy.value = `rollback:${s.id}`
  try {
    const res = await api.rollbackConfigSnapshot(s.id)
    emit(
      'toast',
      `已一键回滚至 ${res.restored_version}（恢复 ${res.restored_plugins} 个插件、${res.restored_rules} 条路由规则、${res.restored_prompts} 个模板）`,
      'success'
    )
    activeDiff.value = null
    emit('refresh-all')
    await loadTab('snapshots')
  } catch (e) {
    emit('toast', `回滚失败：${errMsg(e)}`, 'error')
  } finally {
    v2Busy.value = null
  }
}

async function saveReplayCfg() {
  if (v2Busy.value) return
  if (!replayCfgLoaded.value) {
    emit('toast', '重放捕获策略尚未加载成功，已阻止保存以防覆盖已有线上配置', 'warn')
    return
  }
  const maxB = Math.max(1024, Math.min(65536, Math.trunc(Number(replayCfg.value.max_bytes) || 16384)))
  v2Busy.value = 'saveReplay'
  try {
    const res = await api.updateReplayCaptureSettings({ ...replayCfg.value, max_bytes: maxB })
    replayCfg.value = { ...res.config }
    replayCfgSaved.value = JSON.stringify(replayCfg.value)
    emit('toast', '审计日志完整重放捕获策略已保存', 'success')
  } catch (e) {
    emit('toast', `保存失败：${errMsg(e)}`, 'error')
  } finally {
    v2Busy.value = null
  }
}

const isV2Dirty = computed(() => {
  if (props.tab === 'adaptive_shadow') {
    return shadowCfgLoaded.value && shadowCfgSaved.value !== '' && JSON.stringify(shadowCfg.value) !== shadowCfgSaved.value
  }
  if (props.tab === 'users_invoice') {
    return (
      editingEndUserId.value !== null ||
      endUserForm.value.user_id.trim().length > 0 ||
      Number(invoiceForm.value.official_cost_cny || 0) > 0 ||
      invoiceForm.value.note.trim().length > 0
    )
  }
  if (props.tab === 'batches') {
    return batchForm.value.name.trim().length > 0
  }
  if (props.tab === 'snapshots') {
    return (
      snapSummary.value.trim().length > 0 ||
      (replayCfgLoaded.value && replayCfgSaved.value !== '' && JSON.stringify(replayCfg.value) !== replayCfgSaved.value)
    )
  }
  return false
})

watch(
  isV2Dirty,
  (val) => emit('dirty-change', val),
  { immediate: true }
)

function resetV2Drafts() {
  if (editingEndUserId.value !== null) cancelEditEndUser()
  else {
    endUserForm.value.user_id = ''
    endUserForm.value.display_name = ''
  }
  invoiceForm.value.official_cost_cny = 0
  invoiceForm.value.note = ''
  batchForm.value.name = ''
  snapSummary.value = ''
  if (shadowCfgSaved.value) {
    try { shadowCfg.value = JSON.parse(shadowCfgSaved.value) } catch { /* ignore */ }
  }
  if (replayCfgSaved.value) {
    try { replayCfg.value = JSON.parse(replayCfgSaved.value) } catch { /* ignore */ }
  }
}

defineExpose({
  hasUnsavedChanges: () => isV2Dirty.value,
  resetDrafts: resetV2Drafts,
})
</script>

<template>
  <!-- TAB A: Adaptive Latency Routing & Shadow Traffic Mirroring (#1, #2) -->
  <div v-if="tab === 'adaptive_shadow'" class="space-y-5">
    <div v-if="!hideGuides" class="og-callout-info rounded-xl p-3.5 space-y-1">
      <div class="font-semibold">这个页面用来干什么？</div>
      <div class="leading-relaxed opacity-90">
        ① <strong>动态延迟路由</strong>：同名模型挂了多家供应商时，自动记录近 5 分钟延迟与错误率，哪家卡顿就自动降权。
        <br />② <strong>影子流量对比</strong>：想把高价模型换成低价模型但不放心效果？开启异步镜像后，线上的真实请求会悄悄复制一份给新模型跑，自动对比延迟、省费比例和质量分，用户完全无感。
      </div>
    </div>
    <div class="og-surface border rounded-xl p-4 space-y-3">
      <div class="flex items-center justify-between gap-2">
        <div>
          <div class="font-semibold">动态延迟与健康度感知路由 (EWMA 5 分钟滑窗)</div>
          <div class="og-muted text-[11px]">
            在「策略中心 → 模型绑定 Key 路由」开启 <span class="font-mono">adaptive_routing_enabled</span> 后，自动按下方健康分调权。
          </div>
        </div>
        <div class="flex items-center gap-1.5">
          <button @click="loadTab('adaptive_shadow')" class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer">刷新</button>
          <button v-if="canManagePlugins" :disabled="v2Busy === 'resetAdaptive'" @click="resetAdaptive" class="og-badge-warn px-2.5 py-1 rounded-lg cursor-pointer disabled:opacity-50">清空滑窗</button>
        </div>
      </div>
      <div v-if="!adaptiveNodes.length" class="og-muted py-2">暂无近 5 分钟上游节点采样数据，发起几次调用后即可看到实时 EWMA / P95 延迟与健康分。</div>
      <div v-else class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
        <div
          v-for="n in adaptiveNodes"
          :key="n.provider_model_id"
          class="og-card border rounded-xl overflow-hidden flex flex-col og-tabular"
        >
          <div class="h-0.5 w-full" :style="{ backgroundColor: healthBarColor(n.health_score) }" />
          <div class="p-3 space-y-2.5 flex-1">
            <div class="flex items-start justify-between gap-2">
              <div class="min-w-0">
                <div class="font-mono font-semibold truncate" :title="n.label">{{ n.label }}</div>
                <div class="og-muted text-[10px] mt-0.5">近 5 分钟样本 {{ n.samples }} 次</div>
              </div>
              <span class="og-badge-accent px-1.5 py-0.5 rounded font-mono text-[10px] font-semibold shrink-0" title="基于当前滑窗健康分计算的相对流量权重">
                权重 {{ adaptiveRelativeWeightPct(n.health_score) }}%
              </span>
            </div>

            <div class="space-y-1">
              <div class="flex items-center justify-between text-[11px]">
                <span class="og-muted">动态健康分</span>
                <span :class="healthScoreBadgeClass(n.health_score)" class="px-1.5 py-0 rounded font-mono font-semibold text-[10px]">
                  {{ n.health_score }}
                </span>
              </div>
              <div class="h-1.5 w-full rounded-full overflow-hidden og-surface-2">
                <div
                  class="h-full rounded-full transition-all"
                  :style="{
                    width: `${Math.max(4, Math.min(100, Math.round((Number(n.health_score) || 0) * 100)))}%`,
                    backgroundColor: healthBarColor(n.health_score),
                  }"
                />
              </div>
            </div>

            <div class="grid grid-cols-3 gap-1.5 text-center">
              <div class="og-surface border rounded-lg py-1.5 px-1">
                <div class="og-muted text-[10px]">EWMA</div>
                <div class="font-mono font-semibold text-[11px] mt-0.5">{{ n.ewma_ms }}ms</div>
              </div>
              <div class="og-surface border rounded-lg py-1.5 px-1">
                <div class="og-muted text-[10px]">P95</div>
                <div class="font-mono font-semibold text-[11px] mt-0.5">{{ n.p95_ms }}ms</div>
              </div>
              <div class="og-surface border rounded-lg py-1.5 px-1">
                <div class="og-muted text-[10px]">错误率</div>
                <div
                  class="font-mono font-semibold text-[11px] mt-0.5"
                  :style="n.error_rate > 0 ? 'color: var(--og-danger-text)' : 'color: var(--og-success-text)'"
                >
                  {{ n.error_rate }}%
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <div class="og-surface border rounded-xl p-4 space-y-3">
      <div class="flex items-center justify-between gap-2 flex-wrap">
        <div class="font-semibold">影子流量镜像配置（零风险评估候选新模型）</div>
        <div class="flex items-center gap-2">
          <span :class="shadowCfg.enabled ? 'og-badge-success' : 'og-surface og-muted border'" class="px-1.5 py-0.5 rounded text-[10px]">
            {{ shadowCfg.enabled ? '已启用' : '已关闭' }}
          </span>
          <button
            type="button"
            role="switch"
            :aria-checked="shadowCfg.enabled"
            aria-label="启用异步影子镜像"
            :disabled="!canManagePlugins"
            @click="canManagePlugins && (shadowCfg.enabled = !shadowCfg.enabled)"
            :data-on="String(shadowCfg.enabled)"
            class="og-switch-sm disabled:opacity-60"
          >
            <span class="og-switch-sm-knob" />
          </button>
        </div>
      </div>
      <div class="grid grid-cols-1 lg:grid-cols-12 gap-3 items-end">
        <div class="lg:col-span-4">
          <label class="block og-muted mb-1">被采样的主模型（源模型）</label>
          <input
            v-model="shadowCfg.source_model"
            list="v2-model-options"
            :disabled="!canManagePlugins"
            autocomplete="off"
            placeholder="如：chat-smart"
            :class="shadowSameModelError ? 'og-input-error' : ''"
            class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono"
          />
        </div>
        <div class="lg:col-span-1 flex items-center justify-center">
          <button
            type="button"
            :disabled="!canManagePlugins"
            @click="swapShadowModels"
            title="互换源模型与目标模型"
            class="og-btn-ghost border px-2.5 py-1.5 rounded-lg font-mono text-[11px] cursor-pointer disabled:opacity-50 whitespace-nowrap"
          >
            ⇄ 互换
          </button>
        </div>
        <div class="lg:col-span-4">
          <label class="block og-muted mb-1">异步对比的新模型（目标模型）</label>
          <input
            v-model="shadowCfg.target_model"
            list="v2-model-options"
            :disabled="!canManagePlugins"
            autocomplete="off"
            placeholder="如：chat-fast"
            :class="shadowSameModelError ? 'og-input-error' : ''"
            class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono"
          />
        </div>
        <datalist id="v2-model-options">
          <option v-for="m in models" :key="m.model" :value="m.model" />
        </datalist>
        <div class="lg:col-span-3">
          <div class="flex items-center justify-between gap-1 mb-1">
            <label class="og-muted">采样比例 (0~1)</label>
            <div class="inline-flex items-center gap-1">
              <button
                v-for="chip in SHADOW_RATE_CHIPS"
                :key="chip.label"
                type="button"
                :disabled="!canManagePlugins"
                @click="shadowCfg.sample_rate = chip.value"
                :class="Math.abs(Number(shadowCfg.sample_rate) - chip.value) < 0.001 ? 'og-seg-active' : 'og-btn-ghost border'"
                class="px-1.5 py-0 rounded text-[10px] font-mono cursor-pointer disabled:opacity-50"
              >
                {{ chip.label }}
              </button>
            </div>
          </div>
          <div class="flex items-center gap-2">
            <input
              v-model.number="shadowCfg.sample_rate"
              :disabled="!canManagePlugins"
              type="number"
              step="0.05"
              min="0"
              max="1"
              class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono og-tabular"
            />
            <button
              v-if="canManagePlugins"
              type="button"
              :disabled="v2Busy === 'saveShadow' || !shadowCfgLoaded || shadowSameModelError"
              @click="saveShadowConfig"
              class="og-btn-primary px-3 py-1.5 rounded-lg cursor-pointer shrink-0 disabled:opacity-50"
            >
              {{ v2Busy === 'saveShadow' ? '保存中...' : '保存镜像配置' }}
            </button>
          </div>
        </div>
      </div>
      <div v-if="shadowSameModelError" class="og-badge-danger px-3 py-1.5 rounded-lg text-[11px]">
        源模型与目标对比模型相同（{{ shadowCfg.source_model }}），将产生无意义的重复请求与双倍费用，请更换其中一个模型。
      </div>
    </div>

    <div v-if="shadowByPair.length" class="grid grid-cols-1 md:grid-cols-2 gap-3">
      <button
        v-for="p in shadowByPair"
        :key="shadowPairKey(p.primary_model, p.shadow_model)"
        type="button"
        @click="toggleShadowPairFilter(p)"
        :class="selectedShadowPair === shadowPairKey(p.primary_model, p.shadow_model) ? 'og-card-selected' : 'og-card'"
        class="border rounded-xl p-3.5 space-y-2.5 text-left cursor-pointer transition hover:border-[var(--og-accent-border)]"
      >
        <div class="flex items-center justify-between gap-2">
          <span class="font-mono font-semibold truncate">{{ p.primary_model }} vs {{ p.shadow_model }}</span>
          <div class="flex items-center gap-1.5 shrink-0">
            <span class="og-badge-accent px-2 py-0.5 rounded font-mono text-[10px]">{{ p.sample_count }} 次</span>
            <span v-if="selectedShadowPair === shadowPairKey(p.primary_model, p.shadow_model)" class="og-seg-active px-1.5 py-0.5 rounded text-[10px]">筛选中</span>
          </div>
        </div>
        <div class="grid grid-cols-3 gap-2 text-[11px] og-surface rounded-lg p-2.5 og-tabular">
          <div>
            <div class="og-muted">平均延迟</div>
            <div class="font-mono font-medium">{{ p.avg_primary_ms }}ms → {{ p.avg_shadow_ms }}ms</div>
            <div
              v-if="shadowLatencyDeltaPct(p.avg_primary_ms, p.avg_shadow_ms) !== null"
              class="font-mono text-[10px] font-semibold"
              :style="(shadowLatencyDeltaPct(p.avg_primary_ms, p.avg_shadow_ms) || 0) <= 0 ? 'color: var(--og-success-text)' : 'color: var(--og-danger-text)'"
            >
              Δ {{ (shadowLatencyDeltaPct(p.avg_primary_ms, p.avg_shadow_ms) || 0) > 0 ? '+' : '' }}{{ shadowLatencyDeltaPct(p.avg_primary_ms, p.avg_shadow_ms) }}%
            </div>
          </div>
          <div>
            <div class="og-muted">预计省费</div>
            <div
              class="font-mono font-semibold"
              :style="p.cost_savings_pct >= 0 ? 'color: var(--og-success-text)' : 'color: var(--og-danger-text)'"
            >
              {{ p.cost_savings_pct >= 0 ? '+' : '' }}{{ p.cost_savings_pct }}%
            </div>
            <div class="font-mono text-[10px] og-muted">
              ¥{{ p.total_primary_cost_cny.toFixed(4) }}→¥{{ p.total_shadow_cost_cny.toFixed(4) }}
            </div>
          </div>
          <div>
            <div class="og-muted">质检均分</div>
            <div class="font-mono font-medium">
              {{ p.avg_primary_score }} vs {{ p.avg_shadow_score }}
              <span
                class="text-[10px] font-semibold ml-0.5"
                :style="shadowScoreDiff(p.avg_primary_score, p.avg_shadow_score) >= 0 ? 'color: var(--og-success-text)' : 'color: var(--og-danger-text)'"
              >
                ({{ shadowScoreDiff(p.avg_primary_score, p.avg_shadow_score) >= 0 ? '+' : '' }}{{ shadowScoreDiff(p.avg_primary_score, p.avg_shadow_score) }})
              </span>
            </div>
            <div class="font-mono text-[10px] og-muted">
              影子 胜{{ shadowPairWinStats(p.primary_model, p.shadow_model).win }} / 平{{ shadowPairWinStats(p.primary_model, p.shadow_model).tie }} / 负{{ shadowPairWinStats(p.primary_model, p.shadow_model).lose }}
            </div>
          </div>
        </div>
      </button>
    </div>

    <div class="space-y-2.5">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2 flex-wrap">
          <span class="font-semibold og-tabular">最近影子对比明细 ({{ filteredShadowItems.length }})</span>
          <span v-if="selectedShadowPair" class="og-badge-accent px-2 py-0.5 rounded-md font-mono text-[10px] inline-flex items-center gap-1">
            <span>组合：{{ selectedShadowPair }}</span>
            <button type="button" @click="selectedShadowPair = null" class="cursor-pointer hover:opacity-75">✕</button>
          </span>
        </div>
        <div v-if="shadowItems.length" class="flex items-center gap-1 flex-wrap">
          <button
            v-for="ft in [
              { id: 'all' as const, label: `全部 (${shadowRowFilterCounts.all})` },
              { id: 'error' as const, label: `仅异常 (${shadowRowFilterCounts.error})` },
              { id: 'degraded' as const, label: `仅影子降质 (${shadowRowFilterCounts.degraded})` },
            ]"
            :key="ft.id"
            type="button"
            @click="shadowRowFilter = ft.id"
            :class="shadowRowFilter === ft.id ? 'og-seg-active' : 'og-btn-ghost'"
            class="px-2 py-0.5 rounded-md border text-[11px] cursor-pointer og-tabular"
          >
            {{ ft.label }}
          </button>
        </div>
      </div>
      <div v-if="!shadowItems.length" class="og-surface border rounded-xl p-5 text-center og-muted">暂无影子对比记录。开启影子镜像并调用源模型即可自动生成对比结果。</div>
      <div v-else-if="!filteredShadowItems.length" class="og-surface border rounded-xl p-5 text-center og-muted space-y-2">
        <div>当前筛选条件下暂无影子对比明细</div>
        <button type="button" @click="shadowRowFilter = 'all'; selectedShadowPair = null" class="og-btn-ghost border px-2.5 py-1 rounded-lg text-[11px] cursor-pointer">
          重置筛选
        </button>
      </div>
      <div v-for="it in filteredShadowItems" :key="it.id" class="og-card border rounded-xl px-4 py-2.5 space-y-2">
        <div class="flex items-center justify-between flex-wrap gap-2">
          <div class="flex items-center gap-1.5 flex-wrap font-mono text-[11px] og-tabular">
            <span class="og-surface border px-2 py-0.5 rounded-md">
              主 {{ it.primary_model }} · {{ it.primary_ms }}ms · {{ it.primary_score }}分
            </span>
            <span class="og-muted">vs</span>
            <span class="og-badge-violet px-2 py-0.5 rounded-md font-medium">
              影 {{ it.shadow_model }} · {{ it.shadow_ms }}ms · {{ it.shadow_score }}分
            </span>
            <span
              :class="shadowMsDelta(it) <= 0 ? 'og-badge-success' : 'og-badge-warn'"
              class="px-1.5 py-0.5 rounded text-[10px]"
            >
              Δ{{ shadowMsDelta(it) > 0 ? '+' : '' }}{{ shadowMsDelta(it) }}ms
            </span>
            <span
              :class="shadowCostDelta(it) <= 0 ? 'og-badge-success' : 'og-badge-danger'"
              class="px-1.5 py-0.5 rounded text-[10px]"
            >
              Δ{{ shadowCostDelta(it) >= 0 ? '+' : '-' }}¥{{ Math.abs(shadowCostDelta(it)).toFixed(5) }}
            </span>
            <span :class="(it.shadow_status || 200) === 200 ? 'og-badge-success' : 'og-badge-danger'" class="px-1.5 py-0.5 rounded text-[10px]">
              HTTP {{ it.shadow_status || 200 }}
            </span>
          </div>
          <div class="flex items-center gap-2 shrink-0">
            <span class="og-muted font-mono text-[10px] og-tabular">¥{{ it.primary_cost_cny.toFixed(5) }} / ¥{{ it.shadow_cost_cny.toFixed(5) }}</span>
            <button type="button" @click="toggleShadowExpand(it.id)" class="og-btn-ghost border px-2 py-0.5 rounded text-[10px] cursor-pointer">
              {{ expandedShadowIds[it.id] ? '收起对比' : '查看双栏回复' }}
            </button>
          </div>
        </div>
        <div class="og-muted text-[11px] truncate">Prompt：{{ it.prompt_preview }}</div>
        <div v-if="expandedShadowIds[it.id]" class="og-surface border rounded-lg p-3 space-y-2 text-[11px]">
          <div class="flex items-center justify-between og-muted">
            <span>完整 Prompt：{{ it.prompt_preview }}</span>
            <span v-if="it.created_at" class="font-mono">{{ formatTime(it.created_at) }}</span>
          </div>
          <div class="grid grid-cols-1 md:grid-cols-2 gap-2.5">
            <div class="space-y-1">
              <div class="font-semibold font-mono">主模型回复 · {{ it.primary_model }}</div>
              <div class="og-code border rounded p-2 whitespace-pre-wrap break-all max-h-40 overflow-y-auto">{{ it.primary_preview || '（无内容）' }}</div>
            </div>
            <div class="space-y-1">
              <div class="font-semibold font-mono">影子模型回复 · {{ it.shadow_model }}</div>
              <div class="og-code border rounded p-2 whitespace-pre-wrap break-all max-h-40 overflow-y-auto">{{ it.shadow_preview || '（无内容）' }}</div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <!-- TAB B: End-User Quotas, Cost Tags & Invoice Reconciliation (#6, #7) -->
  <div v-else-if="tab === 'users_invoice'" class="space-y-5">
    <div v-if="!hideGuides" class="og-callout-info rounded-xl p-3.5 space-y-1">
      <div class="font-semibold">使用步骤：管住单个员工预算 & 跟供应商官方账单对账</div>
      <div class="leading-relaxed opacity-90">
        ① <strong>终端用户限额</strong>：多人共用一个应用 Key 时，让客户端在请求头传 <span class="font-mono">X-OmniGate-User: 员工ID</span>，即可按人限制日/月花销与 RPM；传 <span class="font-mono">X-OmniGate-Tags: project:crm</span> 自动出分摊报表。
        <br />② <strong>账单核对</strong>：月末把供应商官方后台的实际扣费填进来，点「核对预览」即可对比网关统计的偏差并定位原因。
      </div>
    </div>
    <div class="og-surface border rounded-xl p-4 space-y-3">
      <div class="flex items-center justify-between">
        <div class="font-semibold">{{ editingEndUserId !== null ? '编辑终端用户限额' : '终端用户级限额管控' }}</div>
        <button v-if="editingEndUserId !== null" type="button" @click="cancelEditEndUser" class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer">取消编辑</button>
      </div>
      <div v-if="canManageApps" class="space-y-3">
        <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
          <div>
            <label class="block og-muted mb-1">用户 ID <span class="og-required">*</span></label>
            <input v-model="endUserForm.user_id" :disabled="editingEndUserId !== null" autocomplete="off" placeholder="emp_1001" class="og-input w-full border rounded-lg px-2.5 py-2 font-mono disabled:opacity-60" />
          </div>
          <div>
            <label class="block og-muted mb-1">显示姓名</label>
            <input v-model="endUserForm.display_name" autocomplete="off" placeholder="张三" class="og-input w-full border rounded-lg px-2.5 py-2" />
          </div>
          <div>
            <label class="block og-muted mb-1">所属部门</label>
            <input v-model="endUserForm.department" autocomplete="off" placeholder="研发部" class="og-input w-full border rounded-lg px-2.5 py-2" />
          </div>
          <div>
            <label class="block og-muted mb-1">日上限 (元)</label>
            <input v-model.number="endUserForm.daily_budget_cny" type="number" min="0" step="1" class="og-input w-full border rounded-lg px-2.5 py-2 font-mono og-tabular" />
          </div>
          <div>
            <label class="block og-muted mb-1">月上限 (元)</label>
            <input v-model.number="endUserForm.monthly_budget_cny" type="number" min="0" step="10" class="og-input w-full border rounded-lg px-2.5 py-2 font-mono og-tabular" />
          </div>
          <div>
            <label class="block og-muted mb-1">独立 RPM</label>
            <input v-model.number="endUserForm.rpm_limit" type="number" min="0" class="og-input w-full border rounded-lg px-2.5 py-2 font-mono og-tabular" />
          </div>
        </div>
        <div class="flex justify-end">
          <button :disabled="v2Busy === 'createEndUser'" @click="createEndUser" class="og-btn-primary px-4 py-1.5 rounded-lg font-medium cursor-pointer disabled:opacity-50">
            {{ v2Busy === 'createEndUser' ? '保存中...' : editingEndUserId !== null ? '保存修改' : '添加限额' }}
          </button>
        </div>
      </div>
      <div v-if="!endUsers.length" class="og-muted py-1">暂未配置终端用户独立限额规则。</div>
      <div v-else class="og-card border rounded-xl overflow-hidden">
        <div class="overflow-x-auto">
          <table class="w-full text-left min-w-[680px] og-tabular">
            <thead class="og-surface og-muted border-b og-border">
              <tr>
                <th class="px-3 py-2 font-medium">用户 / 部门</th>
                <th class="px-3 py-2 font-medium">日额度</th>
                <th class="px-3 py-2 font-medium">月额度</th>
                <th class="px-3 py-2 font-medium text-right">RPM</th>
                <th class="px-3 py-2 font-medium">状态</th>
                <th v-if="canManageApps" class="px-3 py-2 font-medium text-right">操作</th>
              </tr>
            </thead>
            <tbody class="divide-y og-border">
              <tr
                v-for="u in endUsers"
                :key="u.id"
                class="og-row-hover"
                :style="editingEndUserId === u.id ? 'background-color: var(--og-accent-soft)' : ''"
              >
                <td class="px-3 py-2.5">
                  <div class="font-semibold leading-snug">{{ u.display_name || u.user_id }}</div>
                  <div class="flex items-center gap-1.5 mt-0.5 text-[10px]">
                    <span class="font-mono og-muted">{{ u.user_id }}</span>
                    <span v-if="u.department" class="og-surface border px-1.5 py-0 rounded og-muted">{{ u.department }}</span>
                  </div>
                </td>
                <td class="px-3 py-2.5 min-w-[136px]">
                  <div class="font-mono text-[11px] flex items-baseline gap-1" :title="`精确已用：¥${u.used_daily_cny.toFixed(4)}`">
                    <span class="font-semibold">¥{{ u.used_daily_cny.toFixed(2) }}</span>
                    <span class="og-muted text-[10px]">/ {{ u.daily_budget_cny ? `¥${u.daily_budget_cny}` : '∞' }}</span>
                  </div>
                  <div v-if="u.daily_budget_cny > 0" class="w-full h-1.5 rounded-full og-surface overflow-hidden mt-1">
                    <div
                      class="h-full rounded-full transition-all"
                      :class="quotaBarClass(u.used_daily_cny, u.daily_budget_cny)"
                      :style="{ width: `${quotaPct(u.used_daily_cny, u.daily_budget_cny)}%` }"
                    />
                  </div>
                </td>
                <td class="px-3 py-2.5 min-w-[136px]">
                  <div class="font-mono text-[11px] flex items-baseline gap-1" :title="`精确已用：¥${u.used_monthly_cny.toFixed(4)}`">
                    <span class="font-semibold">¥{{ u.used_monthly_cny.toFixed(2) }}</span>
                    <span class="og-muted text-[10px]">/ {{ u.monthly_budget_cny ? `¥${u.monthly_budget_cny}` : '∞' }}</span>
                  </div>
                  <div v-if="u.monthly_budget_cny > 0" class="w-full h-1.5 rounded-full og-surface overflow-hidden mt-1">
                    <div
                      class="h-full rounded-full transition-all"
                      :class="quotaBarClass(u.used_monthly_cny, u.monthly_budget_cny)"
                      :style="{ width: `${quotaPct(u.used_monthly_cny, u.monthly_budget_cny)}%` }"
                    />
                  </div>
                </td>
                <td class="px-3 py-2.5 font-mono text-right">{{ u.rpm_limit || '∞' }}</td>
                <td class="px-3 py-2.5">
                  <span :class="u.enabled ? 'og-badge-success' : 'og-surface og-muted border'" class="px-1.5 py-0.5 rounded text-[10px]">
                    {{ u.enabled ? '启用' : '停用' }}
                  </span>
                </td>
                <td v-if="canManageApps" class="px-3 py-2.5 text-right whitespace-nowrap">
                  <div class="inline-flex items-center gap-1">
                    <button
                      type="button"
                      :disabled="v2Busy !== null"
                      @click="startEditEndUser(u)"
                      class="og-action-link disabled:opacity-50"
                      style="color: var(--og-accent-text)"
                    >
                      编辑
                    </button>
                    <button
                      type="button"
                      :disabled="v2Busy !== null"
                      @click="toggleEndUserEnabled(u)"
                      class="og-action-link og-muted disabled:opacity-50"
                    >
                      {{ u.enabled ? '停用' : '启用' }}
                    </button>
                    <button
                      v-if="u.used_daily_cny > 0 || u.used_monthly_cny > 0"
                      type="button"
                      :disabled="v2Busy !== null"
                      @click="resetEndUserUsage(u)"
                      class="og-action-link disabled:opacity-50"
                      style="color: var(--og-warn-text)"
                    >
                      清零已用
                    </button>
                    <button
                      type="button"
                      :disabled="v2Busy !== null"
                      @click="deleteEndUser(u.id)"
                      class="og-action-link disabled:opacity-50"
                      style="color: var(--og-danger-text)"
                    >
                      删除
                    </button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
      <div class="og-card border rounded-xl p-3.5 space-y-2">
        <div class="font-semibold">近 30 天成本标签分摊（X-OmniGate-Tags / Project）</div>
        <div v-if="!costTags.length" class="og-muted">暂无带标签调用记录（请求头传入 <span class="font-mono">X-OmniGate-Tags: project:crm,env:prod</span>）。</div>
        <div v-for="t in costTags.slice(0, 8)" :key="t.tag" class="flex items-center justify-between text-[11px] og-surface rounded px-2.5 py-1.5">
          <span class="font-mono font-semibold">{{ t.tag }}</span>
          <span class="font-mono">{{ t.requests }}次 · {{ t.tokens.toLocaleString() }} tok · ¥{{ t.cost_cny.toFixed(5) }}</span>
        </div>
      </div>
      <div class="og-card border rounded-xl p-3.5 space-y-2">
        <div class="font-semibold">近 30 天终端用户消费排行（X-OmniGate-User）</div>
        <div v-if="!costUsers.length" class="og-muted">暂无带终端用户标识的调用记录。</div>
        <div v-for="u in costUsers.slice(0, 8)" :key="u.user_id" class="flex items-center justify-between text-[11px] og-surface rounded px-2.5 py-1.5">
          <span class="font-mono font-semibold">{{ u.user_id }}</span>
          <span class="font-mono">{{ u.requests }}次 · {{ u.tokens.toLocaleString() }} tok · ¥{{ u.cost_cny.toFixed(5) }}</span>
        </div>
      </div>
    </div>

    <!-- #7 Invoice Reconciliation -->
    <div class="og-surface border rounded-xl p-4 space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="font-semibold">上游供应商账单核对与偏差诊断</div>
        <div class="flex flex-wrap items-center gap-1.5">
          <span class="og-muted text-[10px]">快捷账期：</span>
          <button
            v-for="rg in [
              { id: 'this_month' as const, label: '本月' },
              { id: 'last_month' as const, label: '上月' },
              { id: '7d' as const, label: '近 7 天' },
              { id: '30d' as const, label: '近 30 天' },
            ]"
            :key="rg.id"
            type="button"
            @click="applyInvoiceRange(rg.id)"
            class="og-btn-ghost border px-2 py-0.5 rounded-md text-[11px] cursor-pointer"
          >
            {{ rg.label }}
          </button>
          <button
            v-if="invoices.length"
            type="button"
            @click="exportInvoicesCsv"
            class="og-badge-accent px-2.5 py-0.5 rounded-md text-[11px] font-medium cursor-pointer ml-1"
          >
            导出对账汇总 CSV
          </button>
        </div>
      </div>
      <div class="space-y-3">
        <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
          <div>
            <label class="block og-muted mb-1">选择供应商</label>
            <select v-model="invoiceForm.provider_name" class="og-input w-full border rounded-lg px-2.5 py-2">
              <option v-for="p in providers" :key="p.id" :value="p.name">{{ p.name }}</option>
            </select>
          </div>
          <div>
            <label class="block og-muted mb-1">账期开始</label>
            <input v-model="invoiceForm.period_start" type="date" class="og-input w-full border rounded-lg px-2.5 py-2 font-mono og-tabular" />
          </div>
          <div>
            <label class="block og-muted mb-1">账期结束</label>
            <input v-model="invoiceForm.period_end" type="date" class="og-input w-full border rounded-lg px-2.5 py-2 font-mono og-tabular" />
          </div>
          <div>
            <label class="block og-muted mb-1">官方实付 (元)</label>
            <input v-model.number="invoiceForm.official_cost_cny" type="number" step="0.01" min="0" class="og-input w-full border rounded-lg px-2.5 py-2 font-mono og-tabular" />
          </div>
          <div class="sm:col-span-2">
            <label class="block og-muted mb-1">对账备注 (可选)</label>
            <input v-model="invoiceForm.note" placeholder="如：含平台优惠券" class="og-input w-full border rounded-lg px-2.5 py-2" />
          </div>
        </div>
        <div class="flex items-center justify-end gap-2">
          <button v-if="allowInvoicePreview" @click="runInvoicePreview" class="og-badge-accent px-3.5 py-1.5 rounded-lg font-medium cursor-pointer">核对预览</button>
          <button v-if="canManageApps" :disabled="v2Busy === 'saveInvoice'" @click="saveInvoice" class="og-btn-primary px-4 py-1.5 rounded-lg font-medium cursor-pointer disabled:opacity-50">
            {{ v2Busy === 'saveInvoice' ? '归档中...' : '归档账单' }}
          </button>
        </div>
      </div>
      <div v-if="invoicePreview" class="og-card border rounded-xl p-3 space-y-2">
        <div class="flex items-center justify-between flex-wrap gap-2">
          <span class="font-semibold">{{ invoicePreview.provider_name }} ({{ invoicePreview.period_start }} ~ {{ invoicePreview.period_end }})</span>
          <span :class="invoicePreview.diff_pct <= 2 ? 'og-badge-success' : 'og-badge-warn'" class="px-2 py-0.5 rounded font-mono">
            偏差 {{ invoicePreview.diff_cny >= 0 ? '+' : '' }}¥{{ invoicePreview.diff_cny.toFixed(4) }} ({{ invoicePreview.diff_pct }}%)
          </span>
        </div>
        <div class="og-muted text-[11px]">
          网关统计：¥{{ invoicePreview.gateway_cost_cny.toFixed(4) }}（{{ invoicePreview.gateway_requests }} 次 / {{ invoicePreview.gateway_tokens.toLocaleString() }} tok） vs 官方账单：¥{{ invoicePreview.official_cost_cny.toFixed(4) }}
          <span v-if="invoicePreview.cached_tokens"> · 缓存命中 {{ invoicePreview.cached_tokens.toLocaleString() }} tok</span>
          <span v-if="invoicePreview.free_tokens_consumed"> · 免费抵扣 {{ invoicePreview.free_tokens_consumed.toLocaleString() }} tok</span>
        </div>
        <div class="text-[11px]">诊断建议：{{ invoicePreview.diagnosis }}</div>
        <div v-if="invoicePreview.by_model && invoicePreview.by_model.length" class="og-surface border rounded-lg p-2 space-y-1">
          <div class="text-[10px] font-semibold og-muted">按模型费用拆分 ({{ invoicePreview.by_model.length }})</div>
          <div v-for="bm in invoicePreview.by_model" :key="bm.logical_model" class="flex items-center justify-between font-mono text-[11px]">
            <span>{{ bm.logical_model }}</span>
            <span>{{ bm.requests }} 次 · {{ bm.tokens.toLocaleString() }} tok · ¥{{ bm.gateway_cost_cny.toFixed(5) }}</span>
          </div>
        </div>
      </div>
      <div v-if="invoices.length" class="space-y-1.5">
        <div v-for="inv in invoices" :key="inv.id" class="og-card border rounded-lg px-3.5 py-2.5 flex items-center justify-between gap-2 flex-wrap">
          <div class="min-w-0 space-y-1">
            <div class="flex items-center gap-2 flex-wrap og-tabular">
              <span class="font-semibold">{{ inv.provider_name }}</span>
              <span class="og-muted font-mono text-[11px]">{{ inv.period_start }} ~ {{ inv.period_end }}</span>
              <span class="font-mono text-[11px]">网关 ¥{{ inv.gateway_cost_cny.toFixed(4) }} vs 官方 ¥{{ inv.official_cost_cny.toFixed(4) }}</span>
              <span
                :class="Math.abs(inv.diff_pct) <= 2 ? 'og-badge-success' : 'og-badge-warn'"
                class="px-1.5 py-0.5 rounded font-mono text-[10px]"
              >
                差额 {{ inv.diff_cny >= 0 ? '+' : '' }}¥{{ inv.diff_cny.toFixed(4) }} ({{ inv.diff_pct }}%)
              </span>
            </div>
            <div v-if="inv.note || inv.diagnosis" class="og-muted text-[11px] flex items-center gap-2 flex-wrap">
              <span v-if="inv.note" class="og-surface border px-1.5 py-0 rounded text-[10px]">备注：{{ inv.note }}</span>
              <span v-if="inv.diagnosis">{{ inv.diagnosis }}</span>
            </div>
          </div>
          <button v-if="canManageApps" @click="removeInvoice(inv.id)" class="og-badge-danger px-2 py-0.5 rounded cursor-pointer shrink-0">删除</button>
        </div>
      </div>
    </div>
  </div>

  <!-- TAB C: Offline Batch Jobs (#9) -->
  <div v-else-if="tab === 'batches'" class="space-y-4">
    <div v-if="!hideGuides" class="og-callout-info rounded-xl p-3.5 space-y-1">
      <div class="font-semibold">使用步骤：一次丢进去几十上百条提问，后台排队自动跑完下载结果</div>
      <div class="leading-relaxed opacity-90">
        选择扣费应用和目标模型，在文本框中<strong>每行写一条 Prompt</strong>，点击「提交批量队列」即可后台并发执行；若勾选「仅低谷时段执行」，遇到高峰期会自动暂停等待低谷折扣时段再跑。完成后可点「下载 JSONL」。
      </div>
    </div>
    <div v-if="allowBatches" ref="batchFormRef" class="og-surface border rounded-xl p-4 space-y-3">
      <div class="font-semibold">创建离线批量推理任务</div>
      <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3 items-end">
        <div>
          <label class="block og-muted mb-1">任务名称</label>
          <input v-model="batchForm.name" autocomplete="off" placeholder="如：夜间客服工单分类" class="og-input w-full border rounded-lg px-2.5 py-2" />
        </div>
        <div>
          <label class="block og-muted mb-1">扣费应用 <span class="og-required">*</span></label>
          <select v-model.number="batchForm.app_id" class="og-input w-full border rounded-lg px-2.5 py-2">
            <option v-if="!apps.length" :value="0">暂无可选应用</option>
            <option v-for="a in apps" :key="a.id" :value="a.id">{{ a.name }}</option>
          </select>
        </div>
        <div>
          <label class="block og-muted mb-1">目标模型 <span class="og-required">*</span></label>
          <input v-model="batchForm.model_name" list="v2-batch-models" autocomplete="off" placeholder="如：deepseek-flash" class="og-input w-full border rounded-lg px-2.5 py-2 font-mono" />
          <datalist id="v2-batch-models">
            <option v-for="m in models" :key="m.model" :value="m.model" />
          </datalist>
        </div>
        <div>
          <label class="block og-muted mb-1">并发数 (1~8)</label>
          <input v-model.number="batchForm.concurrency" type="number" min="1" max="8" class="og-input w-full border rounded-lg px-2.5 py-2 font-mono og-tabular" />
        </div>
        <div class="sm:col-span-2 flex items-center gap-2 pb-2">
          <label class="inline-flex items-center gap-1.5 cursor-pointer shrink-0">
            <input v-model="batchForm.off_peak_only" type="checkbox" /> 仅低谷时段执行（高峰自动暂停等待折扣时段）
          </label>
        </div>
      </div>
      <div class="space-y-1">
        <div class="flex items-center justify-between gap-2 flex-wrap">
          <label class="og-muted">批量输入列表（每行 1 条 Prompt，当前共 <span class="font-mono font-semibold" style="color: var(--og-accent-text)">{{ batchPromptCount }}</span> 条）*</label>
          <label class="og-btn-ghost border px-2.5 py-0.5 rounded-lg text-[11px] cursor-pointer">
            从 .txt 导入
            <input type="file" accept=".txt,text/plain" @change="handleBatchFileUpload" class="hidden" />
          </label>
        </div>
        <textarea v-model="batchForm.prompts_text" rows="4" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
      </div>
      <div class="flex items-center justify-between">
        <button @click="loadTab('batches')" class="og-btn-ghost px-3 py-1.5 rounded-lg border cursor-pointer">刷新进度</button>
        <button
          @click="createBatch"
          :disabled="submittingBatch || !apps.length || !batchForm.app_id || !batchForm.model_name.trim() || batchPromptCount === 0"
          class="og-btn-primary px-4 py-1.5 rounded-lg cursor-pointer disabled:opacity-50"
        >
          {{ submittingBatch ? '提交中...' : `提交批量队列 (${batchPromptCount} 条)` }}
        </button>
      </div>
    </div>

    <div class="space-y-2.5">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="font-semibold og-tabular">
          批量任务队列 ({{ batchStatusFilter === 'all' ? batches.length : `${filteredBatches.length} / ${batches.length}` }})
        </div>
        <div class="flex flex-wrap items-center gap-2">
          <div v-if="batches.length" class="inline-flex items-center gap-1 flex-wrap">
            <button
              v-for="st in [
                { id: 'all' as const, label: `全部 (${batchStatusCounts.all})` },
                { id: 'active' as const, label: `进行中 (${batchStatusCounts.active})` },
                { id: 'completed' as const, label: `已完成 (${batchStatusCounts.completed})` },
                { id: 'failed' as const, label: `失败·已取消 (${batchStatusCounts.failed})` },
              ]"
              :key="st.id"
              type="button"
              @click="batchStatusFilter = st.id"
              :class="batchStatusFilter === st.id ? 'og-seg-active' : 'og-btn-ghost'"
              class="px-2 py-0.5 rounded-md border text-[11px] cursor-pointer og-tabular"
            >
              {{ st.label }}
            </button>
          </div>
          <label class="inline-flex items-center gap-1.5 og-muted text-[11px] cursor-pointer select-none">
            <input v-model="batchAutoRefresh" type="checkbox" />
            <span>自动刷新 (3s)</span>
          </label>
        </div>
      </div>
      <div v-if="loadingTab && !batches.length" class="space-y-2">
        <div v-for="n in 2" :key="n" class="og-skeleton h-16 rounded-xl" />
      </div>
      <div v-else-if="!batches.length" class="og-surface border rounded-xl p-6 text-center og-muted">暂无离线批量任务。</div>
      <div v-else-if="!filteredBatches.length" class="og-surface border rounded-xl p-5 text-center og-muted space-y-2">
        <div>当前状态筛选下暂无批量任务</div>
        <button type="button" @click="batchStatusFilter = 'all'" class="og-btn-ghost border px-2.5 py-1 rounded-lg text-[11px] cursor-pointer">
          显示全部
        </button>
      </div>
      <div v-for="b in filteredBatches" :key="b.batch_id" class="og-card border rounded-xl px-4 py-3 space-y-2.5">
        <div class="flex items-center justify-between gap-3 flex-wrap">
          <div class="space-y-1.5 min-w-0 flex-1">
            <div class="flex items-center gap-2 flex-wrap">
              <span
                :class="b.status === 'completed' ? 'og-badge-success' : b.status === 'failed' || b.status === 'cancelled' ? 'og-badge-danger' : 'og-badge-warn'"
                class="px-2 py-0.5 rounded font-medium text-[10px] inline-flex items-center gap-1"
              >
                <span v-if="b.status === 'running'" class="w-1.5 h-1.5 rounded-full bg-amber-500 animate-pulse" />
                <span>{{ BATCH_STATUS_LABELS[b.status] || b.status }}</span>
              </span>
              <span class="font-semibold">{{ b.name }}</span>
              <span class="og-muted font-mono">{{ b.batch_id }} · {{ b.model_name }}</span>
              <span v-if="b.off_peak_only" class="og-badge-accent px-1.5 py-0.5 rounded text-[10px]">低谷折扣调度</span>
            </div>
            <div class="og-muted text-[11px] font-mono og-tabular">
              进度：{{ b.completed_items }}/{{ b.total_items }} 成功（{{ b.failed_items }} 失败 · {{ batchProgressPct(b) }}%） · {{ b.total_tokens.toLocaleString() }} tok · ¥{{ b.total_cost_cny.toFixed(5) }}
            </div>
            <div class="og-surface-2 w-full max-w-md h-2 rounded-full overflow-hidden flex">
              <div
                class="h-full bg-emerald-500 transition-all duration-300"
                :style="{ width: `${batchSuccessPct(b)}%` }"
                :title="`成功 ${b.completed_items} 条`"
              />
              <div
                class="h-full bg-rose-500 transition-all duration-300"
                :style="{ width: `${batchFailedPct(b)}%` }"
                :title="`失败 ${b.failed_items} 条`"
              />
            </div>
            <div v-if="b.error_message" class="text-[11px]" style="color: var(--og-warn-text)">{{ b.error_message }}</div>
          </div>
          <div class="flex items-center gap-1.5 flex-wrap shrink-0">
            <button
              v-if="b.status === 'completed' || b.status === 'failed' || b.status === 'cancelled' || (b.completed_items + b.failed_items) > 0"
              type="button"
              @click="togglePreviewBatchResults(b)"
              :class="expandedBatchId === b.batch_id ? 'og-seg-active' : 'og-btn-ghost border'"
              class="px-2.5 py-1 rounded-lg cursor-pointer"
            >
              {{ loadingBatchResultId === b.batch_id ? '加载中...' : expandedBatchId === b.batch_id ? '收起结果' : '预览结果' }}
            </button>
            <button
              v-if="allowBatches"
              type="button"
              @click="reuseBatchConfig(b)"
              class="og-btn-ghost border px-2.5 py-1 rounded-lg cursor-pointer"
            >
              复用配置新建
            </button>
            <button
              v-if="b.status === 'completed' || ((b.status === 'failed' || b.status === 'cancelled') && (b.completed_items + b.failed_items) > 0)"
              @click="downloadBatchJsonl(b.batch_id)"
              class="og-badge-accent px-2.5 py-1 rounded-lg cursor-pointer"
            >
              {{ b.status === 'completed' ? '下载 JSONL' : '下载已完成结果' }}
            </button>
            <button
              v-if="allowBatches && (b.status === 'queued' || b.status === 'paused_peak')"
              type="button"
              :disabled="v2Busy !== null"
              @click="runBatchNow(b.batch_id)"
              class="og-badge-success px-2.5 py-1 rounded-lg cursor-pointer disabled:opacity-50"
            >
              {{ v2Busy === `runBatch:${b.batch_id}` ? '执行中...' : '立即执行' }}
            </button>
            <button v-if="allowBatches && (b.status === 'queued' || b.status === 'running' || b.status === 'paused_peak')" @click="cancelBatch(b.batch_id)" class="og-badge-danger px-2.5 py-1 rounded-lg cursor-pointer">取消</button>
            <button v-if="allowBatches && (b.status === 'completed' || b.status === 'failed' || b.status === 'cancelled')" @click="removeBatch(b.batch_id)" class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer">删除</button>
          </div>
        </div>

        <!-- Inline Batch Results Preview Viewer (R3-UE-08) -->
        <div v-if="expandedBatchId === b.batch_id" class="border-t og-border pt-2.5 space-y-2">
          <div class="flex flex-wrap items-center justify-between gap-2 text-[11px]">
            <div class="flex items-center gap-1.5">
              <button
                type="button"
                @click="batchResultFilter = 'all'"
                :class="batchResultFilter === 'all' ? 'og-seg-active' : 'og-btn-ghost'"
                class="px-2 py-0.5 rounded-md border cursor-pointer og-tabular"
              >
                全部 ({{ batchAllResults(b.batch_id).length }})
              </button>
              <button
                type="button"
                @click="batchResultFilter = 'failed'"
                :class="batchResultFilter === 'failed' ? 'og-seg-active' : 'og-btn-ghost'"
                class="px-2 py-0.5 rounded-md border cursor-pointer og-tabular"
              >
                仅看失败 ({{ batchFailedResultsCount(b.batch_id) }})
              </button>
            </div>
            <span v-if="batchFilteredTotalCount(b.batch_id) > 50" class="og-muted text-[10px]">
              仅预览前 50 条（共 {{ batchFilteredTotalCount(b.batch_id) }} 条），完整内容请点击「下载 JSONL」
            </span>
          </div>
          <div v-if="loadingBatchResultId === b.batch_id" class="og-skeleton h-16 rounded-lg" />
          <div v-else-if="!batchPreviewRows(b.batch_id).length" class="og-surface border rounded-lg p-3 text-center og-muted text-[11px]">
            {{ batchAllResults(b.batch_id).length ? '无失败条目' : '暂无可预览结果条目' }}
          </div>
          <div v-else class="max-h-72 overflow-y-auto space-y-1.5 pr-1">
            <div
              v-for="(item, rIdx) in batchPreviewRows(b.batch_id)"
              :key="item.custom_id + '-' + rIdx"
              class="og-surface border rounded-lg px-3 py-2 space-y-1 text-[11px]"
            >
              <div class="flex items-center justify-between gap-2 flex-wrap">
                <div class="flex items-center gap-1.5 font-mono">
                  <span class="font-semibold">{{ item.custom_id }}</span>
                  <span
                    :class="item.status === 'ok' ? 'og-badge-success' : item.status === 'cancelled' ? 'og-surface border og-muted' : 'og-badge-danger'"
                    class="px-1.5 py-0 rounded text-[10px]"
                  >
                    {{ item.status === 'ok' ? '成功' : item.status === 'cancelled' ? '已取消' : '失败' }}
                  </span>
                  <span v-if="item.cost_cny !== undefined" class="og-muted text-[10px] og-tabular">
                    ¥{{ Number(item.cost_cny).toFixed(6) }}
                  </span>
                  <span v-if="item.prompt_tokens || item.completion_tokens" class="og-muted text-[10px] og-tabular">
                    {{ (item.prompt_tokens || 0) + (item.completion_tokens || 0) }} tok
                  </span>
                </div>
                <button
                  type="button"
                  @click="copyResultText(item.status === 'ok' ? (item.content || '') : (item.error || item.status), item.custom_id)"
                  class="og-action-link text-[10px] og-muted"
                >
                  复制{{ item.status === 'ok' ? '回复' : '错误' }}
                </button>
              </div>
              <div
                v-if="item.status === 'ok'"
                class="og-code border rounded px-2 py-1.5 font-mono text-[10px] whitespace-pre-wrap break-all max-h-24 overflow-y-auto"
              >
                {{ item.content || '（空回复）' }}
              </div>
              <div
                v-else
                class="og-badge-danger rounded px-2 py-1 font-mono text-[10px] break-all"
              >
                {{ item.error || '任务条目未完成或已取消' }}
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <!-- TAB D: Config Snapshots Rollback & Replay Capture (#10, #8) -->
  <div v-else-if="tab === 'snapshots'" class="space-y-5">
    <div v-if="!hideGuides" class="og-callout-info rounded-xl p-3.5 space-y-1">
      <div class="font-semibold">这个页面用来干什么？</div>
      <div class="leading-relaxed opacity-90">
        ① <strong>日志完整重放开关</strong>：开启后，去左侧「审计日志」点任意一条日志 → 点「回放到在线调试」，就能 1:1 还原完整多轮对话现场。
        <br />② <strong>配置快照 & 回滚</strong>：改插件或路由规则前先点「立即打快照」，万一改坏了随时点「对比 Diff」和「一键回滚」秒级恢复。
      </div>
    </div>
    <div class="og-surface border rounded-xl p-4 space-y-3">
      <div class="flex items-center justify-between gap-2 flex-wrap">
        <div>
          <div class="font-semibold">审计日志完整请求重放捕获开关 (#8)</div>
          <div class="og-muted text-[11px]">开启后自动脱敏保存完整多轮上下文，在「审计日志详情」点击「回放到在线调试」即可 1:1 还原现场。</div>
        </div>
        <div class="flex items-center gap-2">
          <span :class="replayCfg.enabled ? 'og-badge-success' : 'og-surface og-muted border'" class="px-1.5 py-0.5 rounded text-[10px]">
            {{ replayCfg.enabled ? '已启用' : '已关闭' }}
          </span>
          <button
            type="button"
            role="switch"
            :aria-checked="replayCfg.enabled"
            aria-label="启用请求重放捕获"
            :disabled="!canManagePlugins"
            @click="canManagePlugins && (replayCfg.enabled = !replayCfg.enabled)"
            :data-on="String(replayCfg.enabled)"
            class="og-switch-sm disabled:opacity-60"
          >
            <span class="og-switch-sm-knob" />
          </button>
        </div>
      </div>
      <div class="flex items-center gap-4 flex-wrap">
        <label class="inline-flex items-center gap-1.5 cursor-pointer"><input v-model="replayCfg.mask_pii" :disabled="!canManagePlugins" type="checkbox" /> 自动脱敏手机号/邮箱/API密钥</label>
        <div class="flex items-center gap-1.5">
          <span class="og-muted">单条上限(字节)</span>
          <input v-model.number="replayCfg.max_bytes" :disabled="!canManagePlugins" type="number" step="1024" min="1024" max="65536" class="og-input w-28 border rounded-lg px-2 py-1 font-mono" />
        </div>
        <button v-if="canManagePlugins" :disabled="v2Busy === 'saveReplay' || !replayCfgLoaded" @click="saveReplayCfg" class="og-btn-primary px-3 py-1 rounded-lg cursor-pointer disabled:opacity-50">
          {{ v2Busy === 'saveReplay' ? '保存中...' : '保存捕获策略' }}
        </button>
      </div>
    </div>

    <div class="og-surface border rounded-xl p-4 space-y-3">
      <div class="font-semibold">核心配置版本快照与一键回滚（插件 + 路由规则 + Prompt 模板，保留近 20 版）</div>
      <div v-if="canManagePlugins" class="flex items-center gap-2">
        <input v-model="snapSummary" placeholder="快照备注（如：上线大促降级规则前备份）" class="og-input flex-1 border rounded-lg px-2.5 py-1.5" />
        <button :disabled="v2Busy === 'createSnapshot'" @click="createSnapshot" class="og-btn-primary px-4 py-1.5 rounded-lg cursor-pointer shrink-0 disabled:opacity-50">
          {{ v2Busy === 'createSnapshot' ? '生成中...' : '立即打快照' }}
        </button>
      </div>
      <div v-if="loadingTab && !snapshots.length" class="space-y-2">
        <div v-for="n in 2" :key="n" class="og-skeleton h-14 rounded-xl" />
      </div>
      <div v-else-if="!snapshots.length" class="og-muted py-2">暂无版本快照。修改路由规则或点击「立即打快照」即可自动留存版本。</div>
      <div v-else class="relative pl-5 space-y-3">
        <div class="absolute left-[7px] top-4 bottom-4 w-px bg-[var(--og-border-strong)]" aria-hidden="true" />
        <div
          v-for="(s, sIdx) in snapshots"
          :key="s.id"
          :class="activeDiff?.snapshotId === s.id ? 'og-card-selected' : ''"
          class="relative og-card border rounded-xl px-4 py-3 space-y-3"
        >
          <span
            class="absolute -left-[18px] top-4 w-2.5 h-2.5 rounded-full ring-2 ring-[var(--og-surface)]"
            :class="sIdx === 0 || activeDiff?.snapshotId === s.id ? 'bg-[var(--og-accent)]' : 'bg-[var(--og-border-strong)]'"
            aria-hidden="true"
          />
          <div class="flex items-center justify-between gap-2 flex-wrap">
            <div>
              <div class="flex items-center gap-1.5 flex-wrap">
                <span class="og-badge-accent px-2 py-0.5 rounded font-mono font-semibold">{{ s.version_tag }}</span>
                <span v-if="sIdx === 0" class="og-badge-success px-1.5 py-0.5 rounded text-[10px] font-medium">最新</span>
                <span class="font-semibold">{{ s.change_summary }}</span>
              </div>
              <div class="og-muted text-[11px] mt-0.5 og-tabular">
                操作人：{{ s.actor_username }} · 插件 {{ s.plugin_count }} / 规则 {{ s.rule_count }} / 模板 {{ s.prompt_count }} · {{ formatTime(s.created_at) }}
              </div>
            </div>
            <div class="flex items-center gap-1.5">
              <button v-if="allowDiffSnapshots" type="button" @click="viewDiff(s)" class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer">
                {{ activeDiff?.snapshotId === s.id ? '收起 Diff' : '对比 Diff' }}
              </button>
              <button
                v-if="allowRollbackSnapshots"
                type="button"
                :disabled="v2Busy !== null"
                @click="rollbackSnap(s)"
                class="og-badge-warn px-2.5 py-1 rounded-lg cursor-pointer disabled:opacity-50"
              >
                {{
                  v2Busy === `rollbackCheck:${s.id}`
                    ? '检查差异...'
                    : v2Busy === `rollback:${s.id}`
                      ? '回滚中...'
                      : '一键回滚'
                }}
              </button>
            </div>
          </div>

          <!-- Flattened Diff Viewer with Section Tabs & Color-Coded Left Borders (R3-UI-07 + R3-UE-09) -->
          <div v-if="activeDiff && activeDiff.snapshotId === s.id" class="border-t og-border pt-3 space-y-2.5">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span class="font-semibold text-[11px]">与快照 {{ activeDiff.version }} 的实时差异：共 {{ activeDiff.changed_count }} 处变更</span>
              <div class="flex flex-wrap items-center gap-1.5">
                <template v-if="activeDiff.changed_count > 0">
                  <button
                    v-for="tabSec in [
                      { id: 'all' as const, label: `全部 (${diffSectionCounts.all})` },
                      { id: 'plugin' as const, label: `插件 (${diffSectionCounts.plugin})` },
                      { id: 'routing_rule' as const, label: `路由 (${diffSectionCounts.routing_rule})` },
                      { id: 'prompt' as const, label: `模板 (${diffSectionCounts.prompt})` },
                    ]"
                    :key="tabSec.id"
                    type="button"
                    @click="diffSectionFilter = tabSec.id"
                    :class="diffSectionFilter === tabSec.id ? 'og-seg-active' : 'og-btn-ghost'"
                    class="px-2 py-0.5 rounded-md border text-[10px] cursor-pointer og-tabular"
                  >
                    {{ tabSec.label }}
                  </button>
                </template>
                <button type="button" @click="activeDiff = null" class="og-btn-ghost px-2 py-0.5 rounded border text-[10px] cursor-pointer">收起</button>
              </div>
            </div>
            <div v-if="!activeDiff.changed_count" class="og-muted text-[11px]">当前线上配置与该快照完全一致。</div>
            <div v-else-if="!filteredDiffChanges.length" class="og-muted text-[11px]">该分类下无差异项。</div>
            <div v-else class="divide-y og-border">
              <div v-for="(c, idx) in filteredDiffChanges" :key="idx" class="py-2.5 first:pt-0 last:pb-0 space-y-1.5">
                <div class="flex items-center gap-2 font-mono text-[11px] flex-wrap">
                  <span
                    :class="
                      diffChangeKind(c) === 'added'
                        ? 'og-badge-success'
                        : diffChangeKind(c) === 'removed'
                          ? 'og-badge-danger'
                          : 'og-badge-warn'
                    "
                    class="px-1.5 py-0.5 rounded text-[10px]"
                  >
                    {{ diffChangeKind(c) === 'added' ? '线上新增' : diffChangeKind(c) === 'removed' ? '快照独有' : '配置变更' }}
                  </span>
                  <span class="og-surface border px-1.5 py-0 rounded text-[10px] og-muted">{{ diffSectionLabel(c.section) }}</span>
                  <span class="font-semibold">{{ c.name }}</span>
                </div>
                <div class="grid grid-cols-1 md:grid-cols-2 gap-2.5 text-[10px]">
                  <div class="space-y-1">
                    <div class="font-medium" style="color: var(--og-accent-text)">快照版本（回滚后将恢复为）</div>
                    <pre
                      class="og-code border rounded-lg p-2 font-mono overflow-x-auto max-h-36"
                      style="border-left: 3px solid var(--og-accent)"
                    >{{ formatDiffVal(c.snapshot) }}</pre>
                  </div>
                  <div class="space-y-1">
                    <div class="font-medium" style="color: var(--og-warn-text)">当前线上版本</div>
                    <pre
                      class="og-code border rounded-lg p-2 font-mono overflow-x-auto max-h-36"
                      style="border-left: 3px solid var(--og-warn-text)"
                    >{{ formatDiffVal(c.current) }}</pre>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
