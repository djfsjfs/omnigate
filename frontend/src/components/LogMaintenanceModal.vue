<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { api, type StorageInfoData } from '../api/client'

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'cleaned'): void
  (e: 'toast', msg: string, tone?: 'success' | 'error' | 'warn' | 'info'): void
}>()

const info = ref<StorageInfoData | null>(null)
const loading = ref(true)
const cleaning = ref(false)
const retentionDays = ref(30)
const includeAdminAudit = ref(false)
const optimizeDb = ref(true)
const lastResult = ref<{
  deleted_audit_logs: number
  deleted_admin_audit_logs: number
  db_size_before_kb: number
  db_size_after_kb: number
} | null>(null)

async function loadInfo() {
  loading.value = true
  try {
    info.value = await api.getStorageInfo()
  } finally {
    loading.value = false
  }
}

async function runCleanup() {
  cleaning.value = true
  try {
    const res = await api.cleanupLogs({
      retention_days: retentionDays.value,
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
    @click.self="$emit('close')"
    class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/45 backdrop-blur-[3px] p-4 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-lg w-full overflow-hidden">
      <div class="px-5 py-4 border-b og-border flex items-center justify-between">
        <div>
          <h3 class="font-semibold text-sm">审计日志保留与存储维护</h3>
          <div class="og-muted mt-0.5">按保留天数安全清理历史日志并执行 SQLite 索引优化（自动记入管理操作审计）。</div>
        </div>
        <button @click="$emit('close')" class="og-icon-btn">✕</button>
      </div>

      <div class="p-5 space-y-4">
        <div v-if="loading" class="og-muted text-center py-4">读取存储状态中...</div>
        <div v-else-if="info" class="grid grid-cols-3 gap-2.5">
          <div class="og-surface border rounded-xl p-3">
            <div class="og-muted">代理调用日志</div>
            <div class="text-base font-bold font-mono og-tabular mt-1">{{ info.audit_logs_count }}</div>
          </div>
          <div class="og-surface border rounded-xl p-3">
            <div class="og-muted">管理操作审计</div>
            <div class="text-base font-bold font-mono og-tabular mt-1">{{ info.admin_audit_logs_count }}</div>
          </div>
          <div class="og-surface border rounded-xl p-3">
            <div class="og-muted">数据库体积</div>
            <div class="text-base font-bold font-mono og-tabular mt-1">{{ info.db_size_kb }} KB</div>
          </div>
        </div>

        <div class="space-y-2.5">
          <label class="block og-muted">保留最近天数（早于该天数的日志将被安全清理）</label>
          <div class="flex flex-wrap items-center gap-1.5">
            <button
              v-for="d in [90, 30, 7, 1]"
              :key="d"
              @click="retentionDays = d"
              :class="retentionDays === d ? 'bg-indigo-600 text-white border-indigo-600' : 'og-btn-ghost'"
              class="px-3 py-1 rounded-lg border cursor-pointer"
            >
              保留 {{ d }} 天
            </button>
            <input
              v-model.number="retentionDays"
              type="number"
              min="0"
              max="3650"
              class="og-input border rounded-lg px-2.5 py-1 w-24 font-mono"
            />
          </div>

          <label class="flex items-center gap-2 cursor-pointer pt-1">
            <input v-model="includeAdminAudit" type="checkbox" />
            <span>同时清理超期的「管理操作审计」记录（默认仅清理代理调用日志）</span>
          </label>
          <label class="flex items-center gap-2 cursor-pointer">
            <input v-model="optimizeDb" type="checkbox" />
            <span>清理后执行 <span class="font-mono">PRAGMA optimize</span> 优化查询索引</span>
          </label>
        </div>

        <div v-if="lastResult" class="og-badge-success rounded-xl p-3 space-y-1">
          <div class="font-semibold">最近一次清理结果</div>
          <div>
            已删除代理日志 <span class="font-mono font-semibold">{{ lastResult.deleted_audit_logs }}</span> 条，
            管理审计 <span class="font-mono font-semibold">{{ lastResult.deleted_admin_audit_logs }}</span> 条
            （库体积 {{ lastResult.db_size_before_kb }} KB → {{ lastResult.db_size_after_kb }} KB）。
          </div>
        </div>
      </div>

      <div class="px-5 py-3.5 border-t og-border flex items-center justify-end gap-2">
        <button @click="$emit('close')" class="og-btn-ghost px-3.5 py-1.5 rounded-lg border cursor-pointer">关闭</button>
        <button
          @click="runCleanup"
          :disabled="cleaning"
          class="bg-amber-600 hover:bg-amber-500 text-white px-4 py-1.5 rounded-lg font-medium cursor-pointer disabled:opacity-50"
        >
          {{ cleaning ? '清理中...' : `立即清理 ${retentionDays} 天前日志` }}
        </button>
      </div>
    </div>
  </div>
</template>
