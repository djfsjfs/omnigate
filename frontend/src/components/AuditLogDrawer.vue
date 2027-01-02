<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import { api, triggerBlobDownload, type AuditLogItem, type BillingBreakdownData } from '../api/client'

const props = defineProps<{
  log: AuditLogItem
  canReplay: boolean
  canReadPlugins?: boolean
  canReadModels?: boolean
  canReadProviders?: boolean
  hasPrev?: boolean
  hasNext?: boolean
  positionLabel?: string
  formatTime: (iso: string | null) => string
  pluginTitle: (name: string) => string
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'copy', text: string, label: string): void
  (e: 'replay', log: AuditLogItem): void
  (e: 'prev'): void
  (e: 'next'): void
  (e: 'filter', payload: { kind: 'model' | 'tag' | 'plugin' | 'q'; value: string }): void
  (e: 'open-async-task', taskId: string): void
  (e: 'open-plugin', pluginName: string): void
  (e: 'open-model', modelName: string): void
  (e: 'open-provider', providerName: string): void
  (e: 'filter-provider', providerName: string): void
  (e: 'filter-department', dept: string): void
  (e: 'filter-caller', callerUser: string): void
}>()

const viewMode = ref<'detail' | 'json'>('detail')
const rawJsonQuery = ref('')
const copiedKey = ref('')
let copiedTimer: ReturnType<typeof setTimeout> | null = null
const closeBtnRef = ref<HTMLButtonElement | null>(null)
let prevFocusedEl: HTMLElement | null = null
const loadingCapture = ref(false)
const captureLoaded = ref(false)
const captureError = ref('')
const capturedResponse = ref<{ response_text?: string; reasoning_text?: string; finish_reason?: string } | null>(null)
const billingBreakdown = ref<BillingBreakdownData | null>(null)
const traceFilterMode = ref<'all' | 'issues'>('all')
let captureSeq = 0

const issueTraceCount = computed(() =>
  (props.log.plugin_trace || []).filter((t) => t.status === 'warn' || t.status === 'error').length
)
const visiblePluginTrace = computed(() => {
  const list = props.log.plugin_trace || []
  return traceFilterMode.value === 'issues' ? list.filter((t) => t.status === 'warn' || t.status === 'error') : list
})

const totalPluginMs = computed(() =>
  visiblePluginTrace.value.reduce((sum, t) => sum + Math.max(0, Number(t.duration_ms) || 0), 0)
)

function pluginWidthPct(durationMs: number): number {
  const dur = Math.max(0, Number(durationMs) || 0)
  if (dur <= 0 || totalPluginMs.value <= 0) return 0
  return Math.max(2, Math.min(100, Math.round((dur / totalPluginMs.value) * 100)))
}

function phaseBadgeClass(phase: string): string {
  const p = (phase || '').toLowerCase()
  if (p === 'pre') return 'og-badge-info'
  if (p === 'route') return 'og-badge-violet'
  if (p === 'post') return 'og-badge-accent'
  return 'og-surface border og-muted'
}

const latencySplit = computed(() => {
  const total = Math.max(1, Number(props.log.total_ms) || 0)
  const ttft = Math.min(total, Math.max(0, Number(props.log.ttft_ms) || 0))
  const gen = Math.max(0, total - ttft)
  const ttftPct = Math.round((ttft / total) * 100)
  return { ttft, gen, total, ttftPct, genPct: Math.max(0, 100 - ttftPct) }
})

const tokenSplit = computed(() => {
  const prompt = Math.max(0, Number(props.log.prompt_tokens) || 0)
  const cached = Math.min(prompt, Math.max(0, Number(props.log.cached_tokens) || 0))
  const uncachedPrompt = Math.max(0, prompt - cached)
  const comp = Math.max(0, Number(props.log.completion_tokens) || 0)
  const total = uncachedPrompt + cached + comp
  if (total <= 0) return { total: 0, uncachedPrompt: 0, cached: 0, comp: 0, uncachedPct: 0, cachedPct: 0, compPct: 0 }
  const uncachedPct = Math.round((uncachedPrompt / total) * 100)
  const cachedPct = Math.round((cached / total) * 100)
  const compPct = Math.max(0, 100 - uncachedPct - cachedPct)
  return { total, uncachedPrompt, cached, comp, uncachedPct, cachedPct, compPct }
})

const multimodalTagSummary = computed(() => {
  const tags = props.log.tags || []
  const billingTag = tags.find((t) => t.startsWith('billing:'))
  const cutoffTag = tags.find((t) => t.startsWith('ws_cutoff:'))
  const isWs = tags.includes('realtime_ws')
  const modalityTag = tags.find((t) =>
    ['images', 'audio_speech', 'audio_transcription', 'embeddings', 'responses'].includes(t)
  )
  return {
    hasSpecialBilling: Boolean(billingTag || cutoffTag || isWs || modalityTag),
    billingMode: billingTag ? billingTag.slice('billing:'.length) : isWs ? 'realtime_ws' : '',
    cutoffReason: cutoffTag ? cutoffTag.slice('ws_cutoff:'.length) : '',
    modality: modalityTag || (isWs ? 'realtime_ws' : ''),
  }
})

const billingMetricEntries = computed(() => {
  const m = billingBreakdown.value?.extracted_metrics
  if (!m || typeof m !== 'object') return []
  return Object.entries(m).slice(0, 12)
})

const mergedRawPayloadText = computed(() =>
  JSON.stringify(
    {
      audit_log: props.log,
      billing_breakdown: billingBreakdown.value,
      response_capture: capturedResponse.value,
    },
    null,
    2
  )
)

