<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { api, triggerBlobDownload } from '../api/client'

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
  (e: 'imported'): void
  (e: 'toast', msg: string, tone?: 'success' | 'error' | 'warn' | 'info'): void
}>()

type ConfigModuleKey = 'plugins' | 'routing_rules' | 'prompts' | 'roles' | 'menus'

interface ConfigModuleSpec {
  key: ConfigModuleKey
  label: string
  shortLabel: string
  desc: string
  summaryField: 'plugins_updated' | 'routing_rules_upserted' | 'prompts_upserted' | 'roles_upserted' | 'menus_upserted'
}

const CONFIG_MODULES: ConfigModuleSpec[] = [
  {
    key: 'plugins',
    label: '策略插件配置',
    shortLabel: '策略插件',
    desc: '开关、优先级、容错模式与 JSON 参数',
    summaryField: 'plugins_updated',
  },
  {
    key: 'routing_rules',
    label: '智能路由规则',
    shortLabel: '路由规则',
    desc: '条件分流、模型权重与多级降级规则',
    summaryField: 'routing_rules_upserted',
  },
  {
    key: 'prompts',
    label: 'Prompt Hub 模板',
    shortLabel: 'Prompt 模板',
    desc: '系统提示词内容、注入方式与作用范围',
    summaryField: 'prompts_upserted',
  },
  {
    key: 'roles',
    label: 'RBAC 角色矩阵',
    shortLabel: 'RBAC 角色',
    desc: '预置/自定义角色权限集合与数据范围',
    summaryField: 'roles_upserted',
  },
  {
    key: 'menus',
    label: '动态菜单资源树',
    shortLabel: '动态菜单',
    desc: '目录、页面、按钮权限及外链/内嵌配置',
    summaryField: 'menus_upserted',
  },
]

const ALL_MODULE_KEYS: ConfigModuleKey[] = CONFIG_MODULES.map((m) => m.key)
const GATEWAY_POLICY_KEYS: ConfigModuleKey[] = ['plugins', 'routing_rules', 'prompts']

const tab = ref<'export' | 'import'>('export')
const exportModules = ref<ConfigModuleKey[]>([...ALL_MODULE_KEYS])
const importModules = ref<ConfigModuleKey[]>([...ALL_MODULE_KEYS])
const jsonDraft = ref('')
const textareaRef = ref<HTMLTextAreaElement | null>(null)
const isDragging = ref(false)
let dragDepth = 0
const busy = ref(false)
const busyAction = ref<'export' | 'dryRun' | 'apply' | null>(null)
const dryRunSummary = ref<{
  plugins_updated: number
  prompts_upserted: number
  routing_rules_upserted?: number
  roles_upserted: number
  menus_upserted: number
} | null>(null)

function offsetToLineCol(text: string, offset: number): { line: number; col: number } {
  const clamped = Math.max(0, Math.min(text.length, offset))
  let line = 1
  let col = 1
  for (let i = 0; i < clamped; i++) {
    if (text[i] === '\n') {
      line++
      col = 1
    } else {
      col++
    }
  }
  return { line, col }
}

function lineColToOffset(text: string, targetLine: number, targetCol: number): number {
  let line = 1
  let i = 0
  while (i < text.length && line < targetLine) {
    if (text[i] === '\n') line++
    i++
  }
  return Math.min(text.length, i + Math.max(0, targetCol - 1))
}

function parseJsonErrorLocation(raw: string, message: string): { line: number; col: number; offset: number } | null {
  const lineColMatch = message.match(/line\s+(\d+)\s+column\s+(\d+)/i)
  if (lineColMatch) {
    const line = Math.max(1, Number(lineColMatch[1]))
    const col = Math.max(1, Number(lineColMatch[2]))
    return { line, col, offset: lineColToOffset(raw, line, col) }
  }
  const posMatch = message.match(/position\s+(\d+)/i)
  if (posMatch) {
    const offset = Math.max(0, Number(posMatch[1]))
    const { line, col } = offsetToLineCol(raw, offset)
    return { line, col, offset }
  }
  return null
}

