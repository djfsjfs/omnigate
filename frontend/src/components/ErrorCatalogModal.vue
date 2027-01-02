<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { api, type ErrorCatalogEntry } from '../api/client'

const props = defineProps<{
  gatewayOrigin?: string
  canReadLogs?: boolean
  canReadPlugins?: boolean
  knownPlugins?: string[]
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'copy', text: string, label: string): void
  (e: 'open-plugin', pluginName: string): void
  (e: 'open-logs', payload: { statusCode: number; plugin?: string }): void
}>()

function statusBadgeClass(status: number): string {
  if (status >= 500) return 'og-badge-danger'
  if (status === 429) return 'og-badge-warn'
  if (status === 401 || status === 402 || status === 403) return 'og-badge-accent'
  return 'og-surface border'
}

function isKnownPlugin(pluginName: string): boolean {
  return Boolean(props.canReadPlugins && pluginName && props.knownPlugins?.includes(pluginName))
}

const loading = ref(true)
const items = ref<ErrorCatalogEntry[]>([])
const schemaSample = ref<Record<string, unknown>>({})
const search = ref('')
const filterMode = ref<'all' | 'retryable' | 'custom'>('all')

const filterCounts = computed(() => ({
  all: items.value.length,
  retryable: items.value.filter((it) => it.retryable).length,
  custom: items.value.filter((it) => it.customized).length,
}))

const filteredItems = computed(() => {
  const q = search.value.trim().toLowerCase()
  return items.value.filter((it) => {
    if (filterMode.value === 'retryable' && !it.retryable) return false
    if (filterMode.value === 'custom' && !it.customized) return false
    if (!q) return true
    return (
      it.code.toLowerCase().includes(q) ||
      it.plugin.toLowerCase().includes(q) ||
      it.message.toLowerCase().includes(q) ||
      String(it.http_status).includes(q)
    )
  })
})

const retrySnippet = computed(() => {
  const origin = (props.gatewayOrigin || (typeof window !== 'undefined' ? window.location.origin : 'http://127.0.0.1:8080')).replace(/\/+$/, '')
  return `import time
from openai import OpenAI, APIStatusError

client = OpenAI(base_url="${origin}/v1", api_key="sk-omni-your-key")

for attempt in range(3):
    try:
        resp = client.chat.completions.create(model="chat-smart", messages=[{"role": "user", "content": "Hello"}])
        print(resp.choices[0].message.content)
        break
    except APIStatusError as exc:
        err = (exc.body or {}).get("error", {}) if isinstance(exc.body, dict) else {}
        if not err.get("retryable"):
            raise  # 401/402/403/400 等非可重试错误立即终止
        wait = int(err.get("retry_after") or (2 ** attempt))
        time.sleep(min(wait, 30))`
})

const loadError = ref('')
const copiedKey = ref('')
let copiedTimer: ReturnType<typeof setTimeout> | null = null
let mounted = true

function copyWithFeedback(key: string, text: string, label: string) {
  emit('copy', text, label)
  copiedKey.value = key
  if (copiedTimer) clearTimeout(copiedTimer)
  copiedTimer = setTimeout(() => {
    if (copiedKey.value === key) copiedKey.value = ''
    copiedTimer = null
  }, 1500)
}

onUnmounted(() => {
  mounted = false
  if (copiedTimer) {
    clearTimeout(copiedTimer)
    copiedTimer = null
  }
})

onMounted(async () => {
  try {
    const res = await api.getErrorCatalog()
    if (!mounted) return
    items.value = res.items
    schemaSample.value = res.schema_sample
  } catch (e: unknown) {
    if (!mounted) return
    loadError.value = `加载错误码手册失败：${e instanceof Error ? e.message : String(e)}`
  } finally {
    if (mounted) loading.value = false
  }
})
</script>

