<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api, type ErrorCatalogEntry } from '../api/client'

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'copy', text: string, label: string): void
}>()

const loading = ref(true)
const items = ref<ErrorCatalogEntry[]>([])
const schemaSample = ref<Record<string, unknown>>({})
const search = ref('')
const filterMode = ref<'all' | 'retryable' | 'custom'>('all')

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

const retrySnippet = `import time
from openai import OpenAI, APIStatusError

client = OpenAI(base_url="http://127.0.0.1:8080/v1", api_key="sk-omni-your-key")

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

onMounted(async () => {
  try {
    const res = await api.getErrorCatalog()
    items.value = res.items
    schemaSample.value = res.schema_sample
  } finally {
    loading.value = false
  }
})
</script>

<template>
  <div
    @click.self="$emit('close')"
    class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/45 backdrop-blur-[3px] p-4 text-xs overflow-y-auto"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-4xl w-full max-h-[86vh] flex flex-col overflow-hidden my-auto">
      <div class="px-5 py-4 border-b og-border flex items-center justify-between gap-3 shrink-0">
        <div>
          <h3 class="font-semibold text-sm">智能体错误码手册与重试协议</h3>
          <div class="og-muted mt-0.5">实时汇总网关标准异常与策略中心自定义错误码，供 Agent 开发者精确实现退避重试。</div>
        </div>
        <button @click="$emit('close')" class="og-icon-btn">✕</button>
      </div>

      <div class="p-5 overflow-y-auto flex-1 space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <input
            v-model="search"
            placeholder="搜索错误码 / HTTP 状态 / 插件名..."
            class="og-input border rounded-lg px-3 py-1.5 w-64"
          />
          <div class="flex items-center gap-1.5">
            <button
              v-for="tab in [
                { id: 'all' as const, label: '全部错误码' },
                { id: 'retryable' as const, label: '仅看可重试' },
                { id: 'custom' as const, label: '自定义覆盖' },
              ]"
              :key="tab.id"
              @click="filterMode = tab.id"
              :class="filterMode === tab.id ? 'bg-indigo-600 text-white border-indigo-600' : 'og-btn-ghost'"
              class="px-2.5 py-1 rounded-lg border cursor-pointer"
            >
              {{ tab.label }}
            </button>
          </div>
        </div>

        <div class="og-card border rounded-xl overflow-hidden">
          <table class="w-full text-left">
            <thead class="og-surface og-muted border-b og-border">
              <tr>
                <th class="px-3 py-2 font-medium">HTTP</th>
                <th class="px-3 py-2 font-medium">错误码 (error.code)</th>
                <th class="px-3 py-2 font-medium">来源插件</th>
                <th class="px-3 py-2 font-medium">可重试</th>
                <th class="px-3 py-2 font-medium">说明与处理建议</th>
              </tr>
            </thead>
            <tbody class="divide-y og-border">
              <tr v-if="loading">
                <td colspan="5" class="px-4 py-6 text-center og-muted">加载中...</td>
              </tr>
              <tr v-else-if="!filteredItems.length">
                <td colspan="5" class="px-4 py-6 text-center og-muted">无匹配的错误码条目</td>
              </tr>
              <tr v-for="it in filteredItems" :key="`${it.plugin}-${it.code}-${it.customized}`" class="og-row-hover">
                <td class="px-3 py-2.5 font-mono font-semibold">{{ it.http_status }}</td>
                <td class="px-3 py-2.5 font-mono">
                  <span style="color: var(--og-accent-text)">{{ it.code }}</span>
                  <span v-if="it.customized" class="og-badge-warn ml-1.5 px-1.5 py-0.5 rounded text-[10px]">自定义</span>
                </td>
                <td class="px-3 py-2.5 font-mono og-muted">{{ it.plugin }}</td>
                <td class="px-3 py-2.5">
                  <span :class="it.retryable ? 'og-badge-success' : 'og-surface og-muted border'" class="px-1.5 py-0.5 rounded">
                    {{ it.retryable ? '可重试' : '勿重试' }}
                  </span>
                </td>
                <td class="px-3 py-2.5">
                  <div class="font-medium">{{ it.message }}</div>
                  <div class="og-muted text-[11px] mt-0.5">{{ it.suggestion }}</div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <div class="grid grid-cols-1 lg:grid-cols-2 gap-3">
          <div class="og-surface border rounded-xl p-3 space-y-2">
            <div class="flex items-center justify-between">
              <span class="font-semibold">统一异常 JSON 响应结构</span>
              <button
                @click="emit('copy', JSON.stringify(schemaSample, null, 2), '异常 JSON 示例')"
                class="og-action-link"
                style="color: var(--og-accent-text)"
              >
                复制
              </button>
            </div>
            <pre class="og-code border rounded-lg p-2.5 font-mono text-[11px] overflow-x-auto leading-relaxed">{{ JSON.stringify(schemaSample, null, 2) }}</pre>
          </div>
          <div class="og-surface border rounded-xl p-3 space-y-2">
            <div class="flex items-center justify-between">
              <span class="font-semibold">Python Agent 自动退避重试模板</span>
              <button
                @click="emit('copy', retrySnippet, 'Python 重试代码')"
                class="og-action-link"
                style="color: var(--og-accent-text)"
              >
                复制代码
              </button>
            </div>
            <pre class="og-code border rounded-lg p-2.5 font-mono text-[11px] overflow-x-auto leading-relaxed">{{ retrySnippet }}</pre>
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
