<script setup lang="ts">
import { computed, ref, watch } from 'vue'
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

const tab = ref<'export' | 'import'>('export')
const jsonDraft = ref('')
const isDragging = ref(false)
const busy = ref(false)
const busyAction = ref<'export' | 'dryRun' | 'apply' | null>(null)
const dryRunSummary = ref<{
  plugins_updated: number
  prompts_upserted: number
  routing_rules_upserted?: number
  roles_upserted: number
  menus_upserted: number
} | null>(null)

const jsonValidity = computed<{ state: 'empty' | 'ok' | 'error'; error: string }>(() => {
  const raw = jsonDraft.value.trim()
  if (!raw) return { state: 'empty', error: '' }
  try {
    const parsed = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      return { state: 'error', error: '顶层必须是 JSON 对象 ({ ... })' }
    }
    return { state: 'ok', error: '' }
  } catch (e: unknown) {
    return { state: 'error', error: e instanceof Error ? e.message : 'JSON 语法无效' }
  }
})

watch(jsonDraft, () => {
  dryRunSummary.value = null
})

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

function handleDrop(ev: DragEvent) {
  isDragging.value = false
  if (busy.value) return
  const file = ev.dataTransfer?.files?.[0]
  if (file) loadJsonFile(file)
}

async function downloadExport() {
  if (busy.value) return
  busy.value = true
  busyAction.value = 'export'
  try {
    const bundle = await api.exportConfigBundle()
    const text = JSON.stringify(bundle, null, 2)
    const blob = new Blob([text], { type: 'application/json;charset=utf-8' })
    triggerBlobDownload(blob, `omnigate_config_${new Date().toISOString().slice(0, 10)}.json`)
    emit('toast', '已导出脱敏配置快照 JSON（不含密钥与密码）', 'success')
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

async function runImport(dryRun: boolean) {
  if (busy.value || confirmingImport) return
  let parsed: unknown
  try {
    parsed = JSON.parse(jsonDraft.value)
  } catch {
    emit('toast', 'JSON 格式有误，请检查后重试', 'error')
    return
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    emit('toast', '配置快照顶层必须是 JSON 对象（{ ... }）', 'error')
    return
  }
  if (!dryRun) {
    const s = dryRunSummary.value
    const detail = s
      ? `预计更新：策略 ${s.plugins_updated} 个、路由规则 ${s.routing_rules_upserted ?? 0} 条、Prompt ${s.prompts_upserted} 个、角色 ${s.roles_upserted} 个、菜单 ${s.menus_upserted} 项（导入前会自动创建回滚快照）。`
      : '尚未执行「预检变更 (Dry-Run)」，直接导入将覆盖现有策略、路由规则、Prompt、角色与菜单配置（导入前会自动创建回滚快照）。'
    confirmingImport = true
    let ok = false
    try {
      ok = props.confirmAction
        ? await props.confirmAction({
            title: '确认覆盖导入全平台配置？',
            message: '即将把此 JSON 快照写入当前环境并立即热生效，是否继续？',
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
  try {
    const res = await api.importConfigBundle(parsed as Record<string, unknown>, dryRun)
    if (jsonDraft.value === submittedDraft) {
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
      <div class="px-5 py-4 border-b og-border flex items-center justify-between gap-3 shrink-0">
        <div>
          <h3 id="og-config-transfer-title" class="font-semibold text-sm">配置快照导出 / 跨环境导入</h3>
          <div class="og-muted mt-0.5">用于开发 → 测试 → 生产环境一键迁移策略参数、路由规则、Prompt 模板、角色矩阵与动态菜单。</div>
        </div>
        <button type="button" :disabled="busy" aria-label="关闭配置快照窗口" @click="!busy && $emit('close')" class="og-icon-btn disabled:opacity-40">✕</button>
      </div>

      <div class="p-5 overflow-y-auto flex-1 space-y-4">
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

        <div v-if="tab === 'export'" class="og-surface border rounded-xl p-4 space-y-3">
          <div class="font-semibold">导出内容清单（<code class="font-mono">omnigate.config.v1</code>）</div>
          <ul class="space-y-1.5 og-muted list-disc pl-5">
            <li>策略中心全部插件开关、优先级、容错模式与 JSON 参数配置</li>
            <li>智能路由条件分流与多级降级规则（Routing Rules）</li>
            <li>Prompt Hub 全部系统提示词模板与作用范围</li>
            <li>RBAC 自定义/预置角色权限矩阵与数据范围</li>
            <li>动态菜单与按钮资源树（含自定义内嵌页与外链）</li>
          </ul>
          <div class="og-badge-success px-3 py-2 rounded-lg">
            安全保障：自动剥离上游供应商 API Key、应用 App Key 与成员密码哈希，可安全纳入 Git 或交付运维。
          </div>
          <div class="pt-1">
            <button @click="downloadExport" :disabled="busy" class="og-btn-primary px-4 py-2 rounded-lg font-medium cursor-pointer disabled:opacity-50">
              {{ busy ? '生成快照中...' : '下载配置快照 (.json)' }}
            </button>
          </div>
        </div>

        <div v-else class="space-y-3">
          <div class="flex items-center justify-between gap-2 flex-wrap">
            <div class="flex items-center gap-2">
              <span class="og-muted">拖拽或选择 <code class="font-mono">.json</code> 快照文件，或直接粘贴：</span>
              <span v-if="jsonValidity.state === 'ok'" class="og-badge-success px-1.5 py-0.5 rounded text-[10px]">JSON 语法有效</span>
              <span v-else-if="jsonValidity.state === 'error'" class="og-badge-danger px-1.5 py-0.5 rounded text-[10px]">JSON 语法错误</span>
            </div>
            <label :class="busy ? 'opacity-50 pointer-events-none' : 'cursor-pointer'" class="og-btn-ghost px-3 py-1 rounded-lg border font-medium">
              选择 JSON 文件
              <input type="file" :disabled="busy" accept=".json,application/json" @change="handleFileSelect" class="hidden" />
            </label>
          </div>
          <div
            @dragover.prevent="isDragging = true"
            @dragleave.prevent="isDragging = false"
            @drop.prevent="handleDrop"
            :class="isDragging ? 'ring-2 ring-[var(--og-accent)] rounded-xl' : ''"
          >
            <textarea
              v-model="jsonDraft"
              :disabled="busy"
              rows="9"
              placeholder='{ "schema_version": "omnigate.config.v1", ... }（支持直接拖入 .json 文件）'
              :class="jsonValidity.state === 'error' ? 'og-input-error' : ''"
              class="og-code w-full border rounded-xl p-3 font-mono text-[11px] leading-relaxed disabled:opacity-60"
            />
          </div>
          <div v-if="jsonValidity.state === 'error'" class="text-[11px]" style="color: var(--og-danger-text)">
            {{ jsonValidity.error }}
          </div>

          <div v-if="dryRunSummary" class="og-surface border rounded-xl p-3 grid grid-cols-2 sm:grid-cols-5 gap-2 text-center">
            <div>
              <div class="og-muted">更新策略</div>
              <div class="font-mono font-semibold text-sm">{{ dryRunSummary.plugins_updated }}</div>
            </div>
            <div>
              <div class="og-muted">同步路由规则</div>
              <div class="font-mono font-semibold text-sm">{{ dryRunSummary.routing_rules_upserted ?? 0 }}</div>
            </div>
            <div>
              <div class="og-muted">同步 Prompt</div>
              <div class="font-mono font-semibold text-sm">{{ dryRunSummary.prompts_upserted }}</div>
            </div>
            <div>
              <div class="og-muted">同步角色</div>
              <div class="font-mono font-semibold text-sm">{{ dryRunSummary.roles_upserted }}</div>
            </div>
            <div>
              <div class="og-muted">同步菜单</div>
              <div class="font-mono font-semibold text-sm">{{ dryRunSummary.menus_upserted }}</div>
            </div>
          </div>

          <div class="flex items-center justify-end gap-2">
            <button
              type="button"
              @click="runImport(true)"
              :disabled="busy || jsonValidity.state !== 'ok'"
              class="og-btn-ghost px-3.5 py-2 rounded-lg border cursor-pointer disabled:opacity-50"
            >
              {{ busyAction === 'dryRun' ? '预检中...' : '预检变更 (Dry-Run)' }}
            </button>
            <button
              type="button"
              @click="runImport(false)"
              :disabled="busy || jsonValidity.state !== 'ok'"
              class="og-btn-primary px-4 py-2 rounded-lg font-medium cursor-pointer disabled:opacity-50"
            >
              {{ busyAction === 'apply' ? '导入中...' : '确认应用导入' }}
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
