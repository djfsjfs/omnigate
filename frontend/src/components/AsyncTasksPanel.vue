<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  api,
  type AsyncTasksSummary,
  type GatewayTaskItem,
} from '../api/client'

defineProps<{
  canWrite: boolean
}>()

const emit = defineEmits<{
  (e: 'toast', msg: string, type?: 'info' | 'warn' | 'error'): void
  (e: 'copy', text: string, label: string): void
}>()

const STATUS_PILLS = [
  { id: 'all', label: '全部' },
  { id: 'queued', label: '排队中 queued' },
  { id: 'running', label: '运行中 running' },
  { id: 'succeeded', label: '已完成 succeeded' },
  { id: 'failed', label: '失败 failed' },
  { id: 'canceled', label: '已取消 canceled' },
  { id: 'expired', label: '已过期 expired' },
] as const

const statusFilter = ref<string>('all')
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
const reconcilingTaskId = ref<string | null>(null)
const cancelingTaskId = ref<string | null>(null)
const confirmCancelTaskId = ref<string | null>(null)

const failedOrStoppedCount = computed(
  () => (summary.value.failed || 0) + (summary.value.canceled || 0) + (summary.value.expired || 0)
)
const currentPage = computed(() => Math.floor(offset.value / limit.value) + 1)
const totalPages = computed(() => Math.max(1, Math.ceil(total.value / limit.value)))

