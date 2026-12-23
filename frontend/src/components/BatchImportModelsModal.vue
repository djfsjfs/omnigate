<script setup lang="ts">
import { computed, ref } from 'vue'
import { api, type ProviderItem } from '../api/client'

const props = defineProps<{
  provider: ProviderItem
  existingModelNames: string[]
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'imported', created: string[], skipped: string[]): void
}>()

const probing = ref(false)
const importing = ref(false)
const probeNote = ref('')
const discoveredList = ref<string[]>([...(props.provider.suggested_models || [])])
const customInput = ref('')
const selectedNames = ref<string[]>([])
const boundKeyId = ref<number | null>(props.provider.api_keys[0]?.id ?? null)
const fallbackEnabled = ref(true)
const defaultPriceIn = ref(2.0)
const defaultPriceOut = ref(8.0)
const defaultContext = ref(128000)

const existingSet = computed(() => new Set(props.existingModelNames))

const candidateModels = computed(() => {
  const all = new Set<string>(discoveredList.value)
  for (const raw of customInput.value.split(/[\n,，]+/)) {
    const clean = raw.trim()
    if (clean) all.add(clean)
  }
  return Array.from(all)
})

async function probeUpstream() {
  probing.value = true
  probeNote.value = ''
  try {
    const res = await api.testProvider(props.provider.id, boundKeyId.value ?? undefined)
    if (res.models?.length) {
      discoveredList.value = Array.from(new Set([...res.models, ...discoveredList.value]))
      selectedNames.value = res.models.filter((m) => !existingSet.value.has(m)).slice(0, 10)
      probeNote.value = `成功从上游拉取 ${res.models.length} 个模型（延迟 ${res.latency_ms}ms）`
    } else {
      probeNote.value = res.detail || '上游未返回模型列表，可在下方手动粘贴模型名批量导入'
    }
  } catch (e: unknown) {
    probeNote.value = `拉取失败：${e instanceof Error ? e.message : String(e)}`
  } finally {
    probing.value = false
  }
}

function toggleSelect(name: string) {
  const idx = selectedNames.value.indexOf(name)
  if (idx >= 0) selectedNames.value.splice(idx, 1)
  else selectedNames.value.push(name)
}

function selectAllNew() {
  selectedNames.value = candidateModels.value.filter((m) => !existingSet.value.has(m))
}

async function submitBatch() {
  const toImport = selectedNames.value.filter((m) => !existingSet.value.has(m))
  if (!toImport.length) return
  importing.value = true
  try {
    const res = await api.batchImportModels({
      provider_id: props.provider.id,
      bound_key_id: boundKeyId.value,
      fallback_to_backup_keys: fallbackEnabled.value,
      models: toImport.map((name) => ({
        model_name: name,
        upstream_model: name,
        context_length: defaultContext.value,
        max_output_tokens: 8192,
        price_in_per_1m: defaultPriceIn.value,
        price_out_per_1m: defaultPriceOut.value,
        price_cache_hit_per_1m: Number((defaultPriceIn.value * 0.25).toFixed(2)),
      })),
    })
    emit('imported', res.created, res.skipped)
  } finally {
    importing.value = false
  }
}
</script>

