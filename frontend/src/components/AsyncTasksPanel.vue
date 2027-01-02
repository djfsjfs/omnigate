<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import {
  api,
  type AsyncTasksSummary,
  type GatewayTaskItem,
} from '../api/client'

const props = defineProps<{
  canWrite: boolean
  focusTaskId?: string
  initialModelFilter?: string
  models?: string[]
}>()

const emit = defineEmits<{
  (e: 'toast', msg: string, type?: 'info' | 'warn' | 'error'): void
  (e: 'copy', text: string, label: string): void
  (e: 'open-audit-log', requestId: string): void
  (e: 'open-provider', providerId: number): void
  (e: 'open-app', payload: { appKeyId?: number; appName?: string }): void
  (e: 'open-model', modelName: string): void
}>()

const STATUS_PILLS = [
  { id: 'all', label: '全部', en: 'all' },
  { id: 'queued', label: '排队中', en: 'queued' },
  { id: 'running', label: '运行中', en: 'running' },
  { id: 'succeeded', label: '已完成', en: 'succeeded' },
  { id: 'failed', label: '失败', en: 'failed' },
  { id: 'canceled', label: '已取消', en: 'canceled' },
  { id: 'expired', label: '已过期', en: 'expired' },
] as const

const statusFilter = ref<string>('all')
const modelFilter = ref<string>('')
const searchQuery = ref('')
const limit = ref(25)
const offset = ref(0)
const total = ref(0)
const loading = ref(false)
const loadError = ref('')
const items = ref<GatewayTaskItem[]>([])
const summary = ref<AsyncTasksSummary>({
  queued: 0,
  running: 0,
  succeeded: 0,
  failed: 0,
  canceled: 0,
  expired: 0,
  total_reserved_cny: 0,
  total_settled_cny: 0,
})

const expandedTaskId = ref<string | null>(null)
const videoPreviewOpen = ref<Record<string, boolean>>({})
const reconcilingTaskId = ref<string | null>(null)
const reconcilingAll = ref(false)
const cancelingTaskId = ref<string | null>(null)
const confirmCancelTaskId = ref<string | null>(null)

// Auto-refresh (5s) with document visibility pause (UE-02)
const autoRefresh = ref(false)
let autoRefreshTimer: ReturnType<typeof setInterval> | null = null
let initialFetchTriggered = false

const activeTaskCount = computed(() => (summary.value.queued || 0) + (summary.value.running || 0))
const failedOrStoppedCount = computed(
  () => (summary.value.failed || 0) + (summary.value.canceled || 0) + (summary.value.expired || 0)
)
const totalSummaryCount = computed(
  () =>
    (summary.value.queued || 0) +
    (summary.value.running || 0) +
    (summary.value.succeeded || 0) +
    (summary.value.failed || 0) +
    (summary.value.canceled || 0) +
    (summary.value.expired || 0)
)
const currentPage = computed(() => Math.floor(offset.value / limit.value) + 1)
const totalPages = computed(() => Math.max(1, Math.ceil(total.value / limit.value)))

const modelOptions = computed(() => {
  const set = new Set<string>()
  for (const m of props.models || []) {
    if (m && m.trim()) set.add(m.trim())
  }
  if (modelFilter.value.trim()) set.add(modelFilter.value.trim())
  return Array.from(set)
})

const hasActiveFilters = computed(
  () => statusFilter.value !== 'all' || modelFilter.value.trim() !== '' || searchQuery.value.trim() !== ''
)

function statusCount(id: string): number {
  if (id === 'all') return totalSummaryCount.value
  if (id === 'queued') return summary.value.queued || 0
  if (id === 'running') return summary.value.running || 0
  if (id === 'succeeded') return summary.value.succeeded || 0
  if (id === 'failed') return summary.value.failed || 0
  if (id === 'canceled') return summary.value.canceled || 0
  if (id === 'expired') return summary.value.expired || 0
  return 0
}

async function fetchTasks(resetPage = false, silent = false) {
  if (resetPage) offset.value = 0
  if (!silent) {
    loading.value = true
    loadError.value = ''
  }
  try {
    const res = await api.getAsyncTasks({
      status: statusFilter.value,
      model: modelFilter.value,
      q: searchQuery.value,
      limit: limit.value,
      offset: offset.value,
    })
    items.value = res.items || []
    total.value = res.total || 0
    if (res.summary) summary.value = res.summary
    if (!silent) loadError.value = ''
  } catch (e: unknown) {
    if (!silent) loadError.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (!silent) loading.value = false
  }
}

function selectStatus(st: string) {
  statusFilter.value = st
  confirmCancelTaskId.value = null
  fetchTasks(true)
}