const jsonValidity = computed<{
  state: 'empty' | 'ok' | 'error'
  error: string
  parsed: Record<string, unknown> | null
  errorLoc: { line: number; col: number; offset: number } | null
}>(() => {
  const raw = jsonDraft.value
  const trimmed = raw.trim()
  if (!trimmed) return { state: 'empty', error: '', parsed: null, errorLoc: null }
  try {
    const parsed = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { state: 'error', error: '顶层必须是 JSON 对象 ({ ... })', parsed: null, errorLoc: { line: 1, col: 1, offset: 0 } }
    }
    return { state: 'ok', error: '', parsed: parsed as Record<string, unknown>, errorLoc: null }
  } catch (e: unknown) {
    const msg = e instanceof Error ? e.message : 'JSON 语法无效'
    return {
      state: 'error',
      error: msg,
      parsed: null,
      errorLoc: parseJsonErrorLocation(raw, msg),
    }
  }
})

const draftStats = computed(() => {
  const raw = jsonDraft.value
  if (!raw) return { lines: 0, bytesLabel: '0 B' }
  const lines = raw.split('\n').length
  const bytes = new Blob([raw]).size
  const bytesLabel = bytes >= 1024 ? `${(bytes / 1024).toFixed(1)} KB` : `${bytes} B`
  return { lines, bytesLabel }
})

const snapshotMeta = computed(() => {
  const p = jsonValidity.value.parsed
  if (!p) return null
  const counts: Record<ConfigModuleKey, number> = {
    plugins: Array.isArray(p.plugins) ? p.plugins.length : 0,
    routing_rules: Array.isArray(p.routing_rules) ? p.routing_rules.length : 0,
    prompts: Array.isArray(p.prompts) ? p.prompts.length : 0,
    roles: Array.isArray(p.roles) ? p.roles.length : 0,
    menus: Array.isArray(p.menus) ? p.menus.length : 0,
  }
  const exportedRaw = typeof p.exported_at === 'string' ? p.exported_at : ''
  let exportedDisplay = exportedRaw
  if (exportedRaw) {
    const d = new Date(exportedRaw)
    if (!Number.isNaN(d.getTime())) {
      exportedDisplay = d.toLocaleString('zh-CN', { hour12: false })
    }
  }
  return {
    schemaVersion: typeof p.schema_version === 'string' ? p.schema_version : '未声明版本',
    exportedAt: exportedDisplay,
    counts,
    totalItems: Object.values(counts).reduce((a, b) => a + b, 0),
  }
})

watch(jsonDraft, () => {
  dryRunSummary.value = null
})

watch(
  () => snapshotMeta.value,
  (meta, prev) => {
    if (meta && !prev) {
      const nonEmpty = ALL_MODULE_KEYS.filter((k) => meta.counts[k] > 0)
      importModules.value = nonEmpty.length ? nonEmpty : [...ALL_MODULE_KEYS]
    }
  }
)

watch(importModules, () => {
  dryRunSummary.value = null
}, { deep: true })

function toggleExportModule(key: ConfigModuleKey) {
  if (busy.value) return
  const idx = exportModules.value.indexOf(key)
  if (idx >= 0) exportModules.value.splice(idx, 1)
  else exportModules.value.push(key)
}

function applyExportPreset(kind: 'all' | 'gateway') {
  if (busy.value) return
  exportModules.value = kind === 'all' ? [...ALL_MODULE_KEYS] : [...GATEWAY_POLICY_KEYS]
}

function isExportPreset(kind: 'all' | 'gateway'): boolean {
  const target = kind === 'all' ? ALL_MODULE_KEYS : GATEWAY_POLICY_KEYS
  return exportModules.value.length === target.length && target.every((k) => exportModules.value.includes(k))
}

function toggleImportModule(key: ConfigModuleKey) {
  if (busy.value) return
  const idx = importModules.value.indexOf(key)
  if (idx >= 0) importModules.value.splice(idx, 1)
  else importModules.value.push(key)
}

function applyImportPreset(kind: 'all' | 'gateway') {
  if (busy.value) return
  importModules.value = kind === 'all' ? [...ALL_MODULE_KEYS] : [...GATEWAY_POLICY_KEYS]
}

function formatJsonDraft() {
  if (busy.value || jsonValidity.value.state !== 'ok' || !jsonValidity.value.parsed) return
  jsonDraft.value = JSON.stringify(jsonValidity.value.parsed, null, 2)
  emit('toast', '已格式化 JSON 快照内容', 'info')
}

function clearJsonDraft() {
  if (busy.value) return
  jsonDraft.value = ''
  dryRunSummary.value = null
}