<template>
  <div
    @click.self="$emit('close')"
    class="fixed inset-0 z-50 flex justify-end bg-slate-950/45 backdrop-blur-[3px] text-xs"
  >
    <div class="og-drawer-panel og-card w-full max-w-xl h-full border-l shadow-2xl flex flex-col">
      <div class="p-5 border-b og-border flex items-start justify-between gap-3 shrink-0">
        <div>
          <h3 class="font-semibold text-sm">批量发现并导入模型 · {{ provider.name }}</h3>
          <div class="og-muted mt-0.5">一键拉取上游模型目录或粘贴清单，统一绑定主 Key 与默认单价后批量上线。</div>
        </div>
        <button @click="$emit('close')" class="og-icon-btn">✕</button>
      </div>

      <div class="p-5 overflow-y-auto flex-1 space-y-4">
        <div class="og-surface border rounded-xl p-3.5 space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="font-semibold">1. 统一绑定与默认计费</span>
            <button
              @click="probeUpstream"
              :disabled="probing"
              class="og-badge-accent px-3 py-1.5 rounded-lg font-medium cursor-pointer disabled:opacity-50"
            >
              {{ probing ? '拉取上游模型中...' : '从上游 /v1/models 拉取列表' }}
            </button>
          </div>
          <div v-if="probeNote" class="og-muted">{{ probeNote }}</div>
          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="block og-muted mb-1">绑定主 API Key</label>
              <select v-model="boundKeyId" class="og-input w-full border rounded-lg px-2.5 py-1.5 cursor-pointer">
                <option :value="null">免 Key / 默认首选</option>
                <option v-for="k in provider.api_keys" :key="k.id" :value="k.id">
                  {{ k.label }} (#{{ k.priority }})
                </option>
              </select>
            </div>
            <div>
              <label class="block og-muted mb-1">默认上下文长度</label>
              <input v-model.number="defaultContext" type="number" step="1024" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
            </div>
            <div>
              <label class="block og-muted mb-1">默认输入单价 (¥/1M)</label>
              <input v-model.number="defaultPriceIn" type="number" step="0.1" min="0" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
            </div>
            <div>
              <label class="block og-muted mb-1">默认输出单价 (¥/1M)</label>
              <input v-model.number="defaultPriceOut" type="number" step="0.1" min="0" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
            </div>
          </div>
          <label class="inline-flex items-center gap-2 cursor-pointer">
            <input v-model="fallbackEnabled" type="checkbox" />
            <span>主 Key 触发 429/5xx 时自动切备 Key 兜底</span>
          </label>
        </div>

        <div class="space-y-2">
          <div class="flex items-center justify-between gap-2">
            <span class="font-semibold">2. 勾选待导入模型（已选 {{ selectedNames.length }}）</span>
            <div class="flex items-center gap-2">
              <button @click="selectAllNew" class="og-action-link" style="color: var(--og-accent-text)">全选未导入</button>
              <button @click="selectedNames = []" class="og-action-link og-muted">清空</button>
            </div>
          </div>
          <div class="max-h-56 overflow-y-auto space-y-1.5 pr-1">
            <label
              v-for="name in candidateModels"
              :key="name"
              :class="existingSet.has(name) ? 'opacity-55' : 'cursor-pointer og-row-hover'"
              class="og-card border rounded-lg px-3 py-2 flex items-center justify-between gap-2"
            >
              <div class="flex items-center gap-2 min-w-0">
                <input
                  type="checkbox"
                  :disabled="existingSet.has(name)"
                  :checked="selectedNames.includes(name)"
                  @change="toggleSelect(name)"
                />
                <span class="font-mono font-medium truncate">{{ name }}</span>
              </div>
              <span v-if="existingSet.has(name)" class="og-surface border px-1.5 py-0.5 rounded text-[10px] og-muted">已存在</span>
            </label>
            <div v-if="!candidateModels.length" class="og-muted py-6 text-center og-surface border rounded-xl">
              点击上方「从上游拉取列表」或在下方粘贴模型名
            </div>
          </div>
        </div>

        <div class="space-y-1.5">
          <label class="block og-muted font-medium">手动补充模型名（逗号或换行分隔，支持同时勾选导入）</label>
          <textarea
            v-model="customInput"
            rows="2"
            placeholder="qwen-plus, qwen-coder-plus, deepseek-r1"
            class="og-input w-full border rounded-xl p-2.5 font-mono"
          />
        </div>
      </div>

      <div class="p-4 border-t og-border flex items-center justify-between gap-2 shrink-0">
        <span class="og-muted font-mono">将新增 {{ selectedNames.filter((x) => !existingSet.has(x)).length }} 个模型</span>
        <div class="flex items-center gap-2">
          <button @click="$emit('close')" class="og-btn-ghost px-4 py-2 rounded-lg border cursor-pointer">取消</button>
          <button
            @click="submitBatch"
            :disabled="importing || !selectedNames.filter((x) => !existingSet.has(x)).length"
            class="og-btn-primary px-4 py-2 rounded-lg font-medium cursor-pointer disabled:opacity-50"
          >
            {{ importing ? '导入中...' : '一键批量导入' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
