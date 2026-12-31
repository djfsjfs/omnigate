<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api, type StorageInfoData } from '../api/client'

const props = defineProps<{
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
  (e: 'cleaned'): void
  (e: 'toast', msg: string, tone?: 'success' | 'error' | 'warn' | 'info'): void
}>()

const info = ref<StorageInfoData | null>(null)
const loading = ref(true)
const loadError = ref('')
const cleaning = ref(false)
const retentionDays = ref<number | string>(30)
const includeAdminAudit = ref(false)
const optimizeDb = ref(true)
const lastResult = ref<{
  deleted_audit_logs: number
  deleted_admin_audit_logs: number
  db_size_before_kb: number
  db_size_after_kb: number
} | null>(null)

const parsedRetentionDays = computed(() => {
  if (retentionDays.value === '' || retentionDays.value === null || retentionDays.value === undefined) return NaN
  const n = Number(retentionDays.value)
  return Number.isInteger(n) ? n : NaN
})

const isValidRetentionDays = computed(
  () => Number.isInteger(parsedRetentionDays.value) && parsedRetentionDays.value >= 0 && parsedRetentionDays.value <= 3650
)

function formatSizeKb(kb: number): string {
  const v = Number(kb) || 0
  if (v >= 1024 * 1024) return `${(v / (1024 * 1024)).toFixed(2)} GB`
  if (v >= 1024) return `${(v / 1024).toFixed(2)} MB`
  return `${v.toFixed(1)} KB`
}

defineExpose({
  requestClose: () => {
    if (!cleaning.value) emit('close')
  },
})

async function loadInfo() {
  loading.value = true
  loadError.value = ''
  try {
    info.value = await api.getStorageInfo()
  } catch (e: unknown) {
    loadError.value = `读取存储状态失败：${e instanceof Error ? e.message : String(e)}`
    emit('toast', loadError.value, 'error')
  } finally {
    loading.value = false
  }
}

let confirmingCleanup = false