function jumpToJsonError() {
  const loc = jsonValidity.value.errorLoc
  const el = textareaRef.value
  if (!loc || !el) return
  const raw = jsonDraft.value
  const lineStart = raw.lastIndexOf('\n', Math.max(0, loc.offset - 1)) + 1
  const nextNewline = raw.indexOf('\n', loc.offset)
  const lineEnd = nextNewline >= 0 ? nextNewline : raw.length
  nextTick(() => {
    el.focus()
    el.setSelectionRange(Math.min(loc.offset, raw.length), Math.max(Math.min(loc.offset + 1, raw.length), lineEnd))
    // Approximate scroll to target line
    const approxLineHeight = 18
    el.scrollTop = Math.max(0, (loc.line - 3) * approxLineHeight)
    // Highlight whole offending line if offset is at line end
    if (loc.offset >= lineEnd && lineStart < lineEnd) {
      el.setSelectionRange(lineStart, lineEnd)
    }
  })
}

const MAX_IMPORT_BYTES = 5 * 1024 * 1024
let confirmingImport = false

function loadJsonFile(file: File) {
  if (file.size > MAX_IMPORT_BYTES) {
    emit('toast', `快照文件过大（${(file.size / (1024 * 1024)).toFixed(1)} MB），最大支持 5 MB`, 'warn')
    return
  }
  const reader = new FileReader()
  reader.onload = () => {
    jsonDraft.value = String(reader.result || '')
    dryRunSummary.value = null
  }
  reader.onerror = () => {
    emit('toast', '读取本地快照文件失败，请确认文件可读后重试', 'error')
  }
  reader.readAsText(file, 'utf-8')
}

function handleDragEnter() {
  if (busy.value) return
  dragDepth++
  isDragging.value = true
}

function handleDragLeave() {
  dragDepth = Math.max(0, dragDepth - 1)
  if (dragDepth === 0) isDragging.value = false
}

function handleDrop(ev: DragEvent) {
  dragDepth = 0
  isDragging.value = false
  if (busy.value) return
  const file = ev.dataTransfer?.files?.[0]
  if (file) loadJsonFile(file)
}