<template>
  <div
    @click.self="$emit('close')"
    role="dialog"
    aria-modal="true"
    aria-labelledby="og-errcat-title"
    class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/45 backdrop-blur-[3px] p-4 text-xs overflow-y-auto"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-4xl w-full max-h-[86vh] flex flex-col overflow-hidden my-auto">
      <div class="px-5 py-4 border-b og-border flex items-center justify-between gap-3 shrink-0">
        <div>
          <h3 id="og-errcat-title" class="font-semibold text-sm">智能体错误码手册与重试协议</h3>
          <div class="og-muted mt-0.5">实时汇总网关标准异常与策略中心自定义错误码，供 Agent 开发者精确实现退避重试。</div>
        </div>
        <button type="button" aria-label="关闭错误码手册" @click="$emit('close')" class="og-icon-btn">✕</button>
      </div>

      <div class="p-5 overflow-y-auto flex-1 space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="og-search-box w-full sm:w-72">
            <svg class="og-search-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" /></svg>
            <input
              v-model="search"
              placeholder="搜索错误码 / HTTP 状态 / 插件名..."
              class="og-input w-full border rounded-lg py-1.5"
            />
            <button v-if="search" type="button" aria-label="清空搜索" @click="search = ''" class="og-search-clear">✕</button>
          </div>
          <div class="flex items-center gap-1.5 flex-wrap">
            <button
              v-for="tab in [
                { id: 'all' as const, label: `全部 (${filterCounts.all})` },
                { id: 'retryable' as const, label: `可重试 (${filterCounts.retryable})` },
                { id: 'custom' as const, label: `自定义 (${filterCounts.custom})` },
              ]"
              :key="tab.id"
              type="button"
              @click="filterMode = tab.id"
              :class="filterMode === tab.id ? 'og-seg-active' : 'og-btn-ghost'"
              class="px-2.5 py-1 rounded-lg border cursor-pointer"
            >
              {{ tab.label }}
            </button>
          </div>
        </div>

        <div class="og-card border rounded-xl overflow-hidden">
          <div class="overflow-x-auto max-h-72 overflow-y-auto">
          <table class="w-full text-left min-w-[600px] og-table-sticky">
            <thead class="og-surface og-muted border-b og-border">
              <tr>
                <th class="px-3 py-2 font-medium">HTTP</th>
                <th class="px-3 py-2 font-medium">错误码 (error.code)</th>
                <th class="px-3 py-2 font-medium">来源插件</th>
                <th class="px-3 py-2 font-medium">可重试</th>
                <th class="px-3 py-2 font-medium">说明与处理建议</th>
                <th v-if="canReadLogs" class="px-3 py-2 font-medium text-right">快捷诊断</th>
              </tr>
            </thead>
            <tbody class="divide-y og-border">
              <tr v-if="loading">
                <td :colspan="canReadLogs ? 6 : 5" class="px-4 py-6 text-center og-muted">加载中...</td>
              </tr>
              <tr v-else-if="loadError">
                <td :colspan="canReadLogs ? 6 : 5" class="px-4 py-6 text-center" style="color: var(--og-danger-text)">{{ loadError }}</td>
              </tr>
              <tr v-else-if="!filteredItems.length">
                <td :colspan="canReadLogs ? 6 : 5" class="px-4 py-6 text-center og-muted">无匹配的错误码条目</td>
              </tr>
              <tr v-for="it in filteredItems" :key="`${it.plugin}-${it.code}-${it.customized}`" class="og-row-hover">
                <td class="px-3 py-2.5">
                  <span :class="statusBadgeClass(it.http_status)" class="px-1.5 py-0.5 rounded font-mono font-semibold og-tabular">
                    {{ it.http_status }}
                  </span>
                </td>
                <td class="px-3 py-2.5 font-mono">
                  <div class="inline-flex items-center gap-1.5">
                    <button
                      type="button"
                      @click="copyWithFeedback(`code:${it.plugin}:${it.code}`, it.code, `错误码 ${it.code}`)"
                      :title="'点击复制 ' + it.code"
                      class="hover:underline cursor-pointer text-left"
                      :style="copiedKey === `code:${it.plugin}:${it.code}` ? 'color: var(--og-success-text)' : 'color: var(--og-accent-text)'"
                    >
                      {{ copiedKey === `code:${it.plugin}:${it.code}` ? '✓ 已复制' : it.code }}
                    </button>
                    <span v-if="it.customized" class="og-badge-warn px-1.5 py-0.5 rounded text-[10px]">自定义</span>
                  </div>
                </td>
                <td class="px-3 py-2.5 font-mono">
                  <button
                    v-if="isKnownPlugin(it.plugin)"
                    type="button"
                    @click="$emit('open-plugin', it.plugin)"
                    class="og-action-link font-mono text-left"
                    style="color: var(--og-accent-text)"
                    :title="`打开插件 ${it.plugin} 策略配置`"
                  >
                    <span>{{ it.plugin }}</span>
                    <span class="text-[10px] opacity-80">配置策略 ↗</span>
                  </button>
                  <span v-else class="og-muted">{{ it.plugin }}</span>
                </td>
                <td class="px-3 py-2.5">
                  <span :class="it.retryable ? 'og-badge-success' : 'og-surface og-muted border'" class="px-1.5 py-0.5 rounded">
                    {{ it.retryable ? '可重试' : '勿重试' }}
                  </span>
                </td>
                <td class="px-3 py-2.5">
                  <div class="font-medium">{{ it.message }}</div>
                  <div class="og-muted text-[11px] mt-0.5">{{ it.suggestion }}</div>
                </td>
                <td v-if="canReadLogs" class="px-3 py-2.5 text-right whitespace-nowrap">
                  <button
                    type="button"
                    @click="$emit('open-logs', { statusCode: it.http_status, plugin: it.plugin })"
                    class="og-action-link text-[11px]"
                    style="color: var(--og-accent-text)"
                  >
                    查此类日志
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
          </div>
        </div>

        <div class="grid grid-cols-1 lg:grid-cols-2 gap-3">
          <div class="og-code-frame flex flex-col">
            <div class="og-code-frame-bar">
              <span class="font-semibold">统一异常 JSON 响应结构</span>
              <button
                v-if="!loading && !loadError && Object.keys(schemaSample).length"
                type="button"
                @click="copyWithFeedback('schema', JSON.stringify(schemaSample, null, 2), '异常 JSON 示例')"
                class="og-action-link"
                :style="copiedKey === 'schema' ? 'color: var(--og-success-text)' : 'color: var(--og-accent-text)'"
              >
                {{ copiedKey === 'schema' ? '✓ 已复制' : '复制' }}
              </button>
            </div>
            <div v-if="loading" class="p-3"><div class="og-skeleton h-28 rounded-lg" /></div>
            <div v-else-if="loadError" class="p-3"><div class="og-badge-danger px-3 py-2 rounded-lg">{{ loadError }}</div></div>
            <pre v-else-if="Object.keys(schemaSample).length" class="p-3 font-mono text-[11px] overflow-x-auto max-h-52 overflow-y-auto leading-relaxed" style="color: var(--og-code-text)">{{ JSON.stringify(schemaSample, null, 2) }}</pre>
            <div v-else class="og-muted py-6 text-center">暂无异常结构示例</div>
          </div>
          <div class="og-code-frame flex flex-col">
            <div class="og-code-frame-bar">
              <span class="font-semibold">Python Agent 自动退避重试模板</span>
              <button
                type="button"
                @click="copyWithFeedback('retry', retrySnippet, 'Python 重试代码')"
                class="og-action-link"
                :style="copiedKey === 'retry' ? 'color: var(--og-success-text)' : 'color: var(--og-accent-text)'"
              >
                {{ copiedKey === 'retry' ? '✓ 已复制' : '复制代码' }}
              </button>
            </div>
            <pre class="p-3 font-mono text-[11px] overflow-x-auto max-h-52 overflow-y-auto leading-relaxed" style="color: var(--og-code-text)">{{ retrySnippet }}</pre>
          </div>
        </div>
      </div>

      <div class="px-5 py-3 border-t og-border flex justify-end shrink-0">
        <button @click="$emit('close')" class="og-btn-primary px-4 py-1.5 rounded-lg font-medium cursor-pointer">
          关闭
        </button>
      </div>
    </div>
  </div>
</template>
