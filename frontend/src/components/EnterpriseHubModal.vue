<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import EnterpriseGovernanceV2Tabs, { type V2Tab } from './EnterpriseGovernanceV2Tabs.vue'
import {
  api,
  type AnomalyFrozenItem,
  type ApprovalRequestItem,
  type DepartmentBudgetItem,
  type McpServerItem,
  type ModelSummaryItem,
  type OtelConfigItem,
  type ProviderItem,
  type QualityEvalConfig,
  type QualityEvalItem,
  type QualityModelSummary,
  type RoutingRuleItem,
  type SsoConfigItem,
  type SsoPreset,
  type VirtualKeyItem,
} from '../api/client'

export type HubTab =
  | 'routing'
  | 'adaptive_shadow'
  | 'finops'
  | 'users_invoice'
  | 'approvals'
  | 'quality'
  | 'batches'
  | 'mcp'
  | 'snapshots'
  | 'sso_otel'

const props = defineProps<{
  apps: VirtualKeyItem[]
  models: ModelSummaryItem[]
  providers: ProviderItem[]
  canManagePlugins: boolean
  canManageApps: boolean
  canManageRbac: boolean
  canManageBatches?: boolean
  canSubmitApprovals?: boolean
  canPreviewInvoices?: boolean
  canDiffSnapshots?: boolean
  canRollbackSnapshots?: boolean
  gatewayOrigin: string
  formatTime: (iso: string | null) => string
  initialTab?: HubTab
  confirmAction?: (opts: {
    title: string
    message: string
    detail?: string
    confirmText?: string
    tone?: 'danger' | 'warn' | 'primary'
  }) => Promise<boolean>
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'toast', msg: string, tone?: 'success' | 'error' | 'warn' | 'info'): void
  (e: 'copy', text: string, label: string): void
  (e: 'pending-change', count: number): void
  (e: 'refresh-apps'): void
}>()

const activeTab = ref<HubTab>(props.initialTab || 'routing')
const busy = ref(false)
const actionBusy = ref<string | null>(null)
const guidesHidden = ref(
  typeof window !== 'undefined' && window.localStorage.getItem('omnigate_hub_guides_hidden') === '1'
)
function toggleGuidesHidden() {
  guidesHidden.value = !guidesHidden.value
  if (typeof window !== 'undefined') {
    window.localStorage.setItem('omnigate_hub_guides_hidden', guidesHidden.value ? '1' : '0')
  }
}
const copiedRedirectUri = ref(false)
let copiedRedirectTimer: ReturnType<typeof setTimeout> | null = null
function copyRedirectUri() {
  if (!ssoForm.value.redirect_uri) return
  emit('copy', ssoForm.value.redirect_uri, 'SSO 回调地址')
  copiedRedirectUri.value = true
  if (copiedRedirectTimer) clearTimeout(copiedRedirectTimer)
  copiedRedirectTimer = setTimeout(() => {
    copiedRedirectUri.value = false
    copiedRedirectTimer = null
  }, 1500)
}

