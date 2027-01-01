<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import {
  api,
  type LogStorageConfigData,
  type LogStorageSettingsPayload,
  type StorageInfoData,
  type StorageTierStatus,
} from '../api/client'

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

const activeTab = ref<'cleanup' | 'settings'>('cleanup')
const info = ref<StorageInfoData | null>(null)
const loading = ref(true)
const loadError = ref('')
const cleaning = ref(false)
const retentionDays = ref<number | string>(30)
const includeAdminAudit = ref(false)
const optimizeDb = ref(true)
const archiveBeforeDelete = ref(true)
const lastResult = ref<{
  deleted_audit_logs: number
  deleted_admin_audit_logs: number
  archived?: boolean
  archive_uris?: string[]
  db_size_before_kb: number
  db_size_after_kb: number
} | null>(null)

// Online pluggable log storage config state
const cfgLoading = ref(false)
const cfgLoaded = ref(false)
const cfgError = ref('')
const cfgSaving = ref(false)
const cfgTesting = ref(false)
const cfgMeta = ref<LogStorageConfigData | null>(null)
const testResult = ref<{ ok: boolean; document: StorageTierStatus; object: StorageTierStatus } | null>(null)

const form = reactive({
  doc_store_backend: 'inline',
  mongo_url: '',
  mongo_db: 'omnigate_logs',
  es_url: '',
  es_api_key: '',
  es_index_prefix: 'omnigate',
  doc_ttl_days: 30,
  object_store_backend: 'inline',
  object_local_dir: './data/objects',
  s3_endpoint: '',
  s3_bucket: 'omnigate-logs',
  s3_region: 'us-east-1',
  s3_access_key: '',
  s3_secret_key: '',
  s3_prefix: 'omnigate',
  s3_addressing_style: 'auto' as 'auto' | 'path' | 'virtual',
  archive_on_cleanup: true,
  capture_full_response: false,
})

watch(
  form,
  () => {
    if (testResult.value) testResult.value = null
  },
  { deep: true }
)

const hasExternalObjectStore = computed(() => {
  const backend = info.value?.log_storage?.object?.backend || 'inline'
  return backend !== 'inline'
})

const docBackends = computed(() => cfgMeta.value?.available_backends?.document || ['inline', 'mongodb', 'elasticsearch'])
const objectBackends = computed(() => cfgMeta.value?.available_backends?.object || ['inline', 'local', 's3'])

const parsedRetentionDays = computed(() => {
  if (retentionDays.value === '' || retentionDays.value === null || retentionDays.value === undefined) return NaN
  const n = Number(retentionDays.value)
  return Number.isInteger(n) ? n : NaN
})

const isValidRetentionDays = computed(
  () => Number.isInteger(parsedRetentionDays.value) && parsedRetentionDays.value >= 0 && parsedRetentionDays.value <= 3650
)

const isBusy = computed(() => cleaning.value || cfgSaving.value || cfgTesting.value)

function formatSizeKb(kb: number): string {
  const v = Number(kb) || 0
  if (v >= 1024 * 1024) return `${(v / (1024 * 1024)).toFixed(2)} GB`
  if (v >= 1024) return `${(v / 1024).toFixed(2)} MB`
  return `${v.toFixed(1)} KB`
}

function backendLabel(kind: 'doc' | 'obj', name: string): string {
  if (kind === 'doc') {
    if (name === 'inline') return 'inline（默认：关系型主库内嵌列）'
    if (name === 'mongodb') return 'mongodb（MongoDB 文档库 + TTL）'
    if (name === 'elasticsearch') return 'elasticsearch（ES / OpenSearch 检索库）'
    return name
  }
  if (name === 'inline') return 'inline（默认：关系型主库内嵌列）'
  if (name === 'local') return 'local（本地目录 + gzip 压缩）'
  if (name === 's3') return 's3（S3 兼容协议：MinIO / OSS / COS / AWS / R2）'
  return name
}