async function fetchTasks(resetPage = false) {
  if (resetPage) offset.value = 0
  loading.value = true
  loadError.value = ''
  try {
    const res = await api.getAsyncTasks({
      status: statusFilter.value,
      q: searchQuery.value,
      limit: limit.value,
      offset: offset.value,
    })
    items.value = res.items || []
    total.value = res.total || 0
    if (res.summary) summary.value = res.summary
  } catch (e: unknown) {
    loadError.value = e instanceof Error ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

function selectStatus(st: string) {
  statusFilter.value = st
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
    await fetchTasks(false)
  } catch (e: unknown) {
    emit('toast', `刷新对账失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    reconcilingTaskId.value = null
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
    await fetchTasks(false)
  } catch (e: unknown) {
    emit('toast', `取消任务失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    cancelingTaskId.value = null
  }
}

onMounted(() => {
  fetchTasks(false)
})

defineExpose({
  refresh: () => fetchTasks(false),
})
</script>

<template>
  <div class="space-y-3.5 text-xs">
    <!-- KPI Summary Bar -->
    <div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5">
      <div class="og-card border rounded-xl p-3">
        <div class="og-muted text-[11px]">排队中</div>
        <div class="font-mono font-semibold text-base mt-1 og-tabular" style="color: var(--og-warn-text)">
          {{ summary.queued }}
        </div>
      </div>
      <div class="og-card border rounded-xl p-3">
        <div class="og-muted text-[11px]">运行中</div>
        <div class="font-mono font-semibold text-base mt-1 og-tabular" style="color: var(--og-accent-text)">
          {{ summary.running }}
        </div>
      </div>
      <div class="og-card border rounded-xl p-3">
        <div class="og-muted text-[11px]">已完成</div>
        <div class="font-mono font-semibold text-base mt-1 og-tabular" style="color: var(--og-success-text)">
          {{ summary.succeeded }}
        </div>
      </div>
      <div class="og-card border rounded-xl p-3">
        <div class="og-muted text-[11px]">失败 / 取消 / 过期</div>
        <div class="font-mono font-semibold text-base mt-1 og-tabular" style="color: var(--og-danger-text)">
          {{ failedOrStoppedCount }}
        </div>
      </div>
      <div class="og-card border rounded-xl p-3">
        <div class="og-muted text-[11px]">当前预冻结总额</div>
        <div class="font-mono font-semibold text-base mt-1 og-tabular" style="color: var(--og-warn-text)">
          ¥{{ (summary.total_reserved_cny || 0).toFixed(4) }}
        </div>
      </div>
      <div class="og-card border rounded-xl p-3">
        <div class="og-muted text-[11px]">累计已结算</div>
        <div class="font-mono font-semibold text-base mt-1 og-tabular" style="color: var(--og-success-text)">
          ¥{{ (summary.total_settled_cny || 0).toFixed(4) }}
        </div>
      </div>
    </div>

    <!-- Filter Toolbar -->
    <div class="og-card border rounded-xl p-3 flex flex-wrap items-center justify-between gap-2.5">
      <div class="flex flex-wrap items-center gap-1 p-0.5 rounded-lg og-surface border">
        <button
          v-for="pill in STATUS_PILLS"
          :key="pill.id"
          type="button"
          @click="selectStatus(pill.id)"
          :class="statusFilter === pill.id ? 'og-seg-active' : 'og-muted'"
          class="px-2.5 py-1 rounded-md cursor-pointer font-medium transition whitespace-nowrap"
        >
          {{ pill.label }}
        </button>
      </div>
      <div class="flex flex-wrap items-center gap-2 flex-1 sm:flex-initial justify-end">
        <div class="og-search-box w-full sm:w-64">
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
          :disabled="loading"
          @click="fetchTasks(false)"
          class="og-btn-ghost px-3 py-1.5 rounded-lg border font-medium cursor-pointer disabled:opacity-50"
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
            <tr v-if="loading && !items.length">
              <td colspan="6" class="px-4 py-10 text-center og-muted">正在加载异步任务台账...</td>
            </tr>
            <tr v-else-if="!items.length">
              <td colspan="6" class="px-4 py-10 text-center og-muted">暂无匹配的异步多模态任务记录</td>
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
                  <div class="font-mono font-medium">{{ task.model }}</div>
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
                      :class="task.status === 'succeeded' ? 'bg-emerald-500' : task.status === 'failed' || task.status === 'expired' ? 'bg-rose-500' : 'bg-indigo-500'"
                      :style="{ width: `${Math.max(0, Math.min(100, task.progress || 0))}%` }"
                    />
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
                  <div class="font-medium">
                    {{ task.provider_name || '-' }}
                    <span v-if="task.provider_key_label" class="og-surface border px-1.5 py-0.5 rounded font-mono text-[10px] ml-1 og-muted">
                      {{ task.provider_key_label }}
                    </span>
                  </div>
                  <div class="text-[11px] og-muted mt-0.5">
                    {{ task.app_name || `App #${task.app_key_id || '-'}` }}
                    <span v-if="task.department" class="ml-1">· {{ task.department }}</span>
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
                      <div class="font-semibold">上游任务与轮询轨迹</div>
                      <div class="flex items-center justify-between gap-2">
                        <span class="og-muted">上游 Task ID</span>
                        <span class="font-mono break-all">{{ task.upstream_task_id || '-' }}</span>
                      </div>
                      <div class="flex items-center justify-between gap-2">
                        <span class="og-muted">轮询接口</span>
                        <span class="font-mono break-all text-right">{{ task.upstream_poll_method || 'GET' }} {{ task.upstream_poll_url || '-' }}</span>
                      </div>
                      <div class="flex items-center justify-between gap-2">
                        <span class="og-muted">轮询次数 / 上游原始状态</span>
                        <span class="font-mono">{{ task.poll_attempts ?? 0 }} 次 · {{ task.upstream_status || '-' }}</span>
                      </div>
                      <div class="flex items-center justify-between gap-2">
                        <span class="og-muted">完成时间 / 过期时间</span>
                        <span class="font-mono">{{ formatTime(task.finished_at) }} / {{ formatTime(task.expires_at) }}</span>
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
                            class="font-mono underline truncate max-w-[260px]"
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
                        </div>
                        <span v-else class="og-muted">-</span>
                      </div>
                      <div v-if="task.output?.resolution || task.output?.duration" class="flex items-center justify-between gap-2">
                        <span class="og-muted">分辨率 / 时长</span>
                        <span class="font-mono">{{ task.output?.resolution || '-' }} · {{ task.output?.duration ?? '-' }}s</span>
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
