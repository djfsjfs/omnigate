<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api, type ProviderItem } from '../api/client'

const props = defineProps<{
  provider: ProviderItem
  existingModelNames: string[]
  initialDiscoveredModels?: string[]
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'imported', created: string[], skipped: string[]): void
}>()

const initialDiscovered = Array.from(
  new Set(
    [
      ...(props.initialDiscoveredModels || []).map((m) => m.trim()).filter(Boolean),
      ...(props.provider.suggested_models || []),
    ]
  )
)

const probing = ref(false)
const importing = ref(false)
const probeNote = ref(
  props.initialDiscoveredModels?.length
    ? `已自动带入上游已发现的 ${props.initialDiscoveredModels.length} 个模型，可直接勾选导入或重新拉取刷新。`
    : ''
)
const importError = ref('')
const discoveredList = ref<string[]>(initialDiscovered)
const customInput = ref('')
const searchQuery = ref('')
const hideExisting = ref(false)
const selectedNames = ref<string[]>([])
let prevCustomAutoSet = new Set<string>()
const boundKeyId = ref<number | null>(
  props.provider.api_keys.find((k) => k.enabled && k.ready)?.id ??
    props.provider.api_keys.find((k) => k.enabled)?.id ??
    null
)
const fallbackEnabled = ref(true)
const defaultAlwaysFree = ref(false)
const defaultPriceIn = ref(2.0)
const defaultPriceOut = ref(8.0)
const defaultContext = ref(128000)
const modelNamePrefix = ref('')

const existingSet = computed(() => new Set(props.existingModelNames))

function targetModelName(name: string): string {
  const prefix = modelNamePrefix.value.trim()
  return prefix ? `${prefix}${name}` : name
}

function isExistingModel(name: string): boolean {
  return existingSet.value.has(targetModelName(name))
}

const probeNoteClass = computed(() => {
  if (probeNote.value.includes('拉取失败')) return 'og-badge-danger'
  if (probeNote.value.includes('成功')) return 'og-badge-success'
  return 'og-callout-info'
})

const candidateModels = computed(() => {
  const all = new Set<string>(discoveredList.value)
  for (const raw of customInput.value.split(/[\n,，]+/)) {
    const clean = raw.trim()
    if (clean) all.add(clean)
  }
  return Array.from(all)
})

const filteredCandidateModels = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  return candidateModels.value.filter((name) => {
    if (hideExisting.value && isExistingModel(name)) return false
    if (q) {
      const target = targetModelName(name).toLowerCase()
      if (!name.toLowerCase().includes(q) && !target.includes(q)) return false
    }
    return true
  })
})

const validSelectedNames = computed(() => {
  const candSet = new Set(candidateModels.value)
  return selectedNames.value.filter((m) => candSet.has(m) && !isExistingModel(m))
})

const importStats = computed(() => {
  let existing = 0
  for (const name of candidateModels.value) {
    if (isExistingModel(name)) existing++
  }
  return {
    available: candidateModels.value.length - existing,
    existing,
    selected: validSelectedNames.value.length,
  }
})

function candidateRowClass(name: string): string {
  if (isExistingModel(name)) return 'opacity-55'
  if (selectedNames.value.includes(name)) {
    return 'cursor-pointer border-[var(--og-accent)] bg-[var(--og-accent-soft)]/60'
  }
  return 'cursor-pointer og-row-hover'
}

watch(customInput, (rawVal) => {
  const nextCustom = new Set(
    rawVal
      .split(/[\n,，]+/)
      .map((s) => s.trim())
      .filter((s) => Boolean(s) && !isExistingModel(s))
  )
  const toAdd: string[] = []
  for (const name of nextCustom) {
    if (!prevCustomAutoSet.has(name) && !selectedNames.value.includes(name)) {
      toAdd.push(name)
    }
  }
  if (toAdd.length) {
    selectedNames.value = [...selectedNames.value, ...toAdd]
  }
  prevCustomAutoSet = nextCustom
})