async function runCleanup() {
  if (cleaning.value || confirmingCleanup) return
  const safeDays = parsedRetentionDays.value
  if (!isValidRetentionDays.value) {
    emit('toast', '请输入 0 ~ 3650 之间的有效整数保留天数', 'warn')
    return
  }
  if (safeDays === 0) {
    confirmingCleanup = true
    let ok = false
    try {
      ok = props.confirmAction
        ? await props.confirmAction({
            title: '高危确认：清空全部历史日志',
            message: '保留天数为 0 将永久删除全部历史代理调用审计日志，确定继续吗？',
            detail: includeAdminAudit.value
              ? '同时还将清空管理操作审计记录，该操作不可恢复。'
              : '清空后无法恢复历史请求统计与回放记录。',
            confirmText: '确认清空全部日志',
            tone: 'danger',
          })
        : typeof window !== 'undefined'
          ? window.confirm('高危确认：保留天数为 0 将永久清空全部历史审计日志，确定继续吗？')
          : true
    } finally {
      confirmingCleanup = false
    }
    if (!ok) return
  }
  cleaning.value = true
  try {
    const res = await api.cleanupLogs({
      retention_days: safeDays,
      include_admin_audit: includeAdminAudit.value,
      optimize_db: optimizeDb.value,
    })
    lastResult.value = res
    await loadInfo()
    emit(
      'toast',
      `清理完成：删除代理日志 ${res.deleted_audit_logs} 条` +
        (res.deleted_admin_audit_logs ? `、管理审计 ${res.deleted_admin_audit_logs} 条` : ''),
      'success'
    )
    emit('cleaned')
  } catch (e: unknown) {
    emit('toast', `清理失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    cleaning.value = false
  }
}

onMounted(loadInfo)
</script>

<template>
  <div
    @click.self="!cleaning && $emit('close')"
    role="dialog"
    aria-modal="true"
    aria-labelledby="og-log-maint-title"
    class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/45 backdrop-blur-[3px] p-4 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-lg w-full max-h-[88vh] flex flex-col overflow-hidden">
      <div class="px-5 py-4 border-b og-border flex items-center justify-between shrink-0">
        <div>
          <h3 id="og-log-maint-title" class="font-semibold text-sm">审计日志保留与存储维护</h3>
          <div class="og-muted mt-0.5">按保留天数安全清理历史日志并执行 SQLite 索引优化与空间回收（记入管理审计）。</div>
        </div>
        <button type="button" :disabled="cleaning" aria-label="关闭日志维护窗口" @click="!cleaning && $emit('close')" class="og-icon-btn disabled:opacity-40">✕</button>
      </div>

      <div class="p-5 overflow-y-auto flex-1 space-y-4">
        <div v-if="loading" class="og-muted text-center py-4">读取存储状态中...</div>
        <div v-else-if="loadError" class="og-badge-danger rounded-xl p-3 flex items-center justify-between gap-2">
          <span>{{ loadError }}</span>
          <button type="button" @click="loadInfo" class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer shrink-0">重试</button>
        </div>
        <div v-else-if="info" class="grid grid-cols-3 gap-2.5">
          <div class="og-surface border rounded-xl p-3">
            <div class="og-muted">代理调用日志</div>
            <div class="text-base font-bold font-mono og-tabular mt-1">{{ info.audit_logs_count.toLocaleString() }}</div>
          </div>
          <div class="og-surface border rounded-xl p-3">
            <div class="og-muted">管理操作审计</div>
            <div class="text-base font-bold font-mono og-tabular mt-1">{{ info.admin_audit_logs_count.toLocaleString() }}</div>
          </div>
          <div class="og-surface border rounded-xl p-3">
            <div class="og-muted">数据库体积</div>
            <div class="text-base font-bold font-mono og-tabular mt-1">{{ formatSizeKb(info.db_size_kb) }}</div>
          </div>
        </div>

        <div class="space-y-2.5">
          <label class="block og-muted">保留最近天数（早于该天数的日志将被安全清理）</label>
          <div class="flex flex-wrap items-center gap-1.5">
            <button
              v-for="d in [90, 30, 7, 1]"
              :key="d"
              type="button"
              :disabled="cleaning"
              @click="retentionDays = d"
              :class="retentionDays === d ? 'og-seg-active' : 'og-btn-ghost'"
              class="px-3 py-1 rounded-lg border cursor-pointer disabled:opacity-50"
            >
              保留 {{ d }} 天
            </button>
            <input
              v-model.number="retentionDays"
              :disabled="cleaning"
              type="number"
              min="0"
              max="3650"
              :class="!isValidRetentionDays ? 'og-input-error' : ''"
              class="og-input border rounded-lg px-2.5 py-1 w-24 font-mono"
            />
          </div>
          <div v-if="!isValidRetentionDays" class="text-[11px]" style="color: var(--og-danger-text)">
            请输入 0 ~ 3650 之间的整数保留天数。
          </div>

          <div v-if="parsedRetentionDays === 0" class="og-badge-danger px-3 py-2 rounded-lg">
            高危提示：保留天数为 0 将清空全部历史审计日志，请确认后再操作！
          </div>
          <label class="flex items-center gap-2 cursor-pointer pt-1">
            <input v-model="includeAdminAudit" :disabled="cleaning" type="checkbox" />
            <span>同时清理超期的「管理操作审计」记录（默认仅清理代理调用日志）</span>
          </label>
          <label class="flex items-center gap-2 cursor-pointer">
            <input v-model="optimizeDb" :disabled="cleaning" type="checkbox" />
            <span>清理后执行 <span class="font-mono">PRAGMA optimize + VACUUM</span> 回收磁盘空间</span>
          </label>
        </div>

        <div v-if="lastResult" class="og-badge-success rounded-xl p-3 space-y-1">
          <div class="font-semibold">最近一次清理结果</div>
          <div>
            已删除代理日志 <span class="font-mono font-semibold">{{ lastResult.deleted_audit_logs.toLocaleString() }}</span> 条，
            管理审计 <span class="font-mono font-semibold">{{ lastResult.deleted_admin_audit_logs.toLocaleString() }}</span> 条
            （库体积 {{ formatSizeKb(lastResult.db_size_before_kb) }} → {{ formatSizeKb(lastResult.db_size_after_kb) }}）。
          </div>
        </div>
      </div>

      <div class="px-5 py-3.5 border-t og-border flex items-center justify-end gap-2 shrink-0">
        <button type="button" :disabled="cleaning" @click="!cleaning && $emit('close')" class="og-btn-ghost px-3.5 py-1.5 rounded-lg border cursor-pointer disabled:opacity-50">关闭</button>
        <button
          type="button"
          @click="runCleanup"
          :disabled="cleaning || !isValidRetentionDays"
          :class="parsedRetentionDays === 0 ? 'bg-rose-600 hover:bg-rose-500' : 'bg-amber-600 hover:bg-amber-500'"
          class="text-white px-4 py-1.5 rounded-lg font-medium cursor-pointer disabled:opacity-50"
        >
          {{
            cleaning
              ? '清理中...'
              : parsedRetentionDays === 0
                ? '确认清空全部日志'
                : `立即清理 ${isValidRetentionDays ? parsedRetentionDays : 30} 天前日志`
          }}
        </button>
      </div>
    </div>
  </div>
</template>