const filteredRawJson = computed(() => {
  const lines = mergedRawPayloadText.value.split('\n')
  const q = rawJsonQuery.value.trim().toLowerCase()
  if (!q) return { text: mergedRawPayloadText.value, matchedLines: lines.length, totalLines: lines.length }
  const matched = lines.filter((l) => l.toLowerCase().includes(q))
  return {
    text: matched.length ? matched.join('\n') : '// 未匹配到包含关键词的 JSON 行',
    matchedLines: matched.length,
    totalLines: lines.length,
  }
})

function downloadRawJson() {
  const blob = new Blob([mergedRawPayloadText.value], { type: 'application/json;charset=utf-8' })
  triggerBlobDownload(blob, `audit_log_${props.log.request_id || props.log.id}.json`)
}

function tagBadgeClass(tag: string): string {
  const t = tag.toLowerCase()
  if (t.includes('blocked') || t.startsWith('ws_cutoff:')) return 'og-badge-danger'
  if (t.includes('fallback') || t.includes('pii') || t.includes('guard') || t.includes('trimmed')) return 'og-badge-warn'
  if (t.includes('cache') || t.startsWith('billing:') || t === 'realtime_ws') return 'og-badge-success'
  if (['images', 'audio_speech', 'audio_transcription', 'embeddings', 'responses', 'canary'].includes(t)) return 'og-badge-info'
  return 'og-badge-accent'
}

function billingModeLabel(mode: string | undefined): string {
  const map: Record<string, string> = {
    token: '标准 Token 计费',
    cache_hit: '缓存命中免费',
    per_image: '按张计费（文生图）',
    per_10k_chars: '按万字计费（TTS）',
    per_minute: '按分钟计费（ASR）',
    per_request: '按次计费',
    tiered_matrix: '分档单价矩阵 + 公式',
    custom_formula: '自定义字段 + 公式',
    realtime_ws: 'Realtime WS 双轨计费',
    plugin: '外部计费插件',
  }
  return map[mode || ''] || mode || '默认计费'
}

async function loadObjectCapture(silent = false) {
  if (loadingCapture.value) return
  const seq = ++captureSeq
  loadingCapture.value = true
  captureError.value = ''
  try {
    const res = await api.getLogReplayPayload(props.log.id)
    if (seq !== captureSeq) return
    capturedResponse.value = res.response_capture || null
    billingBreakdown.value = res.billing_breakdown || null
    captureLoaded.value = true
  } catch (e: unknown) {
    if (seq !== captureSeq) return
    if (!silent) captureError.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (seq === captureSeq) loadingCapture.value = false
  }
}

watch(
  () => props.log.id,
  () => {
    captureSeq++
    loadingCapture.value = false
    captureLoaded.value = false
    captureError.value = ''
    capturedResponse.value = null
    billingBreakdown.value = null
    traceFilterMode.value = 'all'
    rawJsonQuery.value = ''
    if (multimodalTagSummary.value.hasSpecialBilling) {
      loadObjectCapture(true)
    }
  },
  { immediate: true }
)

function triggerFilter(kind: 'model' | 'tag' | 'plugin' | 'q', value: string) {
  if (!value) return
  emit('filter', { kind, value })
}

function handleDrawerKeydown(e: KeyboardEvent) {
  const target = e.target as HTMLElement | null
  if (target && ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName)) return
  if ((e.key === 'ArrowUp' || e.key === '[') && props.hasPrev) {
    e.preventDefault()
    emit('prev')
  } else if ((e.key === 'ArrowDown' || e.key === ']') && props.hasNext) {
    e.preventDefault()
    emit('next')
  }
}

onMounted(() => {
  prevFocusedEl = document.activeElement instanceof HTMLElement ? document.activeElement : null
  window.addEventListener('keydown', handleDrawerKeydown)
  nextTick(() => closeBtnRef.value?.focus())
})
onUnmounted(() => {
  window.removeEventListener('keydown', handleDrawerKeydown)
  if (copiedTimer) clearTimeout(copiedTimer)
  prevFocusedEl?.focus?.()
})

function copyLocal(key: string, text: string, label: string) {
  emit('copy', text, label)
  copiedKey.value = key
  if (copiedTimer) clearTimeout(copiedTimer)
  copiedTimer = setTimeout(() => {
    if (copiedKey.value === key) copiedKey.value = ''
  }, 1500)
}
</script>

