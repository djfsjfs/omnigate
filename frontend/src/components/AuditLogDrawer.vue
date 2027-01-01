<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import { api, type AuditLogItem } from '../api/client'

const props = defineProps<{
  log: AuditLogItem
  canReplay: boolean
  formatTime: (iso: string | null) => string
  pluginTitle: (name: string) => string
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'copy', text: string, label: string): void
  (e: 'replay', log: AuditLogItem): void
}>()

const copiedKey = ref('')
let copiedTimer: ReturnType<typeof setTimeout> | null = null
const closeBtnRef = ref<HTMLButtonElement | null>(null)
let prevFocusedEl: HTMLElement | null = null
const loadingCapture = ref(false)
const captureLoaded = ref(false)
const captureError = ref('')
const capturedResponse = ref<{ response_text?: string; reasoning_text?: string; finish_reason?: string } | null>(null)
const traceFilterMode = ref<'all' | 'issues'>('all')

const issueTraceCount = computed(() =>
  (props.log.plugin_trace || []).filter((t) => t.status === 'warn' || t.status === 'error').length
)
const visiblePluginTrace = computed(() => {
  const list = props.log.plugin_trace || []
  return traceFilterMode.value === 'issues' ? list.filter((t) => t.status === 'warn' || t.status === 'error') : list
})

function tagBadgeClass(tag: string): string {
  const t = tag.toLowerCase()
  if (t.includes('blocked') || t.startsWith('ws_cutoff:')) return 'og-badge-danger'
  if (t.includes('fallback') || t.includes('pii') || t.includes('guard') || t.includes('trimmed')) return 'og-badge-warn'
  if (t.includes('cache') || t.startsWith('billing:') || t === 'realtime_ws') return 'og-badge-success'
  return 'og-badge-accent'
}

async function loadObjectCapture() {
  if (loadingCapture.value) return
  loadingCapture.value = true
  captureError.value = ''
  try {
    const res = await api.getLogReplayPayload(props.log.id)
    capturedResponse.value = res.response_capture || null
    captureLoaded.value = true
  } catch (e: unknown) {
    captureError.value = e instanceof Error ? e.message : String(e)
  } finally {
    loadingCapture.value = false
  }
}