function resetFilters() {
  statusFilter.value = 'all'
  modelFilter.value = ''
  searchQuery.value = ''
  confirmCancelTaskId.value = null
  fetchTasks(true)
}

function goPage(nextPage: number) {
  const clamped = Math.max(1, Math.min(totalPages.value, nextPage))
  offset.value = (clamped - 1) * limit.value
  fetchTasks(false)
}

function toggleDetail(taskId: string) {
  expandedTaskId.value = expandedTaskId.value === taskId ? null : taskId
}

function toggleVideoPreview(taskId: string) {
  videoPreviewOpen.value = {
    ...videoPreviewOpen.value,
    [taskId]: !videoPreviewOpen.value[taskId],
  }
}

function isHttpVideoUrl(url: string | undefined): boolean {
  if (!url) return false
  return /^https?:\/\//i.test(url.trim())
}

function isTaskActive(status: string): boolean {
  return status === 'queued' || status === 'running'
}

function statusBadgeClass(status: string): string {
  if (status === 'succeeded') return 'og-badge-success'
  if (status === 'running') return 'og-badge-accent'
  if (status === 'queued') return 'og-badge-warn'
  if (status === 'failed' || status === 'expired') return 'og-badge-danger'
  return 'og-surface og-muted border'
}

function progressBarColor(status: string): string {
  if (status === 'succeeded') return 'var(--og-success-text)'
  if (status === 'failed' || status === 'expired') return 'var(--og-danger-text)'
  if (status === 'queued') return 'var(--og-warn-text)'
  if (status === 'running') return 'var(--og-accent)'
  return 'var(--og-border-strong)'
}

function progressBarWidth(task: GatewayTaskItem): number {
  const pct = Math.max(0, Math.min(100, Number(task.progress) || 0))
  if (task.status === 'running' && pct === 0) return 8
  return pct
}

function statusLabel(status: string): string {
  if (status === 'queued') return '排队中'
  if (status === 'running') return '运行中'
  if (status === 'succeeded') return '已完成'
  if (status === 'failed') return '失败'
  if (status === 'canceled') return '已取消'
  if (status === 'expired') return '已过期'
  return status || '未知'
}

function billingBadgeClass(st: string): string {
  if (st === 'settled') return 'og-badge-success'
  if (st === 'reserved') return 'og-badge-warn'
  if (st === 'refunded') return 'og-badge-accent'
  return 'og-surface og-muted border'
}

function billingLabel(st: string): string {
  if (st === 'reserved') return '预冻结'
  if (st === 'settled') return '已结算'
  if (st === 'refunded') return '已退款'
  if (st === 'unbilled') return '未计费'
  return st || '-'
}

function formatTime(iso: string | null | undefined): string {
  if (!iso) return '-'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  return d.toLocaleString('zh-CN', { hour12: false })
}

function formatJson(obj: unknown): string {
  if (obj === null || obj === undefined) return '{}'
  try {
    return JSON.stringify(obj, null, 2)
  } catch {
    return String(obj)
  }
}

function shortId(id: string): string {
  if (!id) return '-'
  return id.length > 22 ? `${id.slice(0, 14)}…${id.slice(-6)}` : id
}