watch(
  () => props.initialDiscoveredModels,
  (list) => {
    if (!list?.length) return
    const cleaned = list.map((m) => m.trim()).filter(Boolean)
    if (cleaned.length) {
      discoveredList.value = Array.from(new Set([...cleaned, ...discoveredList.value]))
    }
  }
)

watch(candidateModels, (list) => {
  const candSet = new Set(list)
  const pruned = selectedNames.value.filter((m) => candSet.has(m))
  if (pruned.length !== selectedNames.value.length) {
    selectedNames.value = pruned
  }
})

async function probeUpstream() {
  if (probing.value || importing.value) return
  probing.value = true
  probeNote.value = ''
  try {
    const res = await api.testProvider(props.provider.id, boundKeyId.value ?? undefined)
    if (!res.ok) {
      probeNote.value = `拉取失败：${res.detail || '上游连接失败'}（未自动勾选，可检查 Key 后重试或手动粘贴导入）`
    } else if (res.models?.length) {
      discoveredList.value = Array.from(new Set([...res.models, ...discoveredList.value]))
      const allNew = res.models.filter((m) => !isExistingModel(m))
      const newlyDiscovered = allNew.slice(0, 10)
      selectedNames.value = Array.from(new Set([...selectedNames.value, ...newlyDiscovered]))
      const capHint = allNew.length > 10 ? `，已自动勾选前 10 个未导入模型` : ''
      probeNote.value = `成功从上游拉取 ${res.models.length} 个模型（延迟 ${res.latency_ms}ms${capHint}）`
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
  const visibleNew = filteredCandidateModels.value.filter((m) => !isExistingModel(m))
  selectedNames.value = Array.from(new Set([...selectedNames.value, ...visibleNew]))
}

async function submitBatch() {
  if (importing.value) return
  const toImport = validSelectedNames.value
  if (!toImport.length) return
  if (toImport.length > 500) {
    importError.value = '单次批量导入最多支持 500 个模型，请分批勾选导入'
    return
  }
  importing.value = true
  importError.value = ''
  try {
    const rawIn = Number(defaultPriceIn.value)
    const rawOut = Number(defaultPriceOut.value)
    const rawCtx = Number(defaultContext.value)
    const safePriceIn = Number.isFinite(rawIn) ? Math.max(0, rawIn) : 0
    const safePriceOut = Number.isFinite(rawOut) ? Math.max(0, rawOut) : 0
    const safeContext = Number.isFinite(rawCtx) ? Math.max(1024, Math.min(10_000_000, Math.trunc(rawCtx))) : 128000
    const res = await api.batchImportModels({
      provider_id: props.provider.id,
      bound_key_id: boundKeyId.value,
      fallback_to_backup_keys: fallbackEnabled.value,
      models: toImport.map((name) => ({
        model_name: targetModelName(name),
        upstream_model: name,
        context_length: safeContext,
        max_input_tokens: safeContext,
        max_output_tokens: Math.min(8192, safeContext),
        is_always_free: defaultAlwaysFree.value,
        price_in_per_1m: defaultAlwaysFree.value ? 0 : safePriceIn,
        price_out_per_1m: defaultAlwaysFree.value ? 0 : safePriceOut,
        price_cache_hit_per_1m: defaultAlwaysFree.value ? 0 : Number((safePriceIn * 0.25).toFixed(2)),
      })),
    })
    emit('imported', res.created, res.skipped)
  } catch (e: unknown) {
    importError.value = `导入失败：${e instanceof Error ? e.message : String(e)}`
  } finally {
    importing.value = false
  }
}

defineExpose({
  requestClose: () => {
    if (!importing.value) emit('close')
  },
})
</script>

<template>
  <div
    @click.self="!importing && $emit('close')"
    role="dialog"
    aria-modal="true"
    aria-labelledby="og-batch-import-title"
    class="fixed inset-0 z-50 flex justify-end og-backdrop text-xs"
  >
    <div class="og-drawer-panel og-card w-full max-w-xl h-full border-l flex flex-col">
      <div class="p-5 border-b og-border flex items-start justify-between gap-3 shrink-0">
        <div>
          <h3 id="og-batch-import-title" class="font-semibold text-sm">批量发现并导入模型 · {{ provider.name }}</h3>
          <div class="og-muted mt-0.5">一键拉取上游模型目录或粘贴清单，统一绑定主 Key 与默认单价后批量上线。</div>
        </div>
        <button type="button" aria-label="关闭批量导入" :disabled="importing" @click="$emit('close')" class="og-icon-btn disabled:opacity-40">✕</button>
      </div>

      <div class="p-5 overflow-y-auto flex-1 space-y-4">
        <div class="og-surface border rounded-xl p-3.5 space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="font-semibold">1. 统一绑定与默认计费</span>
            <button
              type="button"
              @click="probeUpstream"
              :disabled="probing || importing"
              class="og-badge-accent px-3 py-1.5 rounded-lg font-medium cursor-pointer disabled:opacity-50"
            >
              {{ probing ? '拉取上游模型中...' : '从上游 /v1/models 拉取列表' }}
            </button>
          </div>
          <div v-if="probeNote" :class="probeNoteClass" class="rounded-lg px-3 py-2 text-[11px] leading-relaxed">
            {{ probeNote }}
          </div>
          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="block og-muted mb-1">绑定主 API Key</label>
              <select v-model="boundKeyId" class="og-input w-full border rounded-lg px-2.5 py-1.5 cursor-pointer">
                <option :value="null">免 Key / 默认首选</option>
                <option v-for="k in provider.api_keys" :key="k.id" :value="k.id" :disabled="!k.enabled">
                  {{ k.label }} (#{{ k.priority }}){{ !k.enabled ? ' [已停用]' : !k.ready ? ' [未填密钥]' : '' }}
                </option>
              </select>
            </div>
            <div>
              <label class="block og-muted mb-1">默认上下文长度</label>
              <input v-model.number="defaultContext" type="number" min="1024" step="1024" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
            </div>
            <div class="col-span-2">
              <div class="flex items-center justify-between gap-2 mb-1">
                <label class="og-muted">统一对外模型名前缀（选填）</label>
                <span v-if="modelNamePrefix.trim()" class="font-mono text-[10px]" style="color: var(--og-accent-text)">
                  示例：deepseek-chat → {{ modelNamePrefix.trim() }}deepseek-chat
                </span>
              </div>
              <input
                v-model="modelNamePrefix"
                autocomplete="off"
                placeholder="留空则与上游模型名一致（如 ds- / prod/ 用于避免跨厂商重名冲突）"
                class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono"
              />
            </div>
            <template v-if="!defaultAlwaysFree">
            <div>
              <label class="block og-muted mb-1">默认输入单价 (¥/1M)</label>
              <input v-model.number="defaultPriceIn" type="number" step="0.1" min="0" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
            </div>
            <div>
              <label class="block og-muted mb-1">默认输出单价 (¥/1M)</label>
              <input v-model.number="defaultPriceOut" type="number" step="0.1" min="0" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
            </div>
            </template>
          </div>
          <div class="flex flex-wrap items-center gap-4">
            <label class="inline-flex items-center gap-2 cursor-pointer">
              <input v-model="defaultAlwaysFree" type="checkbox" />
              <span style="color: var(--og-success-text)" class="font-medium">始终免费模型（免维护价格）</span>
            </label>
            <label class="inline-flex items-center gap-2 cursor-pointer">
              <input v-model="fallbackEnabled" type="checkbox" />
              <span>主 Key 触发 429/5xx 时自动切备 Key 兜底</span>
            </label>
          </div>
        </div>

        <div class="space-y-2">
          <div class="flex items-center justify-between gap-2 flex-wrap">
            <span class="font-semibold">2. 勾选待导入模型（共 {{ candidateModels.length }}）</span>
            <div class="flex items-center gap-2">
              <label class="inline-flex items-center gap-1 og-muted cursor-pointer text-[11px]">
                <input v-model="hideExisting" type="checkbox" />
                <span>隐藏已存在</span>
              </label>
              <button type="button" @click="selectAllNew" class="og-action-link" style="color: var(--og-accent-text)">
                {{ searchQuery.trim() ? '全选当前筛选' : '全选未导入' }}
              </button>
              <button type="button" @click="selectedNames = []" class="og-action-link og-muted">清空</button>
            </div>
          </div>
          <div class="flex flex-wrap items-center gap-1.5 text-[11px] og-tabular">
            <span class="og-badge-success px-2 py-0.5 rounded-md font-mono">可新增 {{ importStats.available }}</span>
            <span :class="importStats.existing > 0 ? 'og-badge-warn' : 'og-surface border og-muted'" class="px-2 py-0.5 rounded-md font-mono">
              已存在冲突 {{ importStats.existing }}
            </span>
            <span class="og-badge-accent px-2 py-0.5 rounded-md font-mono font-semibold">已勾选 {{ importStats.selected }}</span>
          </div>
          <div class="og-search-box">
            <svg class="og-search-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7" /><path d="m20 20-3.5-3.5" /></svg>
            <input
              v-model="searchQuery"
              placeholder="筛选模型名称（如 deepseek / qwen / gpt）..."
              class="og-input w-full border rounded-lg py-1.5 font-mono"
            />
            <button v-if="searchQuery" type="button" aria-label="清空模型搜索" @click="searchQuery = ''" class="og-search-clear">✕</button>
          </div>
          <div class="min-h-[220px] max-h-[42vh] overflow-y-auto space-y-1.5 pr-1">
            <label
              v-for="name in filteredCandidateModels"
              :key="name"
              :class="candidateRowClass(name)"
              class="og-card border rounded-lg px-3 py-2 flex items-center justify-between gap-2 transition"
            >
              <div class="flex items-center gap-2 min-w-0">
                <input
                  type="checkbox"
                  :disabled="isExistingModel(name)"
                  :checked="!isExistingModel(name) && selectedNames.includes(name)"
                  @change="toggleSelect(name)"
                />
                <span class="font-mono font-medium truncate" :title="name">{{ name }}</span>
                <template v-if="modelNamePrefix.trim()">
                  <span class="og-muted shrink-0">→</span>
                  <span
                    class="font-mono text-[11px] truncate"
                    style="color: var(--og-accent-text)"
                    :title="targetModelName(name)"
                  >
                    {{ targetModelName(name) }}
                  </span>
                </template>
              </div>
              <span v-if="isExistingModel(name)" class="og-surface border px-1.5 py-0.5 rounded text-[10px] og-muted shrink-0">已存在</span>
              <span v-else-if="selectedNames.includes(name)" class="og-badge-accent px-1.5 py-0.5 rounded text-[10px] font-medium shrink-0">待导入</span>
            </label>
            <div v-if="!filteredCandidateModels.length" class="og-muted py-6 text-center og-surface border rounded-xl">
              {{ candidateModels.length ? '当前筛选条件无匹配模型，请清除搜索词或取消勾选「隐藏已存在」' : '点击上方「从上游拉取列表」或在下方粘贴模型名' }}
            </div>
          </div>
        </div>

        <div class="space-y-1.5">
          <label class="block og-muted font-medium">手动补充模型名（逗号或换行分隔，输入后自动加入列表并勾选）</label>
          <textarea
            v-model="customInput"
            rows="2"
            placeholder="qwen-plus, qwen-coder-plus, deepseek-r1"
            class="og-input w-full border rounded-xl p-2.5 font-mono"
          />
          <div v-if="importError" class="og-badge-danger px-3 py-2 rounded-lg">{{ importError }}</div>
        </div>
      </div>

      <div class="p-4 border-t og-border flex items-center justify-between gap-2 shrink-0">
        <span class="og-muted font-mono">将新增 {{ validSelectedNames.length }} 个模型</span>
        <div class="flex items-center gap-2">
          <button :disabled="importing" @click="$emit('close')" class="og-btn-ghost px-4 py-2 rounded-lg border cursor-pointer disabled:opacity-40">取消</button>
          <button
            @click="submitBatch"
            :disabled="importing || !validSelectedNames.length"
            class="og-btn-primary px-4 py-2 rounded-lg font-medium cursor-pointer disabled:opacity-50"
          >
            {{ importing ? '导入中...' : '一键批量导入' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