onMounted(() => {
  prevFocusedEl = document.activeElement instanceof HTMLElement ? document.activeElement : null
  nextTick(() => closeBtnRef.value?.focus())
})
onUnmounted(() => {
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
    class="fixed inset-0 z-50 flex justify-end bg-slate-950/45 backdrop-blur-[3px] text-xs"
  >
    <div class="og-drawer-panel og-card w-full max-w-xl h-full border-l shadow-2xl flex flex-col">
      <div class="p-5 border-b og-border flex items-start justify-between gap-3 shrink-0">
        <div class="space-y-1 min-w-0">
          <div class="flex items-center gap-2 flex-wrap">
            <span id="og-audit-drawer-title" class="font-semibold text-sm">审计日志详情</span>
            <span
              :class="log.status_code === 200 ? 'og-badge-success' : 'og-badge-danger'"
              class="px-2 py-0.5 rounded font-mono font-semibold"
            >
              HTTP {{ log.status_code }}
            </span>
            <span v-for="t in log.tags" :key="t" :class="tagBadgeClass(t)" class="px-1.5 py-0.5 rounded font-mono">{{ t }}</span>
          </div>
          <div class="flex items-center gap-2 font-mono og-muted flex-wrap">
            <span>{{ log.request_id }}</span>
            <span>·</span>
            <span>{{ formatTime(log.created_at) }}</span>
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
        <button ref="closeBtnRef" type="button" aria-label="关闭审计日志详情" @click="$emit('close')" class="og-icon-btn">✕</button>
      </div>

      <div class="p-5 overflow-y-auto flex-1 space-y-4">
        <div class="og-surface border rounded-xl p-3.5 grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div class="min-w-0">
            <div class="og-muted">调用应用 Key</div>
            <div class="font-mono font-medium mt-0.5 break-all">{{ log.key_value }}</div>
          </div>
          <div class="min-w-0">
            <div class="og-muted">目标模型 → 命中供应商</div>
            <div class="font-mono font-medium mt-0.5 break-all">
              {{ log.logical_model }} → {{ log.provider_name }}
              <span v-if="log.provider_key_label">[{{ log.provider_key_label }}]</span>
            </div>
          </div>
          <div v-if="log.department || log.caller_user" class="min-w-0">
            <div class="og-muted">所属部门 / 终端用户</div>
            <div class="font-mono font-medium mt-0.5 break-all">
              {{ log.department || '默认部门' }}
              <span v-if="log.caller_user" class="og-muted"> · {{ log.caller_user }}</span>
            </div>
          </div>
          <div v-if="log.caller_trace_id || (log.cost_tags && log.cost_tags.length)" class="min-w-0">
            <div class="og-muted">Trace ID / 成本标签</div>
            <div class="flex flex-wrap items-center gap-1 mt-0.5">
              <span v-if="log.caller_trace_id" class="font-mono text-[11px] truncate max-w-[180px]" :title="log.caller_trace_id">{{ log.caller_trace_id }}</span>
              <span v-for="ct in log.cost_tags || []" :key="ct" class="og-badge-accent px-1.5 py-0.5 rounded font-mono text-[10px]">{{ ct }}</span>
            </div>
          </div>
        </div>

        <div class="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
          <div class="og-surface border rounded-lg p-2.5">
            <div class="og-muted">首字 TTFT</div>
            <div class="font-mono font-semibold text-sm mt-0.5 og-tabular">{{ log.ttft_ms }} ms</div>
          </div>
          <div class="og-surface border rounded-lg p-2.5">
            <div class="og-muted">总耗时</div>
            <div class="font-mono font-semibold text-sm mt-0.5 og-tabular">{{ log.total_ms }} ms</div>
          </div>
          <div class="og-surface border rounded-lg p-2.5">
            <div class="og-muted">Token (入/出)</div>
            <div class="font-mono font-semibold text-sm mt-0.5 og-tabular">{{ log.prompt_tokens }} / {{ log.completion_tokens }}</div>
          </div>
          <div class="og-surface border rounded-lg p-2.5">
            <div class="og-muted">本次费用</div>
            <div class="font-mono font-semibold text-sm mt-0.5 og-tabular">¥{{ log.cost_cny.toFixed(6) }}</div>
          </div>
        </div>

        <div
          v-if="(log.cached_tokens || 0) > 0 || (log.cache_write_tokens || 0) > 0 || (log.free_tokens_consumed || 0) > 0"
          class="og-surface border rounded-xl px-3.5 py-2.5 flex flex-wrap items-center gap-3 font-mono text-[11px]"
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

        <div
          v-if="log.payload_uri || log.trace_ref"
          class="og-surface border rounded-xl p-3 space-y-1.5 text-[11px]"
        >
          <div class="font-semibold flex items-center justify-between gap-2">
            <span>外部存储指针</span>
            <button
              v-if="log.payload_uri && !captureLoaded"
              type="button"
              :disabled="loadingCapture"
              @click="loadObjectCapture"
              class="og-btn-ghost px-2 py-0.5 rounded border cursor-pointer disabled:opacity-50"
            >
              {{ loadingCapture ? '拉取中...' : '查看对象存储响应快照' }}
            </button>
          </div>
          <div v-if="log.trace_ref" class="font-mono og-muted break-all">文档链路: {{ log.trace_ref }}</div>
          <div v-if="log.payload_uri" class="font-mono og-muted break-all">对象载荷: {{ log.payload_uri }}</div>
          <div v-if="captureError" style="color: var(--og-danger-text)">拉取失败：{{ captureError }}</div>
          <div v-if="captureLoaded && capturedResponse" class="pt-1 space-y-1.5">
            <div v-if="capturedResponse.reasoning_text" class="og-code border rounded-lg p-2.5 font-mono whitespace-pre-wrap break-all">
              <div class="og-muted text-[10px] mb-1">深度思考 (Reasoning)</div>
              {{ capturedResponse.reasoning_text }}
            </div>
            <div v-if="capturedResponse.response_text" class="og-code border rounded-lg p-2.5 font-mono whitespace-pre-wrap break-all">
              <div class="og-muted text-[10px] mb-1">脱敏完整回复 (Response)</div>
              {{ capturedResponse.response_text }}
            </div>
          </div>
          <div v-else-if="captureLoaded && !capturedResponse" class="og-muted">
            该对象快照仅包含请求重放负载（未开启完整响应留存）。
          </div>
        </div>

        <div class="space-y-1.5">
          <div class="flex items-center justify-between">
            <span class="font-semibold">请求内容摘要 (Prompt Preview)</span>
            <button
              v-if="log.prompt_preview"
              type="button"
              @click="copyLocal('preview', log.prompt_preview, '请求摘要')"
              class="og-btn-ghost px-2 py-0.5 rounded border cursor-pointer"
              :style="copiedKey === 'preview' ? 'color: var(--og-success-text)' : ''"
            >
              {{ copiedKey === 'preview' ? '✓ 已复制' : '复制' }}
            </button>
          </div>
          <div class="og-code border rounded-xl p-3 font-mono whitespace-pre-wrap break-all leading-relaxed">
            {{ log.prompt_preview || '（无文本摘要）' }}
          </div>
        </div>

        <div class="space-y-2">
          <div class="flex items-center justify-between gap-2">
            <span class="font-semibold">策略插件执行链路 ({{ log.plugin_trace.length }})</span>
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
            v-for="(item, idx) in visiblePluginTrace"
            :key="idx"
            :class="
              item.status === 'error'
                ? 'og-badge-danger'
                : item.status === 'warn'
                  ? 'og-badge-warn'
                  : item.status === 'skipped'
                    ? 'og-surface og-muted border'
                    : 'og-badge-success'
            "
            class="p-3 rounded-xl space-y-1"
          >
            <div class="flex items-center justify-between font-semibold">
              <span>
                <span class="font-mono mr-1">[P{{ item.priority }}]</span>{{ pluginTitle(item.plugin) }}
                <span v-if="item.status === 'skipped'" class="ml-1.5 text-[10px] font-normal og-muted">(已跳过)</span>
              </span>
              <span class="font-mono">{{ item.phase }} · {{ item.duration_ms }}ms</span>
            </div>
            <div class="leading-relaxed">{{ item.detail }}</div>
          </div>
        </div>
      </div>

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
            @click="copyLocal('json', JSON.stringify(log, null, 2), '完整审计日志 JSON')"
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