async function downloadExport() {
  if (busy.value || !exportModules.value.length) return
  busy.value = true
  busyAction.value = 'export'
  try {
    const isPartial = exportModules.value.length < ALL_MODULE_KEYS.length
    const bundle = await api.exportConfigBundle([...exportModules.value])
    const text = JSON.stringify(bundle, null, 2)
    const blob = new Blob([text], { type: 'application/json;charset=utf-8' })
    const dateStr = new Date().toISOString().slice(0, 10)
    const suffix = isPartial ? `_${exportModules.value.join('-')}` : ''
    triggerBlobDownload(blob, `omnigate_config_${dateStr}${suffix}.json`)
    emit(
      'toast',
      isPartial
        ? `已导出选中的 ${exportModules.value.length} 项脱敏配置快照 JSON`
        : '已导出全量脱敏配置快照 JSON（不含密钥与密码）',
      'success'
    )
  } catch (e: unknown) {
    emit('toast', `导出失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    busy.value = false
    busyAction.value = null
  }
}

function handleFileSelect(ev: Event) {
  const input = ev.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  loadJsonFile(file)
  input.value = ''
}

function buildFilteredBundle(parsed: Record<string, unknown>): Record<string, unknown> {
  const filtered: Record<string, unknown> = { ...parsed }
  for (const key of ALL_MODULE_KEYS) {
    if (!importModules.value.includes(key)) {
      filtered[key] = []
    }
  }
  return filtered
}

function getSummaryCount(field: ConfigModuleSpec['summaryField']): number {
  if (!dryRunSummary.value) return 0
  return Number(dryRunSummary.value[field] ?? 0)
}

async function runImport(dryRun: boolean) {
  if (busy.value || confirmingImport || !importModules.value.length) return
  const parsed = jsonValidity.value.parsed
  if (jsonValidity.value.state !== 'ok' || !parsed) {
    emit('toast', 'JSON 格式有误，请检查后重试', 'error')
    return
  }
  const filteredBundle = buildFilteredBundle(parsed)
  if (!dryRun) {
    const s = dryRunSummary.value
    const selectedLabels = CONFIG_MODULES.filter((m) => importModules.value.includes(m.key))
      .map((m) => m.shortLabel)
      .join('、')
    const detail = s
      ? `导入范围：${selectedLabels}。预计更新：策略 ${s.plugins_updated} 个、路由规则 ${s.routing_rules_upserted ?? 0} 条、Prompt ${s.prompts_upserted} 个、角色 ${s.roles_upserted} 个、菜单 ${s.menus_upserted} 项（导入前会自动创建回滚快照）。`
      : `尚未执行「预检变更 (Dry-Run)」，直接导入将覆盖当前勾选范围（${selectedLabels}）的线上配置（导入前会自动创建回滚快照）。`
    confirmingImport = true
    let ok = false
    try {
      ok = props.confirmAction
        ? await props.confirmAction({
            title: '确认覆盖导入平台配置？',
            message: '即将把选中的配置快照模块写入当前环境并立即热生效，是否继续？',
            detail,
            confirmText: '确认应用导入',
            tone: 'warn',
          })
        : false
      if (!props.confirmAction) {
        emit('toast', '缺少确认对话框组件，已安全取消高危导入操作', 'warn')
      }
    } finally {
      confirmingImport = false
    }
    if (!ok) return
  }
  busy.value = true
  busyAction.value = dryRun ? 'dryRun' : 'apply'
  const submittedDraft = jsonDraft.value
  const submittedModules = [...importModules.value].sort().join(',')
  try {
    const res = await api.importConfigBundle(filteredBundle, dryRun)
    if (jsonDraft.value === submittedDraft && [...importModules.value].sort().join(',') === submittedModules) {
      dryRunSummary.value = res.summary
    }
    if (!dryRun) {
      emit('toast', '配置快照已成功导入并同步生效', 'success')
      emit('imported')
      emit('close')
    } else {
      emit('toast', '预检通过，可点击「确认应用导入」写入配置', 'info')
    }
  } catch (e: unknown) {
    emit('toast', `导入失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    busy.value = false
    busyAction.value = null
  }
}

defineExpose({
  requestClose: () => {
    if (!busy.value) emit('close')
  },
})
</script>

<template>
  <div
    @click.self="!busy && $emit('close')"
    role="dialog"
    aria-modal="true"
    aria-labelledby="og-config-transfer-title"
    class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/45 backdrop-blur-[3px] p-4 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-2xl w-full max-h-[88vh] flex flex-col overflow-hidden">
      <!-- Modal Header -->
      <div class="px-5 py-4 border-b og-border flex items-center justify-between gap-3 shrink-0">
        <div>
          <h3 id="og-config-transfer-title" class="font-semibold text-sm">配置快照导出 / 跨环境导入</h3>
          <div class="og-muted mt-0.5">按模块选择导出或增量迁移策略参数、路由规则、Prompt 模板、角色矩阵与动态菜单。</div>
        </div>
        <button type="button" :disabled="busy" aria-label="关闭配置快照窗口" @click="!busy && $emit('close')" class="og-icon-btn disabled:opacity-40">✕</button>
      </div>

      <!-- Scrollable Body -->
      <div class="p-5 overflow-y-auto flex-1 space-y-4">
        <div class="flex items-center justify-between gap-3 flex-wrap">
          <div class="flex p-0.5 rounded-lg og-surface border w-fit">
            <button
              type="button"
              :disabled="busy"
              @click="tab = 'export'"
              :class="tab === 'export' ? 'og-seg-active' : 'og-muted'"
              class="px-3.5 py-1 rounded-md cursor-pointer font-medium transition disabled:opacity-50"
            >
              导出快照
            </button>
            <button
              type="button"
              :disabled="busy"
              @click="tab = 'import'"
              :class="tab === 'import' ? 'og-seg-active' : 'og-muted'"
              class="px-3.5 py-1 rounded-md cursor-pointer font-medium transition disabled:opacity-50"
            >
              导入快照
            </button>
          </div>

          <div v-if="tab === 'export'" class="flex items-center gap-1.5">
            <span class="og-muted text-[11px] font-mono og-tabular mr-1">已选 {{ exportModules.length }}/5</span>
            <button
              type="button"
              :disabled="busy"
              @click="applyExportPreset('all')"
              :class="isExportPreset('all') ? 'og-seg-active' : 'og-btn-ghost'"
              class="px-2.5 py-1 rounded-lg border text-[11px] cursor-pointer transition disabled:opacity-50"
            >
              全选
            </button>
            <button
              type="button"
              :disabled="busy"
              @click="applyExportPreset('gateway')"
              :class="isExportPreset('gateway') ? 'og-seg-active' : 'og-btn-ghost'"
              class="px-2.5 py-1 rounded-lg border text-[11px] cursor-pointer transition disabled:opacity-50"
            >
              仅网关策略
            </button>
          </div>
        </div>

        <!-- Export Tab -->
        <div v-if="tab === 'export'" class="space-y-3.5">
          <div class="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
            <label
              v-for="mod in CONFIG_MODULES"
              :key="mod.key"
              :class="exportModules.includes(mod.key) ? 'og-card-selected' : 'og-card'"
              class="border rounded-xl p-3 flex items-start gap-2.5 cursor-pointer transition select-none"
            >
              <input
                type="checkbox"
                :checked="exportModules.includes(mod.key)"
                :disabled="busy"
                @change="toggleExportModule(mod.key)"
                class="mt-0.5 cursor-pointer"
              />
              <span
                class="w-7 h-7 rounded-lg og-surface border flex items-center justify-center shrink-0"
                :style="exportModules.includes(mod.key) ? 'color: var(--og-accent-text)' : 'color: var(--og-muted)'"
              >
                <svg v-if="mod.key === 'plugins'" class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z" />
                </svg>
                <svg v-else-if="mod.key === 'routing_rules'" class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <circle cx="6" cy="6" r="2.5" /><circle cx="18" cy="6" r="2.5" /><circle cx="18" cy="18" r="2.5" />
                  <path d="M8.5 6h7M6 8.5v4a5.5 5.5 0 0 0 5.5 5.5h4" />
                </svg>
                <svg v-else-if="mod.key === 'prompts'" class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" /><polyline points="14 2 14 8 20 8" /><line x1="8" y1="13" x2="16" y2="13" /><line x1="8" y1="17" x2="13" y2="17" />
                </svg>
                <svg v-else-if="mod.key === 'roles'" class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2" /><circle cx="9" cy="7" r="4" /><path d="M23 21v-2a4 4 0 0 0-3-3.87" /><path d="M16 3.13a4 4 0 0 1 0 7.75" />
                </svg>
                <svg v-else class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <rect x="3" y="3" width="7" height="7" rx="1" /><rect x="14" y="3" width="7" height="7" rx="1" /><rect x="14" y="14" width="7" height="7" rx="1" /><rect x="3" y="14" width="7" height="7" rx="1" />
                </svg>
              </span>
              <div class="min-w-0 flex-1">
                <div class="font-semibold flex items-center justify-between gap-2">
                  <span>{{ mod.label }}</span>
                  <code class="text-[10px] font-mono og-muted">{{ mod.key }}</code>
                </div>
                <div class="og-muted text-[11px] mt-0.5 leading-relaxed">{{ mod.desc }}</div>
              </div>
            </label>
          </div>

          <div class="og-callout-info rounded-xl p-3 space-y-1">
            <div class="font-semibold text-[11px]">脱敏安全保障（<code class="font-mono">omnigate.config.v1</code>）</div>
            <div class="og-muted text-[11px] leading-relaxed">
              导出快照会自动剥离上游供应商 API Key、应用 App Key 与成员密码哈希，可安全纳入 Git 版本控制或交付测试/生产运维。
            </div>
          </div>
        </div>

        <!-- Import Tab -->
        <div v-else class="space-y-3.5">
          <div
            class="relative"
            @dragenter.prevent="handleDragEnter"
            @dragover.prevent="isDragging = true"
            @dragleave.prevent="handleDragLeave"
            @drop.prevent="handleDrop"
          >
            <div
              v-if="isDragging"
              class="absolute inset-0 z-10 rounded-xl border-2 border-dashed flex flex-col items-center justify-center gap-1.5 backdrop-blur-[2px] pointer-events-none"
              style="border-color: var(--og-accent); background-color: color-mix(in srgb, var(--og-accent-soft) 85%, transparent)"
            >
              <svg class="w-6 h-6" style="color: var(--og-accent-text)" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" /><polyline points="17 8 12 3 7 8" /><line x1="12" y1="3" x2="12" y2="15" />
              </svg>
              <div class="font-semibold" style="color: var(--og-accent-text)">松开以加载 .json 配置快照</div>
              <div class="og-muted text-[11px]">支持 UTF-8 JSON 快照文件（最大 5 MB）</div>
            </div>

            <div class="og-code-frame" :class="jsonValidity.state === 'error' ? 'og-input-error' : ''">
              <div class="og-code-frame-bar flex-wrap">
                <div class="flex items-center gap-2 flex-wrap">
                  <span v-if="jsonValidity.state === 'ok'" class="og-badge-success px-1.5 py-0.5 rounded text-[10px] font-medium">
                    JSON 语法有效
                  </span>
                  <span v-else-if="jsonValidity.state === 'error'" class="og-badge-danger px-1.5 py-0.5 rounded text-[10px] font-medium">
                    JSON 语法错误
                  </span>
                  <span v-else class="og-surface border px-1.5 py-0.5 rounded text-[10px] og-muted">
                    待输入快照
                  </span>
                  <span class="font-mono text-[10px] og-muted og-tabular">
                    {{ draftStats.lines }} 行 · {{ draftStats.bytesLabel }}
                  </span>
                </div>
                <div class="flex items-center gap-1.5">
                  <button
                    type="button"
                    :disabled="busy || jsonValidity.state !== 'ok'"
                    @click="formatJsonDraft"
                    class="og-btn-ghost border px-2 py-0.5 rounded text-[11px] cursor-pointer disabled:opacity-45"
                  >
                    格式化 JSON
                  </button>
                  <label :class="busy ? 'opacity-50 pointer-events-none' : 'cursor-pointer'" class="og-btn-ghost border px-2 py-0.5 rounded text-[11px] font-medium">
                    选择文件
                    <input type="file" :disabled="busy" accept=".json,application/json" @change="handleFileSelect" class="hidden" />
                  </label>
                  <button
                    type="button"
                    :disabled="busy || !jsonDraft"
                    @click="clearJsonDraft"
                    class="og-btn-ghost border px-2 py-0.5 rounded text-[11px] cursor-pointer disabled:opacity-45"
                  >
                    清空
                  </button>
                </div>
              </div>
              <textarea
                ref="textareaRef"
                v-model="jsonDraft"
                :disabled="busy"
                rows="8"
                placeholder='{ "schema_version": "omnigate.config.v1", ... }（支持直接拖入 .json 文件或粘贴）'
                class="og-code w-full p-3 font-mono text-[11px] leading-relaxed focus:outline-none disabled:opacity-60 block resize-y"
              />
            </div>
          </div>

          <!-- JSON Error Detail & Jump Button -->
          <div
            v-if="jsonValidity.state === 'error'"
            class="og-badge-danger rounded-xl px-3 py-2 flex flex-wrap items-center justify-between gap-2 text-[11px]"
          >
            <div class="min-w-0">
              <span v-if="jsonValidity.errorLoc" class="font-mono font-semibold mr-1.5">
                第 {{ jsonValidity.errorLoc.line }} 行第 {{ jsonValidity.errorLoc.col }} 列：
              </span>
              <span class="font-mono break-all">{{ jsonValidity.error }}</span>
            </div>
            <button
              v-if="jsonValidity.errorLoc"
              type="button"
              @click="jumpToJsonError"
              class="og-btn-ghost border px-2 py-0.5 rounded text-[11px] font-medium cursor-pointer shrink-0"
            >
              定位错误行
            </button>
          </div>

          <!-- Snapshot Metadata Recognition Bar & Per-Module Import Selection -->
          <div v-if="snapshotMeta" class="og-surface border rounded-xl p-3 space-y-2.5">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex items-center gap-2 flex-wrap">
                <span class="font-semibold">已识别快照元数据</span>
                <span class="og-badge-accent px-1.5 py-0.5 rounded font-mono text-[10px]">{{ snapshotMeta.schemaVersion }}</span>
                <span v-if="snapshotMeta.exportedAt" class="og-muted font-mono text-[10px] og-tabular">
                  导出于 {{ snapshotMeta.exportedAt }}
                </span>
              </div>
              <div class="flex items-center gap-1.5">
                <button
                  type="button"
                  :disabled="busy"
                  @click="applyImportPreset('all')"
                  class="og-action-link text-[11px]"
                  style="color: var(--og-accent-text)"
                >
                  全选
                </button>
                <span class="og-muted">·</span>
                <button
                  type="button"
                  :disabled="busy"
                  @click="applyImportPreset('gateway')"
                  class="og-action-link text-[11px]"
                  style="color: var(--og-accent-text)"
                >
                  仅网关策略
                </button>
              </div>
            </div>

            <div class="grid grid-cols-2 sm:grid-cols-5 gap-2">
              <label
                v-for="mod in CONFIG_MODULES"
                :key="mod.key"
                :class="importModules.includes(mod.key) ? 'og-card border' : 'og-surface border opacity-60'"
                class="rounded-lg px-2.5 py-2 flex items-center gap-1.5 cursor-pointer select-none transition"
              >
                <input
                  type="checkbox"
                  :checked="importModules.includes(mod.key)"
                  :disabled="busy"
                  @change="toggleImportModule(mod.key)"
                  class="cursor-pointer"
                />
                <div class="min-w-0 flex-1">
                  <div class="text-[11px] font-medium truncate">{{ mod.shortLabel }}</div>
                  <div class="font-mono text-[10px] og-muted og-tabular">{{ snapshotMeta.counts[mod.key] }} 项</div>
                </div>
              </label>
            </div>
            <div class="og-muted text-[10px]">
              取消勾选的模块将在预检与导入时置为空数组 <code class="font-mono">[]</code>，不会覆盖当前环境对应配置。
            </div>
          </div>

          <!-- Dry-Run Summary KPI Cards -->
          <div v-if="dryRunSummary" class="space-y-1.5">
            <div class="font-semibold text-[11px] og-muted">预检变更影响范围 (Dry-Run)</div>
            <div class="grid grid-cols-2 sm:grid-cols-5 gap-2 text-center">
              <div
                v-for="mod in CONFIG_MODULES"
                :key="mod.key"
                :class="getSummaryCount(mod.summaryField) > 0 ? 'og-card border' : 'og-surface border opacity-55'"
                :style="getSummaryCount(mod.summaryField) > 0 ? 'border-color: var(--og-accent-border)' : ''"
                class="rounded-xl p-2.5 transition"
              >
                <div class="og-muted text-[11px]">{{ mod.shortLabel }}</div>
                <div
                  class="font-mono font-semibold text-base mt-0.5 og-tabular"
                  :style="getSummaryCount(mod.summaryField) > 0 ? 'color: var(--og-accent-text)' : 'color: var(--og-muted)'"
                >
                  {{ getSummaryCount(mod.summaryField) }}
                </div>
              </div>
            </div>
          </div>
        </div>
      </div>

      <!-- Sticky Modal Footer -->
      <div class="px-5 py-3.5 border-t og-border shrink-0 flex flex-wrap items-center justify-between gap-2">
        <template v-if="tab === 'export'">
          <span class="og-muted text-[11px] font-mono og-tabular">
            {{ exportModules.length === 5 ? '将导出全部 5 个模块快照' : `将按需导出已选 ${exportModules.length} / 5 个模块` }}
          </span>
          <div class="flex items-center gap-2">
            <button type="button" :disabled="busy" @click="$emit('close')" class="og-btn-ghost px-3.5 py-1.5 rounded-lg border cursor-pointer disabled:opacity-50">
              取消
            </button>
            <button
              type="button"
              @click="downloadExport"
              :disabled="busy || !exportModules.length"
              class="og-btn-primary px-4 py-1.5 rounded-lg font-medium cursor-pointer disabled:opacity-50"
            >
              {{ busyAction === 'export' ? '生成快照中...' : '下载配置快照 (.json)' }}
            </button>
          </div>
        </template>
        <template v-else>
          <span class="og-muted text-[11px]">
            {{
              dryRunSummary
                ? '预检已完成，可安全应用到当前环境'
                : importModules.length
                  ? `已勾选 ${importModules.length} 个模块，建议先执行 Dry-Run 预检`
                  : '请至少勾选 1 个要导入的配置模块'
            }}
          </span>
          <div class="flex items-center gap-2">
            <button
              type="button"
              @click="runImport(true)"
              :disabled="busy || jsonValidity.state !== 'ok' || !importModules.length"
              class="og-btn-ghost px-3.5 py-1.5 rounded-lg border cursor-pointer disabled:opacity-50"
            >
              {{ busyAction === 'dryRun' ? '预检中...' : '预检变更 (Dry-Run)' }}
            </button>
            <button
              type="button"
              @click="runImport(false)"
              :disabled="busy || jsonValidity.state !== 'ok' || !importModules.length"
              class="og-btn-primary px-4 py-1.5 rounded-lg font-medium cursor-pointer disabled:opacity-50"
            >
              {{ busyAction === 'apply' ? '导入中...' : '确认应用导入' }}
            </button>
          </div>
        </template>
      </div>
    </div>
  </div>
</template>