async function askHubConfirm(opts: {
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
const BUDGET_PERIOD_LABELS: Record<string, string> = {
  daily: '按日重置',
  monthly: '按月重置',
  total: '累计总额',
}

const NAV_GROUPS: { group: string; items: { id: HubTab; label: string; desc: string }[] }[] = [
  {
    group: '智能调度与高可用',
    items: [
      { id: 'routing', label: '规则路由 & 异常熔断', desc: '按条件分流、多级降级与防死循环解封' },
      { id: 'adaptive_shadow', label: '动态路由 & 影子对比', desc: '延迟健康分调权、新模型无感镜像评测' },
    ],
  },
  {
    group: '成本治理 (FinOps)',
    items: [
      { id: 'finops', label: '部门预算池 & 周报', desc: '同部门共享硬封顶、耗尽预测与发报表' },
      { id: 'users_invoice', label: '终端用户 & 账单核对', desc: '单员工日/月限额、标签分摊与官方对账' },
      { id: 'approvals', label: '自助申请 & 审批流', desc: '申请开通模型/提额，批准后自动生效' },
    ],
  },
  {
    group: '质量、批量与工具',
    items: [
      { id: 'quality', label: '线上质量抽检', desc: '抽样自动打分，模型变傻/拒答及时告警' },
      { id: 'batches', label: '离线批量任务', desc: '批量跑 Prompt、支持低谷折扣时段执行' },
      { id: 'mcp', label: 'MCP 工具网关', desc: '托管外部 MCP、白名单管控与统一审计' },
    ],
  },
  {
    group: '安全与运维工程',
    items: [
      { id: 'snapshots', label: '配置快照 & 回滚', desc: '改坏配置一键回滚、日志完整重放开关' },
      { id: 'sso_otel', label: '企业 SSO & OTel', desc: '飞书/钉钉/OIDC 单点登录与链路导出' },
    ],
  },
]

// #3 & #4 Routing Rules + Anomaly Frozen
const routingRules = ref<RoutingRuleItem[]>([])
const frozenApps = ref<AnomalyFrozenItem[]>([])
const editingRuleId = ref<number | null>(null)
const ruleForm = ref({
  name: '',
  priority: 10,
  match_model: '*',
  match_department: '',
  match_app_id: null as number | null,
  min_chars: 0,
  require_tools: false,
  require_media: false,
  target_models_text: '',
})

const rightPaneRef = ref<HTMLDivElement | null>(null)
const rejectingApprovalId = ref<number | null>(null)
const rejectReasonDraft = ref('')
const expandedQualityIds = ref<Record<number, boolean>>({})
const REPORT_SCHEDULE_LABELS: Record<string, string> = {
  none: '手动发送',
  weekly: '每周自动发',
  monthly: '每月自动发',
}

function toggleQualityExpand(id: number) {
  expandedQualityIds.value = { ...expandedQualityIds.value, [id]: !expandedQualityIds.value[id] }
}

// #5 Department Budgets & FinOps
const deptBudgets = ref<DepartmentBudgetItem[]>([])
const editingDeptId = ref<number | null>(null)
const deptForm = ref({
  department: '',
  budget_cny: 500,
  soft_budget_pct: 0,
  downgrade_model: '',
  budget_period: 'monthly' as 'daily' | 'monthly' | 'total',
  owner_email: '',
  report_schedule: 'weekly' as 'none' | 'weekly' | 'monthly',
})

// #6 Approvals
const approvals = ref<ApprovalRequestItem[]>([])
const canReviewApprovals = ref(false)
const approvalForm = ref({
  request_type: 'model_grant' as 'model_grant' | 'budget_increase',
  app_id: 0,
  selected_models: [] as string[],
  requested_budget_cny: 100,
  reason: '',
})

// #9 Quality Eval
const qualityConfig = ref<QualityEvalConfig>({
  enabled: false,
  sample_rate: 0.05,
  judge_model: 'heuristic',
  min_score_alert: 3.0,
})
const qualityItems = ref<QualityEvalItem[]>([])
const qualityByModel = ref<QualityModelSummary[]>([])
const manualEvalForm = ref({
  logical_model: '',
  prompt: '请用三句话介绍量子计算的核心原理。',
  response: '量子计算利用量子比特的叠加态和纠缠态进行并行计算，能够在特定问题上显著超越经典计算机。',
})

// #10 MCP Gateway
const mcpServers = ref<McpServerItem[]>([])
const editingMcpId = ref<number | null>(null)
const mcpForm = ref({
  name: '',
  title: '',
  upstream_url: '',
  transport: 'streamable_http',
  auth_header: '',
  allowed_tools_text: '*',
})

// #7 SSO & #8 OTel
const ssoPresets = ref<Record<string, SsoPreset>>({})
const ssoForm = ref<SsoConfigItem>({
  enabled: false,
  configured: false,
  provider_type: 'oidc',
  display_name: '企业 OIDC 单点登录',
  client_id: '',
  client_secret: '',
  authorize_url: '',
  token_url: '',
  userinfo_url: '',
  redirect_uri: `${(props.gatewayOrigin || (typeof window !== 'undefined' ? window.location.origin : 'http://127.0.0.1:8080')).replace(/\/+$/, '')}/api/auth/sso/callback`,
  scope: 'openid profile email',
  default_role: 'developer',
  auto_create_user: true,
})
const otelForm = ref<OtelConfigItem>({
  enabled: false,
  endpoint: '',
  service_name: 'omnigate-gateway',
  headers: '',
  exported_spans: 0,
  export_errors: 0,
  last_error: '',
})

const pendingCount = computed(() => approvals.value.filter((a) => a.status === 'pending').length)

// R2-UE-10: Live search & status filters for Routing Rules, Approvals, and Quality Eval
const ruleStatusFilter = ref<'all' | 'enabled' | 'disabled'>('all')
const ruleSearchQuery = ref('')

// R7-UE-06: Collapsible Routing Rule Hit Simulator (¥0 dry-run)
const ruleSimOpen = ref(false)
const ruleSimForm = ref({
  model: 'auto-route',
  department: '',
  app_id: null as number | null,
  chars: 120,
  has_tools: false,
  has_media: false,
})

const sortedRoutingRules = computed(() =>
  [...routingRules.value].sort((a, b) => (a.priority - b.priority) || (a.id - b.id))
)

const ruleSimEvaluation = computed(() => {
  const simModel = ruleSimForm.value.model.trim().toLowerCase()
  const selectedApp =
    ruleSimForm.value.app_id !== null
      ? props.apps.find((a) => a.id === ruleSimForm.value.app_id) || null
      : null
  const effectiveDept = (ruleSimForm.value.department.trim() || selectedApp?.department || '').toLowerCase()
  const simChars = Math.max(0, Number(ruleSimForm.value.chars) || 0)

  let winner: RoutingRuleItem | null = null
  const verdictById: Record<number, 'matched' | 'preempted' | 'unmatched' | 'disabled'> = {}
  const preemptedByName: Record<number, string> = {}
  let preemptedCount = 0

  for (const r of sortedRoutingRules.value) {
    if (!r.enabled) {
      verdictById[r.id] = 'disabled'
      continue
    }
    const ruleModel = (r.match_model || '*').trim().toLowerCase()
    const modelOk = !ruleModel || ruleModel === '*' || ruleModel === simModel
    const ruleDept = (r.match_department || '').trim().toLowerCase()
    const deptOk = !ruleDept || ruleDept === effectiveDept
    const appOk = r.match_app_id == null || r.match_app_id === ruleSimForm.value.app_id
    const charsOk = !(r.min_chars > 0) || simChars >= r.min_chars
    const toolsOk = !r.require_tools || ruleSimForm.value.has_tools
    const mediaOk = !r.require_media || ruleSimForm.value.has_media

    if (modelOk && deptOk && appOk && charsOk && toolsOk && mediaOk) {
      if (!winner) {
        winner = r
        verdictById[r.id] = 'matched'
      } else {
        verdictById[r.id] = 'preempted'
        preemptedByName[r.id] = winner.name
        preemptedCount++
      }
    } else {
      verdictById[r.id] = 'unmatched'
    }
  }

  return { winner, verdictById, preemptedByName, preemptedCount }
})

const ruleStatusCounts = computed(() => {
  let enabled = 0
  let disabled = 0
  for (const r of routingRules.value) {
    if (r.enabled) enabled++
    else disabled++
  }
  return { all: routingRules.value.length, enabled, disabled }
})

const filteredRoutingRules = computed(() => {
  const q = ruleSearchQuery.value.trim().toLowerCase()
  return sortedRoutingRules.value.filter((r) => {
    if (ruleStatusFilter.value === 'enabled' && !r.enabled) return false
    if (ruleStatusFilter.value === 'disabled' && r.enabled) return false
    if (!q) return true
    const appName = r.match_app_id ? props.apps.find((a) => a.id === r.match_app_id)?.name || '' : ''
    return (
      (r.name || '').toLowerCase().includes(q) ||
      (r.match_model || '').toLowerCase().includes(q) ||
      (r.match_department || '').toLowerCase().includes(q) ||
      appName.toLowerCase().includes(q) ||
      (r.target_models || []).some((m) => m.toLowerCase().includes(q))
    )
  })
})

function routingRuleIndex(ruleId: number): number {
  return sortedRoutingRules.value.findIndex((x) => x.id === ruleId)
}

async function moveRoutingRule(r: RoutingRuleItem, direction: -1 | 1) {
  if (actionBusy.value) return
  const list = sortedRoutingRules.value
  const idx = list.findIndex((x) => x.id === r.id)
  const targetIdx = idx + direction
  if (idx < 0 || targetIdx < 0 || targetIdx >= list.length) return
  const neighbor = list[targetIdx]

  let nextSelfPriority = neighbor.priority
  let nextNeighborPriority = r.priority
  if (r.priority === neighbor.priority) {
    if (direction === -1) {
      if (r.priority > 1) {
        nextSelfPriority = r.priority - 1
        nextNeighborPriority = neighbor.priority
      } else {
        nextSelfPriority = 1
        nextNeighborPriority = 2
      }
    } else {
      if (r.priority < 999) {
        nextSelfPriority = r.priority + 1
        nextNeighborPriority = neighbor.priority
      } else {
        nextSelfPriority = 999
        nextNeighborPriority = 998
      }
    }
  }

  actionBusy.value = `moveRule:${r.id}`
  try {
    const tasks: Promise<unknown>[] = [api.updateRoutingRule(r.id, { priority: nextSelfPriority })]
    if (nextNeighborPriority !== neighbor.priority) {
      tasks.push(api.updateRoutingRule(neighbor.id, { priority: nextNeighborPriority }))
    }
    await Promise.all(tasks)
    emit('toast', `已调整规则「${r.name}」优先级为 P${nextSelfPriority}`, 'success')
    await loadTabData('routing')
  } catch (e) {
    emit('toast', `调整优先级失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

const hasRoutingFilter = computed(() => ruleStatusFilter.value !== 'all' || ruleSearchQuery.value.trim().length > 0)
function resetRoutingFilters() {
  ruleStatusFilter.value = 'all'
  ruleSearchQuery.value = ''
}

const approvalStatusFilter = ref<'pending' | 'approved' | 'rejected' | 'all'>('all')
const approvalSearchQuery = ref('')

const approvalStatusCounts = computed(() => {
  let pending = 0
  let approved = 0
  let rejected = 0
  for (const a of approvals.value) {
    if (a.status === 'pending') pending++
    else if (a.status === 'approved') approved++
    else if (a.status === 'rejected') rejected++
  }
  return { pending, approved, rejected, all: approvals.value.length }
})

const filteredApprovals = computed(() => {
  const q = approvalSearchQuery.value.trim().toLowerCase()
  return approvals.value.filter((a) => {
    if (approvalStatusFilter.value !== 'all' && a.status !== approvalStatusFilter.value) return false
    if (!q) return true
    return (
      (a.app_name || '').toLowerCase().includes(q) ||
      (a.applicant_username || '').toLowerCase().includes(q) ||
      (a.reason || '').toLowerCase().includes(q) ||
      (a.requested_models || []).some((m) => m.toLowerCase().includes(q)) ||
      (a.reviewer_username || '').toLowerCase().includes(q) ||
      (a.review_note || '').toLowerCase().includes(q)
    )
  })
})

const hasApprovalFilter = computed(
  () => approvalStatusFilter.value !== 'all' || approvalSearchQuery.value.trim().length > 0
)
function resetApprovalFilters() {
  approvalStatusFilter.value = 'all'
  approvalSearchQuery.value = ''
}

const qualityModelFilter = ref('all')
const qualityLowScoreOnly = ref(false)

const qualityAvailableModels = computed(() => {
  const set = new Set<string>()
  for (const m of qualityByModel.value) {
    if (m.logical_model) set.add(m.logical_model)
  }
  for (const q of qualityItems.value) {
    if (q.logical_model) set.add(q.logical_model)
  }
  return Array.from(set).sort()
})

const filteredQualityItems = computed(() => {
  const threshold = Number(qualityConfig.value.min_score_alert ?? 3.0)
  return qualityItems.value.filter((q) => {
    if (qualityModelFilter.value !== 'all' && q.logical_model !== qualityModelFilter.value) return false
    if (qualityLowScoreOnly.value && !(q.score < threshold)) return false
    return true
  })
})

const hasQualityFilter = computed(() => qualityModelFilter.value !== 'all' || qualityLowScoreOnly.value)
function resetQualityFilters() {
  qualityModelFilter.value = 'all'
  qualityLowScoreOnly.value = false
}

let loadSeq = 0

watch(
  () => props.apps,
  (list) => {
    if (!list.length) {
      approvalForm.value.app_id = 0
    } else if (!list.some((a) => a.id === approvalForm.value.app_id)) {
      approvalForm.value.app_id = list[0].id
    }
  },
  { immediate: true }
)

function errMsg(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

const qualityConfigLoaded = ref(false)
const otelLoaded = ref(false)
const ssoLoaded = ref(false)
const qualityConfigSaved = ref('')
const otelSaved = ref('')
const ssoSaved = ref('')
const v2TabsRef = ref<{ hasUnsavedChanges: () => boolean; resetDrafts: () => void } | null>(null)
const v2Dirty = ref(false)
const mcpWhitelistDrafts = ref<Record<number, string[]>>({})

async function loadTabData(tab: HubTab) {
  const seq = ++loadSeq
  busy.value = true
  try {
    if (tab === 'routing') {
      const [rRes, fRes] = await Promise.all([api.getRoutingRules(), api.getAnomalyFrozen()])
      if (seq !== loadSeq) return
      routingRules.value = rRes.items || []
      frozenApps.value = fRes.items || []
    } else if (tab === 'finops') {
      const res = await api.getDepartmentBudgets(7)
      if (seq !== loadSeq) return
      deptBudgets.value = res.items || []
    } else if (tab === 'approvals') {
      const res = await api.getApprovals()
      if (seq !== loadSeq) return
      approvals.value = res.items || []
      canReviewApprovals.value = res.can_review
      emit('pending-change', res.pending_count || 0)
      if (!approvalForm.value.app_id && props.apps.length) {
        approvalForm.value.app_id = props.apps[0].id
      }
    } else if (tab === 'quality') {
      qualityConfigLoaded.value = false
      const [cfgRes, listRes] = await Promise.allSettled([
        api.getQualityEvalSettings(),
        api.getQualityEvals(40),
      ])
      if (seq !== loadSeq) return
      if (cfgRes.status === 'fulfilled' && cfgRes.value?.config) {
        qualityConfig.value = { ...cfgRes.value.config }
        qualityConfigSaved.value = JSON.stringify(qualityConfig.value)
        qualityConfigLoaded.value = true
      }
      if (listRes.status === 'fulfilled' && listRes.value) {
        qualityItems.value = listRes.value.items || []
        qualityByModel.value = listRes.value.by_model || []
        if (listRes.value.config) {
          qualityConfig.value = { ...listRes.value.config }
          qualityConfigSaved.value = JSON.stringify(qualityConfig.value)
          qualityConfigLoaded.value = true
        }
      }
      if (cfgRes.status === 'rejected' && listRes.status === 'rejected') {
        throw listRes.reason
      }
      if (cfgRes.status === 'rejected' && !qualityConfigLoaded.value) {
        emit('toast', `加载抽检配置失败：${errMsg(cfgRes.reason)}`, 'warn')
      }
      if (!manualEvalForm.value.logical_model && props.models.length) {
        manualEvalForm.value.logical_model = props.models[0].model
      }
    } else if (tab === 'mcp') {
      const res = await api.getMcpServers()
      if (seq !== loadSeq) return
      mcpServers.value = res.items || []
    } else if (tab === 'sso_otel') {
      otelLoaded.value = false
      ssoLoaded.value = false
      const tasks: Promise<unknown>[] = []
      if (props.canManagePlugins) {
        tasks.push(
          api.getOtelSettings().then((r) => {
            if (seq === loadSeq) {
              otelForm.value = { ...r.config }
              otelSaved.value = JSON.stringify(otelForm.value)
              otelLoaded.value = true
            }
          })
        )
      }
      if (props.canManageRbac) {
        tasks.push(
          api.getSsoSettings().then((r) => {
            if (seq === loadSeq) {
              ssoForm.value = { ...r.config }
              ssoSaved.value = JSON.stringify(ssoForm.value)
              ssoPresets.value = r.presets || {}
              ssoLoaded.value = true
            }
          })
        )
      }
      const results = await Promise.allSettled(tasks)
      if (seq !== loadSeq) return
      const rejected = results.filter((r) => r.status === 'rejected') as PromiseRejectedResult[]
      if (rejected.length === results.length && rejected.length > 0) {
        throw rejected[0].reason
      }
      if (rejected.length > 0) {
        emit('toast', `部分配置加载失败：${errMsg(rejected[0].reason)}（已锁定对应保存以防覆盖）`, 'warn')
      }
    }
  } catch (e) {
    if (seq === loadSeq) emit('toast', `加载失败：${errMsg(e)}`, 'error')
  } finally {
    if (seq === loadSeq) busy.value = false
  }
}

const V2_TABS: readonly V2Tab[] = ['adaptive_shadow', 'users_invoice', 'batches', 'snapshots']
const isV2Tab = computed(() => (V2_TABS as readonly string[]).includes(activeTab.value))

const currentNavMeta = computed(() => {
  for (const grp of NAV_GROUPS) {
    const found = grp.items.find((it) => it.id === activeTab.value)
    if (found) return { group: grp.group, label: found.label, desc: found.desc }
  }
  return { group: '企业治理', label: activeTab.value, desc: '' }
})

const isV1TabDirty = computed(() => {
  if (activeTab.value === 'routing') {
    return editingRuleId.value !== null || ruleForm.value.name.trim().length > 0 || ruleForm.value.target_models_text.trim().length > 0
  }
  if (activeTab.value === 'finops') {
    return editingDeptId.value !== null || deptForm.value.department.trim().length > 0
  }
  if (activeTab.value === 'approvals') {
    return approvalForm.value.selected_models.length > 0 || approvalForm.value.reason.trim().length > 0
  }
  if (activeTab.value === 'quality') {
    return qualityConfigLoaded.value && qualityConfigSaved.value !== '' && JSON.stringify(qualityConfig.value) !== qualityConfigSaved.value
  }
  if (activeTab.value === 'mcp') {
    return (
      editingMcpId.value !== null ||
      mcpForm.value.name.trim().length > 0 ||
      mcpForm.value.upstream_url.trim().length > 0 ||
      Object.keys(mcpWhitelistDrafts.value).length > 0
    )
  }
  if (activeTab.value === 'sso_otel') {
    const ssoChanged = ssoLoaded.value && ssoSaved.value !== '' && JSON.stringify(ssoForm.value) !== ssoSaved.value
    const otelChanged = otelLoaded.value && otelSaved.value !== '' && JSON.stringify(otelForm.value) !== otelSaved.value
    return ssoChanged || otelChanged
  }
  return false
})

const hasUnsavedChanges = computed(() =>
  isV2Tab.value ? Boolean(v2Dirty.value || v2TabsRef.value?.hasUnsavedChanges()) : isV1TabDirty.value
)

function resetCurrentTabDrafts() {
  if (isV2Tab.value) {
    v2TabsRef.value?.resetDrafts()
    v2Dirty.value = false
    return
  }
  if (activeTab.value === 'routing') cancelEditRoutingRule()
  else if (activeTab.value === 'finops') cancelEditDeptBudget()
  else if (activeTab.value === 'approvals') {
    approvalForm.value.selected_models = []
    approvalForm.value.reason = ''
  } else if (activeTab.value === 'quality' && qualityConfigSaved.value) {
    try { qualityConfig.value = JSON.parse(qualityConfigSaved.value) } catch { /* ignore */ }
  } else if (activeTab.value === 'mcp') {
    cancelEditMcp()
    mcpWhitelistDrafts.value = {}
  } else if (activeTab.value === 'sso_otel') {
    if (ssoSaved.value) { try { ssoForm.value = JSON.parse(ssoSaved.value) } catch { /* ignore */ } }
    if (otelSaved.value) { try { otelForm.value = JSON.parse(otelSaved.value) } catch { /* ignore */ } }
  }
}

async function confirmDiscardHubDraft(actionLabel: string): Promise<boolean> {
  if (!hasUnsavedChanges.value) return true
  return await askHubConfirm({
    title: '放弃未保存的配置草稿？',
    message: `当前页签「${currentNavMeta.value.label}」有尚未保存的更改，确定放弃并${actionLabel}吗？`,
    confirmText: '放弃并离开',
    tone: 'warn',
  })
}

async function switchTab(tab: HubTab, force = false): Promise<boolean> {
  if (tab === activeTab.value) return true
  if (!force) {
    const ok = await confirmDiscardHubDraft('切换页签')
    if (!ok) return false
    resetCurrentTabDrafts()
  }
  v2Dirty.value = false
  activeTab.value = tab
  if (rightPaneRef.value) rightPaneRef.value.scrollTop = 0
  if (!(V2_TABS as readonly string[]).includes(tab)) {
    loadTabData(tab)
  } else {
    loadSeq++
    busy.value = false
  }
  return true
}

async function onMobileTabSelect(e: Event) {
  const sel = e.target as HTMLSelectElement
  const next = sel.value as HubTab
  const switched = await switchTab(next)
  if (!switched) {
    sel.value = activeTab.value
  }
}

async function requestClose() {
  if (actionBusy.value) return
  if (!(await confirmDiscardHubDraft('关闭企业治理中心'))) return
  emit('close')
}

defineExpose({ requestClose })

watch(
  () => props.initialTab,
  (nextTab) => {
    if (nextTab && nextTab !== activeTab.value) {
      switchTab(nextTab, true)
    }
  }
)

// ---------- Example Fill Helpers ----------
function fillRoutingExample() {
  const m1 = props.models[0]?.model || 'chat-smart'
  const m2 = props.models[1]?.model || 'chat-fast'
  ruleForm.value = {
    name: '长文本自动降级链',
    priority: 10,
    match_model: 'auto-route',
    match_department: '',
    match_app_id: null,
    min_chars: 100,
    require_tools: false,
    require_media: false,
    target_models_text: m1 === m2 ? m1 : `${m1}, ${m2}`,
  }
}

function fillMcpExample() {
  mcpForm.value = {
    name: 'github-mcp',
    title: 'GitHub 仓库工具集',
    upstream_url: 'https://mcp.example.com/github/rpc',
    transport: 'streamable_http',
    auth_header: '',
    allowed_tools_text: 'search_code, get_issue',
  }
}

// ---------- Actions: #3 & #4 ----------
function startEditRoutingRule(r: RoutingRuleItem) {
  editingRuleId.value = r.id
  ruleForm.value = {
    name: r.name,
    priority: r.priority ?? 10,
    match_model: r.match_model || '*',
    match_department: r.match_department || '',
    match_app_id: r.match_app_id ?? null,
    min_chars: r.min_chars || 0,
    require_tools: Boolean(r.require_tools),
    require_media: Boolean(r.require_media),
    target_models_text: (r.target_models || []).join(', '),
  }
  if (rightPaneRef.value) rightPaneRef.value.scrollTop = 0
}

function cancelEditRoutingRule() {
  editingRuleId.value = null
  ruleForm.value = {
    name: '',
    priority: 10,
    match_model: '*',
    match_department: '',
    match_app_id: null,
    min_chars: 0,
    require_tools: false,
    require_media: false,
    target_models_text: '',
  }
}

function appendRuleTargetModel(modelName: string) {
  const existing = ruleForm.value.target_models_text
    .split(/[,，>\n]+/)
    .map((s) => s.trim())
    .filter(Boolean)
  if (!existing.includes(modelName)) {
    existing.push(modelName)
    ruleForm.value.target_models_text = existing.join(', ')
  }
}

async function createRoutingRule() {
  if (actionBusy.value) return
  const targets = ruleForm.value.target_models_text
    .split(/[,，>\n]+/)
    .map((s) => s.trim())
    .filter(Boolean)
  if (!ruleForm.value.name.trim() || !targets.length) {
    emit('toast', '请填写「规则名称」及至少一个「目标降级链模型」', 'warn')
    return
  }
  actionBusy.value = 'createRule'
  try {
    const payload = {
      name: ruleForm.value.name.trim(),
      priority: Math.max(1, Math.min(999, Math.trunc(Number(ruleForm.value.priority) || 10))),
      match_model: ruleForm.value.match_model.trim() || '*',
      match_department: ruleForm.value.match_department.trim(),
      match_app_id: ruleForm.value.match_app_id,
      min_chars: Math.max(0, Number(ruleForm.value.min_chars) || 0),
      require_tools: ruleForm.value.require_tools,
      require_media: ruleForm.value.require_media,
      target_models: targets,
    }
    if (editingRuleId.value !== null) {
      await api.updateRoutingRule(editingRuleId.value, payload)
      cancelEditRoutingRule()
      emit('toast', '路由规则已更新并实时生效', 'success')
    } else {
      await api.createRoutingRule(payload)
      cancelEditRoutingRule()
      emit('toast', '规则路由已创建并实时生效', 'success')
    }
    await loadTabData('routing')
  } catch (e) {
    emit('toast', `${editingRuleId.value !== null ? '更新' : '创建'}路由规则失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

async function toggleRoutingRule(r: RoutingRuleItem) {
  if (actionBusy.value) return
  actionBusy.value = `toggleRule:${r.id}`
  try {
    await api.updateRoutingRule(r.id, { enabled: !r.enabled })
    await loadTabData('routing')
  } catch (e) {
    emit('toast', `更新失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

async function removeRoutingRule(id: number) {
  if (actionBusy.value) return
  const ok = await askHubConfirm({
    title: '删除条件路由规则',
    message: '确定删除该条件路由规则吗？',
    detail: '删除后匹配该条件的请求将回退到默认模型路由链。',
    confirmText: '确认删除',
    tone: 'danger',
  })
  if (!ok) return
  actionBusy.value = `removeRule:${id}`
  try {
    await api.deleteRoutingRule(id)
    if (editingRuleId.value === id) cancelEditRoutingRule()
    emit('toast', '路由规则已删除', 'success')
    await loadTabData('routing')
  } catch (e) {
    emit('toast', `删除失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

async function unfreezeApp(appId: number) {
  if (actionBusy.value) return
  actionBusy.value = `unfreeze:${appId}`
  try {
    await api.unfreezeAnomalyApp(appId)
    emit('toast', `已手动解封应用 #${appId}`, 'success')
    await loadTabData('routing')
  } catch (e) {
    emit('toast', `解封失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

// ---------- Actions: #5 FinOps ----------
function startEditDeptBudget(d: DepartmentBudgetItem) {
  editingDeptId.value = d.id
  deptForm.value = {
    department: d.department,
    budget_cny: d.budget_cny,
    soft_budget_pct: d.soft_budget_pct ?? 0,
    downgrade_model: d.downgrade_model || '',
    budget_period: d.budget_period || 'monthly',
    owner_email: d.owner_email || '',
    report_schedule: d.report_schedule || 'weekly',
  }
  if (rightPaneRef.value) rightPaneRef.value.scrollTop = 0
}

function cancelEditDeptBudget() {
  editingDeptId.value = null
  deptForm.value = {
    department: '',
    budget_cny: 500,
    soft_budget_pct: 0,
    downgrade_model: '',
    budget_period: 'monthly',
    owner_email: '',
    report_schedule: 'weekly',
  }
}

async function createDeptBudget() {
  if (actionBusy.value) return
  if (!deptForm.value.department.trim()) {
    emit('toast', '请输入部门名称（需与应用管理中的“部门”一致）', 'warn')
    return
  }
  const budgetNum = Number(deptForm.value.budget_cny)
  if (!Number.isFinite(budgetNum) || budgetNum <= 0) {
    emit('toast', '请填写大于 0 的有效部门预算金额', 'warn')
    return
  }
  const softPct = Math.max(0, Math.min(99, Math.round(Number(deptForm.value.soft_budget_pct) || 0)))
  const dgModel = (deptForm.value.downgrade_model || '').trim()
  if (softPct > 0 && !dgModel) {
    emit('toast', `已设置软上限阈值 (${softPct}%)，请填写触发降级目标模型或将软上限设为 0`, 'warn')
    return
  }
  actionBusy.value = 'createDept'
  try {
    if (editingDeptId.value !== null) {
      await api.updateDepartmentBudget(editingDeptId.value, {
        budget_cny: budgetNum,
        budget_period: deptForm.value.budget_period,
        owner_email: deptForm.value.owner_email.trim(),
        report_schedule: deptForm.value.report_schedule,
        soft_budget_pct: softPct,
        downgrade_model: dgModel,
      })
      cancelEditDeptBudget()
      emit('toast', '部门预算池配置已更新', 'success')
    } else {
      await api.createDepartmentBudget({
        ...deptForm.value,
        budget_cny: budgetNum,
        soft_budget_pct: softPct,
        downgrade_model: dgModel,
      })
      cancelEditDeptBudget()
      emit('toast', '部门硬预算池已创建', 'success')
    }
    await loadTabData('finops')
  } catch (e) {
    emit('toast', `${editingDeptId.value !== null ? '更新' : '创建'}失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

async function sendDeptReport(d: DepartmentBudgetItem) {
  if (actionBusy.value) return
  actionBusy.value = `sendReport:${d.id}`
  try {
    const res = await api.sendDepartmentReport(d.id, 7)
    if (!res.ok) {
      emit('toast', `发送「${d.department}」FinOps 报表失败：${res.email_detail || 'SMTP 推送异常'}`, 'error')
    } else {
      emit(
        'toast',
        res.email_sent
          ? `已发送「${d.department}」FinOps 报表邮件与站内通知`
          : `已生成站内 FinOps 报表（邮件状态：${res.email_detail}）`,
        res.email_sent ? 'success' : 'info'
      )
    }
    await loadTabData('finops')
  } catch (e) {
    emit('toast', `发送报表失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

async function removeDeptBudget(id: number) {
  if (actionBusy.value) return
  const ok = await askHubConfirm({
    title: '删除部门硬预算池',
    message: '确定删除该部门硬预算池吗？',
    detail: '删除后该部门下各应用将不再受共享部门预算上限约束。',
    confirmText: '确认删除',
    tone: 'danger',
  })
  if (!ok) return
  actionBusy.value = `removeDept:${id}`
  try {
    await api.deleteDepartmentBudget(id)
    if (editingDeptId.value === id) cancelEditDeptBudget()
    emit('toast', '部门预算池已删除', 'success')
    await loadTabData('finops')
  } catch (e) {
    emit('toast', `删除失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

// ---------- Actions: #6 Approvals ----------
const approvalModelSearch = ref('')

const approvalSelectedApp = computed<VirtualKeyItem | null>(
  () => props.apps.find((a) => a.id === approvalForm.value.app_id) ?? null
)

const approvalSelectedAppGrantedSet = computed(() => {
  const app = approvalSelectedApp.value
  if (!app || app.model_access_mode !== 'restricted') return new Set<string>()
  return new Set((app.model_grants || []).filter((g) => g.enabled).map((g) => g.model_name))
})

const filteredApprovalModels = computed(() => {
  const q = approvalModelSearch.value.trim().toLowerCase()
  if (!q) return props.models
  return props.models.filter((m) => m.model.toLowerCase().includes(q))
})

const approvalCurrentBudget = computed(() => Number(approvalSelectedApp.value?.budget_cny ?? 0))
const approvalCurrentUsed = computed(() => Number(approvalSelectedApp.value?.used_cny ?? 0))
const approvalCurrentUsedPct = computed(() => {
  const b = approvalCurrentBudget.value
  if (!b || b <= 0) return 0
  return Math.min(100, Math.round((approvalCurrentUsed.value / b) * 100))
})

const approvalBudgetDelta = computed(() => {
  const req = Number(approvalForm.value.requested_budget_cny)
  if (!Number.isFinite(req)) return 0
  return req - approvalCurrentBudget.value
})

const approvalBudgetTooLow = computed(() => {
  if (approvalForm.value.request_type !== 'budget_increase' || !approvalSelectedApp.value) return false
  const req = Number(approvalForm.value.requested_budget_cny)
  return !Number.isFinite(req) || req <= approvalCurrentBudget.value
})

function applyBudgetQuickChip(mode: 'add50' | 'add100' | 'add500' | 'double') {
  const base = approvalCurrentBudget.value
  if (mode === 'add50') approvalForm.value.requested_budget_cny = Number((base + 50).toFixed(2))
  else if (mode === 'add100') approvalForm.value.requested_budget_cny = Number((base + 100).toFixed(2))
  else if (mode === 'add500') approvalForm.value.requested_budget_cny = Number((base + 500).toFixed(2))
  else approvalForm.value.requested_budget_cny = Number(Math.max(10, base * 2).toFixed(2))
}

function copyApprovalSummary(a: ApprovalRequestItem) {
  const statusLabel = a.status === 'approved' ? '已通过' : a.status === 'rejected' ? '已驳回' : '待审批'
  const detail =
    a.request_type === 'model_grant'
      ? `申请开通模型：${(a.requested_models || []).join(', ')}`
      : `申请预算提额至：¥${a.requested_budget_cny}`
  const parts = [
    `【OmniGate 审批工单 #${a.id} · ${statusLabel}】`,
    `应用：${a.app_name}`,
    detail,
    `申请人：${a.applicant_username}`,
    `申请理由：${a.reason || '无'}`,
  ]
  if (a.reviewer_username) {
    parts.push(`审批人：${a.reviewer_username}${a.review_note ? `（意见：${a.review_note}）` : ''}`)
  }
  emit('copy', parts.join('\n'), `工单 #${a.id} 摘要`)
}

function toggleApprovalModel(modelName: string) {
  const list = approvalForm.value.selected_models
  const idx = list.indexOf(modelName)
  if (idx >= 0) list.splice(idx, 1)
  else list.push(modelName)
}

async function submitApproval() {
  if (actionBusy.value) return
  if (!approvalForm.value.app_id) {
    emit('toast', '请选择目标应用', 'warn')
    return
  }
  if (approvalForm.value.request_type === 'model_grant' && !approvalForm.value.selected_models.length) {
    emit('toast', '请至少点击勾选一个需要开通的模型', 'warn')
    return
  }
  const reqBudget = Number(approvalForm.value.requested_budget_cny)
  if (
    approvalForm.value.request_type === 'budget_increase' &&
    (!Number.isFinite(reqBudget) || reqBudget <= 0)
  ) {
    emit('toast', '请填写大于 0 的有效目标预算金额', 'warn')
    return
  }
  if (approvalBudgetTooLow.value) {
    emit('toast', `申请目标预算须高于当前预算上限 ¥${approvalCurrentBudget.value}`, 'warn')
    return
  }
  actionBusy.value = 'submitApproval'
  try {
    await api.createApproval({
      request_type: approvalForm.value.request_type,
      app_id: approvalForm.value.app_id,
      requested_models:
        approvalForm.value.request_type === 'model_grant' ? approvalForm.value.selected_models : [],
      requested_budget_cny:
        approvalForm.value.request_type === 'budget_increase' ? reqBudget : null,
      reason: approvalForm.value.reason.trim(),
    })
    approvalForm.value.selected_models = []
    approvalForm.value.reason = ''
    emit('toast', '工单已提交，等待管理员审批', 'success')
    await loadTabData('approvals')
  } catch (e) {
    emit('toast', `提交申请失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

function startRejectApproval(a: ApprovalRequestItem) {
  rejectingApprovalId.value = a.id
  rejectReasonDraft.value = ''
}

async function reviewApproval(a: ApprovalRequestItem, action: 'approve' | 'reject', customNote?: string) {
  if (actionBusy.value) return
  if (action === 'approve') {
    const summary =
      a.request_type === 'model_grant'
        ? `为应用「${a.app_name}」开通模型：${a.requested_models.join(', ')}`
        : `将应用「${a.app_name}」预算上限提升至 ¥${a.requested_budget_cny}`
    const ok = await askHubConfirm({
      title: '确认批准该申请并立即生效？',
      message: summary,
      detail: `申请人：${a.applicant_username}；理由：${a.reason || '无'}。批准后系统将自动写入权限/预算配置。`,
      confirmText: '确认批准并生效',
      tone: 'primary',
    })
    if (!ok) return
  }
  actionBusy.value = `review:${a.id}`
  try {
    const note =
      action === 'approve'
        ? '同意申请，已自动生效'
        : (customNote || '').trim() || '暂不符合配额条件'
    await api.reviewApproval(a.id, action, note)
    rejectingApprovalId.value = null
    rejectReasonDraft.value = ''
    emit('toast', action === 'approve' ? '已批准并自动应用变更' : '已驳回该工单', 'success')
    if (action === 'approve') emit('refresh-apps')
    await loadTabData('approvals')
  } catch (e) {
    emit('toast', `审批失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

// ---------- Actions: #9 Quality Eval ----------
async function saveQualityConfig() {
  if (actionBusy.value) return
  if (!qualityConfigLoaded.value) {
    emit('toast', '线上质量抽检配置尚未成功加载，已阻止保存以防覆盖已有设置，请重新切换页签刷新', 'warn')
    return
  }
  const rate = Number(qualityConfig.value.sample_rate)
  const minScore = Number(qualityConfig.value.min_score_alert)
  if (!Number.isFinite(rate) || rate < 0 || rate > 1) {
    emit('toast', '抽样比例必须在 0 ~ 1 之间', 'warn')
    return
  }
  if (!Number.isFinite(minScore) || minScore < 1 || minScore > 5) {
    emit('toast', '低分告警线必须在 1 ~ 5 之间', 'warn')
    return
  }
  actionBusy.value = 'saveQuality'
  try {
    const res = await api.updateQualityEvalSettings({
      ...qualityConfig.value,
      sample_rate: rate,
      min_score_alert: minScore,
    })
    qualityConfig.value = { ...res.config }
    qualityConfigSaved.value = JSON.stringify(qualityConfig.value)
    emit('toast', '线上质量抽检策略已保存', 'success')
  } catch (e) {
    emit('toast', `保存失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

async function runManualEval() {
  if (actionBusy.value) return
  if (!manualEvalForm.value.logical_model.trim()) {
    emit('toast', '请填写被测模型名称', 'warn')
    return
  }
  actionBusy.value = 'runManualEval'
  try {
    await api.runManualQualityEval(manualEvalForm.value)
    emit('toast', '已完成单次质检评估并入库', 'success')
    await loadTabData('quality')
  } catch (e) {
    emit('toast', `质检失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

// ---------- Actions: #10 MCP Gateway ----------
async function createMcpServer() {
  if (actionBusy.value) return
  if (!mcpForm.value.name.trim() || !mcpForm.value.upstream_url.trim()) {
    emit('toast', '请填写「路由标识」和「上游 MCP 地址 (http/https)」', 'warn')
    return
  }
  const tools = mcpForm.value.allowed_tools_text
    .split(/[,，\n]+/)
    .map((s) => s.trim())
    .filter(Boolean)
  actionBusy.value = 'createMcp'
  try {
    if (editingMcpId.value !== null) {
      const patch: Record<string, unknown> = {
        title: mcpForm.value.title.trim() || mcpForm.value.name.trim(),
        upstream_url: mcpForm.value.upstream_url.trim(),
        transport: mcpForm.value.transport || 'streamable_http',
        allowed_tools: tools.length ? tools : ['*'],
      }
      if (mcpForm.value.auth_header.trim()) {
        patch.auth_header = mcpForm.value.auth_header.trim()
      }
      await api.updateMcpServer(editingMcpId.value, patch)
      cancelEditMcp()
      emit('toast', 'MCP 工具服务配置已更新', 'success')
    } else {
      await api.createMcpServer({
        name: mcpForm.value.name.trim(),
        title: mcpForm.value.title.trim() || mcpForm.value.name.trim(),
        upstream_url: mcpForm.value.upstream_url.trim(),
        transport: mcpForm.value.transport || 'streamable_http',
        auth_header: mcpForm.value.auth_header.trim(),
        allowed_tools: tools.length ? tools : ['*'],
      })
      cancelEditMcp()
      emit('toast', 'MCP 工具服务已注册到统一网关', 'success')
    }
    await loadTabData('mcp')
  } catch (e) {
    emit('toast', `${editingMcpId.value !== null ? '更新' : '注册'}失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

function startEditMcp(s: McpServerItem) {
  editingMcpId.value = s.id
  mcpForm.value = {
    name: s.name,
    title: s.title,
    upstream_url: s.upstream_url,
    transport: s.transport || 'streamable_http',
    auth_header: '',
    allowed_tools_text: (s.allowed_tools || ['*']).join(', '),
  }
  if (rightPaneRef.value) rightPaneRef.value.scrollTop = 0
}

function cancelEditMcp() {
  editingMcpId.value = null
  mcpForm.value = {
    name: '',
    title: '',
    upstream_url: '',
    transport: 'streamable_http',
    auth_header: '',
    allowed_tools_text: '*',
  }
}

async function toggleMcpEnabled(s: McpServerItem) {
  if (actionBusy.value) return
  actionBusy.value = `toggleMcp:${s.id}`
  try {
    await api.updateMcpServer(s.id, { enabled: !s.enabled })
    emit('toast', `MCP 服务「${s.title}」已${!s.enabled ? '启用' : '停用'}`, 'success')
    await loadTabData('mcp')
  } catch (e) {
    emit('toast', `操作失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

async function probeMcp(s: McpServerItem) {
  if (actionBusy.value) return
  actionBusy.value = `probeMcp:${s.id}`
  try {
    const res = await api.probeMcpServer(s.id)
    emit('toast', `探测成功：发现 ${res.tools.length} 个可用工具`, 'success')
    await loadTabData('mcp')
  } catch (e) {
    emit('toast', `探测失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

function getEffectiveMcpWhitelist(s: McpServerItem): string[] {
  return mcpWhitelistDrafts.value[s.id] ?? (s.allowed_tools || ['*'])
}

function isMcpToolAllowed(s: McpServerItem, toolName: string): boolean {
  const list = getEffectiveMcpWhitelist(s)
  return list.includes('*') || list.includes(toolName)
}

function mcpAllowedCount(s: McpServerItem): number {
  const tools = s.cached_tools || []
  if (!tools.length) return 0
  let cnt = 0
  for (const t of tools) {
    if (isMcpToolAllowed(s, t.name)) cnt++
  }
  return cnt
}

function mcpAllowedPct(s: McpServerItem): number {
  const total = (s.cached_tools || []).length
  if (!total) return 0
  return Math.round((mcpAllowedCount(s) / total) * 100)
}

function toggleMcpToolWhitelist(s: McpServerItem, toolName: string) {
  if (!props.canManagePlugins || actionBusy.value) return
  const current = getEffectiveMcpWhitelist(s)
  const allNames = (s.cached_tools || []).map((t) => t.name)
  let next: string[]
  if (current.includes('*')) {
    next = allNames.filter((n) => n !== toolName)
  } else if (current.includes(toolName)) {
    next = current.filter((n) => n !== toolName)
  } else {
    next = [...current, toolName]
  }
  mcpWhitelistDrafts.value = { ...mcpWhitelistDrafts.value, [s.id]: next }
}

function resetMcpWhitelistDraft(serverId: number) {
  const copy = { ...mcpWhitelistDrafts.value }
  delete copy[serverId]
  mcpWhitelistDrafts.value = copy
}

async function saveMcpWhitelist(s: McpServerItem, allowAll = false) {
  if (actionBusy.value) return
  const tools = allowAll ? ['*'] : (mcpWhitelistDrafts.value[s.id] || [])
  if (!tools.length) {
    emit('toast', '白名单至少需保留 1 个允许调用的工具，或点击「恢复全部放行 (*)」', 'warn')
    return
  }
  actionBusy.value = `mcpWhitelist:${s.id}`
  try {
    await api.updateMcpServer(s.id, { allowed_tools: tools })
    resetMcpWhitelistDraft(s.id)
    emit('toast', allowAll ? `已恢复「${s.title}」全部工具放行 (*)` : `已更新「${s.title}」工具白名单 (${tools.length} 项)`, 'success')
    await loadTabData('mcp')
  } catch (e) {
    emit('toast', `保存白名单失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

function copyMcpClientJson(s: McpServerItem) {
  const origin = (props.gatewayOrigin || (typeof window !== 'undefined' ? window.location.origin : 'http://127.0.0.1:8080')).replace(/\/+$/, '')
  const snippet = JSON.stringify(
    {
      mcpServers: {
        [s.name]: {
          url: `${origin}${s.endpoint_path}`,
          transport: s.transport || 'streamable_http',
          headers: {
            Authorization: 'Bearer <替换为你的 OmniGate App Key>',
          },
        },
      },
    },
    null,
    2
  )
  emit('copy', snippet, `${s.title} 客户端接入 JSON`)
}

async function removeMcp(id: number) {
  if (actionBusy.value) return
  const ok = await askHubConfirm({
    title: '移除 MCP 工具服务',
    message: '确定移除该托管 MCP 工具服务吗？',
    detail: '移除后已接入该 MCP 网关入口的客户端调用将返回 404。',
    confirmText: '确认移除',
    tone: 'danger',
  })
  if (!ok) return
  actionBusy.value = `removeMcp:${id}`
  try {
    await api.deleteMcpServer(id)
    if (editingMcpId.value === id) cancelEditMcp()
    emit('toast', 'MCP 服务已移除', 'success')
    await loadTabData('mcp')
  } catch (e) {
    emit('toast', `删除失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

// ---------- Actions: #7 SSO & #8 OTel ----------
function applySsoPreset(ptype: string) {
  const p = ssoPresets.value[ptype]
  ssoForm.value.provider_type = ptype
  if (p) {
    ssoForm.value.display_name = p.label
    ssoForm.value.authorize_url = p.authorize_url
    ssoForm.value.token_url = p.token_url
    ssoForm.value.userinfo_url = p.userinfo_url
    ssoForm.value.scope = p.scope
  }
}

async function saveSso() {
  if (actionBusy.value) return
  if (!ssoLoaded.value) {
    emit('toast', '企业 SSO 配置尚未成功加载，已阻止保存以防覆盖已有设置，请先刷新重试', 'warn')
    return
  }
  actionBusy.value = 'saveSso'
  try {
    const res = await api.updateSsoSettings(ssoForm.value as unknown as Record<string, unknown>)
    ssoForm.value = { ...res.config }
    ssoSaved.value = JSON.stringify(ssoForm.value)
    emit('toast', '企业 SSO 配置已保存', 'success')
  } catch (e) {
    emit('toast', `保存 SSO 失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

async function saveOtel() {
  if (!props.canManagePlugins || actionBusy.value) return
  if (!otelLoaded.value) {
    emit('toast', 'OpenTelemetry 配置尚未成功加载，已阻止保存以防覆盖已有设置，请先刷新重试', 'warn')
    return
  }
  actionBusy.value = 'saveOtel'
  try {
    const res = await api.updateOtelSettings({
      enabled: otelForm.value.enabled,
      endpoint: otelForm.value.endpoint,
      service_name: otelForm.value.service_name,
      headers: otelForm.value.headers,
    })
    otelForm.value = { ...res.config }
    otelSaved.value = JSON.stringify(otelForm.value)
    emit('toast', 'OpenTelemetry (OTLP) 导出配置已保存', 'success')
  } catch (e) {
    emit('toast', `保存 OTel 失败：${errMsg(e)}`, 'error')
  } finally {
    actionBusy.value = null
  }
}

let hubMounted = true

onUnmounted(() => {
  hubMounted = false
  loadSeq++
  if (copiedRedirectTimer) {
    clearTimeout(copiedRedirectTimer)
    copiedRedirectTimer = null
  }
})

onMounted(() => {
  if (!isV2Tab.value) {
    loadTabData(activeTab.value)
  }
  // Preload pending approvals badge only when not already loading the approvals tab
  if (activeTab.value !== 'approvals') {
    api
      .getApprovals()
      .then((res) => {
        if (!hubMounted) return
        approvals.value = res.items || []
        canReviewApprovals.value = res.can_review
        emit('pending-change', res.pending_count || 0)
      })
      .catch(() => {})
  }
})
</script>

<template>
  <div
    @click.self="requestClose"
    role="dialog"
    aria-modal="true"
    aria-labelledby="og-enterprise-hub-title"
    class="fixed inset-0 z-50 flex items-center justify-center og-backdrop p-3 sm:p-5 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl w-full max-w-6xl h-[92vh] sm:h-[88vh] flex flex-col overflow-hidden">
      <!-- Top Header -->
      <div class="px-5 py-3.5 border-b og-border flex items-center justify-between gap-3 shrink-0">
        <div>
          <div id="og-enterprise-hub-title" class="font-semibold text-sm flex items-center gap-2 flex-wrap">
            <span>企业治理中心</span>
            <span class="og-badge-accent px-2 py-0.5 rounded-full text-[10px] font-mono">Enterprise Hub</span>
            <span v-if="hasUnsavedChanges" class="og-badge-warn px-2 py-0.5 rounded-full text-[10px] font-medium">当前页有未保存草稿</span>
          </div>
          <div class="og-muted text-[11px] mt-0.5">
            所有企业级进阶能力集中在此管理，每一项均附带「用途说明」与「操作步骤」。
          </div>
        </div>
        <div class="flex items-center gap-2 shrink-0">
          <button type="button" @click="requestClose" class="og-icon-btn" aria-label="关闭企业治理中心">✕</button>
        </div>
      </div>

      <!-- Mobile (< md) Grouped Select replacing cramped dual-scroll nav (UI-09) -->
      <div class="md:hidden px-4 py-2.5 border-b og-border og-surface shrink-0 flex items-center gap-2">
        <label for="og-hub-mobile-select" class="og-muted text-[11px] shrink-0 font-medium">治理模块</label>
        <select
          id="og-hub-mobile-select"
          :value="activeTab"
          @change="onMobileTabSelect"
          class="og-input flex-1 border rounded-lg px-2.5 py-1.5 font-medium cursor-pointer"
        >
          <optgroup v-for="grp in NAV_GROUPS" :key="grp.group" :label="grp.group">
            <option v-for="item in grp.items" :key="item.id" :value="item.id">
              {{ item.label }}
            </option>
          </optgroup>
        </select>
      </div>

      <!-- Body: Left Grouped Navigation (md+) + Right Content -->
      <div class="flex-1 flex flex-col md:flex-row min-h-0 overflow-hidden">
        <!-- Left Vertical Sidebar (md+) -->
        <aside class="hidden md:block w-56 shrink-0 border-r og-border p-3 overflow-y-auto og-surface">
          <div class="flex flex-col gap-3.5">
            <div v-for="grp in NAV_GROUPS" :key="grp.group" class="space-y-1">
              <div class="px-2.5 text-[10px] font-semibold uppercase tracking-wider og-muted">
                {{ grp.group }}
              </div>
              <div class="flex flex-col gap-1">
                <button
                  v-for="item in grp.items"
                  :key="item.id"
                  type="button"
                  @click="switchTab(item.id)"
                  :class="
                    activeTab === item.id
                      ? 'og-card border og-border font-semibold relative before:content-[\'\'] before:absolute before:left-0 before:top-2 before:bottom-2 before:w-[3px] before:rounded-r before:bg-[var(--og-accent)]'
                      : 'og-muted og-row-hover border-transparent'
                  "
                  class="px-3 py-2 rounded-xl border text-left cursor-pointer transition flex items-center justify-between gap-1.5"
                >
                  <div class="min-w-0">
                    <div class="text-xs leading-snug flex items-center gap-1.5">
                      <span>{{ item.label }}</span>
                      <span
                        v-if="activeTab === item.id && hasUnsavedChanges"
                        class="w-1.5 h-1.5 rounded-full bg-amber-500 shrink-0"
                        title="存在未保存修改"
                      />
                    </div>
                    <div class="text-[10px] og-muted font-normal mt-0.5 leading-tight">{{ item.desc }}</div>
                  </div>
                  <span v-if="item.id === 'routing' && frozenApps.length" class="og-badge-danger px-1.5 py-0.5 rounded-full text-[10px] shrink-0 og-tabular">{{ frozenApps.length }}</span>
                  <span v-if="item.id === 'approvals' && pendingCount" class="og-badge-warn px-1.5 py-0.5 rounded-full text-[10px] shrink-0 og-tabular">{{ pendingCount }}</span>
                </button>
              </div>
            </div>
          </div>
        </aside>

        <!-- Right Main Content with Sticky Context Header (UI-09) -->
        <div ref="rightPaneRef" class="flex-1 overflow-y-auto min-w-0 flex flex-col">
          <div
            class="sticky top-0 z-10 px-5 py-2.5 border-b og-border backdrop-blur-xs flex items-center justify-between gap-2 shrink-0"
            style="background-color: color-mix(in srgb, var(--og-card) 92%, transparent)"
          >
            <div class="min-w-0 flex items-center gap-2 flex-wrap">
              <span class="og-muted text-[11px]">{{ currentNavMeta.group }}</span>
              <span class="og-muted">/</span>
              <span class="font-semibold text-xs">{{ currentNavMeta.label }}</span>
              <span v-if="hasUnsavedChanges" class="og-badge-warn px-1.5 py-0 rounded text-[10px]">未保存</span>
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
              <button
                type="button"
                @click="toggleGuidesHidden"
                :class="guidesHidden ? 'og-btn-ghost border' : 'og-badge-accent'"
                class="px-2 py-0.5 rounded-md text-[11px] cursor-pointer"
                :title="guidesHidden ? '显示当前页面的操作指引' : '收起当前页面的操作指引'"
              >
                ? 指引
              </button>
            </div>
          </div>
          <div class="p-5 space-y-5 flex-1">
          <div v-if="busy && !isV2Tab" class="og-surface border rounded-xl px-3.5 py-2 flex items-center gap-2 og-muted">
            <span class="w-2 h-2 rounded-full bg-indigo-500 animate-pulse" />
            <span>正在加载最新治理数据...</span>
          </div>
          <EnterpriseGovernanceV2Tabs
            v-if="isV2Tab"
            ref="v2TabsRef"
            :tab="activeTab as V2Tab"
            :apps="apps"
            :models="models"
            :providers="providers"
            :can-manage-plugins="canManagePlugins"
            :can-manage-apps="canManageApps"
            :can-manage-batches="canManageBatches"
            :can-preview-invoices="canPreviewInvoices"
            :can-diff-snapshots="canDiffSnapshots"
            :can-rollback-snapshots="canRollbackSnapshots"
            :format-time="formatTime"
            :hide-guides="guidesHidden"
            :confirm-action="confirmAction"
            @toast="(m, t) => $emit('toast', m, t)"
            @refresh-all="$emit('refresh-apps')"
            @dirty-change="(d) => (v2Dirty = d)"
          />

          <!-- TAB 1: Routing Rules & Anomaly Freeze -->
          <template v-else-if="activeTab === 'routing'">
            <div v-if="!guidesHidden" class="og-callout-info rounded-xl p-3.5 space-y-1">
              <div class="font-semibold">这个页面用来干什么？</div>
              <div class="leading-relaxed opacity-90">
                ① <strong>规则路由</strong>：按「请求模型 / 所属部门 / 输入字数 / 是否含工具或图片」自动改派模型，并按顺序逐级降级（例如首选模型挂了自动切第二个）。
                <br />② <strong>异常熔断解封</strong>：如果某个应用因为代码死循环 5 分钟内狂刷请求/金额，网关会自动冻结它（返回 429），可在此查看并一键解封。
              </div>
            </div>

            <div class="og-surface border rounded-xl p-4 space-y-3">
              <div class="flex items-center justify-between">
                <div class="font-semibold">当前被异常熔断冻结的应用</div>
                <button @click="loadTabData('routing')" class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer">刷新状态</button>
              </div>
              <div v-if="!frozenApps.length" class="og-muted py-1">当前所有应用运行正常，无被冻结的应用。（可在左侧「策略中心 → 消费突增异常检测与紧急熔断」调整触发阈值）</div>
              <div v-else class="space-y-2">
                <div v-for="f in frozenApps" :key="f.app_id" class="og-card border rounded-lg px-3.5 py-2.5 flex items-center justify-between gap-2">
                  <div>
                    <div class="font-semibold">{{ f.app_name }} <span class="og-muted font-mono">(#{{ f.app_id }})</span></div>
                    <div class="og-muted text-[11px]">原因：{{ f.reason }} · 剩余自动解封时间：{{ f.remaining_seconds }} 秒</div>
                  </div>
                  <button
                    v-if="canManagePlugins"
                    type="button"
                    :disabled="actionBusy !== null"
                    @click="unfreezeApp(f.app_id)"
                    class="og-badge-accent px-3 py-1 rounded-lg cursor-pointer disabled:opacity-50"
                  >
                    {{ actionBusy === `unfreeze:${f.app_id}` ? '解封中...' : '一键解封' }}
                  </button>
                </div>
              </div>
            </div>

            <form
              v-if="canManagePlugins"
              autocomplete="off"
              @submit.prevent="createRoutingRule"
              :class="editingRuleId !== null ? 'og-card-selected' : ''"
              class="og-surface border rounded-xl p-4 space-y-3"
            >
              <div class="flex items-center justify-between gap-2">
                <div class="font-semibold">
                  {{ editingRuleId !== null ? `编辑路由规则：${ruleForm.name}` : '新增可视化路由规则 & 有序降级链' }}
                </div>
                <div class="flex items-center gap-1.5">
                  <button v-if="editingRuleId !== null" type="button" @click="cancelEditRoutingRule" class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer">取消编辑</button>
                  <button v-else type="button" @click="fillRoutingExample" class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer">填入示例</button>
                </div>
              </div>
              <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
                <div>
                  <label class="block og-muted mb-1">规则名称 <span class="og-required">*</span></label>
                  <input v-model="ruleForm.name" autocomplete="off" placeholder="如：长文本降级链" class="og-input w-full border rounded-lg px-2.5 py-1.5" />
                </div>
                <div>
                  <label class="block og-muted mb-1">优先级 (越小越先)</label>
                  <input v-model.number="ruleForm.priority" type="number" min="1" max="999" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                </div>
                <div>
                  <label class="block og-muted mb-1">匹配模型 (* 为全部)</label>
                  <input v-model="ruleForm.match_model" list="hub-rule-models" autocomplete="off" placeholder="* 或 auto-route" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                  <datalist id="hub-rule-models">
                    <option value="*" />
                    <option value="auto-route" />
                    <option v-for="m in models" :key="m.model" :value="m.model" />
                  </datalist>
                </div>
                <div>
                  <label class="block og-muted mb-1">限定部门 (留空不限)</label>
                  <input v-model="ruleForm.match_department" autocomplete="off" placeholder="如：AI产品部" class="og-input w-full border rounded-lg px-2.5 py-1.5" />
                </div>
                <div>
                  <label class="block og-muted mb-1">限定应用 (留空不限)</label>
                  <select v-model="ruleForm.match_app_id" class="og-input w-full border rounded-lg px-2.5 py-1.5 cursor-pointer">
                    <option :value="null">全部应用</option>
                    <option v-for="a in apps" :key="a.id" :value="a.id">{{ a.name }}</option>
                  </select>
                </div>
                <div>
                  <label class="block og-muted mb-1">最小字数 (0 不限)</label>
                  <input v-model.number="ruleForm.min_chars" type="number" min="0" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                </div>
              </div>
              <div class="grid grid-cols-1 sm:grid-cols-4 gap-3 items-end">
                <div class="sm:col-span-2 space-y-1">
                  <label class="block og-muted">目标降级链模型 <span class="og-required">*</span>（逗号分隔，点击下方模型可快速追加）</label>
                  <input v-model="ruleForm.target_models_text" autocomplete="off" placeholder="例如：deepseek-flash, chat-smart" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                  <div v-if="models.length" class="flex flex-wrap gap-1 pt-0.5">
                    <button
                      v-for="m in models.slice(0, 8)"
                      :key="m.model"
                      type="button"
                      @click="appendRuleTargetModel(m.model)"
                      class="og-btn-ghost border px-1.5 py-0.5 rounded font-mono text-[10px] cursor-pointer"
                    >
                      + {{ m.model }}
                    </button>
                  </div>
                </div>
                <div class="flex items-center gap-3 pb-1.5">
                  <label class="inline-flex items-center gap-1.5 cursor-pointer"><input v-model="ruleForm.require_tools" type="checkbox" /> 仅含 Tools</label>
                  <label class="inline-flex items-center gap-1.5 cursor-pointer"><input v-model="ruleForm.require_media" type="checkbox" /> 仅含图片</label>
                </div>
                <button type="submit" :disabled="actionBusy === 'createRule'" class="og-btn-primary px-3 py-1.5 rounded-lg cursor-pointer disabled:opacity-50">
                  {{ actionBusy === 'createRule' ? '保存中...' : editingRuleId !== null ? '保存修改' : '添加规则' }}
                </button>
              </div>
            </form>

            <div class="space-y-2.5">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex items-center gap-2 flex-wrap">
                  <div class="font-semibold og-tabular">
                    已配置的路由规则 ({{ hasRoutingFilter ? `${filteredRoutingRules.length} / ${routingRules.length}` : routingRules.length }})
                  </div>
                  <button
                    v-if="routingRules.length"
                    type="button"
                    @click="ruleSimOpen = !ruleSimOpen"
                    :class="ruleSimOpen ? 'og-badge-accent font-semibold' : 'og-btn-ghost border'"
                    class="px-2.5 py-0.5 rounded-lg text-[11px] cursor-pointer transition"
                  >
                    {{ ruleSimOpen ? '收起规则命中模拟器' : '规则命中模拟器 (¥0 预演)' }}
                  </button>
                </div>
                <div v-if="routingRules.length" class="flex flex-wrap items-center gap-2">
                  <div class="inline-flex items-center gap-1">
                    <button
                      v-for="st in [
                        { id: 'all' as const, label: `全部 (${ruleStatusCounts.all})` },
                        { id: 'enabled' as const, label: `启用 (${ruleStatusCounts.enabled})` },
                        { id: 'disabled' as const, label: `停用 (${ruleStatusCounts.disabled})` },
                      ]"
                      :key="st.id"
                      type="button"
                      @click="ruleStatusFilter = st.id"
                      :class="ruleStatusFilter === st.id ? 'og-seg-active' : 'og-btn-ghost'"
                      class="px-2 py-0.5 rounded-md border text-[11px] cursor-pointer og-tabular"
                    >
                      {{ st.label }}
                    </button>
                  </div>
                  <div class="og-search-box w-52">
                    <svg class="og-search-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" /></svg>
                    <input
                      v-model="ruleSearchQuery"
                      placeholder="搜索规则名 / 模型 / 部门..."
                      class="og-input w-full border rounded-lg py-1 text-[11px]"
                    />
                    <button v-if="ruleSearchQuery" type="button" aria-label="清空搜索" @click="ruleSearchQuery = ''" class="og-search-clear">✕</button>
                  </div>
                </div>
              </div>

              <!-- Collapsible Routing Rule Hit Simulator (R7-UE-06) -->
              <div v-if="ruleSimOpen && routingRules.length" class="og-surface border rounded-xl p-3.5 space-y-3">
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div class="font-semibold flex items-center gap-1.5">
                    <span>规则命中模拟器 (¥0 预演)</span>
                    <span class="og-badge-success px-1.5 py-0 rounded font-mono text-[10px]">按优先级实时评估</span>
                  </div>
                  <span class="og-muted text-[11px]">下方规则卡片会实时标记「✓ 当前命中 / 被更高优先级抢占 / 未匹配」</span>
                </div>
                <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2.5">
                  <div>
                    <label class="block og-muted mb-1 text-[11px]">模拟请求模型</label>
                    <input
                      v-model="ruleSimForm.model"
                      list="hub-rule-models"
                      autocomplete="off"
                      placeholder="如：auto-route"
                      class="og-input w-full border rounded-lg px-2.5 py-1 font-mono"
                    />
                  </div>
                  <div>
                    <label class="block og-muted mb-1 text-[11px]">模拟应用</label>
                    <select v-model="ruleSimForm.app_id" class="og-input w-full border rounded-lg px-2.5 py-1 cursor-pointer">
                      <option :value="null">不指定应用</option>
                      <option v-for="a in apps" :key="a.id" :value="a.id">
                        {{ a.name }}{{ a.department ? ` (${a.department})` : '' }}
                      </option>
                    </select>
                  </div>
                  <div>
                    <label class="block og-muted mb-1 text-[11px]">模拟部门 (留空取应用部门)</label>
                    <input
                      v-model="ruleSimForm.department"
                      autocomplete="off"
                      placeholder="如：AI产品部"
                      class="og-input w-full border rounded-lg px-2.5 py-1"
                    />
                  </div>
                  <div>
                    <label class="block og-muted mb-1 text-[11px]">模拟输入字数</label>
                    <input
                      v-model.number="ruleSimForm.chars"
                      type="number"
                      min="0"
                      class="og-input w-full border rounded-lg px-2.5 py-1 font-mono og-tabular"
                    />
                  </div>
                </div>
                <div class="flex flex-wrap items-center justify-between gap-2 pt-1">
                  <div class="flex items-center gap-4">
                    <label class="inline-flex items-center gap-1.5 cursor-pointer">
                      <input v-model="ruleSimForm.has_tools" type="checkbox" />
                      <span>请求含 Tools</span>
                    </label>
                    <label class="inline-flex items-center gap-1.5 cursor-pointer">
                      <input v-model="ruleSimForm.has_media" type="checkbox" />
                      <span>请求含图片/媒体</span>
                    </label>
                  </div>
                  <div
                    v-if="ruleSimEvaluation.winner"
                    class="og-badge-success px-2.5 py-1 rounded-lg text-[11px] flex items-center gap-1.5 flex-wrap"
                  >
                    <span class="font-semibold">✓ 命中：{{ ruleSimEvaluation.winner.name }} (P{{ ruleSimEvaluation.winner.priority }})</span>
                    <span class="font-mono">→ {{ ruleSimEvaluation.winner.target_models.join(' → ') }}</span>
                    <span v-if="ruleSimEvaluation.preemptedCount > 0" class="opacity-85">
                      （另有 {{ ruleSimEvaluation.preemptedCount }} 条低优规则被抢占）
                    </span>
                  </div>
                  <div v-else class="og-card border px-2.5 py-1 rounded-lg text-[11px] og-muted">
                    未命中任何启用规则，将按默认模型路由执行
                  </div>
                </div>
              </div>

              <div v-if="!routingRules.length" class="og-surface border rounded-xl p-5 text-center og-muted">
                暂无自定义规则。点击上方「填入示例」再点「添加规则」即可体验。
              </div>
              <div v-else-if="!filteredRoutingRules.length" class="og-surface border rounded-xl p-5 text-center og-muted space-y-2">
                <div>当前筛选条件下暂无匹配的路由规则</div>
                <button type="button" @click="resetRoutingFilters" class="og-btn-ghost border px-3 py-1 rounded-lg text-[11px] cursor-pointer">
                  重置筛选
                </button>
              </div>
              <div
                v-for="r in filteredRoutingRules"
                :key="r.id"
                :class="[
                  editingRuleId === r.id ? 'og-card-selected' : '',
                  !r.enabled ? 'opacity-65 border-dashed' : '',
                  ruleSimOpen && ruleSimEvaluation.verdictById[r.id] === 'matched'
                    ? 'border-[var(--og-success-border)]'
                    : '',
                ]"
                class="og-card border rounded-xl p-3.5 space-y-2.5 transition"
              >
                <!-- Tier 1: Header (Priority, Name, Status, Sim Verdict, Reorder & Actions) -->
                <div class="flex items-center justify-between gap-2 flex-wrap">
                  <div class="flex items-center gap-2 flex-wrap min-w-0">
                    <span class="og-badge-accent px-1.5 py-0.5 rounded font-mono text-[10px] font-semibold">P{{ r.priority }}</span>
                    <span class="font-semibold text-xs">{{ r.name }}</span>
                    <span
                      :class="r.enabled ? 'og-badge-success' : 'og-surface border og-muted'"
                      class="px-1.5 py-0 rounded text-[10px]"
                    >
                      {{ r.enabled ? '启用中' : '已停用' }}
                    </span>
                    <template v-if="ruleSimOpen">
                      <span
                        v-if="ruleSimEvaluation.verdictById[r.id] === 'matched'"
                        class="og-badge-success px-2 py-0 rounded-full text-[10px] font-semibold"
                      >
                        ✓ 当前命中
                      </span>
                      <span
                        v-else-if="ruleSimEvaluation.verdictById[r.id] === 'preempted'"
                        class="og-badge-warn px-2 py-0 rounded-full text-[10px] font-medium"
                        :title="`已被更高优先级规则「${ruleSimEvaluation.preemptedByName[r.id]}」抢占`"
                      >
                        被更高优先级抢占
                      </span>
                      <span
                        v-else-if="ruleSimEvaluation.verdictById[r.id] === 'unmatched'"
                        class="og-surface border og-muted px-2 py-0 rounded-full text-[10px]"
                      >
                        未匹配
                      </span>
                    </template>
                  </div>
                  <div v-if="canManagePlugins" class="flex items-center gap-1 shrink-0">
                    <button
                      type="button"
                      :disabled="actionBusy !== null || hasRoutingFilter || routingRuleIndex(r.id) <= 0"
                      @click="moveRoutingRule(r, -1)"
                      :title="hasRoutingFilter ? '清空筛选后可调整优先级顺序' : '提高优先级（上移）'"
                      aria-label="上移优先级"
                      class="og-btn-ghost border px-1.5 py-1 rounded-lg font-mono cursor-pointer disabled:opacity-40"
                    >
                      ↑
                    </button>
                    <button
                      type="button"
                      :disabled="actionBusy !== null || hasRoutingFilter || routingRuleIndex(r.id) >= sortedRoutingRules.length - 1"
                      @click="moveRoutingRule(r, 1)"
                      :title="hasRoutingFilter ? '清空筛选后可调整优先级顺序' : '降低优先级（下移）'"
                      aria-label="下移优先级"
                      class="og-btn-ghost border px-1.5 py-1 rounded-lg font-mono cursor-pointer disabled:opacity-40"
                    >
                      ↓
                    </button>
                    <button type="button" :disabled="actionBusy !== null" @click="startEditRoutingRule(r)" class="og-btn-ghost border px-2 py-1 rounded-lg cursor-pointer disabled:opacity-50">编辑</button>
                    <button type="button" :disabled="actionBusy !== null" @click="toggleRoutingRule(r)" :class="r.enabled ? 'og-badge-success' : 'og-surface border'" class="px-2 py-1 rounded-lg cursor-pointer disabled:opacity-50">
                      {{ r.enabled ? '停用' : '启用' }}
                    </button>
                    <button type="button" :disabled="actionBusy !== null" @click="removeRoutingRule(r.id)" class="og-badge-danger px-2 py-1 rounded-lg cursor-pointer disabled:opacity-50">删除</button>
                  </div>
                </div>

                <!-- Tier 2: IF Condition Pills -->
                <div class="og-surface border rounded-lg px-2.5 py-2 flex items-center gap-1.5 flex-wrap text-[11px]">
                  <span class="og-badge-info px-1.5 py-0 rounded font-mono text-[10px] font-bold">IF</span>
                  <span class="og-card border px-2 py-0.5 rounded font-mono">
                    模型 = {{ r.match_model === '*' ? '任意 (*)' : r.match_model }}
                  </span>
                  <span v-if="r.match_department" class="og-badge-violet px-2 py-0.5 rounded">
                    部门 = {{ r.match_department }}
                  </span>
                  <span v-if="r.match_app_id" class="og-badge-info px-2 py-0.5 rounded">
                    应用 = {{ apps.find((a) => a.id === r.match_app_id)?.name || ('#' + r.match_app_id) }}
                  </span>
                  <span v-if="r.min_chars > 0" class="og-card border px-2 py-0.5 rounded font-mono">
                    字数 ≥ {{ r.min_chars }}
                  </span>
                  <span v-if="r.require_tools" class="og-badge-warn px-2 py-0.5 rounded font-medium">含 Tools</span>
                  <span v-if="r.require_media" class="og-badge-warn px-2 py-0.5 rounded font-medium">含图片/媒体</span>
                </div>

                <!-- Tier 3: THEN Ordered Fallback Chain Chips -->
                <div class="flex items-center gap-1.5 flex-wrap text-[11px]">
                  <span class="og-badge-accent px-1.5 py-0 rounded font-mono text-[10px] font-bold">THEN</span>
                  <template v-for="(m, idx) in r.target_models" :key="m + idx">
                    <span
                      :class="idx === 0 ? 'og-badge-accent font-semibold' : 'og-code border'"
                      class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md font-mono"
                    >
                      <span class="text-[10px] opacity-80">{{ idx + 1 }}</span>
                      <span>{{ m }}</span>
                    </span>
                    <span v-if="idx < r.target_models.length - 1" class="og-muted">→</span>
                  </template>
                </div>
              </div>
            </div>
          </template>

          <!-- TAB 2: Department Budgets & FinOps Reports -->
          <template v-else-if="activeTab === 'finops'">
            <div v-if="!guidesHidden" class="og-callout-info rounded-xl p-3.5 space-y-1">
              <div class="font-semibold">使用步骤：给整个部门设一个“总钱包封顶”</div>
              <div class="leading-relaxed opacity-90">
                1. 在「应用管理」给各个 App Key 填好所属部门（例如都填 <span class="font-mono">默认部门</span> 或 <span class="font-mono">研发部</span>）。
                2. 在下方为该部门创建硬预算池，同部门下所有应用共享该上限，花超后自动返回 402 停服。
                3. 点击卡片上的「立即发报表」，自动发送成本汇总与耗尽天数预测到站内通知及负责人邮箱。
              </div>
            </div>

            <form
              v-if="canManageApps"
              autocomplete="off"
              @submit.prevent="createDeptBudget"
              :class="editingDeptId !== null ? 'og-card-selected' : ''"
              class="og-surface border rounded-xl p-4 space-y-3"
            >
              <div class="flex items-center justify-between gap-2">
                <div class="font-semibold">{{ editingDeptId !== null ? `编辑部门预算池：${deptForm.department}` : '新建部门级硬预算池' }}</div>
                <button v-if="editingDeptId !== null" type="button" @click="cancelEditDeptBudget" class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer">
                  取消编辑
                </button>
              </div>
              <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
                <div>
                  <label class="block og-muted mb-1">部门名称 <span class="og-required">*</span></label>
                  <input v-model="deptForm.department" :disabled="editingDeptId !== null" autocomplete="off" placeholder="如：默认部门" class="og-input w-full border rounded-lg px-2.5 py-2 disabled:opacity-60" />
                </div>
                <div>
                  <label class="block og-muted mb-1">预算硬上限（元）<span class="og-required">*</span></label>
                  <input v-model.number="deptForm.budget_cny" type="number" min="0.01" step="any" class="og-input w-full border rounded-lg px-2.5 py-2 font-mono og-tabular" />
                </div>
                <div>
                  <label class="block og-muted mb-1">自动重置周期</label>
                  <select v-model="deptForm.budget_period" class="og-input w-full border rounded-lg px-2.5 py-2">
                    <option value="monthly">按月自动清零</option>
                    <option value="daily">按日自动清零</option>
                    <option value="total">累计总额封顶</option>
                  </select>
                </div>
                <div>
                  <label class="block og-muted mb-1">负责人邮箱（收报表）</label>
                  <input v-model="deptForm.owner_email" autocomplete="off" placeholder="lead@company.com" class="og-input w-full border rounded-lg px-2.5 py-2" />
                </div>
                <div>
                  <label class="block og-muted mb-1">定时成本报表周期</label>
                  <select v-model="deptForm.report_schedule" class="og-input w-full border rounded-lg px-2.5 py-2">
                    <option value="weekly">每周自动发送</option>
                    <option value="monthly">每月自动发送</option>
                    <option value="none">仅手动发送</option>
                  </select>
                </div>
                <div>
                  <label class="block og-muted mb-1">软上限自动降级阈值（%，0=不降级）</label>
                  <input v-model.number="deptForm.soft_budget_pct" type="number" min="0" max="99" placeholder="如：85" class="og-input w-full border rounded-lg px-2.5 py-2 font-mono og-tabular" />
                </div>
              </div>
              <div class="flex flex-wrap items-end justify-between gap-3 pt-1">
                <div class="flex-1 min-w-[200px] max-w-sm">
                  <label class="block og-muted mb-1">软上限触发后降级目标模型</label>
                  <input v-model="deptForm.downgrade_model" list="hub-downgrade-models" autocomplete="off" placeholder="如：chat-fast" class="og-input w-full border rounded-lg px-2.5 py-2 font-mono" />
                  <datalist id="hub-downgrade-models">
                    <option v-for="m in models" :key="m.model" :value="m.model" />
                  </datalist>
                </div>
                <button type="submit" :disabled="actionBusy === 'createDept'" class="og-btn-primary px-4 py-2 rounded-lg font-medium cursor-pointer disabled:opacity-50">
                  {{ actionBusy === 'createDept' ? '保存中...' : editingDeptId !== null ? '保存修改' : '创建预算池' }}
                </button>
              </div>
            </form>

            <div class="grid grid-cols-1 xl:grid-cols-2 gap-3.5">
              <div v-if="!deptBudgets.length" class="xl:col-span-2 og-surface border rounded-xl p-6 text-center og-muted">
                尚未配置部门级硬预算池。
              </div>
              <div
                v-for="d in deptBudgets"
                :key="d.id"
                :class="editingDeptId === d.id ? 'og-card-selected' : ''"
                class="og-card border rounded-xl p-4 space-y-2.5"
              >
                <div class="flex items-center justify-between gap-2">
                  <div>
                    <div class="font-semibold text-sm flex items-center gap-1.5 flex-wrap">
                      <span>{{ d.department }}</span>
                      <span
                        v-if="d.soft_budget_pct && d.soft_budget_pct > 0 && d.downgrade_model"
                        class="og-badge-warn px-1.5 py-0.5 rounded font-mono text-[10px]"
                      >
                        ≥{{ d.soft_budget_pct }}%→{{ d.downgrade_model }}
                      </span>
                    </div>
                    <div class="og-muted text-[11px]">
                      周期：{{ BUDGET_PERIOD_LABELS[d.budget_period] || d.budget_period }} · 报表：{{ REPORT_SCHEDULE_LABELS[d.report_schedule] || d.report_schedule }} · 负责人：{{ d.owner_email || '未填' }}
                    </div>
                  </div>
                  <span :class="d.usage_pct >= 90 ? 'og-badge-danger' : d.usage_pct >= 70 ? 'og-badge-warn' : 'og-badge-success'" class="px-2 py-0.5 rounded font-mono og-tabular shrink-0">
                    {{ d.usage_pct }}%
                  </span>
                </div>
                <div class="relative w-full h-2 rounded-full overflow-hidden og-surface-2">
                  <div
                    class="h-full rounded-full transition-all"
                    :class="d.usage_pct >= 90 ? 'bg-rose-500' : d.usage_pct >= 70 ? 'bg-amber-500' : 'bg-indigo-500'"
                    :style="{ width: `${Math.min(100, d.usage_pct)}%` }"
                  />
                  <div
                    v-if="d.soft_budget_pct && d.soft_budget_pct > 0"
                    class="absolute top-0 bottom-0 w-[2px] bg-[var(--og-text)] ring-1 ring-[var(--og-card)] z-[2]"
                    :style="{ left: `${Math.min(99, d.soft_budget_pct)}%` }"
                    :title="`软上限降级阈值：${d.soft_budget_pct}%`"
                  />
                </div>
                <div class="grid grid-cols-3 gap-2 text-[11px] og-surface rounded-lg p-2 og-tabular">
                  <div class="min-w-0">
                    <div class="og-muted">已用 / 总额</div>
                    <div class="font-mono font-semibold leading-tight mt-0.5" :title="`精确已用：¥${d.used_cny.toFixed(4)}`">
                      ¥{{ d.used_cny.toFixed(2) }}
                    </div>
                    <div class="font-mono og-muted text-[10px] leading-tight">/ ¥{{ d.budget_cny }}</div>
                  </div>
                  <div class="min-w-0">
                    <div class="og-muted">近7天日均</div>
                    <div class="font-mono mt-0.5">¥{{ d.daily_burn_cny.toFixed(4) }}/天</div>
                  </div>
                  <div class="min-w-0">
                    <div class="og-muted">预计可用</div>
                    <div class="font-mono mt-0.5">{{ d.projected_days_left !== null ? `${d.projected_days_left} 天` : '充足' }}</div>
                  </div>
                </div>
                <div class="flex flex-wrap items-center justify-between gap-2 pt-1.5 border-t og-border">
                  <span class="og-muted text-[10px] og-tabular">近7天 {{ d.window_requests }} 次 · {{ d.window_tokens.toLocaleString() }} tokens</span>
                  <div v-if="canManageApps" class="flex items-center gap-1.5 flex-wrap">
                    <button type="button" :disabled="actionBusy !== null" @click="startEditDeptBudget(d)" class="og-btn-ghost border px-2.5 py-1 rounded-lg cursor-pointer disabled:opacity-50">编辑</button>
                    <button type="button" :disabled="actionBusy !== null" @click="sendDeptReport(d)" class="og-badge-accent px-2.5 py-1 rounded-lg cursor-pointer disabled:opacity-50">
                      {{ actionBusy === `sendReport:${d.id}` ? '发送中...' : '立即发报表' }}
                    </button>
                    <button type="button" :disabled="actionBusy !== null" @click="removeDeptBudget(d.id)" class="og-badge-danger px-2.5 py-1 rounded-lg cursor-pointer disabled:opacity-50">删除</button>
                  </div>
                </div>
              </div>
            </div>
          </template>

          <!-- TAB 3: Self-Service Approvals -->
          <template v-else-if="activeTab === 'approvals'">
            <div v-if="!guidesHidden" class="og-callout-info rounded-xl p-3.5 space-y-1">
              <div class="font-semibold">使用步骤：开发者自助提单 → 管理员一键批准自动生效</div>
              <div class="leading-relaxed opacity-90">
                ① <strong>谁来审批？</strong>拥有 <span class="font-mono">apps:write</span>（应用管理）权限的管理员负责审批（默认角色：<strong>超级管理员 super_admin</strong>、<strong>运维工程师 ops_engineer</strong>；可在左侧「权限中心 → 角色管理」自定义）。
                <br />② 提交后，管理员侧边栏「企业治理中心」与右上角通知铃铛都会收到待批提醒；点击下方「批准并生效」后，系统<strong>自动写入新模型授权或新预算</strong>，无需手动再去应用管理配置。
              </div>
            </div>

            <form v-if="canSubmitApprovals !== false" autocomplete="off" @submit.prevent="submitApproval" class="og-surface border rounded-xl p-4 space-y-3.5">
              <div class="font-semibold">发起新申请单</div>

              <!-- 2-Card Request Type Selector (R7-UI-06) -->
              <div class="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                <button
                  type="button"
                  @click="approvalForm.request_type = 'model_grant'"
                  :class="approvalForm.request_type === 'model_grant' ? 'og-card-selected' : 'og-card og-row-hover'"
                  class="border rounded-xl p-3 text-left cursor-pointer transition space-y-1"
                >
                  <div class="flex items-center justify-between gap-2">
                    <span class="font-semibold text-xs">申请开通新模型权限</span>
                    <span
                      :class="approvalForm.request_type === 'model_grant' ? 'og-badge-accent' : 'og-surface border og-muted'"
                      class="px-1.5 py-0 rounded text-[10px] font-mono"
                    >
                      model_grant
                    </span>
                  </div>
                  <div class="og-muted text-[11px] leading-snug">
                    为白名单受限应用申请追加逻辑模型访问授权，审批通过自动写入模型白名单。
                  </div>
                </button>
                <button
                  type="button"
                  @click="approvalForm.request_type = 'budget_increase'"
                  :class="approvalForm.request_type === 'budget_increase' ? 'og-card-selected' : 'og-card og-row-hover'"
                  class="border rounded-xl p-3 text-left cursor-pointer transition space-y-1"
                >
                  <div class="flex items-center justify-between gap-2">
                    <span class="font-semibold text-xs">申请提升应用预算上限</span>
                    <span
                      :class="approvalForm.request_type === 'budget_increase' ? 'og-badge-accent' : 'og-surface border og-muted'"
                      class="px-1.5 py-0 rounded text-[10px] font-mono"
                    >
                      budget_increase
                    </span>
                  </div>
                  <div class="og-muted text-[11px] leading-snug">
                    提高应用周期或总额预算封顶，审批通过自动扩容，无需手工修改应用配置。
                  </div>
                </button>
              </div>

              <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label class="block og-muted mb-1">目标应用 <span class="og-required">*</span></label>
                  <select v-model.number="approvalForm.app_id" class="og-input w-full border rounded-lg px-2.5 py-1.5 cursor-pointer">
                    <option v-if="!apps.length" :value="0">暂无可选应用</option>
                    <option v-for="a in apps" :key="a.id" :value="a.id">
                      {{ a.name }} (当前 ¥{{ a.budget_cny }} · {{ a.model_access_mode === 'restricted' ? '白名单模式' : '全量模型' }})
                    </option>
                  </select>
                </div>
                <div>
                  <label class="block og-muted mb-1">申请理由</label>
                  <input v-model="approvalForm.reason" autocomplete="off" placeholder="如：新业务上线需要扩量 / 接入多模态能力" class="og-input w-full border rounded-lg px-2.5 py-1.5" />
                </div>
              </div>

              <!-- Budget Increase Context Bar + Quick Chips + Preview (R7-UE-10) -->
              <div v-if="approvalForm.request_type === 'budget_increase'" class="og-card border rounded-xl p-3 space-y-2.5">
                <div v-if="approvalSelectedApp" class="space-y-1.5">
                  <div class="flex flex-wrap items-center justify-between gap-2 text-[11px] og-tabular">
                    <span class="font-medium">
                      {{ approvalSelectedApp.name }} 当前预算水位
                      <span class="og-muted font-normal">({{ BUDGET_PERIOD_LABELS[approvalSelectedApp.budget_period || 'total'] || '累计总额' }})</span>
                    </span>
                    <span class="font-mono">
                      已用 <strong>¥{{ approvalCurrentUsed.toFixed(2) }}</strong> / 上限 <strong>¥{{ approvalCurrentBudget }}</strong>
                      ({{ approvalCurrentUsedPct }}%)
                    </span>
                  </div>
                  <div class="h-1.5 w-full rounded-full overflow-hidden og-surface-2">
                    <div
                      class="h-full rounded-full transition-all"
                      :class="approvalCurrentUsedPct >= 90 ? 'bg-rose-500' : approvalCurrentUsedPct >= 70 ? 'bg-amber-500' : 'bg-indigo-500'"
                      :style="{ width: `${approvalCurrentUsedPct}%` }"
                    />
                  </div>
                </div>

                <div class="grid grid-cols-1 sm:grid-cols-2 gap-3 items-end">
                  <div>
                    <label class="block og-muted mb-1">申请提升至（元）<span class="og-required">*</span></label>
                    <input
                      v-model.number="approvalForm.requested_budget_cny"
                      type="number"
                      min="0.01"
                      step="any"
                      :class="approvalBudgetTooLow ? 'og-input-error' : ''"
                      class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono og-tabular"
                    />
                  </div>
                  <div class="space-y-1">
                    <div class="og-muted text-[11px]">快捷增量预设：</div>
                    <div class="flex flex-wrap items-center gap-1.5">
                      <button type="button" @click="applyBudgetQuickChip('add50')" class="og-btn-ghost border px-2 py-1 rounded-lg font-mono text-[11px] cursor-pointer">+¥50</button>
                      <button type="button" @click="applyBudgetQuickChip('add100')" class="og-btn-ghost border px-2 py-1 rounded-lg font-mono text-[11px] cursor-pointer">+¥100</button>
                      <button type="button" @click="applyBudgetQuickChip('add500')" class="og-btn-ghost border px-2 py-1 rounded-lg font-mono text-[11px] cursor-pointer">+¥500</button>
                      <button type="button" @click="applyBudgetQuickChip('double')" class="og-badge-accent px-2 py-1 rounded-lg font-mono text-[11px] cursor-pointer">翻倍 ×2</button>
                    </div>
                  </div>
                </div>

                <div v-if="approvalSelectedApp" class="flex flex-wrap items-center justify-between gap-2 pt-1 border-t og-border text-[11px]">
                  <span v-if="approvalBudgetTooLow" class="font-medium" style="color: var(--og-danger-text)">
                    申请预算 ¥{{ approvalForm.requested_budget_cny || 0 }} 须高于当前预算上限 ¥{{ approvalCurrentBudget }}
                  </span>
                  <span v-else class="og-badge-success px-2.5 py-0.5 rounded-lg font-mono og-tabular">
                    变更预览：¥{{ approvalCurrentBudget }} → ¥{{ approvalForm.requested_budget_cny }} (+¥{{ approvalBudgetDelta.toFixed(2) }})
                  </span>
                </div>
              </div>

              <!-- Model Grant Selector with All-Mode Notice & Search Box (R7-UE-10) -->
              <div v-if="approvalForm.request_type === 'model_grant'" class="space-y-2">
                <div
                  v-if="approvalSelectedApp && approvalSelectedApp.model_access_mode === 'all'"
                  class="og-callout-info rounded-xl px-3 py-2 text-[11px] leading-relaxed"
                >
                  提示：应用「<strong>{{ approvalSelectedApp.name }}</strong>」当前为<strong>全量模型放行 (all)</strong> 模式，已可直接调用全部已启用模型；通常仅「白名单受限模式」的应用才需要提交模型开通申请。
                </div>
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <label class="block og-muted">点击勾选需要开通的模型 <span class="og-required">*</span>（已选 {{ approvalForm.selected_models.length }} 个）</label>
                  <div v-if="models.length" class="og-search-box w-full sm:w-56">
                    <svg class="og-search-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" /></svg>
                    <input
                      v-model="approvalModelSearch"
                      placeholder="搜索逻辑模型名..."
                      class="og-input w-full border rounded-lg py-1 text-[11px] font-mono"
                    />
                    <button v-if="approvalModelSearch" type="button" aria-label="清空模型搜索" @click="approvalModelSearch = ''" class="og-search-clear">✕</button>
                  </div>
                </div>
                <div v-if="!models.length" class="og-muted text-[11px]">当前暂无已启用的逻辑模型，请先在左侧「模型管理」添加模型。</div>
                <div v-else-if="!filteredApprovalModels.length" class="og-muted text-[11px] py-2">未找到匹配「{{ approvalModelSearch }}」的模型</div>
                <div v-else class="flex flex-wrap gap-1.5 max-h-40 overflow-y-auto pr-1">
                  <button
                    v-for="m in filteredApprovalModels"
                    :key="m.model"
                    type="button"
                    @click="toggleApprovalModel(m.model)"
                    :class="approvalForm.selected_models.includes(m.model) ? 'og-badge-accent font-semibold' : 'og-card border og-muted'"
                    class="px-2.5 py-1 rounded-lg font-mono cursor-pointer inline-flex items-center gap-1"
                  >
                    <span>{{ approvalForm.selected_models.includes(m.model) ? '✓' : '+' }}</span>
                    <span>{{ m.model }}</span>
                    <span
                      v-if="approvalSelectedAppGrantedSet.has(m.model)"
                      class="og-badge-success px-1 py-0 rounded text-[9px]"
                    >
                      已授权
                    </span>
                  </button>
                </div>
              </div>
              <div class="flex justify-end">
                <button
                  type="submit"
                  :disabled="actionBusy === 'submitApproval' || !apps.length || approvalBudgetTooLow"
                  class="og-btn-primary px-4 py-1.5 rounded-lg cursor-pointer disabled:opacity-50"
                >
                  {{ actionBusy === 'submitApproval' ? '提交中...' : '提交审批单' }}
                </button>
              </div>
            </form>

            <div class="space-y-2.5">
              <div class="flex items-center justify-between gap-2 flex-wrap">
                <div class="font-semibold og-tabular">
                  工单列表 ({{ hasApprovalFilter ? `${filteredApprovals.length} / ${approvals.length}` : approvals.length }})
                </div>
                <span :class="canReviewApprovals ? 'og-badge-success' : 'og-surface border og-muted'" class="px-2 py-0.5 rounded text-[11px]">
                  {{
                    canReviewApprovals
                      ? '当前账号拥有审批权（可直接在下方批准/驳回）'
                      : canSubmitApprovals === false
                        ? '只读视图：当前账号无提单与审批权限'
                        : '当前账号仅可提单（提交后由管理员审批）'
                  }}
                </span>
              </div>
              <div v-if="approvals.length" class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex flex-wrap items-center gap-1.5">
                  <button
                    v-for="tab in [
                      { id: 'pending' as const, label: `待审批 (${approvalStatusCounts.pending})` },
                      { id: 'approved' as const, label: `已通过 (${approvalStatusCounts.approved})` },
                      { id: 'rejected' as const, label: `已驳回 (${approvalStatusCounts.rejected})` },
                      { id: 'all' as const, label: `全部 (${approvalStatusCounts.all})` },
                    ]"
                    :key="tab.id"
                    type="button"
                    @click="approvalStatusFilter = tab.id"
                    :class="approvalStatusFilter === tab.id ? 'og-seg-active' : 'og-btn-ghost'"
                    class="px-2.5 py-1 rounded-lg border text-[11px] cursor-pointer og-tabular"
                  >
                    {{ tab.label }}
                  </button>
                </div>
                <div class="og-search-box w-full sm:w-64">
                  <svg class="og-search-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" /></svg>
                  <input
                    v-model="approvalSearchQuery"
                    placeholder="搜索应用 / 申请人 / 理由 / 模型..."
                    class="og-input w-full border rounded-lg py-1 text-[11px]"
                  />
                  <button v-if="approvalSearchQuery" type="button" aria-label="清空搜索" @click="approvalSearchQuery = ''" class="og-search-clear">✕</button>
                </div>
              </div>
              <div v-if="!approvals.length" class="og-surface border rounded-xl p-6 text-center og-muted">暂无申请工单。</div>
              <div v-else-if="!filteredApprovals.length" class="og-surface border rounded-xl p-6 text-center og-muted space-y-2">
                <div>当前筛选条件下暂无匹配的申请工单</div>
                <button type="button" @click="resetApprovalFilters" class="og-btn-ghost border px-3 py-1 rounded-lg text-[11px] cursor-pointer">
                  重置筛选
                </button>
              </div>
              <div
                v-for="a in filteredApprovals"
                :key="a.id"
                class="og-card border border-l-[3px] rounded-xl px-4 py-3 space-y-2"
                :style="{
                  borderLeftColor:
                    a.status === 'approved'
                      ? 'var(--og-success-text)'
                      : a.status === 'rejected'
                        ? 'var(--og-danger-text)'
                        : 'var(--og-warn-text)',
                }"
              >
                <div class="flex items-start justify-between gap-3 flex-wrap">
                  <div class="space-y-1.5 min-w-0 flex-1">
                    <div class="flex items-center gap-2 flex-wrap">
                      <span :class="a.status === 'approved' ? 'og-badge-success' : a.status === 'rejected' ? 'og-badge-danger' : 'og-badge-warn'" class="px-2 py-0.5 rounded text-[10px] font-semibold">
                        {{ a.status === 'approved' ? '已通过' : a.status === 'rejected' ? '已驳回' : '待审批' }}
                      </span>
                      <span class="font-semibold">{{ a.app_name }}</span>
                      <span class="og-muted font-mono text-[10px]">#{{ a.id }}</span>
                      <span
                        v-if="a.request_type === 'budget_increase'"
                        class="og-badge-accent px-2 py-0.5 rounded font-mono text-[11px] font-semibold"
                      >
                        提额至 ¥{{ a.requested_budget_cny }}
                      </span>
                    </div>

                    <div v-if="a.request_type === 'model_grant'" class="flex items-center gap-1.5 flex-wrap">
                      <span class="og-muted text-[11px]">申请模型：</span>
                      <span
                        v-for="mName in a.requested_models"
                        :key="mName"
                        class="og-code border px-2 py-0.5 rounded font-mono text-[11px]"
                      >
                        {{ mName }}
                      </span>
                    </div>

                    <div
                      v-if="a.reason"
                      class="og-surface border-l-2 rounded-r-lg px-2.5 py-1.5 text-[11px] leading-relaxed"
                      style="border-left-color: var(--og-border-strong)"
                    >
                      {{ a.reason }}
                    </div>

                    <div class="og-muted text-[11px] flex flex-wrap items-center gap-x-2 gap-y-0.5">
                      <span>申请人：{{ a.applicant_username }}</span>
                      <span>· {{ formatTime(a.created_at) }}</span>
                      <span v-if="a.reviewer_username">· 审批人：{{ a.reviewer_username }}</span>
                      <span v-if="a.review_note">· 意见：{{ a.review_note }}</span>
                    </div>
                  </div>
                  <div class="flex items-center gap-1.5 shrink-0 flex-wrap">
                    <button
                      type="button"
                      @click="copyApprovalSummary(a)"
                      class="og-btn-ghost border px-2.5 py-1 rounded-lg text-[11px] cursor-pointer"
                    >
                      复制摘要
                    </button>
                    <template v-if="a.status === 'pending' && (a.can_review_this ?? canReviewApprovals)">
                      <button type="button" :disabled="actionBusy === `review:${a.id}`" @click="reviewApproval(a, 'approve')" class="og-badge-success px-3 py-1 rounded-lg cursor-pointer disabled:opacity-50">批准并生效</button>
                      <button type="button" :disabled="actionBusy === `review:${a.id}`" @click="startRejectApproval(a)" class="og-badge-danger px-3 py-1 rounded-lg cursor-pointer disabled:opacity-50">驳回</button>
                    </template>
                    <span
                      v-else-if="a.status === 'pending' && canReviewApprovals && a.can_review_this === false"
                      class="og-surface border og-muted px-2.5 py-1 rounded-lg text-[11px] shrink-0"
                    >
                      {{ a.cannot_review_reason || '待他人审批' }}
                    </span>
                  </div>
                </div>
                <form
                  v-if="rejectingApprovalId === a.id"
                  @submit.prevent="reviewApproval(a, 'reject', rejectReasonDraft)"
                  class="og-surface border rounded-lg p-2.5 flex flex-wrap items-center gap-2"
                >
                  <input
                    v-model="rejectReasonDraft"
                    placeholder="填写驳回理由（留空则使用默认说明“暂不符合配额条件”）..."
                    class="og-input flex-1 min-w-[200px] border rounded-lg px-2.5 py-1"
                  />
                  <button type="button" @click="rejectingApprovalId = null" class="og-btn-ghost border px-2.5 py-1 rounded-lg cursor-pointer">取消</button>
                  <button type="submit" :disabled="actionBusy === `review:${a.id}`" class="og-badge-danger px-3 py-1 rounded-lg font-medium cursor-pointer disabled:opacity-50">确认驳回</button>
                </form>
              </div>
            </div>
          </template>

          <!-- TAB 4: Quality Eval -->
          <template v-else-if="activeTab === 'quality'">
            <div v-if="!guidesHidden" class="og-callout-info rounded-xl p-3.5 space-y-1">
              <div class="font-semibold">使用步骤：自动抽查模型回答质量，防“模型暗降智 / 拒答 / 复读”</div>
              <div class="leading-relaxed opacity-90">
                开启左侧「线上响应异步自动质检」并设好抽样比例（例如 0.1 = 抽检 10% 线上请求）后保存；你也可以直接在右侧点「立即评估并记录」测试打分效果。
              </div>
            </div>

            <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div class="og-surface border rounded-xl p-4 space-y-3">
                <div class="flex items-center justify-between gap-2">
                  <div class="font-semibold">线上流量异步抽检配置</div>
                  <div class="flex items-center gap-2">
                    <span :class="qualityConfig.enabled ? 'og-badge-success' : 'og-surface og-muted border'" class="px-1.5 py-0.5 rounded text-[10px]">
                      {{ qualityConfig.enabled ? '已启用' : '已关闭' }}
                    </span>
                    <button
                      type="button"
                      role="switch"
                      :aria-checked="qualityConfig.enabled"
                      aria-label="开启线上响应异步自动质检"
                      :disabled="!canManagePlugins"
                      @click="canManagePlugins && (qualityConfig.enabled = !qualityConfig.enabled)"
                      :data-on="String(qualityConfig.enabled)"
                      class="og-switch-sm disabled:opacity-60"
                    >
                      <span class="og-switch-sm-knob" />
                    </button>
                  </div>
                </div>
                <div class="og-muted text-[11px]">异步抽检不影响用户首字延迟，低于告警线自动记录预警。</div>
                <div class="grid grid-cols-2 gap-3">
                  <div>
                    <label class="block og-muted mb-1">抽样比例 (0~1，如 0.1=10%)</label>
                    <input v-model.number="qualityConfig.sample_rate" :disabled="!canManagePlugins" type="number" step="0.05" min="0" max="1" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono disabled:opacity-60" />
                  </div>
                  <div>
                    <label class="block og-muted mb-1">低分告警线 (低于此分触发告警)</label>
                    <input v-model.number="qualityConfig.min_score_alert" :disabled="!canManagePlugins" type="number" step="0.5" min="1" max="5" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono disabled:opacity-60" />
                  </div>
                </div>
                <button v-if="canManagePlugins" :disabled="actionBusy === 'saveQuality' || !qualityConfigLoaded" @click="saveQualityConfig" class="og-btn-primary px-4 py-1.5 rounded-lg cursor-pointer disabled:opacity-50">保存抽检配置</button>
              </div>

              <div class="og-surface border rounded-xl p-4 space-y-2.5">
                <div class="font-semibold">手动试评一条回答</div>
                <div>
                  <label class="block og-muted mb-1">被测模型名称</label>
                  <input v-model="manualEvalForm.logical_model" autocomplete="off" placeholder="如 deepseek-flash" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                </div>
                <div>
                  <label class="block og-muted mb-1">测试 Prompt（用户输入）</label>
                  <input v-model="manualEvalForm.prompt" autocomplete="off" placeholder="输入对应提问内容..." class="og-input w-full border rounded-lg px-2.5 py-1.5" />
                </div>
                <div>
                  <label class="block og-muted mb-1">模型回复内容（试着输入“我不能提供”看看低分检测）</label>
                  <textarea v-model="manualEvalForm.response" rows="2" class="og-input w-full border rounded-lg px-2.5 py-1.5" />
                </div>
                <button v-if="canManagePlugins" :disabled="actionBusy === 'runManualEval'" @click="runManualEval" class="og-badge-accent px-3 py-1.5 rounded-lg cursor-pointer disabled:opacity-50">
                  {{ actionBusy === 'runManualEval' ? '评估中...' : '立即评估并记录' }}
                </button>
              </div>
            </div>

            <div v-if="qualityByModel.length" class="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
              <div v-for="m in qualityByModel" :key="m.logical_model" class="og-card border rounded-xl p-3">
                <div class="font-mono font-semibold truncate">{{ m.logical_model }}</div>
                <div
                  class="text-lg font-mono font-bold mt-1"
                  :style="
                    m.avg_score >= 4
                      ? 'color: var(--og-success-text)'
                      : m.avg_score >= 3
                        ? 'color: var(--og-warn-text)'
                        : 'color: var(--og-danger-text)'
                  "
                >
                  {{ m.avg_score }} <span class="text-[11px] og-muted font-normal">/ 5.0</span>
                </div>
                <div class="og-muted text-[10px]">样本 {{ m.sample_count }} 条 · 最低 {{ m.min_score }}</div>
              </div>
            </div>

            <div class="space-y-2.5">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="font-semibold og-tabular">
                  最近质检记录 ({{ hasQualityFilter ? `${filteredQualityItems.length} / ${qualityItems.length}` : qualityItems.length }})
                </div>
                <div v-if="qualityItems.length" class="flex flex-wrap items-center gap-2.5">
                  <select
                    v-model="qualityModelFilter"
                    aria-label="按模型筛选质检记录"
                    class="og-input border rounded-lg px-2.5 py-1 text-[11px] font-mono cursor-pointer"
                  >
                    <option value="all">全部模型</option>
                    <option v-for="mName in qualityAvailableModels" :key="mName" :value="mName">{{ mName }}</option>
                  </select>
                  <label class="inline-flex items-center gap-1.5 cursor-pointer select-none text-[11px]">
                    <input v-model="qualityLowScoreOnly" type="checkbox" />
                    <span>仅看低分预警 (&lt; {{ qualityConfig.min_score_alert }} 分)</span>
                  </label>
                </div>
              </div>
              <div v-if="!qualityItems.length" class="og-surface border rounded-xl p-5 text-center og-muted">暂无抽检记录，可点上方「立即评估并记录」试跑一条。</div>
              <div v-else-if="!filteredQualityItems.length" class="og-surface border rounded-xl p-5 text-center og-muted space-y-2">
                <div>当前筛选条件下暂无符合条件的质检记录</div>
                <button type="button" @click="resetQualityFilters" class="og-btn-ghost border px-3 py-1 rounded-lg text-[11px] cursor-pointer">
                  重置筛选
                </button>
              </div>
              <div v-for="q in filteredQualityItems" :key="q.id" class="og-card border rounded-xl px-4 py-2.5 space-y-2">
                <div class="flex items-center justify-between gap-3">
                  <div class="min-w-0 space-y-0.5 flex-1">
                    <div class="flex items-center gap-2 flex-wrap">
                      <span class="font-mono font-semibold">{{ q.logical_model }}</span>
                      <span class="og-muted text-[11px]">{{ q.reason }}</span>
                      <span v-if="q.created_at" class="og-muted font-mono text-[10px]">· {{ formatTime(q.created_at) }}</span>
                    </div>
                    <div class="og-muted text-[11px] truncate">回复预览：{{ q.response_preview }}</div>
                  </div>
                  <div class="flex items-center gap-1.5 shrink-0">
                    <span :class="q.score >= 4 ? 'og-badge-success' : q.score >= 3 ? 'og-badge-warn' : 'og-badge-danger'" class="px-2.5 py-0.5 rounded font-mono font-semibold">
                      {{ q.score }} / 5
                    </span>
                    <button
                      type="button"
                      @click="toggleQualityExpand(q.id)"
                      class="og-btn-ghost border px-2 py-0.5 rounded text-[10px] cursor-pointer"
                    >
                      {{ expandedQualityIds[q.id] ? '收起' : '详情' }}
                    </button>
                  </div>
                </div>
                <div v-if="expandedQualityIds[q.id]" class="og-surface border rounded-lg p-3 space-y-2 text-[11px]">
                  <div v-if="q.dimensions && Object.keys(q.dimensions).length" class="flex flex-wrap gap-1.5 font-mono">
                    <span v-for="(val, dim) in q.dimensions" :key="dim" class="og-card border px-2 py-0.5 rounded">
                      {{ dim }}: {{ val }}
                    </span>
                  </div>
                  <div v-if="q.prompt_preview">
                    <div class="og-muted mb-0.5">输入 Prompt：</div>
                    <div class="og-code border rounded p-2 whitespace-pre-wrap break-all">{{ q.prompt_preview }}</div>
                  </div>
                  <div>
                    <div class="og-muted mb-0.5">完整回复预览：</div>
                    <div class="og-code border rounded p-2 whitespace-pre-wrap break-all">{{ q.response_preview || '（空）' }}</div>
                  </div>
                </div>
              </div>
            </div>
          </template>

          <!-- TAB 5: MCP Tool Gateway -->
          <template v-else-if="activeTab === 'mcp'">
            <div v-if="!guidesHidden" class="og-callout-info rounded-xl p-3.5 space-y-1">
              <div class="font-semibold">什么是 MCP 工具网关？3 步用起来</div>
              <div class="leading-relaxed opacity-90">
                如果你有外部/内网的 HTTP MCP 工具服务（例如 GitHub、数据库查询、内部工单 MCP），不用把它的密钥发给每个员工：
                <br />1. 在下方把上游 MCP 的 HTTP 地址与鉴权头注册进来，并填好<strong>允许调用的工具白名单</strong>（屏蔽删库等高危工具）。
                <br />2. 点「探测工具」拉取它的工具列表，再点「复制入口」拿到统一网关地址 <span class="font-mono">{{ gatewayOrigin }}/mcp/&lt;路由标识&gt;</span>。
                <br />3. 在 Cursor / Claude / Agent 里配置该入口 + OmniGate App Key，所有工具调用自动过白名单并写入审计日志。
              </div>
            </div>

            <form v-if="canManagePlugins" autocomplete="off" @submit.prevent="createMcpServer" class="og-surface border rounded-xl p-4 space-y-3">
              <div class="flex items-center justify-between">
                <div class="font-semibold">{{ editingMcpId !== null ? '编辑托管 MCP Server' : '托管新的上游 MCP Server' }}</div>
                <button v-if="editingMcpId !== null" type="button" @click="cancelEditMcp" class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer">取消编辑</button>
                <button v-else type="button" @click="fillMcpExample" class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer">填入示例</button>
              </div>
              <div class="grid grid-cols-1 sm:grid-cols-4 gap-3">
                <div>
                  <label class="block og-muted mb-1">路由标识 *（英文/数字）</label>
                  <input v-model="mcpForm.name" :disabled="editingMcpId !== null" name="mcp_server_name" autocomplete="off" placeholder="如：github-mcp" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono disabled:opacity-60" />
                </div>
                <div>
                  <label class="block og-muted mb-1">显示名称（中文备注）</label>
                  <input v-model="mcpForm.title" name="mcp_server_title" autocomplete="off" placeholder="如：GitHub 代码检索" class="og-input w-full border rounded-lg px-2.5 py-1.5" />
                </div>
                <div>
                  <label class="block og-muted mb-1">上游 MCP HTTP 地址 *</label>
                  <input v-model="mcpForm.upstream_url" name="mcp_upstream_url" autocomplete="off" placeholder="https://your-mcp-server/rpc" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                </div>
                <div>
                  <label class="block og-muted mb-1">传输协议</label>
                  <select v-model="mcpForm.transport" class="og-input w-full border rounded-lg px-2.5 py-1.5 cursor-pointer font-mono">
                    <option value="streamable_http">streamable_http</option>
                    <option value="sse">sse</option>
                  </select>
                </div>
              </div>
              <div class="grid grid-cols-1 sm:grid-cols-3 gap-3 items-end">
                <div>
                  <label class="block og-muted mb-1">上游 Authorization 头（{{ editingMcpId !== null ? '留空保持原密钥不变' : '可选，加密保存' }}）</label>
                  <input v-model="mcpForm.auth_header" name="mcp_auth_header" type="password" autocomplete="new-password" placeholder="如：Bearer ghp_xxx（无认证可留空）" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                </div>
                <div>
                  <label class="block og-muted mb-1">允许的工具白名单（* 表示全部放行）</label>
                  <input v-model="mcpForm.allowed_tools_text" name="mcp_allowed_tools" autocomplete="off" placeholder="* 或逗号分隔：search_docs, get_issue" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                </div>
                <button type="submit" :disabled="actionBusy === 'createMcp'" class="og-btn-primary px-3 py-1.5 rounded-lg cursor-pointer disabled:opacity-50">
                  {{ actionBusy === 'createMcp' ? '保存中...' : editingMcpId !== null ? '保存修改' : '注册 MCP 服务' }}
                </button>
              </div>
            </form>

            <div class="space-y-2.5">
              <div v-if="!mcpServers.length" class="og-surface border rounded-xl p-6 text-center og-muted">
                暂未托管 MCP 服务。可先点上方「填入示例」了解填写格式。
              </div>
              <div v-for="s in mcpServers" :key="s.id" :class="editingMcpId === s.id ? 'og-card-selected' : ''" class="og-card border rounded-xl p-4 space-y-2.5">
                <div class="flex items-start justify-between gap-2 flex-wrap">
                  <div class="min-w-0 flex-1 space-y-1.5">
                    <div class="font-semibold text-sm flex items-center gap-2 flex-wrap">
                      <span>{{ s.title }}</span>
                      <span class="og-badge-accent px-1.5 py-0.5 rounded font-mono text-[10px]">{{ s.endpoint_path }}</span>
                      <span :class="s.enabled ? 'og-badge-success' : 'og-surface og-muted border'" class="px-1.5 py-0.5 rounded text-[10px]">{{ s.enabled ? '已启用' : '已停用' }}</span>
                      <span
                        :class="s.has_auth_header ? 'og-badge-success' : 'og-surface og-muted border'"
                        class="px-1.5 py-0.5 rounded text-[10px]"
                      >
                        {{ s.has_auth_header ? '已加密鉴权' : '无鉴权' }}
                      </span>
                      <span class="og-badge-info px-1.5 py-0.5 rounded font-mono text-[10px]">{{ s.transport || 'streamable_http' }}</span>
                      <span class="og-muted font-mono text-[11px] og-tabular">累计调用 {{ s.call_count }} 次</span>
                    </div>
                    <div class="flex items-center gap-2 min-w-0">
                      <span class="og-muted text-[11px] shrink-0">上游地址</span>
                      <code
                        class="og-code border rounded-md px-2 py-0.5 font-mono text-[11px] truncate max-w-full block"
                        :title="s.upstream_url"
                      >
                        {{ s.upstream_url }}
                      </code>
                    </div>
                  </div>
                  <div class="flex items-center gap-1.5 flex-wrap shrink-0">
                    <button
                      v-if="canManagePlugins"
                      type="button"
                      :disabled="actionBusy !== null"
                      @click="probeMcp(s)"
                      class="og-badge-accent px-2.5 py-1 rounded-lg font-medium cursor-pointer disabled:opacity-50"
                    >
                      {{ actionBusy === `probeMcp:${s.id}` ? '探测中...' : '探测工具' }}
                    </button>
                    <button
                      type="button"
                      @click="copyMcpClientJson(s)"
                      class="og-badge-info px-2.5 py-1 rounded-lg font-medium cursor-pointer"
                      title="复制 Cursor / Claude Desktop 标准 mcpServers JSON 配置"
                    >
                      复制接入 JSON
                    </button>
                  </div>
                </div>
                <div class="flex items-center justify-between gap-2 flex-wrap pt-1.5 border-t og-border text-[11px]">
                  <div class="flex items-center gap-1 flex-wrap">
                    <button
                      type="button"
                      @click="$emit('copy', `${gatewayOrigin}${s.endpoint_path}`, 'MCP 网关入口')"
                      class="og-action-link og-muted"
                    >
                      复制入口
                    </button>
                    <template v-if="canManagePlugins">
                      <button
                        type="button"
                        :disabled="actionBusy !== null"
                        @click="startEditMcp(s)"
                        class="og-action-link disabled:opacity-50"
                        style="color: var(--og-accent-text)"
                      >
                        编辑
                      </button>
                      <button
                        type="button"
                        :disabled="actionBusy !== null"
                        @click="toggleMcpEnabled(s)"
                        class="og-action-link og-muted disabled:opacity-50"
                      >
                        {{ s.enabled ? '停用' : '启用' }}
                      </button>
                      <button
                        type="button"
                        :disabled="actionBusy !== null"
                        @click="removeMcp(s.id)"
                        class="og-action-link disabled:opacity-50"
                        style="color: var(--og-danger-text)"
                      >
                        删除
                      </button>
                    </template>
                  </div>
                  <span class="og-muted font-mono text-[10px]">白名单规则：{{ s.allowed_tools.join(', ') }}</span>
                </div>
                <!-- 3-Col Tool Description Card Matrix + Allowed Progress Bar (R7-UI-07) -->
                <div v-if="s.cached_tools.length" class="space-y-2.5 pt-1">
                  <div class="space-y-1">
                    <div class="flex items-center justify-between gap-2 text-[11px] og-tabular">
                      <span class="og-muted">
                        已放行 <strong style="color: var(--og-text)">{{ mcpAllowedCount(s) }}</strong> / {{ s.cached_tools.length }} 个探测工具 ({{ mcpAllowedPct(s) }}%)
                        <template v-if="canManagePlugins"> · 点击卡片切换放行/拦截</template>
                      </span>
                      <span v-if="mcpWhitelistDrafts[s.id]" class="og-badge-warn px-1.5 py-0 rounded text-[10px]">白名单待保存</span>
                    </div>
                    <div class="h-1.5 w-full rounded-full overflow-hidden og-surface-2">
                      <div
                        class="h-full rounded-full transition-all"
                        :style="{
                          width: `${mcpAllowedPct(s)}%`,
                          backgroundColor: mcpAllowedPct(s) === 0 ? 'var(--og-danger-text)' : 'var(--og-success-text)',
                        }"
                      />
                    </div>
                  </div>
                  <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2">
                    <button
                      v-for="t in s.cached_tools"
                      :key="t.name"
                      type="button"
                      :disabled="!canManagePlugins"
                      @click="toggleMcpToolWhitelist(s, t.name)"
                      :class="
                        isMcpToolAllowed(s, t.name)
                          ? 'og-card border-[var(--og-success-border)] og-row-hover'
                          : 'og-surface border-dashed opacity-75'
                      "
                      class="border rounded-xl p-2.5 text-left space-y-1 cursor-pointer disabled:cursor-default transition"
                    >
                      <div class="flex items-center justify-between gap-1.5">
                        <span
                          class="font-mono font-semibold text-[11px] truncate"
                          :class="!isMcpToolAllowed(s, t.name) ? 'line-through og-muted' : ''"
                          :title="t.name"
                        >
                          {{ t.name }}
                        </span>
                        <span
                          :class="isMcpToolAllowed(s, t.name) ? 'og-badge-success' : 'og-badge-danger'"
                          class="px-1.5 py-0 rounded text-[10px] font-medium shrink-0"
                        >
                          {{ isMcpToolAllowed(s, t.name) ? '✓ 放行' : '✕ 拦截' }}
                        </span>
                      </div>
                      <div class="og-muted text-[11px] leading-snug line-clamp-2" :title="t.description || t.name">
                        {{ t.description || '暂无工具描述' }}
                      </div>
                    </button>
                  </div>
                  <div v-if="mcpWhitelistDrafts[s.id] && canManagePlugins" class="og-surface border rounded-lg px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-[11px]">
                    <span class="og-muted">已选允许调用 <strong>{{ mcpWhitelistDrafts[s.id].length }}</strong> / {{ s.cached_tools.length }} 个工具</span>
                    <div class="flex items-center gap-1.5">
                      <button type="button" @click="resetMcpWhitelistDraft(s.id)" class="og-btn-ghost border px-2 py-0.5 rounded cursor-pointer">取消</button>
                      <button type="button" :disabled="actionBusy !== null" @click="saveMcpWhitelist(s, true)" class="og-btn-ghost border px-2 py-0.5 rounded cursor-pointer">恢复全部放行 (*)</button>
                      <button type="button" :disabled="actionBusy !== null" @click="saveMcpWhitelist(s, false)" class="og-btn-primary px-2.5 py-0.5 rounded font-medium cursor-pointer">
                        {{ actionBusy === `mcpWhitelist:${s.id}` ? '保存中...' : '保存白名单' }}
                      </button>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          </template>

          <!-- TAB 6: Enterprise SSO & OpenTelemetry -->
          <template v-else-if="activeTab === 'sso_otel'">
            <div v-if="!guidesHidden" class="og-callout-info rounded-xl p-3.5 space-y-1">
              <div class="font-semibold">使用步骤：对接公司单点登录（SSO）与监控追踪平台（OTel）</div>
              <div class="leading-relaxed opacity-90">
                ① <strong>企业 SSO</strong>：点选「飞书 / 钉钉 / 企微 / OIDC」预设自动填好接口地址，填入应用的 Client ID 与 Secret 并开启，登录页就会出现企业一键登录按钮。
                <br />② <strong>OTel 追踪</strong>：填入 Jaeger / Tempo / Langfuse 的 OTLP HTTP Endpoint，网关每次调用都会自动上报 Span 与耗时瀑布图。
              </div>
            </div>

            <div class="grid grid-cols-1 xl:grid-cols-2 gap-4 items-start">
              <!-- SSO -->
              <form v-if="canManageRbac" autocomplete="off" @submit.prevent="saveSso" class="og-surface border rounded-xl p-4 space-y-3">
                <div class="flex items-center justify-between gap-2">
                  <div class="font-semibold">企业 SSO 单点登录</div>
                  <div class="flex items-center gap-2">
                    <span :class="ssoForm.enabled ? 'og-badge-success' : 'og-surface og-muted border'" class="px-1.5 py-0.5 rounded text-[10px]">
                      {{ ssoForm.enabled ? '已启用' : '已关闭' }}
                    </span>
                    <button
                      type="button"
                      role="switch"
                      :aria-checked="ssoForm.enabled"
                      aria-label="启用企业 SSO 单点登录"
                      @click="ssoForm.enabled = !ssoForm.enabled"
                      :data-on="String(ssoForm.enabled)"
                      class="og-switch-sm"
                    >
                      <span class="og-switch-sm-knob" />
                    </button>
                  </div>
                </div>
                <div class="flex flex-wrap gap-1.5">
                  <button
                    v-for="(preset, key) in ssoPresets"
                    :key="key"
                    type="button"
                    @click="applySsoPreset(String(key))"
                    :class="ssoForm.provider_type === key ? 'og-badge-accent font-semibold' : 'og-card border og-muted'"
                    class="px-2.5 py-1 rounded-lg cursor-pointer"
                  >
                    {{ preset.label }}
                  </button>
                </div>
                <div class="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                  <div>
                    <label class="block og-muted mb-1">登录按钮显示名</label>
                    <input v-model="ssoForm.display_name" autocomplete="off" class="og-input w-full border rounded-lg px-2.5 py-1.5" />
                  </div>
                  <div>
                    <label class="block og-muted mb-1">首次登录默认角色</label>
                    <input v-model="ssoForm.default_role" autocomplete="off" placeholder="developer" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                  </div>
                  <div>
                    <label class="block og-muted mb-1">Client ID / App ID</label>
                    <input v-model="ssoForm.client_id" name="sso_client_id" autocomplete="off" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                  </div>
                  <div>
                    <label class="block og-muted mb-1">Client Secret</label>
                    <input v-model="ssoForm.client_secret" name="sso_client_secret" type="password" autocomplete="new-password" :placeholder="ssoForm.has_secret ? '已保存密文（留空不改）' : '输入密钥'" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                  </div>
                </div>
                <div>
                  <label class="block og-muted mb-1">Authorize URL</label>
                  <input v-model="ssoForm.authorize_url" autocomplete="off" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                </div>
                <div>
                  <label class="block og-muted mb-1">Token URL</label>
                  <input v-model="ssoForm.token_url" autocomplete="off" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                </div>
                <div>
                  <label class="block og-muted mb-1">UserInfo URL</label>
                  <input v-model="ssoForm.userinfo_url" autocomplete="off" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                </div>
                <div>
                  <div class="flex items-center justify-between gap-2 mb-1">
                    <label class="og-muted">回调地址 (Redirect URI，需填到飞书/钉钉后台)</label>
                    <button
                      type="button"
                      @click="copyRedirectUri"
                      class="og-action-link text-[11px]"
                      :style="copiedRedirectUri ? 'color: var(--og-success-text)' : 'color: var(--og-accent-text)'"
                    >
                      {{ copiedRedirectUri ? '✓ 已复制' : '复制回调地址' }}
                    </button>
                  </div>
                  <input v-model="ssoForm.redirect_uri" autocomplete="off" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                </div>
                <div class="flex flex-wrap items-center justify-between gap-2 pt-2.5 border-t og-border">
                  <label class="inline-flex items-center gap-1.5 cursor-pointer">
                    <input v-model="ssoForm.auto_create_user" type="checkbox" /> 首次登录自动建号
                  </label>
                  <button type="submit" :disabled="actionBusy === 'saveSso' || !ssoLoaded" class="og-btn-primary px-4 py-1.5 rounded-lg font-medium cursor-pointer disabled:opacity-50">
                    {{ actionBusy === 'saveSso' ? '保存中...' : '保存 SSO' }}
                  </button>
                </div>
              </form>

              <!-- OpenTelemetry -->
              <form v-if="canManagePlugins" autocomplete="off" @submit.prevent="saveOtel" class="og-surface border rounded-xl p-4 space-y-3">
                <div class="flex items-center justify-between gap-2">
                  <div class="font-semibold">OpenTelemetry (OTLP/HTTP JSON)</div>
                  <div class="flex items-center gap-2">
                    <span :class="otelForm.enabled ? 'og-badge-success' : 'og-surface og-muted border'" class="px-1.5 py-0.5 rounded text-[10px]">
                      {{ otelForm.enabled ? '已启用' : '已关闭' }}
                    </span>
                    <button
                      type="button"
                      role="switch"
                      :aria-checked="otelForm.enabled"
                      aria-label="启用 OpenTelemetry 导出"
                      @click="otelForm.enabled = !otelForm.enabled"
                      :data-on="String(otelForm.enabled)"
                      class="og-switch-sm"
                    >
                      <span class="og-switch-sm-knob" />
                    </button>
                  </div>
                </div>
                <div>
                  <label class="block og-muted mb-1">OTLP Traces Endpoint</label>
                  <input v-model="otelForm.endpoint" autocomplete="off" placeholder="http://collector:4318/v1/traces" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                </div>
                <div>
                  <label class="block og-muted mb-1">服务名 (service.name)</label>
                  <input v-model="otelForm.service_name" autocomplete="off" placeholder="omnigate-gateway" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                </div>
                <div>
                  <label class="block og-muted mb-1">导出认证 Headers（逗号分隔，如 Authorization=Basic xxx）</label>
                  <input v-model="otelForm.headers" autocomplete="off" placeholder="可选" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
                </div>
                <div class="grid grid-cols-2 gap-2.5 og-tabular">
                  <div class="og-card border rounded-xl px-3 py-2.5">
                    <div class="og-muted text-[11px]">累计导出 Span</div>
                    <div class="font-mono font-bold text-base mt-0.5">{{ otelForm.exported_spans.toLocaleString() }}</div>
                  </div>
                  <div
                    :class="otelForm.export_errors > 0 ? 'og-badge-danger' : 'og-card border'"
                    class="rounded-xl px-3 py-2.5"
                  >
                    <div class="text-[11px]" :class="otelForm.export_errors > 0 ? '' : 'og-muted'">导出失败</div>
                    <div class="font-mono font-bold text-base mt-0.5">{{ otelForm.export_errors.toLocaleString() }}</div>
                  </div>
                </div>
                <div v-if="otelForm.last_error" class="og-badge-danger px-3 py-1.5 rounded-lg text-[11px] font-mono break-all">
                  最近导出错误：{{ otelForm.last_error }}
                </div>
                <div class="flex flex-wrap items-center justify-between gap-2 pt-2.5 border-t og-border">
                  <span class="og-muted text-[11px]">
                    {{ otelForm.enabled ? '每次网关请求完成后异步上报 OTLP Span' : '开启后将自动上报请求链路与耗时瀑布' }}
                  </span>
                  <button type="submit" :disabled="actionBusy === 'saveOtel' || !otelLoaded" class="og-btn-primary px-4 py-1.5 rounded-lg font-medium cursor-pointer disabled:opacity-50">
                    {{ actionBusy === 'saveOtel' ? '保存中...' : '保存 OTel' }}
                  </button>
                </div>
              </form>
              <div v-if="!canManageRbac && !canManagePlugins" class="xl:col-span-2 og-surface border rounded-xl p-6 text-center og-muted">
                当前账号无「权限中心 (rbac:manage)」或「策略中心 (plugins:write)」写权限，暂无法配置企业 SSO 与 OpenTelemetry。
              </div>
            </div>
          </template>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