<template>
  <div
    @click.self="$emit('close')"
    role="dialog"
    aria-modal="true"
    aria-labelledby="og-audit-drawer-title"
    class="fixed inset-0 z-50 flex justify-end og-backdrop text-xs"
  >
    <div class="og-drawer-panel og-card w-full max-w-xl h-full border-l flex flex-col">
      <!-- Header -->
      <div class="p-4 sm:p-5 border-b og-border space-y-2.5 shrink-0">
        <div class="flex items-start justify-between gap-3">
          <div class="space-y-1 min-w-0 flex-1">
            <div class="flex items-center gap-2 flex-wrap">
              <span id="og-audit-drawer-title" class="font-semibold text-sm">审计日志详情</span>
              <span
                :class="log.status_code >= 200 && log.status_code < 300 ? 'og-badge-success' : 'og-badge-danger'"
                class="px-2 py-0.5 rounded font-mono font-semibold"
              >
                HTTP {{ log.status_code }}
              </span>
            </div>
            <div class="flex items-center gap-2 font-mono og-muted flex-wrap text-[11px]">
              <span class="truncate max-w-[220px]" :title="log.request_id">{{ log.request_id }}</span>
              <span>·</span>
              <span class="og-tabular">{{ formatTime(log.created_at) }}</span>
              <button
                type="button"
                @click="copyLocal('req_id', log.request_id, 'Request ID')"
                class="og-btn-ghost px-1.5 py-0.5 rounded border text-[10px] cursor-pointer"
                :style="copiedKey === 'req_id' ? 'color: var(--og-success-text)' : ''"
              >
                {{ copiedKey === 'req_id' ? '✓ 已复制' : '复制 ID' }}
              </button>
            </div>
          </div>

          <div class="flex items-center gap-1 shrink-0">
            <div v-if="hasPrev || hasNext || positionLabel" class="inline-flex items-center gap-0.5 mr-1 og-surface border rounded-lg p-0.5">
              <button
                type="button"
                :disabled="!hasPrev"
                @click="$emit('prev')"
                title="上一条日志 (↑ / [)"
                aria-label="上一条日志"
                class="og-icon-btn !w-6 !h-6 disabled:opacity-35"
              >
                ↑
              </button>
              <span v-if="positionLabel" class="px-1.5 font-mono text-[10px] og-muted og-tabular">{{ positionLabel }}</span>
              <button
                type="button"
                :disabled="!hasNext"
                @click="$emit('next')"
                title="下一条日志 (↓ / ])"
                aria-label="下一条日志"
                class="og-icon-btn !w-6 !h-6 disabled:opacity-35"
              >
                ↓
              </button>
            </div>
            <button ref="closeBtnRef" type="button" aria-label="关闭审计日志详情" @click="$emit('close')" class="og-icon-btn">✕</button>
          </div>
        </div>

        <!-- View Mode Segmented Toggle -->
        <div class="flex items-center justify-between gap-2 flex-wrap">
          <div class="inline-flex p-0.5 rounded-lg og-surface border">
            <button
              type="button"
              @click="viewMode = 'detail'"
              :class="viewMode === 'detail' ? 'og-seg-active' : 'og-muted'"
              class="px-3 py-1 rounded-md font-medium cursor-pointer transition"
            >
              详情视图
            </button>
            <button
              type="button"
              @click="viewMode = 'json'"
              :class="viewMode === 'json' ? 'og-seg-active' : 'og-muted'"
              class="px-3 py-1 rounded-md font-medium cursor-pointer transition"
            >
              原始 JSON
            </button>
          </div>
          <span v-if="log.tags.length" class="og-muted text-[10px] font-mono og-tabular">{{ log.tags.length }} 个标签</span>
        </div>

        <!-- Bounded Tags Row -->
        <div v-if="log.tags.length" class="max-h-14 overflow-y-auto flex flex-wrap gap-1 pr-1">
          <button
            v-for="t in log.tags"
            :key="t"
            type="button"
            :class="tagBadgeClass(t)"
            @click="triggerFilter('tag', t)"
            title="点击按此标签筛选日志"
            class="px-1.5 py-0.5 rounded font-mono text-[10px] cursor-pointer"
          >
            {{ t }}
          </button>
        </div>
      </div>

      <!-- Raw JSON Inspector Mode -->
      <div v-if="viewMode === 'json'" class="p-5 overflow-y-auto flex-1 flex flex-col gap-3">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="og-search-box flex-1 min-w-[180px]">
            <svg class="og-search-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <circle cx="11" cy="11" r="8" /><line x1="21" y1="21" x2="16.65" y2="16.65" />
            </svg>
            <input
              v-model="rawJsonQuery"
              type="text"
              placeholder="按字段名或值过滤 JSON 行..."
              class="og-input w-full border rounded-lg py-1.5 text-[11px] font-mono"
            />
            <button
              v-if="rawJsonQuery"
              type="button"
              @click="rawJsonQuery = ''"
              aria-label="清除搜索"
              class="og-search-clear"
            >
              ✕
            </button>
          </div>
          <div class="flex items-center gap-1.5">
            <button
              v-if="!captureLoaded && (log.payload_uri || multimodalTagSummary.hasSpecialBilling)"
              type="button"
              :disabled="loadingCapture"
              @click="loadObjectCapture(false)"
              class="og-btn-ghost border px-2.5 py-1.5 rounded-lg text-[11px] cursor-pointer disabled:opacity-50"
            >
              {{ loadingCapture ? '拉取中...' : '补充完整载荷' }}
            </button>
            <button
              type="button"
              @click="copyLocal('raw_json', mergedRawPayloadText, '完整合并 JSON')"
              class="og-btn-ghost border px-2.5 py-1.5 rounded-lg text-[11px] cursor-pointer"
              :style="copiedKey === 'raw_json' ? 'color: var(--og-success-text)' : ''"
            >
              {{ copiedKey === 'raw_json' ? '✓ 已复制' : '复制 JSON' }}
            </button>
            <button
              type="button"
              @click="downloadRawJson"
              class="og-badge-accent px-2.5 py-1.5 rounded-lg text-[11px] font-medium cursor-pointer"
            >
              下载 .json
            </button>
          </div>
        </div>

        <div class="og-code-frame flex-1 flex flex-col min-h-0">
          <div class="og-code-frame-bar">
            <span class="font-mono og-muted text-[10px]">
              { audit_log, billing_breakdown, response_capture }
            </span>
            <span class="font-mono og-muted text-[10px] og-tabular">
              {{ filteredRawJson.matchedLines }} / {{ filteredRawJson.totalLines }} 行
            </span>
          </div>
          <pre class="p-3 font-mono text-[11px] leading-relaxed overflow-auto flex-1 whitespace-pre">{{ filteredRawJson.text }}</pre>
        </div>
      </div>

      <!-- Structured Detail Mode -->
      <div v-else class="p-5 overflow-y-auto flex-1 space-y-4">
        <!-- Context Metadata Card -->
        <div class="og-surface border rounded-xl p-3.5 grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div class="min-w-0">
            <div class="og-muted text-[11px]">调用应用 Key</div>
            <button
              type="button"
              @click="triggerFilter('q', log.key_value)"
              title="点击按此 Key 筛选日志"
              class="font-mono font-medium mt-0.5 break-all text-left hover:underline cursor-pointer"
            >
              {{ log.key_value }}
            </button>
          </div>
          <div class="min-w-0">
            <div class="og-muted text-[11px]">目标模型 → 命中供应商</div>
            <div class="font-mono font-medium mt-0.5 break-all flex flex-wrap items-center gap-1">
              <button
                type="button"
                @click="triggerFilter('model', log.logical_model)"
                title="点击按此模型精准筛选日志"
                class="hover:underline cursor-pointer"
                style="color: var(--og-accent-text)"
              >
                {{ log.logical_model }}
              </button>
              <button
                v-if="canReadModels && log.logical_model"
                type="button"
                @click="$emit('open-model', log.logical_model)"
                :title="`前往模型管理查看「${log.logical_model}」配置`"
                :aria-label="`前往模型管理查看 ${log.logical_model} 配置`"
                class="og-btn-ghost border px-1 py-0 rounded text-[10px] leading-tight cursor-pointer"
                style="color: var(--og-accent-text)"
              >
                ↗
              </button>
              <span class="og-muted">→</span>
              <button
                type="button"
                @click="log.provider_name && $emit('filter-provider', log.provider_name)"
                title="点击按此供应商精准筛选日志"
                class="hover:underline cursor-pointer"
              >
                {{ log.provider_name }}
              </button>
              <button
                v-if="canReadProviders && log.provider_name"
                type="button"
                @click="$emit('open-provider', log.provider_name)"
                :title="`前往供应商管理查看「${log.provider_name}」配置`"
                :aria-label="`前往供应商管理查看 ${log.provider_name} 配置`"
                class="og-btn-ghost border px-1 py-0 rounded text-[10px] leading-tight cursor-pointer"
                style="color: var(--og-accent-text)"
              >
                ↗
              </button>
              <span v-if="log.provider_key_label" class="og-muted">[{{ log.provider_key_label }}]</span>
            </div>
          </div>
          <div v-if="log.department || log.caller_user" class="min-w-0">
            <div class="og-muted text-[11px]">所属部门 / 终端用户</div>
            <div class="font-mono font-medium mt-0.5 break-all flex flex-wrap items-center gap-1">
              <button
                v-if="log.department"
                type="button"
                @click="$emit('filter-department', log.department)"
                title="点击按此部门精准筛选日志"
                class="hover:underline cursor-pointer"
              >
                {{ log.department }}
              </button>
              <span v-else class="og-muted">默认部门</span>
              <template v-if="log.caller_user">
                <span class="og-muted">·</span>
                <button
                  type="button"
                  @click="$emit('filter-caller', log.caller_user)"
                  title="点击按该终端用户精准筛选日志"
                  class="hover:underline cursor-pointer"
                  style="color: var(--og-accent-text)"
                >
                  {{ log.caller_user }}
                </button>
              </template>
            </div>
          </div>
          <div v-if="log.caller_trace_id || (log.cost_tags && log.cost_tags.length)" class="min-w-0">
            <div class="og-muted text-[11px]">Trace ID / 成本标签</div>
            <div class="flex flex-wrap items-center gap-1 mt-0.5">
              <template v-if="log.caller_trace_id">
                <button
                  type="button"
                  @click="triggerFilter('q', log.caller_trace_id)"
                  class="font-mono text-[11px] truncate max-w-[155px] hover:underline cursor-pointer"
                  :title="`按 Trace ID 筛选：${log.caller_trace_id}`"
                >
                  {{ log.caller_trace_id }}
                </button>
                <button
                  type="button"
                  @click="copyLocal('trace_id', log.caller_trace_id, 'Trace ID')"
                  class="og-btn-ghost px-1.5 py-0.5 rounded border text-[10px] cursor-pointer"
                >
                  {{ copiedKey === 'trace_id' ? '✓' : '复制' }}
                </button>
              </template>
              <button
                v-for="ct in log.cost_tags || []"
                :key="ct"
                type="button"
                @click="triggerFilter('q', ct)"
                title="点击按此成本标签筛选日志"
                class="og-badge-accent px-1.5 py-0.5 rounded font-mono text-[10px] cursor-pointer"
              >
                {{ ct }}
              </button>
            </div>
          </div>
        </div>

        <!-- Async Task Link Strip -->
        <div
          v-if="log.async_task_id"
          class="og-callout-info rounded-xl p-3 flex flex-wrap items-center justify-between gap-2.5 text-[11px]"
        >
          <div class="flex items-center gap-2 flex-wrap min-w-0">
            <span class="font-semibold shrink-0">异步任务关联</span>
            <span v-if="log.task_phase" class="og-badge-accent px-1.5 py-0.5 rounded font-mono text-[10px]">
              {{ log.task_phase }}
            </span>
            <span class="font-mono break-all text-[11px]">{{ log.async_task_id }}</span>
            <button
              type="button"
              @click="copyLocal('async_task_id', log.async_task_id, '异步任务 ID')"
              class="og-btn-ghost px-1.5 py-0.5 rounded border text-[10px] cursor-pointer shrink-0"
              :style="copiedKey === 'async_task_id' ? 'color: var(--og-success-text)' : ''"
            >
              {{ copiedKey === 'async_task_id' ? '✓ 已复制' : '复制' }}
            </button>
          </div>
          <button
            type="button"
            @click="$emit('open-async-task', log.async_task_id)"
            class="og-badge-accent px-2.5 py-1 rounded-lg font-medium cursor-pointer shrink-0"
          >
            前往异步任务监控查看 →
          </button>
        </div>

        <!-- 4 KPI tiles -->
        <div class="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
          <div class="og-surface border rounded-lg p-2.5">
            <div class="og-muted text-[11px]">首字 TTFT</div>
            <div class="font-mono font-semibold text-sm mt-0.5 og-tabular">{{ log.ttft_ms }} ms</div>
          </div>
          <div class="og-surface border rounded-lg p-2.5">
            <div class="og-muted text-[11px]">总耗时</div>
            <div class="font-mono font-semibold text-sm mt-0.5 og-tabular">{{ log.total_ms }} ms</div>
          </div>
          <div class="og-surface border rounded-lg p-2.5">
            <div class="og-muted text-[11px]">Token (入/出)</div>
            <div class="font-mono font-semibold text-sm mt-0.5 og-tabular">{{ log.prompt_tokens }} / {{ log.completion_tokens }}</div>
          </div>
          <div class="og-surface border rounded-lg p-2.5">
            <div class="og-muted text-[11px]">本次费用</div>
            <div class="font-mono font-semibold text-sm mt-0.5 og-tabular">¥{{ log.cost_cny.toFixed(6) }}</div>
          </div>
        </div>

        <!-- Compact 2-column Latency & Token Composition Micro-Bars -->
        <div class="og-surface border rounded-xl p-3 grid grid-cols-1 sm:grid-cols-2 gap-3 text-[11px]">
          <div class="space-y-1.5">
            <div class="flex items-center justify-between gap-2">
              <span class="og-muted font-medium">耗时构成</span>
              <span class="font-mono og-tabular og-muted">TTFT {{ latencySplit.ttftPct }}% · 生成 {{ latencySplit.gen }}ms</span>
            </div>
            <div class="h-2 rounded-full overflow-hidden flex og-surface-2">
              <div
                class="h-full transition-all"
                style="background-color: var(--og-accent)"
                :style="{ width: `${latencySplit.ttftPct}%` }"
                :title="`首字 TTFT: ${latencySplit.ttft}ms`"
              />
              <div
                class="h-full transition-all"
                style="background-color: var(--og-info-text)"
                :style="{ width: `${latencySplit.genPct}%` }"
                :title="`生成阶段: ${latencySplit.gen}ms`"
              />
            </div>
          </div>
          <div class="space-y-1.5">
            <div class="flex items-center justify-between gap-2">
              <span class="og-muted font-medium">Token 构成</span>
              <span class="font-mono og-tabular og-muted">
                {{ tokenSplit.total > 0 ? `共 ${tokenSplit.total.toLocaleString()} tok` : '无 Token 计量' }}
              </span>
            </div>
            <div class="h-2 rounded-full overflow-hidden flex og-surface-2">
              <div
                v-if="tokenSplit.uncachedPct > 0"
                class="h-full"
                style="background-color: var(--og-accent)"
                :style="{ width: `${tokenSplit.uncachedPct}%` }"
                :title="`常规输入: ${tokenSplit.uncachedPrompt}`"
              />
              <div
                v-if="tokenSplit.cachedPct > 0"
                class="h-full"
                style="background-color: var(--og-success-text)"
                :style="{ width: `${tokenSplit.cachedPct}%` }"
                :title="`缓存命中: ${tokenSplit.cached}`"
              />
              <div
                v-if="tokenSplit.compPct > 0"
                class="h-full"
                style="background-color: var(--og-warn-text)"
                :style="{ width: `${tokenSplit.compPct}%` }"
                :title="`模型输出: ${tokenSplit.comp}`"
              />
            </div>
          </div>
        </div>

        <div
          v-if="(log.cached_tokens || 0) > 0 || (log.cache_write_tokens || 0) > 0 || (log.free_tokens_consumed || 0) > 0"
          class="og-surface border rounded-xl px-3.5 py-2.5 flex flex-wrap items-center gap-3 font-mono text-[11px] og-tabular"
        >
          <span v-if="(log.cached_tokens || 0) > 0" style="color: var(--og-success-text)">
            Prompt 缓存命中: {{ (log.cached_tokens || 0).toLocaleString() }} tok
          </span>
          <span v-if="(log.cache_write_tokens || 0) > 0" class="og-muted">
            缓存写入: {{ (log.cache_write_tokens || 0).toLocaleString() }} tok
          </span>
          <span v-if="(log.free_tokens_consumed || 0) > 0" style="color: var(--og-accent-text)">
            免费额度抵扣: {{ (log.free_tokens_consumed || 0).toLocaleString() }} tok
          </span>
        </div>

        <!-- Structured Billing Breakdown Receipt Card -->
        <div
          v-if="multimodalTagSummary.hasSpecialBilling || billingBreakdown"
          class="og-card border rounded-xl p-3.5 space-y-3 text-[11px]"
        >
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-1.5 flex-wrap">
              <span class="font-semibold">计费明细凭据</span>
              <span
                v-if="billingBreakdown?.source"
                :class="billingBreakdown.source === 'recorded' ? 'og-badge-success' : 'og-badge-info'"
                class="px-1.5 py-0.5 rounded font-mono text-[10px]"
              >
                {{ billingBreakdown.source === 'recorded' ? 'recorded · 实录' : 'synthesized · 推演' }}
              </span>
              <span class="og-badge-accent px-1.5 py-0.5 rounded font-mono text-[10px]">
                {{ billingModeLabel(billingBreakdown?.billing_mode || multimodalTagSummary.billingMode) }}
              </span>
              <span v-if="billingBreakdown?.matched_tier" class="og-badge-info px-1.5 py-0.5 rounded font-mono text-[10px]">
                档位: {{ billingBreakdown.matched_tier }}
              </span>
              <span
                v-if="billingBreakdown?.cutoff_reason || multimodalTagSummary.cutoffReason"
                class="og-badge-danger px-1.5 py-0.5 rounded font-mono text-[10px]"
              >
                截断: {{ billingBreakdown?.cutoff_reason || multimodalTagSummary.cutoffReason }}
              </span>
            </div>
            <button
              v-if="!captureLoaded && !loadingCapture"
              type="button"
              @click="loadObjectCapture(false)"
              class="og-btn-ghost px-2 py-0.5 rounded border text-[10px] cursor-pointer"
            >
              加载明细
            </button>
          </div>

          <!-- Extracted Metrics Grid with Source Attribution -->
          <div v-if="billingMetricEntries.length" class="grid grid-cols-2 sm:grid-cols-3 gap-2">
            <div
              v-for="[k, v] in billingMetricEntries"
              :key="k"
              class="og-surface border rounded-lg px-2.5 py-2 min-w-0"
            >
              <div class="og-muted text-[10px] font-mono truncate">{{ k }}</div>
              <div class="font-mono font-semibold text-xs mt-0.5 og-tabular truncate">{{ v }}</div>
              <div
                v-if="billingBreakdown?.extracted_sources && billingBreakdown.extracted_sources[k]"
                class="font-mono text-[10px] og-muted truncate mt-0.5"
                :title="`来源字段: ${billingBreakdown.extracted_sources[k]}`"
              >
                ← {{ billingBreakdown.extracted_sources[k] }}
              </div>
            </div>
          </div>

          <!-- Base Cost x Discount -> Final Cost Row -->
          <div
            v-if="billingBreakdown && (billingBreakdown.base_cost_cny !== undefined || billingBreakdown.cost_cny !== undefined)"
            class="og-surface border rounded-lg px-3 py-2 flex flex-wrap items-center justify-between gap-2 font-mono og-tabular"
          >
            <div class="flex flex-wrap items-center gap-1.5">
              <span class="og-muted">原价 ¥{{ Number(billingBreakdown.base_cost_cny ?? billingBreakdown.cost_cny ?? log.cost_cny).toFixed(6) }}</span>
              <span class="og-muted">×</span>
              <span>{{ Number(billingBreakdown.applied_discount ?? 1).toFixed(2) }}</span>
              <span class="og-muted">→</span>
              <span class="font-semibold" style="color: var(--og-accent-text)">
                ¥{{ Number(billingBreakdown.cost_cny ?? log.cost_cny).toFixed(6) }}
              </span>
            </div>
            <span v-if="billingBreakdown.in_off_peak" class="og-badge-success px-1.5 py-0.5 rounded text-[10px] font-sans font-medium">
              低峰优惠命中
            </span>
          </div>

          <!-- Formula Code Frame -->
          <div v-if="billingBreakdown?.formula_used" class="og-code-frame">
            <div class="og-code-frame-bar">
              <span class="og-muted font-medium">计费公式</span>
              <button
                type="button"
                @click="copyLocal('formula', billingBreakdown.formula_used || '', '计费公式')"
                class="og-btn-ghost border px-1.5 py-0.5 rounded text-[10px] cursor-pointer"
                :style="copiedKey === 'formula' ? 'color: var(--og-success-text)' : ''"
              >
                {{ copiedKey === 'formula' ? '✓ 已复制' : '复制公式' }}
              </button>
            </div>
            <div class="p-2.5 font-mono text-[11px] break-all leading-relaxed">{{ billingBreakdown.formula_used }}</div>
          </div>

          <div v-if="billingBreakdown?.summary" class="font-mono text-[11px] og-muted">{{ billingBreakdown.summary }}</div>
        </div>

        <!-- Chronological Replay Card: Request -> Reasoning -> Response + Collapsible Storage Pointer -->
        <div class="og-card border rounded-xl p-3.5 space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="font-semibold">对话与响应回放</span>
            <button
              v-if="log.payload_uri && !captureLoaded"
              type="button"
              :disabled="loadingCapture"
              @click="loadObjectCapture(false)"
              class="og-btn-ghost px-2.5 py-1 rounded-lg border text-[11px] cursor-pointer disabled:opacity-50"
            >
              {{ loadingCapture ? '拉取中...' : '拉取完整响应快照' }}
            </button>
          </div>

          <!-- 1. Request (Prompt Preview) -->
          <div class="og-code-frame">
            <div class="og-code-frame-bar">
              <span class="og-muted font-medium">1. 请求摘要 (Prompt Preview)</span>
              <button
                v-if="log.prompt_preview"
                type="button"
                @click="copyLocal('preview', log.prompt_preview, '请求摘要')"
                class="og-btn-ghost px-1.5 py-0.5 rounded border text-[10px] cursor-pointer"
                :style="copiedKey === 'preview' ? 'color: var(--og-success-text)' : ''"
              >
                {{ copiedKey === 'preview' ? '✓ 已复制' : '复制' }}
              </button>
            </div>
            <div class="p-3 font-mono whitespace-pre-wrap break-all leading-relaxed max-h-48 overflow-y-auto">
              {{ log.prompt_preview || '（无文本摘要）' }}
            </div>
          </div>

          <div v-if="captureError" class="og-badge-danger px-3 py-2 rounded-lg text-[11px]">
            响应快照拉取失败：{{ captureError }}
          </div>

          <!-- 2. Reasoning (.og-cot-details) -->
          <details
            v-if="captureLoaded && capturedResponse?.reasoning_text"
            class="og-cot-details og-code border rounded-xl overflow-hidden"
          >
            <summary class="px-3 py-2 og-surface flex items-center justify-between gap-2 cursor-pointer select-none">
              <span class="og-muted font-medium inline-flex items-center gap-1.5">
                <svg class="og-cot-chevron w-3 h-3 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5">
                  <polyline points="9 18 15 12 9 6" />
                </svg>
                <span>2. 深度思考 (Reasoning · {{ capturedResponse.reasoning_text.length }} 字)</span>
              </span>
              <button
                type="button"
                @click.stop="copyLocal('reasoning', capturedResponse.reasoning_text || '', '深度思考内容')"
                class="og-btn-ghost px-1.5 py-0.5 rounded border text-[10px] cursor-pointer"
                :style="copiedKey === 'reasoning' ? 'color: var(--og-success-text)' : ''"
              >
                {{ copiedKey === 'reasoning' ? '✓ 已复制' : '复制' }}
              </button>
            </summary>
            <div class="p-3 border-t og-border font-mono whitespace-pre-wrap break-all max-h-48 overflow-y-auto leading-relaxed">
              {{ capturedResponse.reasoning_text }}
            </div>
          </details>

          <!-- 3. Response (.og-code-frame) -->
          <div v-if="captureLoaded && capturedResponse?.response_text" class="og-code-frame">
            <div class="og-code-frame-bar">
              <div class="flex items-center gap-2">
                <span class="og-muted font-medium">3. 脱敏完整回复 (Response)</span>
                <span v-if="capturedResponse.finish_reason" class="og-surface border px-1.5 py-0 rounded font-mono text-[10px] og-muted">
                  {{ capturedResponse.finish_reason }}
                </span>
              </div>
              <button
                type="button"
                @click="copyLocal('response', capturedResponse.response_text || '', '完整回复内容')"
                class="og-btn-ghost px-1.5 py-0.5 rounded border text-[10px] cursor-pointer"
                :style="copiedKey === 'response' ? 'color: var(--og-success-text)' : ''"
              >
                {{ copiedKey === 'response' ? '✓ 已复制' : '复制' }}
              </button>
            </div>
            <div class="p-3 font-mono whitespace-pre-wrap break-all max-h-56 overflow-y-auto leading-relaxed">
              {{ capturedResponse.response_text }}
            </div>
          </div>

          <div v-else-if="captureLoaded && !capturedResponse" class="og-muted text-[11px]">
            该对象快照仅包含请求重放负载（未开启完整响应留存）。
          </div>

          <!-- Collapsible Storage Pointer Footer -->
          <details v-if="log.payload_uri || log.trace_ref" class="pt-2 border-t og-border text-[11px]">
            <summary class="og-muted cursor-pointer select-none hover:underline">
              外部存储指针（{{ log.payload_uri ? 'payload_uri' : '' }}{{ log.payload_uri && log.trace_ref ? ' / ' : '' }}{{ log.trace_ref ? 'trace_ref' : '' }}）
            </summary>
            <div class="mt-2 space-y-1.5 font-mono text-[10px] og-muted">
              <div v-if="log.trace_ref" class="flex items-center justify-between gap-2 og-surface border rounded-lg px-2.5 py-1.5">
                <span class="break-all">trace_ref: {{ log.trace_ref }}</span>
                <button
                  type="button"
                  @click="copyLocal('trace_ref', log.trace_ref, 'Trace Ref')"
                  class="og-btn-ghost border px-1.5 py-0.5 rounded shrink-0 cursor-pointer"
                >
                  {{ copiedKey === 'trace_ref' ? '✓' : '复制' }}
                </button>
              </div>
              <div v-if="log.payload_uri" class="flex items-center justify-between gap-2 og-surface border rounded-lg px-2.5 py-1.5">
                <span class="break-all">payload_uri: {{ log.payload_uri }}</span>
                <button
                  type="button"
                  @click="copyLocal('payload_uri', log.payload_uri, 'Payload URI')"
                  class="og-btn-ghost border px-1.5 py-0.5 rounded shrink-0 cursor-pointer"
                >
                  {{ copiedKey === 'payload_uri' ? '✓' : '复制' }}
                </button>
              </div>
            </div>
          </details>
        </div>

        <!-- Plugin Trace Timeline with Node Dots, Phase Pills, Real Total Denominator & Quick Jump -->
        <div class="space-y-2">
          <div class="flex items-center justify-between gap-2 flex-wrap">
            <div class="flex items-center gap-2">
              <span class="font-semibold">策略插件执行链路 ({{ log.plugin_trace.length }})</span>
              <span class="og-muted font-mono text-[10px] og-tabular">插件总耗时 {{ totalPluginMs }}ms</span>
            </div>
            <div v-if="issueTraceCount > 0" class="flex p-0.5 rounded-lg og-surface border text-[11px]">
              <button
                type="button"
                @click="traceFilterMode = 'all'"
                :class="traceFilterMode === 'all' ? 'og-seg-active' : 'og-muted'"
                class="px-2 py-0.5 rounded cursor-pointer transition"
              >
                全部 ({{ log.plugin_trace.length }})
              </button>
              <button
                type="button"
                @click="traceFilterMode = 'issues'"
                :class="traceFilterMode === 'issues' ? 'og-seg-active' : 'og-muted'"
                class="px-2 py-0.5 rounded cursor-pointer transition"
              >
                告警/异常 ({{ issueTraceCount }})
              </button>
            </div>
          </div>
          <div v-if="!visiblePluginTrace.length" class="og-muted py-6 text-center og-surface border rounded-xl">
            {{ traceFilterMode === 'issues' ? '无异常或告警步骤' : '无插件轨迹记录' }}
          </div>
          <div
            v-else
            class="relative pl-5 space-y-2 before:content-[''] before:absolute before:left-[6px] before:top-2 before:bottom-2 before:w-px before:bg-[var(--og-border)]"
          >
            <div
              v-for="(item, idx) in visiblePluginTrace"
              :key="idx"
              :class="
                item.status === 'error'
                  ? 'og-badge-danger border-l-[3px]'
                  : item.status === 'warn'
                    ? 'og-badge-warn border-l-[3px]'
                    : item.status === 'skipped'
                      ? 'og-surface og-muted border border-l-[3px]'
                      : 'og-card border border-l-[3px]'
              "
              :style="
                item.status === 'error'
                  ? 'border-left-color: var(--og-danger-text)'
                  : item.status === 'warn'
                    ? 'border-left-color: var(--og-warn-text)'
                    : item.status === 'skipped'
                      ? 'border-left-color: var(--og-border-strong)'
                      : 'border-left-color: var(--og-success-text)'
              "
              class="relative p-2.5 rounded-xl space-y-1.5"
            >
              <!-- Timeline Node Dot -->
              <span
                class="absolute -left-[16px] top-3.5 w-2.5 h-2.5 rounded-full border-2 border-[var(--og-card)]"
                :style="{
                  backgroundColor:
                    item.status === 'error'
                      ? 'var(--og-danger-text)'
                      : item.status === 'warn'
                        ? 'var(--og-warn-text)'
                        : item.status === 'skipped'
                          ? 'var(--og-border-strong)'
                          : 'var(--og-success-text)',
                }"
              />
              <div class="flex items-center justify-between gap-2 flex-wrap">
                <div class="flex items-center gap-1.5 min-w-0 flex-wrap">
                  <span class="font-mono text-[10px] og-muted">[P{{ item.priority }}]</span>
                  <span :class="phaseBadgeClass(item.phase)" class="px-1.5 py-0 rounded font-mono text-[10px]">
                    {{ item.phase || 'pre' }}
                  </span>
                  <button
                    type="button"
                    @click="triggerFilter('plugin', item.plugin)"
                    title="点击按此触发插件筛选日志"
                    class="font-semibold hover:underline cursor-pointer truncate"
                  >
                    {{ pluginTitle(item.plugin) }}
                  </button>
                  <span
                    v-if="item.status === 'skipped'"
                    class="text-[10px] og-surface border px-1 py-0.5 rounded og-muted"
                  >
                    已跳过
                  </span>
                </div>
                <div class="flex items-center gap-1.5 shrink-0">
                  <span class="font-mono text-[11px] og-tabular og-muted">{{ item.duration_ms }}ms</span>
                  <button
                    v-if="canReadPlugins"
                    type="button"
                    @click="$emit('open-plugin', item.plugin)"
                    class="og-btn-ghost border px-1.5 py-0.5 rounded text-[10px] cursor-pointer"
                    style="color: var(--og-accent-text)"
                  >
                    调策略
                  </button>
                </div>
              </div>
              <!-- Proportional Waterfall Duration Bar (totalPluginMs denominator; 0% when 0ms) -->
              <div class="h-1 rounded-full overflow-hidden og-surface-2">
                <div
                  class="h-full rounded-full transition-all"
                  :style="{
                    width: `${pluginWidthPct(item.duration_ms)}%`,
                    backgroundColor:
                      item.status === 'error'
                        ? 'var(--og-danger-text)'
                        : item.status === 'warn'
                          ? 'var(--og-warn-text)'
                          : item.status === 'skipped'
                            ? 'var(--og-border-strong)'
                            : 'var(--og-accent)',
                  }"
                />
              </div>
              <div class="leading-relaxed text-[11px]">{{ item.detail }}</div>
            </div>
          </div>
        </div>
      </div>

      <!-- Footer -->
      <div class="p-4 border-t og-border flex flex-wrap items-center justify-between gap-2 shrink-0">
        <div class="flex items-center gap-2">
          <button
            v-if="canReplay"
            type="button"
            @click="$emit('replay', log)"
            class="og-btn-primary px-3.5 py-2 rounded-lg font-medium cursor-pointer inline-flex items-center gap-1.5"
          >
            <svg class="w-3.5 h-3.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="5 3 19 12 5 21 5 3"/></svg>
            <span>回放到在线调试</span>
          </button>
          <button
            type="button"
            @click="copyLocal('json', mergedRawPayloadText, '完整审计日志 JSON')"
            class="og-badge-accent px-3 py-2 rounded-lg font-medium cursor-pointer"
          >
            {{ copiedKey === 'json' ? '✓ 已复制 JSON' : '复制完整 JSON' }}
          </button>
        </div>
        <button type="button" @click="$emit('close')" class="og-btn-ghost px-4 py-2 rounded-lg border cursor-pointer">
          关闭 (Esc)
        </button>
      </div>
    </div>
  </div>
</template>