async function handleReconcile(task: GatewayTaskItem) {
  if (reconcilingTaskId.value) return
  reconcilingTaskId.value = task.task_id
  try {
    const updated = await api.reconcileAsyncTask(task.task_id)
    const idx = items.value.findIndex((t) => t.task_id === task.task_id)
    if (idx >= 0) items.value[idx] = updated
    emit('toast', `已完成任务对账：${updated.task_id}（${statusLabel(updated.status)} / ${billingLabel(updated.billing_status)}）`, 'info')
    await fetchTasks(false, true)
  } catch (e: unknown) {
    emit('toast', `刷新对账失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    reconcilingTaskId.value = null
  }
}

async function handleReconcileAllActive() {
  if (reconcilingAll.value) return
  reconcilingAll.value = true
  try {
    const res = await api.reconcileActiveAsyncTasks()
    const errPart = res.failed_errors?.length ? `，失败 ${res.failed_errors.length} 项` : ''
    emit(
      'toast',
      `批量对账完成：已扫描 ${res.reconciled} 个活跃任务，结算 ${res.settled} 个，仍在进行中 ${res.still_active} 个${errPart}`,
      res.failed_errors?.length ? 'warn' : 'info'
    )
    await fetchTasks(false, true)
  } catch (e: unknown) {
    emit('toast', `批量对账失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    reconcilingAll.value = false
  }
}

async function handleConfirmCancel(task: GatewayTaskItem) {
  if (cancelingTaskId.value) return
  cancelingTaskId.value = task.task_id
  try {
    const updated = await api.cancelAsyncTask(task.task_id)
    const idx = items.value.findIndex((t) => t.task_id === task.task_id)
    if (idx >= 0) items.value[idx] = updated
    confirmCancelTaskId.value = null
    emit('toast', `已取消任务并释放预冻结额度：${updated.task_id}`, 'info')
    await fetchTasks(false, true)
  } catch (e: unknown) {
    emit('toast', `取消任务失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    cancelingTaskId.value = null
  }
}

function clearAutoRefreshTimer() {
  if (autoRefreshTimer) {
    clearInterval(autoRefreshTimer)
    autoRefreshTimer = null
  }
}

function syncAutoRefreshTimer() {
  clearAutoRefreshTimer()
  if (!autoRefresh.value) return
  if (typeof document !== 'undefined' && document.hidden) return
  autoRefreshTimer = setInterval(() => {
    if (typeof document !== 'undefined' && document.hidden) return
    if (!loading.value && !reconcilingAll.value) {
      fetchTasks(false, true)
    }
  }, 5000)
}

function handleVisibilityChange() {
  if (!autoRefresh.value) return
  if (typeof document !== 'undefined' && document.hidden) {
    clearAutoRefreshTimer()
  } else {
    fetchTasks(false, true)
    syncAutoRefreshTimer()
  }
}

watch(autoRefresh, (enabled) => {
  if (enabled) {
    fetchTasks(false, true)
    syncAutoRefreshTimer()
  } else {
    clearAutoRefreshTimer()
  }
})

// Deep-link watchers (UE-01)
watch(
  () => props.focusTaskId,
  (taskId) => {
    const clean = (taskId || '').trim()
    if (!clean) return
    searchQuery.value = clean
    statusFilter.value = 'all'
    modelFilter.value = ''
    expandedTaskId.value = clean
    initialFetchTriggered = true
    fetchTasks(true)
  },
  { immediate: true }
)

watch(
  () => props.initialModelFilter,
  (m) => {
    const clean = (m || '').trim()
    if (!clean) return
    if ((props.focusTaskId || '').trim()) return
    modelFilter.value = clean
    initialFetchTriggered = true
    fetchTasks(true)
  },
  { immediate: true }
)

onMounted(() => {
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', handleVisibilityChange)
  }
  if (!initialFetchTriggered) {
    fetchTasks(false)
  }
})

onUnmounted(() => {
  clearAutoRefreshTimer()
  if (typeof document !== 'undefined') {
    document.removeEventListener('visibilitychange', handleVisibilityChange)
  }
})

defineExpose({
  refresh: () => fetchTasks(false),
})
</script>

<template>
  <div class="space-y-3.5 text-xs">
    <!-- KPI Summary Bar (UI-04: .og-kpi-card + 2px top bar + first 4 clickable) -->
    <div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5">
      <button
        type="button"
        @click="selectStatus(statusFilter === 'queued' ? 'all' : 'queued')"
        :class="statusFilter === 'queued' ? 'og-card-selected' : ''"
        class="og-kpi-card border rounded-xl p-3 text-left relative overflow-hidden cursor-pointer"
        title="点击筛选排队中任务"
      >
        <div class="absolute top-0 left-0 right-0 h-[2px]" style="background-color: var(--og-warn-text)" />
        <div class="og-muted text-[11px]">排队中</div>
        <div class="font-mono font-semibold text-base mt-1 og-tabular" style="color: var(--og-warn-text)">
          {{ summary.queued }}
        </div>
      </button>

      <button
        type="button"
        @click="selectStatus(statusFilter === 'running' ? 'all' : 'running')"
        :class="statusFilter === 'running' ? 'og-card-selected' : ''"
        class="og-kpi-card border rounded-xl p-3 text-left relative overflow-hidden cursor-pointer"
        title="点击筛选运行中任务"
      >
        <div class="absolute top-0 left-0 right-0 h-[2px]" style="background-color: var(--og-accent)" />
        <div class="og-muted text-[11px]">运行中</div>
        <div class="font-mono font-semibold text-base mt-1 og-tabular" style="color: var(--og-accent-text)">
          {{ summary.running }}
        </div>
      </button>

      <button
        type="button"
        @click="selectStatus(statusFilter === 'succeeded' ? 'all' : 'succeeded')"
        :class="statusFilter === 'succeeded' ? 'og-card-selected' : ''"
        class="og-kpi-card border rounded-xl p-3 text-left relative overflow-hidden cursor-pointer"
        title="点击筛选已完成任务"
      >
        <div class="absolute top-0 left-0 right-0 h-[2px]" style="background-color: var(--og-success-text)" />
        <div class="og-muted text-[11px]">已完成</div>
        <div class="font-mono font-semibold text-base mt-1 og-tabular" style="color: var(--og-success-text)">
          {{ summary.succeeded }}
        </div>
      </button>

      <button
        type="button"
        @click="selectStatus(statusFilter === 'failed' ? 'all' : 'failed')"
        :class="statusFilter === 'failed' ? 'og-card-selected' : ''"
        class="og-kpi-card border rounded-xl p-3 text-left relative overflow-hidden cursor-pointer"
        title="点击筛选失败任务"
      >
        <div class="absolute top-0 left-0 right-0 h-[2px]" style="background-color: var(--og-danger-text)" />
        <div class="og-muted text-[11px]">失败 / 取消 / 过期</div>
        <div class="font-mono font-semibold text-base mt-1 og-tabular" style="color: var(--og-danger-text)">
          {{ failedOrStoppedCount }}
        </div>
      </button>

      <div class="og-kpi-card border rounded-xl p-3 relative overflow-hidden">
        <div class="absolute top-0 left-0 right-0 h-[2px]" style="background-color: var(--og-warn-text)" />
        <div class="og-muted text-[11px]">当前预冻结总额</div>
        <div
          class="font-mono font-semibold text-base mt-1 og-tabular truncate"
          style="color: var(--og-warn-text)"
          :title="`¥${(summary.total_reserved_cny || 0).toFixed(4)}`"
        >
          ¥{{ (summary.total_reserved_cny || 0).toFixed(4) }}
        </div>
      </div>

      <div class="og-kpi-card border rounded-xl p-3 relative overflow-hidden">
        <div class="absolute top-0 left-0 right-0 h-[2px]" style="background-color: var(--og-success-text)" />
        <div class="og-muted text-[11px]">累计已结算</div>
        <div
          class="font-mono font-semibold text-base mt-1 og-tabular truncate"
          style="color: var(--og-success-text)"
          :title="`¥${(summary.total_settled_cny || 0).toFixed(4)}`"
        >
          ¥{{ (summary.total_settled_cny || 0).toFixed(4) }}
        </div>
      </div>
    </div>

    <!-- Filter Toolbar -->
    <div class="og-card border rounded-xl p-3 flex flex-wrap items-center justify-between gap-2.5">
      <div class="overflow-x-auto max-w-full">
        <div class="inline-flex items-center gap-1 p-0.5 rounded-lg og-surface border">
          <button
            v-for="pill in STATUS_PILLS"
            :key="pill.id"
            type="button"
            :title="pill.en"
            @click="selectStatus(pill.id)"
            :class="statusFilter === pill.id ? 'og-seg-active' : 'og-muted'"
            class="px-2.5 py-1 rounded-md cursor-pointer font-medium transition whitespace-nowrap inline-flex items-center gap-1"
          >
            <span>{{ pill.label }}</span>
            <span class="font-mono text-[10px] og-tabular opacity-80">{{ statusCount(pill.id) }}</span>
          </button>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-2 flex-1 sm:flex-initial justify-end">
        <select
          v-if="modelOptions.length"
          v-model="modelFilter"
          @change="fetchTasks(true)"
          aria-label="按模型筛选异步任务"
          class="og-input border rounded-lg px-2.5 py-1.5 font-mono cursor-pointer max-w-[180px]"
        >
          <option value="">全部模型</option>
          <option v-for="m in modelOptions" :key="m" :value="m">{{ m }}</option>
        </select>

        <div class="og-search-box w-full sm:w-56">
          <svg class="og-search-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <circle cx="11" cy="11" r="7" />
            <path d="m20 20-3.5-3.5" />
          </svg>
          <input
            v-model="searchQuery"
            @keydown.enter="fetchTasks(true)"
            placeholder="搜索 task_id / 上游ID / 模型 / 部门..."
            class="og-input border rounded-lg py-1.5 w-full"
          />
          <button
            v-if="searchQuery"
            type="button"
            aria-label="清空搜索"
            @click="searchQuery = ''; fetchTasks(true)"
            class="og-search-clear"
            title="清空"
          >
            ✕
          </button>
        </div>

        <button
          type="button"
          @click="autoRefresh = !autoRefresh"
          :class="autoRefresh ? 'og-badge-accent' : 'og-btn-ghost border'"
          class="px-2.5 py-1.5 rounded-lg font-medium cursor-pointer inline-flex items-center gap-1.5 whitespace-nowrap"
          title="开启后每 5 秒静默刷新任务进度（切后台自动暂停）"
        >
          <span class="relative flex h-2 w-2">
            <span
              v-if="autoRefresh && activeTaskCount > 0"
              class="animate-ping absolute inline-flex h-full w-full rounded-full opacity-75"
              style="background-color: var(--og-accent)"
            />
            <span
              class="relative inline-flex rounded-full h-2 w-2"
              :style="{ backgroundColor: autoRefresh ? 'var(--og-accent)' : 'var(--og-border-strong)' }"
            />
          </span>
          <span>自动刷新 (5s)</span>
        </button>

        <button
          v-if="canWrite && activeTaskCount > 0"
          type="button"
          :disabled="reconcilingAll"
          @click="handleReconcileAllActive"
          class="og-badge-warn px-2.5 py-1.5 rounded-lg font-medium cursor-pointer whitespace-nowrap disabled:opacity-50"
        >
          {{ reconcilingAll ? '对账中...' : `一键对账活跃任务 (${activeTaskCount})` }}
        </button>

        <button
          type="button"
          :disabled="loading"
          @click="fetchTasks(false)"
          class="og-btn-ghost px-3 py-1.5 rounded-lg border font-medium cursor-pointer disabled:opacity-50 whitespace-nowrap"
        >
          {{ loading ? '刷新中...' : '刷新' }}
        </button>
      </div>
    </div>

    <div v-if="loadError" class="og-badge-danger rounded-xl px-4 py-2.5">
      加载异步任务失败：{{ loadError }}
    </div>

    <!-- Task Table -->
    <div class="og-card border rounded-xl overflow-hidden">
      <div class="overflow-x-auto max-h-[66vh] og-table-sticky">
        <table class="w-full text-left">
          <thead class="og-surface og-muted border-b og-border">
            <tr>
              <th class="px-4 py-2.5 font-medium">任务 ID / 创建时间</th>
              <th class="px-4 py-2.5 font-medium">模型 / 协议</th>
              <th class="px-4 py-2.5 font-medium">执行状态 / 进度</th>
              <th class="px-4 py-2.5 font-medium">计费与预冻结</th>
              <th class="px-4 py-2.5 font-medium">供应商 / 调用应用</th>
              <th class="px-4 py-2.5 font-medium text-right">操作</th>
            </tr>
          </thead>
          <tbody class="divide-y og-border">
            <!-- 5-row skeleton loading state (UI-04) -->
            <template v-if="loading && !items.length">
              <tr v-for="n in 5" :key="'sk-' + n">
                <td class="px-4 py-3">
                  <div class="og-skeleton h-3.5 w-36 rounded" />
                  <div class="og-skeleton h-3 w-28 rounded mt-1.5" />
                </td>
                <td class="px-4 py-3">
                  <div class="og-skeleton h-3.5 w-28 rounded" />
                  <div class="og-skeleton h-3 w-20 rounded mt-1.5" />
                </td>
                <td class="px-4 py-3">
                  <div class="og-skeleton h-4 w-20 rounded-full" />
                  <div class="og-skeleton h-1.5 w-24 rounded-full mt-2" />
                </td>
                <td class="px-4 py-3">
                  <div class="og-skeleton h-4 w-24 rounded" />
                </td>
                <td class="px-4 py-3">
                  <div class="og-skeleton h-3.5 w-28 rounded" />
                  <div class="og-skeleton h-3 w-20 rounded mt-1.5" />
                </td>
                <td class="px-4 py-3 text-right">
                  <div class="og-skeleton h-6 w-24 rounded-lg ml-auto" />
                </td>
              </tr>
            </template>

            <!-- Enriched empty state (UI-04) -->
            <tr v-else-if="!items.length">
              <td colspan="6" class="px-4 py-12 text-center">
                <div class="flex flex-col items-center justify-center gap-2.5 og-muted">
                  <svg class="w-9 h-9 opacity-45" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5">
                    <rect x="3" y="5" width="18" height="14" rx="2" />
                    <path d="m10 9 5 3-5 3V9Z" />
                  </svg>
                  <div class="font-medium text-[var(--og-text)]">暂无匹配的异步多模态任务记录</div>
                  <div class="text-[11px] max-w-md">
                    {{ hasActiveFilters ? '当前筛选条件下没有找到对应任务，可以尝试放宽状态或清空搜索关键词。' : '通过 /v1/videos/generations 提交的异步长耗时任务会实时登记并追踪在此。' }}
                  </div>
                  <button
                    v-if="hasActiveFilters"
                    type="button"
                    @click="resetFilters"
                    class="og-btn-ghost px-3 py-1.5 rounded-lg border text-[11px] font-medium cursor-pointer mt-1"
                  >
                    重置筛选
                  </button>
                </div>
              </td>
            </tr>

            <template v-else v-for="task in items" :key="task.task_id">
              <tr class="og-row-hover">
                <td class="px-4 py-2.5 whitespace-nowrap">
                  <div class="flex items-center gap-1.5">
                    <button
                      type="button"
                      @click="$emit('copy', task.task_id, 'Task ID')"
                      :title="`点击复制完整 Task ID：${task.task_id}`"
                      class="font-mono font-semibold hover:underline cursor-pointer"
                      style="color: var(--og-accent-text)"
                    >
                      {{ shortId(task.task_id) }}
                    </button>
                  </div>
                  <div class="font-mono text-[11px] og-muted mt-0.5 og-tabular">{{ formatTime(task.created_at) }}</div>
                </td>

                <td class="px-4 py-2.5">
                  <button
                    v-if="task.model"
                    type="button"
                    @click="$emit('open-model', task.model)"
                    :title="`前往模型管理查看「${task.model}」`"
                    class="block font-mono font-medium max-w-[220px] truncate text-left hover:underline cursor-pointer"
                    style="color: var(--og-accent-text)"
                  >
                    {{ task.model }}
                  </button>
                  <div v-else class="font-mono font-medium max-w-[220px] truncate">-</div>
                  <div class="flex items-center gap-1.5 mt-0.5 flex-wrap">
                    <span v-if="task.protocol_preset" class="og-badge-accent px-1.5 py-0.5 rounded font-mono text-[10px]">
                      {{ task.protocol_preset }}
                    </span>
                    <span class="og-surface border px-1.5 py-0.5 rounded font-mono text-[10px] og-muted">
                      {{ task.capability || 'videos' }}
                    </span>
                  </div>
                </td>

                <td class="px-4 py-2.5 whitespace-nowrap">
                  <div class="flex items-center gap-1.5">
                    <span :class="statusBadgeClass(task.status)" class="px-2 py-0.5 rounded-full font-medium">
                      {{ statusLabel(task.status) }}
                    </span>
                    <span class="font-mono text-[11px] og-muted og-tabular">{{ task.progress ?? 0 }}%</span>
                  </div>
                  <div class="og-surface w-24 h-1.5 rounded-full overflow-hidden mt-1">
                    <div
                      class="h-full rounded-full transition-all"
                      :class="task.status === 'running' ? 'animate-pulse' : ''"
                      :style="{
                        width: `${progressBarWidth(task)}%`,
                        backgroundColor: progressBarColor(task.status),
                      }"
                    />
                  </div>
                  <div
                    v-if="task.status === 'running' && (task.progress || 0) === 0"
                    class="text-[10px] og-muted mt-0.5"
                  >
                    等待上游进度
                  </div>
                </td>

                <td class="px-4 py-2.5 whitespace-nowrap font-mono og-tabular">
                  <div class="flex items-center gap-1.5">
                    <span :class="billingBadgeClass(task.billing_status)" class="px-1.5 py-0.5 rounded font-sans text-[10px] font-medium">
                      {{ billingLabel(task.billing_status) }}
                    </span>
                    <span v-if="task.billing_status === 'settled'" class="font-semibold">
                      ¥{{ (task.final_cost_cny || 0).toFixed(4) }}
                    </span>
                    <span v-else class="og-muted">
                      冻结 ¥{{ (task.reserved_cny || 0).toFixed(4) }}
                    </span>
                  </div>
                  <div v-if="task.billing_status === 'settled' && task.reserved_cny > 0" class="text-[10px] og-muted mt-0.5">
                    原冻结 ¥{{ task.reserved_cny.toFixed(4) }}
                  </div>
                </td>

                <td class="px-4 py-2.5 whitespace-nowrap">
                  <div class="font-medium flex items-center gap-1">
                    <button
                      v-if="task.provider_id && task.provider_name"
                      type="button"
                      @click="$emit('open-provider', task.provider_id)"
                      :title="`前往供应商管理查看「${task.provider_name}」`"
                      class="max-w-[220px] truncate text-left hover:underline cursor-pointer"
                      style="color: var(--og-accent-text)"
                    >
                      {{ task.provider_name }}
                    </button>
                    <span
                      v-else
                      class="max-w-[220px] truncate"
                      :title="task.provider_name || '-'"
                    >
                      {{ task.provider_name || '-' }}
                    </span>
                    <span v-if="task.provider_key_label" class="og-surface border px-1.5 py-0.5 rounded font-mono text-[10px] og-muted shrink-0">
                      {{ task.provider_key_label }}
                    </span>
                  </div>
                  <div class="text-[11px] og-muted mt-0.5 flex items-center gap-1">
                    <button
                      v-if="task.app_key_id || task.app_name"
                      type="button"
                      @click="$emit('open-app', { appKeyId: task.app_key_id, appName: task.app_name })"
                      :title="`前往应用管理查看「${task.app_name || `App #${task.app_key_id}`}」`"
                      class="max-w-[220px] truncate text-left hover:underline cursor-pointer"
                    >
                      {{ task.app_name || `App #${task.app_key_id}` }}
                    </button>
                    <span v-else class="max-w-[220px] truncate">App #-</span>
                    <span v-if="task.department" class="shrink-0">· {{ task.department }}</span>
                  </div>
                </td>

                <td class="px-4 py-2.5 whitespace-nowrap text-right">
                  <div class="inline-flex items-center justify-end gap-1.5">
                    <button
                      v-if="canWrite"
                      type="button"
                      :disabled="reconcilingTaskId === task.task_id"
                      @click="handleReconcile(task)"
                      class="og-btn-ghost px-2 py-1 rounded-lg border text-[11px] cursor-pointer disabled:opacity-45"
                    >
                      {{ reconcilingTaskId === task.task_id ? '对账中...' : '刷新对账' }}
                    </button>

                    <template v-if="canWrite && isTaskActive(task.status)">
                      <button
                        v-if="confirmCancelTaskId !== task.task_id"
                        type="button"
                        @click="confirmCancelTaskId = task.task_id"
                        class="og-badge-danger px-2 py-1 rounded-lg text-[11px] cursor-pointer"
                      >
                        取消退款
                      </button>
                      <span v-else class="inline-flex items-center gap-1">
                        <button
                          type="button"
                          :disabled="cancelingTaskId === task.task_id"
                          @click="handleConfirmCancel(task)"
                          class="og-badge-danger px-2 py-1 rounded-lg text-[11px] font-semibold cursor-pointer disabled:opacity-45"
                        >
                          {{ cancelingTaskId === task.task_id ? '取消中...' : '确认取消' }}
                        </button>
                        <button
                          type="button"
                          @click="confirmCancelTaskId = null"
                          class="og-btn-ghost px-1.5 py-1 rounded-lg border text-[11px] cursor-pointer"
                        >
                          放弃
                        </button>
                      </span>
                    </template>

                    <button
                      type="button"
                      @click="toggleDetail(task.task_id)"
                      class="og-action-link"
                      style="color: var(--og-accent-text)"
                    >
                      {{ expandedTaskId === task.task_id ? '收起 ▴' : '详情 ▾' }}
                    </button>
                  </div>
                </td>
              </tr>

              <!-- Expandable Detail Row -->
              <tr v-if="expandedTaskId === task.task_id" class="og-surface">
                <td colspan="6" class="px-5 py-4 space-y-3">
                  <div class="grid grid-cols-1 md:grid-cols-2 gap-3 text-[11px]">
                    <div class="og-card border rounded-lg p-3 space-y-1.5">
                      <div class="flex items-center justify-between gap-2">
                        <span class="font-semibold">上游任务与轮询轨迹</span>
                        <button
                          v-if="task.request_id"
                          type="button"
                          @click="$emit('open-audit-log', task.request_id)"
                          class="og-badge-accent px-2 py-0.5 rounded font-medium text-[10px] cursor-pointer shrink-0"
                        >
                          查看提交审计日志 →
                        </button>
                      </div>
                      <div class="flex items-center justify-between gap-2">
                        <span class="og-muted shrink-0">上游 Task ID</span>
                        <div class="flex items-center gap-1.5 min-w-0">
                          <span class="font-mono break-all text-right">{{ task.upstream_task_id || '-' }}</span>
                          <button
                            v-if="task.upstream_task_id"
                            type="button"
                            @click="$emit('copy', task.upstream_task_id, '上游 Task ID')"
                            class="og-btn-ghost px-1.5 py-0.5 rounded border text-[10px] cursor-pointer shrink-0"
                          >
                            复制
                          </button>
                        </div>
                      </div>
                      <div class="flex items-start justify-between gap-2">
                        <span class="og-muted shrink-0">轮询接口</span>
                        <div class="flex items-center gap-1.5 min-w-0">
                          <span class="font-mono break-all text-right">{{ task.upstream_poll_method || 'GET' }} {{ task.upstream_poll_url || '-' }}</span>
                          <button
                            v-if="task.upstream_poll_url"
                            type="button"
                            @click="$emit('copy', task.upstream_poll_url, '上游轮询 URL')"
                            class="og-btn-ghost px-1.5 py-0.5 rounded border text-[10px] cursor-pointer shrink-0"
                          >
                            复制
                          </button>
                        </div>
                      </div>
                      <div class="flex items-center justify-between gap-2">
                        <span class="og-muted">轮询次数 / 上游原始状态</span>
                        <span class="font-mono og-tabular">{{ task.poll_attempts ?? 0 }} 次 · {{ task.upstream_status || '-' }}</span>
                      </div>
                      <div class="flex items-center justify-between gap-2">
                        <span class="og-muted">完成时间 / 过期时间</span>
                        <span class="font-mono og-tabular">{{ formatTime(task.finished_at) }} / {{ formatTime(task.expires_at) }}</span>
                      </div>
                    </div>

                    <div class="og-card border rounded-lg p-3 space-y-1.5">
                      <div class="font-semibold">生成产物与错误信息</div>
                      <div class="flex items-start justify-between gap-2">
                        <span class="og-muted shrink-0">视频产物 URL</span>
                        <div v-if="task.output?.video_url" class="flex items-center gap-1.5 min-w-0">
                          <a
                            :href="task.output.video_url"
                            target="_blank"
                            rel="noopener noreferrer"
                            class="font-mono underline truncate max-w-[220px]"
                            style="color: var(--og-accent-text)"
                          >
                            {{ task.output.video_url }}
                          </a>
                          <button
                            type="button"
                            @click="$emit('copy', task.output.video_url, '视频 URL')"
                            class="og-btn-ghost px-1.5 py-0.5 rounded border text-[10px] cursor-pointer shrink-0"
                          >
                            复制
                          </button>
                          <button
                            v-if="isHttpVideoUrl(task.output.video_url)"
                            type="button"
                            @click="toggleVideoPreview(task.task_id)"
                            class="og-badge-accent px-1.5 py-0.5 rounded text-[10px] cursor-pointer shrink-0"
                          >
                            {{ videoPreviewOpen[task.task_id] ? '收起预览 ▴' : '在线预览 ▾' }}
                          </button>
                        </div>
                        <span v-else class="og-muted">-</span>
                      </div>
                      <video
                        v-if="task.output?.video_url && isHttpVideoUrl(task.output.video_url) && videoPreviewOpen[task.task_id]"
                        :src="task.output.video_url"
                        controls
                        preload="metadata"
                        class="w-full max-h-56 rounded-lg mt-2"
                      />
                      <div v-if="task.output?.resolution || task.output?.duration" class="flex items-center justify-between gap-2">
                        <span class="og-muted">分辨率 / 时长</span>
                        <span class="font-mono og-tabular">{{ task.output?.resolution || '-' }} · {{ task.output?.duration ?? '-' }}s</span>
                      </div>
                      <div v-if="task.error_message" class="og-badge-danger rounded-lg px-2.5 py-1.5 font-mono break-all">
                        {{ task.error_message }}
                      </div>
                      <div v-else class="og-muted">无异常报错</div>
                    </div>
                  </div>

                  <div class="grid grid-cols-1 md:grid-cols-2 gap-3 text-[11px]">
                    <div class="space-y-1">
                      <div class="og-muted font-medium">计费明细 (billing_breakdown)</div>
                      <pre class="og-code border rounded-lg p-2.5 font-mono text-[11px] max-h-48 overflow-auto">{{ formatJson(task.billing_breakdown) }}</pre>
                    </div>
                    <div class="space-y-1">
                      <div class="og-muted font-medium">上游原始回包 (upstream_raw)</div>
                      <pre class="og-code border rounded-lg p-2.5 font-mono text-[11px] max-h-48 overflow-auto">{{ formatJson(task.upstream_raw) }}</pre>
                    </div>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>

      <!-- Pagination -->
      <div class="px-4 py-2.5 border-t og-border flex flex-wrap items-center justify-between gap-2 og-muted">
        <span class="font-mono og-tabular">
          第 {{ currentPage }} / {{ totalPages }} 页 · 共 {{ total }} 条任务
        </span>
        <div class="flex items-center gap-1.5">
          <button
            type="button"
            :disabled="currentPage <= 1 || loading"
            @click="goPage(currentPage - 1)"
            class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer disabled:opacity-45"
          >
            上一页
          </button>
          <button
            type="button"
            :disabled="currentPage >= totalPages || loading"
            @click="goPage(currentPage + 1)"
            class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer disabled:opacity-45"
          >
            下一页
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