function applyS3Preset(preset: 'minio' | 'oss' | 'cos' | 'r2') {
  if (preset === 'minio') {
    form.s3_endpoint = 'http://127.0.0.1:9000'
    form.s3_region = 'us-east-1'
    form.s3_addressing_style = 'path'
  } else if (preset === 'oss') {
    form.s3_endpoint = 'https://oss-cn-hangzhou.aliyuncs.com'
    form.s3_region = 'oss-cn-hangzhou'
    form.s3_addressing_style = 'virtual'
  } else if (preset === 'cos') {
    form.s3_endpoint = 'https://cos.ap-shanghai.myqcloud.com'
    form.s3_region = 'ap-shanghai'
    form.s3_addressing_style = 'virtual'
  } else if (preset === 'r2') {
    form.s3_endpoint = 'https://<account-id>.r2.cloudflarestorage.com'
    form.s3_region = 'auto'
    form.s3_addressing_style = 'path'
  }
}

defineExpose({
  requestClose: () => {
    if (!isBusy.value) emit('close')
  },
})

async function loadInfo() {
  loading.value = true
  loadError.value = ''
  try {
    info.value = await api.getStorageInfo()
    if (typeof info.value.archive_on_cleanup_default === 'boolean') {
      archiveBeforeDelete.value = info.value.archive_on_cleanup_default
    }
  } catch (e: unknown) {
    loadError.value = `读取存储状态失败：${e instanceof Error ? e.message : String(e)}`
    emit('toast', loadError.value, 'error')
  } finally {
    loading.value = false
  }
}

function syncFormFromConfig(cfg: LogStorageConfigData) {
  cfgMeta.value = cfg
  form.doc_store_backend = cfg.doc_store_backend || 'inline'
  form.mongo_url = ''
  form.mongo_db = cfg.mongo_db || 'omnigate_logs'
  form.es_url = cfg.es_url || ''
  form.es_api_key = ''
  form.es_index_prefix = cfg.es_index_prefix || 'omnigate'
  form.doc_ttl_days = Number(cfg.doc_ttl_days ?? 30)
  form.object_store_backend = cfg.object_store_backend || 'inline'
  form.object_local_dir = cfg.object_local_dir || './data/objects'
  form.s3_endpoint = cfg.s3_endpoint || ''
  form.s3_bucket = cfg.s3_bucket || 'omnigate-logs'
  form.s3_region = cfg.s3_region || 'us-east-1'
  form.s3_access_key = cfg.s3_access_key || ''
  form.s3_secret_key = ''
  form.s3_prefix = cfg.s3_prefix || 'omnigate'
  form.s3_addressing_style = cfg.s3_addressing_style || 'auto'
  form.archive_on_cleanup = Boolean(cfg.archive_on_cleanup)
  form.capture_full_response = Boolean(cfg.capture_full_response)
}

async function loadSettings() {
  cfgLoading.value = true
  cfgError.value = ''
  try {
    const res = await api.getLogStorageSettings()
    syncFormFromConfig(res.config)
    cfgLoaded.value = true
  } catch (e: unknown) {
    cfgError.value = `读取存储引擎配置失败（需超级管理员权限）：${e instanceof Error ? e.message : String(e)}`
  } finally {
    cfgLoading.value = false
  }
}

function switchTab(tab: 'cleanup' | 'settings') {
  if (isBusy.value) return
  activeTab.value = tab
  if (tab === 'settings' && !cfgLoaded.value && !cfgLoading.value) {
    loadSettings()
  }
}

function buildSettingsPayload(): LogStorageSettingsPayload {
  return {
    doc_store_backend: form.doc_store_backend,
    mongo_url: form.mongo_url.trim(),
    mongo_db: form.mongo_db.trim() || 'omnigate_logs',
    es_url: form.es_url.trim(),
    es_api_key: form.es_api_key.trim(),
    es_index_prefix: form.es_index_prefix.trim() || 'omnigate',
    doc_ttl_days: Math.max(0, Math.min(3650, Number(form.doc_ttl_days) || 0)),
    object_store_backend: form.object_store_backend,
    object_local_dir: form.object_local_dir.trim() || './data/objects',
    s3_endpoint: form.s3_endpoint.trim(),
    s3_bucket: form.s3_bucket.trim(),
    s3_region: form.s3_region.trim() || 'us-east-1',
    s3_access_key: form.s3_access_key.trim(),
    s3_secret_key: form.s3_secret_key.trim(),
    s3_prefix: form.s3_prefix.trim(),
    s3_addressing_style: form.s3_addressing_style,
    archive_on_cleanup: form.archive_on_cleanup,
    capture_full_response: form.capture_full_response,
  }
}

async function runTestConnection() {
  if (isBusy.value) return
  cfgTesting.value = true
  testResult.value = null
  try {
    const res = await api.testLogStorageSettings(buildSettingsPayload())
    testResult.value = res
    emit('toast', res.ok ? '连接测试通过，文档库与对象存储均就绪' : '部分存储后端连接异常，请检查详情', res.ok ? 'success' : 'warn')
  } catch (e: unknown) {
    emit('toast', `连接测试失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    cfgTesting.value = false
  }
}

async function saveSettings() {
  if (isBusy.value) return
  cfgSaving.value = true
  try {
    const res = await api.updateLogStorageSettings(buildSettingsPayload())
    syncFormFromConfig(res.config)
    testResult.value = {
      ok: Boolean(res.health.document.ok && res.health.object.ok),
      document: res.health.document,
      object: res.health.object,
    }
    await loadInfo()
    emit(
      'toast',
      `日志存储配置已保存并热生效（文档库: ${res.config.doc_store_backend} · 对象存储: ${res.config.object_store_backend}）`,
      'success'
    )
  } catch (e: unknown) {
    emit('toast', `保存失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    cfgSaving.value = false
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
        : false
      if (!props.confirmAction) {
        emit('toast', '缺少确认对话框组件，已安全取消全量清空操作', 'warn')
      }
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
      archive_before_delete: hasExternalObjectStore.value ? archiveBeforeDelete.value : false,
    })
    lastResult.value = res
    await loadInfo()
    emit(
      'toast',
      `清理完成：删除代理日志 ${res.deleted_audit_logs} 条` +
        (res.deleted_admin_audit_logs ? `、管理审计 ${res.deleted_admin_audit_logs} 条` : '') +
        (res.archived && res.archive_uris?.length ? `（已归档 ${res.archive_uris.length} 个文件）` : ''),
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
    @click.self="!isBusy && $emit('close')"
    role="dialog"
    aria-modal="true"
    aria-labelledby="og-log-maint-title"
    class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/45 backdrop-blur-[3px] p-4 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-2xl w-full max-h-[90vh] flex flex-col overflow-hidden">
      <div class="px-5 py-4 border-b og-border flex items-start justify-between gap-3 shrink-0">
        <div class="space-y-2">
          <div>
            <h3 id="og-log-maint-title" class="font-semibold text-sm">审计日志保留与多级存储引擎</h3>
            <div class="og-muted mt-0.5">支持按保留天数归档清理，以及免重启在线切换文档库与对象存储后端。</div>
          </div>
          <div class="inline-flex items-center gap-1 p-0.5 rounded-lg og-surface border">
            <button
              type="button"
              :disabled="isBusy"
              @click="switchTab('cleanup')"
              :class="activeTab === 'cleanup' ? 'og-seg-active' : 'og-muted hover:opacity-90'"
              class="px-3 py-1 rounded-md font-medium cursor-pointer transition"
            >
              存储概览与清理
            </button>
            <button
              type="button"
              :disabled="isBusy"
              @click="switchTab('settings')"
              :class="activeTab === 'settings' ? 'og-seg-active' : 'og-muted hover:opacity-90'"
              class="px-3 py-1 rounded-md font-medium cursor-pointer transition"
            >
              存储引擎配置
            </button>
          </div>
        </div>
        <button type="button" :disabled="isBusy" aria-label="关闭日志维护窗口" @click="!isBusy && $emit('close')" class="og-icon-btn disabled:opacity-40">✕</button>
      </div>

      <!-- TAB 1: Overview & Cleanup -->
      <div v-if="activeTab === 'cleanup'" class="p-5 overflow-y-auto flex-1 space-y-4">
        <div v-if="loading" class="og-muted text-center py-4">读取存储状态中...</div>
        <div v-else-if="loadError" class="og-badge-danger rounded-xl p-3 flex items-center justify-between gap-2">
          <span>{{ loadError }}</span>
          <button type="button" @click="loadInfo" class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer shrink-0">重试</button>
        </div>
        <div v-else-if="info" class="space-y-3">
          <div class="grid grid-cols-3 gap-2.5">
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

          <div v-if="info.log_storage" class="og-surface border rounded-xl p-3 space-y-2">
            <div class="flex items-center justify-between gap-2">
              <span class="font-semibold">三层可插拔日志存储引擎</span>
              <div class="flex items-center gap-1.5">
                <span v-if="info.capture_full_response" class="og-badge-accent px-1.5 py-0.5 rounded font-mono text-[10px]">
                  完整响应留存已开启
                </span>
                <button type="button" @click="switchTab('settings')" class="og-btn-ghost px-2 py-0.5 rounded border text-[11px] cursor-pointer">
                  配置引擎 →
                </button>
              </div>
            </div>
            <div class="grid grid-cols-1 sm:grid-cols-3 gap-2">
              <div class="border og-border rounded-lg p-2 space-y-0.5">
                <div class="og-muted text-[10px]">关系型账本主库</div>
                <div class="font-mono font-semibold flex items-center justify-between">
                  <span>{{ info.log_storage.relational.backend }}</span>
                  <span class="og-badge-success px-1.5 py-0.5 rounded text-[10px]">OK</span>
                </div>
              </div>
              <div class="border og-border rounded-lg p-2 space-y-0.5" :title="info.log_storage.document.detail">
                <div class="og-muted text-[10px]">文档 / 检索库</div>
                <div class="font-mono font-semibold flex items-center justify-between">
                  <span>{{ info.log_storage.document.backend }}</span>
                  <span :class="info.log_storage.document.ok ? 'og-badge-success' : 'og-badge-danger'" class="px-1.5 py-0.5 rounded text-[10px]">
                    {{ info.log_storage.document.ok ? 'OK' : '异常' }}
                  </span>
                </div>
              </div>
              <div class="border og-border rounded-lg p-2 space-y-0.5" :title="info.log_storage.object.detail">
                <div class="og-muted text-[10px]">对象存储</div>
                <div class="font-mono font-semibold flex items-center justify-between">
                  <span>{{ info.log_storage.object.backend }}</span>
                  <span :class="info.log_storage.object.ok ? 'og-badge-success' : 'og-badge-danger'" class="px-1.5 py-0.5 rounded text-[10px]">
                    {{ info.log_storage.object.ok ? 'OK' : '异常' }}
                  </span>
                </div>
              </div>
            </div>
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
          <label
            :class="hasExternalObjectStore ? 'cursor-pointer' : 'opacity-60 cursor-not-allowed'"
            class="flex items-center gap-2"
          >
            <input v-model="archiveBeforeDelete" :disabled="cleaning || !hasExternalObjectStore" type="checkbox" />
            <span>
              清理前先将超期日志打包归档至对象存储（<span class="font-mono">.jsonl.gz</span>）
              <span v-if="!hasExternalObjectStore" class="og-muted">（需先在「存储引擎配置」启用 local / s3）</span>
            </span>
          </label>
        </div>

        <div v-if="lastResult" class="og-badge-success rounded-xl p-3 space-y-1">
          <div class="font-semibold">最近一次清理结果</div>
          <div>
            已删除代理日志 <span class="font-mono font-semibold">{{ lastResult.deleted_audit_logs.toLocaleString() }}</span> 条，
            管理审计 <span class="font-mono font-semibold">{{ lastResult.deleted_admin_audit_logs.toLocaleString() }}</span> 条
            （库体积 {{ formatSizeKb(lastResult.db_size_before_kb) }} → {{ formatSizeKb(lastResult.db_size_after_kb) }}）。
          </div>
          <div v-if="lastResult.archived && lastResult.archive_uris?.length" class="pt-1 space-y-0.5">
            <div class="font-medium">已归档冷数据文件：</div>
            <div v-for="u in lastResult.archive_uris" :key="u" class="font-mono text-[11px] break-all">{{ u }}</div>
          </div>
        </div>
      </div>

      <!-- TAB 2: Pluggable Storage Engine Configuration -->
      <div v-else class="p-5 overflow-y-auto flex-1 space-y-4">
        <div v-if="cfgLoading" class="og-muted text-center py-6">加载存储引擎配置中...</div>
        <div v-else-if="cfgError" class="og-badge-danger rounded-xl p-3 flex items-center justify-between gap-2">
          <span>{{ cfgError }}</span>
          <button type="button" @click="loadSettings" class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer shrink-0">重试</button>
        </div>
        <template v-else>
          <div class="og-surface border rounded-xl p-3 flex items-center justify-between gap-2">
            <div>
              <div class="font-semibold">关系型账本主库（只读）</div>
              <div class="og-muted text-[11px]">由启动环境变量 <span class="font-mono">OMNIGATE_DATABASE_URL</span> 决定（SQLite / PostgreSQL / MySQL）。</div>
            </div>
            <span class="og-badge-accent px-2 py-0.5 rounded font-mono font-semibold">
              {{ cfgMeta?.relational_backend || 'sqlite' }}
            </span>
          </div>

          <!-- Document / Search Store -->
          <div class="og-surface border rounded-xl p-3.5 space-y-3">
            <div class="flex items-center justify-between gap-2">
              <div>
                <div class="font-semibold">文档 / 检索库（插件链路、质检与影子对比明细）</div>
                <div class="og-muted text-[11px]">写入失败自动 Fail-Open 回落主库，不阻塞代理转发。</div>
              </div>
            </div>
            <div>
              <label class="block og-muted mb-1">文档库驱动</label>
              <select v-model="form.doc_store_backend" :disabled="isBusy" class="og-input border rounded-lg px-2.5 py-1.5 w-full">
                <option v-for="b in docBackends" :key="b" :value="b">{{ backendLabel('doc', b) }}</option>
              </select>
            </div>

            <div v-if="form.doc_store_backend === 'mongodb'" class="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
              <div class="sm:col-span-2">
                <label class="block og-muted mb-1">
                  MongoDB 连接 URI
                  <span v-if="cfgMeta?.has_mongo_url" class="og-badge-success px-1.5 py-0.5 rounded text-[10px] ml-1">已加密保存，留空保持不变</span>
                </label>
                <input
                  v-model="form.mongo_url"
                  :disabled="isBusy"
                  type="password"
                  autocomplete="off"
                  :placeholder="cfgMeta?.mongo_url_masked || 'mongodb://user:pass@127.0.0.1:27017'"
                  class="og-input border rounded-lg px-2.5 py-1.5 w-full font-mono"
                />
              </div>
              <div>
                <label class="block og-muted mb-1">数据库名</label>
                <input v-model="form.mongo_db" :disabled="isBusy" type="text" placeholder="omnigate_logs" class="og-input border rounded-lg px-2.5 py-1.5 w-full font-mono" />
              </div>
              <div>
                <label class="block og-muted mb-1">TTL 自动过期天数（0=不过期）</label>
                <input v-model.number="form.doc_ttl_days" :disabled="isBusy" type="number" min="0" max="3650" class="og-input border rounded-lg px-2.5 py-1.5 w-full font-mono" />
              </div>
            </div>

            <div v-else-if="form.doc_store_backend === 'elasticsearch'" class="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
              <div class="sm:col-span-2">
                <label class="block og-muted mb-1">Elasticsearch / OpenSearch 地址</label>
                <input
                  v-model="form.es_url"
                  :disabled="isBusy"
                  type="text"
                  placeholder="http://127.0.0.1:9200"
                  class="og-input border rounded-lg px-2.5 py-1.5 w-full font-mono"
                />
              </div>
              <div>
                <label class="block og-muted mb-1">
                  API Key / Authorization（可选）
                  <span v-if="cfgMeta?.has_es_api_key" class="og-badge-success px-1.5 py-0.5 rounded text-[10px] ml-1">已加密保存</span>
                </label>
                <input
                  v-model="form.es_api_key"
                  :disabled="isBusy"
                  type="password"
                  autocomplete="off"
                  :placeholder="cfgMeta?.has_es_api_key ? '留空保持原有密钥不变' : 'ApiKey xxx 或 Bearer xxx'"
                  class="og-input border rounded-lg px-2.5 py-1.5 w-full font-mono"
                />
              </div>
              <div>
                <label class="block og-muted mb-1">索引前缀（按月滚动）</label>
                <input v-model="form.es_index_prefix" :disabled="isBusy" type="text" placeholder="omnigate" class="og-input border rounded-lg px-2.5 py-1.5 w-full font-mono" />
              </div>
            </div>
          </div>

          <!-- Object Storage -->
          <div class="og-surface border rounded-xl p-3.5 space-y-3">
            <div>
              <div class="font-semibold">对象存储（重放快照、完整响应、批处理文件与冷归档）</div>
              <div class="og-muted text-[11px]">自动 gzip 压缩存储，历史数据双读兼容。</div>
            </div>
            <div>
              <label class="block og-muted mb-1">对象存储驱动</label>
              <select v-model="form.object_store_backend" :disabled="isBusy" class="og-input border rounded-lg px-2.5 py-1.5 w-full">
                <option v-for="b in objectBackends" :key="b" :value="b">{{ backendLabel('obj', b) }}</option>
              </select>
            </div>

            <div v-if="form.object_store_backend === 'local'">
              <label class="block og-muted mb-1">本地存储目录路径</label>
              <input v-model="form.object_local_dir" :disabled="isBusy" type="text" placeholder="./data/objects" class="og-input border rounded-lg px-2.5 py-1.5 w-full font-mono" />
            </div>

            <div v-else-if="form.object_store_backend === 's3'" class="space-y-2.5">
              <div class="flex flex-wrap items-center gap-1.5">
                <span class="og-muted text-[11px]">快捷模板：</span>
                <button type="button" :disabled="isBusy" @click="applyS3Preset('minio')" class="og-btn-ghost px-2 py-0.5 rounded border text-[11px] cursor-pointer">MinIO</button>
                <button type="button" :disabled="isBusy" @click="applyS3Preset('oss')" class="og-btn-ghost px-2 py-0.5 rounded border text-[11px] cursor-pointer">阿里云 OSS</button>
                <button type="button" :disabled="isBusy" @click="applyS3Preset('cos')" class="og-btn-ghost px-2 py-0.5 rounded border text-[11px] cursor-pointer">腾讯云 COS</button>
                <button type="button" :disabled="isBusy" @click="applyS3Preset('r2')" class="og-btn-ghost px-2 py-0.5 rounded border text-[11px] cursor-pointer">Cloudflare R2</button>
              </div>
              <div class="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                <div class="sm:col-span-2">
                  <label class="block og-muted mb-1">Endpoint URL</label>
                  <input v-model="form.s3_endpoint" :disabled="isBusy" type="text" placeholder="http://127.0.0.1:9000 或 https://oss-cn-hangzhou.aliyuncs.com" class="og-input border rounded-lg px-2.5 py-1.5 w-full font-mono" />
                </div>
                <div>
                  <label class="block og-muted mb-1">Bucket 名称</label>
                  <input v-model="form.s3_bucket" :disabled="isBusy" type="text" placeholder="omnigate-logs" class="og-input border rounded-lg px-2.5 py-1.5 w-full font-mono" />
                </div>
                <div>
                  <label class="block og-muted mb-1">Region</label>
                  <input v-model="form.s3_region" :disabled="isBusy" type="text" placeholder="us-east-1 / oss-cn-hangzhou" class="og-input border rounded-lg px-2.5 py-1.5 w-full font-mono" />
                </div>
                <div>
                  <label class="block og-muted mb-1">Access Key</label>
                  <input v-model="form.s3_access_key" :disabled="isBusy" type="text" autocomplete="off" placeholder="AKIA / LTAI / minioadmin" class="og-input border rounded-lg px-2.5 py-1.5 w-full font-mono" />
                </div>
                <div>
                  <label class="block og-muted mb-1">
                    Secret Key
                    <span v-if="cfgMeta?.has_s3_secret_key" class="og-badge-success px-1.5 py-0.5 rounded text-[10px] ml-1">已加密保存</span>
                  </label>
                  <input
                    v-model="form.s3_secret_key"
                    :disabled="isBusy"
                    type="password"
                    autocomplete="off"
                    :placeholder="cfgMeta?.has_s3_secret_key ? '留空保持原有密钥不变' : '填写 Secret Key'"
                    class="og-input border rounded-lg px-2.5 py-1.5 w-full font-mono"
                  />
                </div>
                <div>
                  <label class="block og-muted mb-1">对象路径前缀</label>
                  <input v-model="form.s3_prefix" :disabled="isBusy" type="text" placeholder="omnigate" class="og-input border rounded-lg px-2.5 py-1.5 w-full font-mono" />
                </div>
                <div>
                  <label class="block og-muted mb-1">寻址风格 (Addressing Style)</label>
                  <select v-model="form.s3_addressing_style" :disabled="isBusy" class="og-input border rounded-lg px-2.5 py-1.5 w-full">
                    <option value="auto">auto（自动识别云厂商 / MinIO）</option>
                    <option value="path">path（MinIO / 自建常用）</option>
                    <option value="virtual">virtual（阿里云 OSS / AWS S3 常用）</option>
                  </select>
                </div>
              </div>
            </div>
          </div>

          <!-- Policy Switches -->
          <div class="og-surface border rounded-xl p-3.5 space-y-2">
            <label class="flex items-center gap-2 cursor-pointer">
              <input v-model="form.archive_on_cleanup" :disabled="isBusy" type="checkbox" />
              <span>清理超期日志前默认归档为 <span class="font-mono">.jsonl.gz</span> 到对象存储</span>
            </label>
            <label class="flex items-center gap-2 cursor-pointer">
              <input v-model="form.capture_full_response" :disabled="isBusy" type="checkbox" />
              <span>启用脱敏完整模型回复（Response + Reasoning）留存至对象存储（需启用 local / s3）</span>
            </label>
          </div>

          <!-- Test / Live Health Result -->
          <div v-if="testResult" :class="testResult.ok ? 'og-badge-success' : 'og-badge-warn'" class="rounded-xl p-3 space-y-1">
            <div class="font-semibold">{{ testResult.ok ? '连接检测通过' : '连接检测存在异常' }}</div>
            <div class="font-mono text-[11px]">
              文档库 [{{ testResult.document.backend }}]：{{ testResult.document.ok ? 'OK' : 'FAIL' }} — {{ testResult.document.detail }}
            </div>
            <div class="font-mono text-[11px]">
              对象存储 [{{ testResult.object.backend }}]：{{ testResult.object.ok ? 'OK' : 'FAIL' }} — {{ testResult.object.detail }}
            </div>
          </div>
        </template>
      </div>

      <!-- Footer -->
      <div class="px-5 py-3.5 border-t og-border flex items-center justify-between gap-2 shrink-0">
        <span v-if="activeTab === 'settings' && cfgMeta" class="og-muted text-[11px]">
          当前配置来源：{{ cfgMeta.source === 'database' ? '控制台持久化（加密）' : '环境变量默认' }}
        </span>
        <span v-else />
        <div class="flex items-center gap-2">
          <button type="button" :disabled="isBusy" @click="!isBusy && $emit('close')" class="og-btn-ghost px-3.5 py-1.5 rounded-lg border cursor-pointer disabled:opacity-50">关闭</button>
          <template v-if="activeTab === 'cleanup'">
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
          </template>
          <template v-else-if="!cfgLoading && !cfgError">
            <button
              type="button"
              :disabled="isBusy"
              @click="runTestConnection"
              class="og-btn-ghost px-3.5 py-1.5 rounded-lg border font-medium cursor-pointer disabled:opacity-50"
            >
              {{ cfgTesting ? '测试中...' : '测试连接' }}
            </button>
            <button
              type="button"
              :disabled="isBusy"
              @click="saveSettings"
              class="og-btn-primary px-4 py-1.5 rounded-lg font-medium cursor-pointer disabled:opacity-50"
            >
              {{ cfgSaving ? '保存中...' : '保存并热生效' }}
            </button>
          </template>
        </div>
      </div>
    </div>
  </div>
</template>
