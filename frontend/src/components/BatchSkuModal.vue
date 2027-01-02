<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  api,
  type BillingRulePresetItem,
  type ModelExecutionConfig,
  type ProviderItem,
  type SkuFamilyTemplateItem,
} from '../api/client'

interface EditableSkuDraft {
  checked: boolean
  model_name: string
  upstream_model: string
  capability_label: string
  upstream_endpoint_override: string
  input_modalities: string[]
  output_modalities: string[]
  execution_config: ModelExecutionConfig
}

const props = defineProps<{
  visible: boolean
  providers: ProviderItem[]
  skuFamilies: SkuFamilyTemplateItem[]
  billingPresets?: BillingRulePresetItem[]
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'created', payload: { created_count: number; skipped: string[] }): void
  (e: 'toast', payload: { msg: string; type?: 'info' | 'warn' | 'error' }): void
}>()

const selectedProviderId = ref<number>(0)
const boundKeyId = ref<number | null>(null)
const fallbackToBackupKeys = ref(true)
const selectedFamilyId = ref<string>('')
const modelPrefix = ref('')
const upstreamModelOverride = ref('')
const selectedBillingPresetId = ref<string>('')
const skuDrafts = ref<EditableSkuDraft[]>([])
const submitting = ref(false)
const submitError = ref('')

const selectedProvider = computed(() => props.providers.find((p) => p.id === selectedProviderId.value) || null)
const selectedFamily = computed(() => props.skuFamilies.find((f) => f.id === selectedFamilyId.value) || null)

const videoFriendlyBillingPresets = computed(() => {
  const list = props.billingPresets || []
  const videoFirst = list.filter(
    (p) =>
      p.id.includes('video') ||
      p.category.includes('视频') ||
      p.billing_mode === 'tiered_matrix' ||
      p.billing_mode === 'custom_formula'
  )
  const others = list.filter((p) => !videoFirst.includes(p))
  return [...videoFirst, ...others]
})

const selectedBillingPreset = computed(
  () => (props.billingPresets || []).find((p) => p.id === selectedBillingPresetId.value) || null
)

const selectedSkuCount = computed(() => skuDrafts.value.filter((s) => s.checked).length)

const allChecked = computed(
  () => skuDrafts.value.length > 0 && skuDrafts.value.every((s) => s.checked)
)

const sharedLifecyclePreview = computed(() => {
  const first = skuDrafts.value[0]?.execution_config
  return {
    pollMethod: first?.poll?.method || 'GET',
    pollUrl: first?.poll?.url || '',
    cancelMethod: first?.cancel?.method || 'POST',
    cancelUrl: first?.cancel?.url || '',
  }
})

function pickDefaultKeyForProvider(prov: ProviderItem | null): number | null {
  if (!prov || !prov.api_keys?.length) return null
  const preferred = prov.api_keys.find((k) => k.enabled && k.ready) || prov.api_keys.find((k) => k.enabled)
  return preferred ? preferred.id : null
}

function hydrateFamilyDrafts(familyId: string) {
  const fam = props.skuFamilies.find((f) => f.id === familyId)
  if (!fam) {
    skuDrafts.value = []
    return
  }
  skuDrafts.value = fam.skus.map((s) => ({
    checked: true,
    model_name: s.model_name,
    upstream_model: s.upstream_model,
    capability_label: s.capability_label,
    upstream_endpoint_override: s.upstream_endpoint_override || s.execution_config?.submit?.url || '',
    input_modalities: [...(s.input_modalities || ['text'])],
    output_modalities: [...(s.output_modalities || ['video'])],
    execution_config: JSON.parse(JSON.stringify(s.execution_config || { execution_mode: 'async' })),
  }))
}

function initModalState() {
  submitError.value = ''
  if (!selectedProviderId.value || !props.providers.some((p) => p.id === selectedProviderId.value)) {
    const firstReady = props.providers.find((p) => p.enabled && p.ready) || props.providers[0]
    selectedProviderId.value = firstReady ? firstReady.id : 0
  }
  boundKeyId.value = pickDefaultKeyForProvider(selectedProvider.value)
  if (!selectedFamilyId.value || !props.skuFamilies.some((f) => f.id === selectedFamilyId.value)) {
    selectedFamilyId.value = props.skuFamilies[0]?.id || ''
  }
  hydrateFamilyDrafts(selectedFamilyId.value)
}

watch(
  () => props.visible,
  (isVisible) => {
    if (isVisible) initModalState()
  },
  { immediate: true }
)

watch(
  () => props.skuFamilies,
  () => {
    if (props.visible && !skuDrafts.value.length && props.skuFamilies.length) {
      initModalState()
    }
  }
)

function onChangeProvider(pid: number) {
  selectedProviderId.value = pid
  boundKeyId.value = pickDefaultKeyForProvider(selectedProvider.value)
}

function onChangeBoundKey(raw: string) {
  boundKeyId.value = raw ? Number(raw) : null
}

function selectFamily(familyId: string) {
  selectedFamilyId.value = familyId
  submitError.value = ''
  hydrateFamilyDrafts(familyId)
}

function toggleSelectAll() {
  const next = !allChecked.value
  for (const s of skuDrafts.value) {
    s.checked = next
  }
}

function previewFinalModelName(baseName: string): string {
  const clean = baseName.trim()
  const prefix = modelPrefix.value.trim()
  if (!clean) return ''
  return prefix ? `${prefix}${clean}` : clean
}

async function submitBatchSku() {
  if (submitting.value) return
  submitError.value = ''
  if (!selectedProviderId.value) {
    submitError.value = '请先选择归属供应商'
    return
  }
  const chosen = skuDrafts.value.filter((s) => s.checked)
  if (!chosen.length) {
    submitError.value = '请至少勾选 1 个能力 SKU'
    return
  }
  const invalidName = chosen.find((s) => !s.model_name.trim())
  if (invalidName) {
    submitError.value = '已勾选的 SKU 中存在空的模型名称，请补全后再创建'
    return
  }

  submitting.value = true
  try {
    const bp = selectedBillingPreset.value
    const payload = {
      provider_id: selectedProviderId.value,
      family_template_id: selectedFamilyId.value,
      bound_key_id: boundKeyId.value,
      fallback_to_backup_keys: fallbackToBackupKeys.value,
      model_prefix: modelPrefix.value.trim(),
      upstream_model_override: upstreamModelOverride.value.trim(),
      billing_mode: bp ? bp.billing_mode : 'token',
      billing_config: bp ? JSON.parse(JSON.stringify(bp.billing_config || {})) : {},
      skus: chosen.map((s) => {
        const execCfg: ModelExecutionConfig = JSON.parse(JSON.stringify(s.execution_config || { execution_mode: 'async' }))
        const editedSubmitUrl = s.upstream_endpoint_override.trim()
        if (editedSubmitUrl) {
          execCfg.submit = {
            ...(execCfg.submit || { method: 'POST', headers: {} }),
            url: editedSubmitUrl,
          }
        }
        return {
          model_name: s.model_name.trim(),
          upstream_model: upstreamModelOverride.value.trim() || s.upstream_model.trim() || s.model_name.trim(),
          upstream_endpoint_override: editedSubmitUrl,
          input_modalities: s.input_modalities,
          output_modalities: s.output_modalities,
          execution_config: execCfg,
        }
      }),
    }
    const res = await api.batchCreateSkuModels(payload)
    const skipPart = res.skipped.length ? `，跳过已存在 ${res.skipped.length} 个（${res.skipped.join(', ')}）` : ''
    emit('toast', {
      msg: `批量创建完成：新增 ${res.created_count} 个多模态异步 SKU${skipPart}`,
      type: res.created_count > 0 ? 'info' : 'warn',
    })
    emit('created', { created_count: res.created_count, skipped: res.skipped })
  } catch (e: unknown) {
    submitError.value = e instanceof Error ? e.message : String(e)
    emit('toast', { msg: `批量创建失败：${submitError.value}`, type: 'error' })
  } finally {
    submitting.value = false
  }
}

function handleBackdropClose() {
  if (!submitting.value) emit('close')
}

defineExpose({
  requestClose: handleBackdropClose,
})
</script>

<template>
  <div
    v-if="visible"
    @click.self="handleBackdropClose"
    role="dialog"
    aria-modal="true"
    aria-labelledby="og-batch-sku-title"
    class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/45 backdrop-blur-[3px] p-4 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-4xl w-full max-h-[90vh] flex flex-col overflow-hidden shadow-2xl">
      <!-- Header -->
      <div class="px-5 py-4 border-b og-border flex items-start justify-between gap-3 shrink-0">
        <div class="min-w-0">
          <div class="flex items-center gap-2 flex-wrap">
            <h3 id="og-batch-sku-title" class="font-semibold text-sm">多模态模型族一键批量创建</h3>
            <span class="og-badge-accent px-2 py-0.5 rounded-full text-[10px] font-medium">异步视频 / 长耗时多模态 SKU</span>
          </div>
          <div class="og-muted mt-0.5">
            按能力维度（图生视频 / 参考生视频 / 首尾帧等）一键批量生成独立路由模型，自动绑定提交、轮询与取消生命周期协议。
          </div>
        </div>
        <button
          type="button"
          aria-label="关闭批量创建弹窗"
          :disabled="submitting"
          @click="$emit('close')"
          class="og-icon-btn disabled:opacity-40"
        >
          ✕
        </button>
      </div>

      <!-- Body -->
      <div class="p-5 overflow-y-auto flex-1 space-y-4">
        <!-- Step 1: Provider & Key & Common Options -->
        <div class="og-surface border rounded-xl p-4 space-y-3">
          <div class="font-semibold">1. 归属供应商、Key 绑定与统一配置</div>
          <div class="grid grid-cols-1 md:grid-cols-3 gap-3">
            <div>
              <label class="block og-muted mb-1">归属供应商 <span class="og-required">*</span></label>
              <select
                :value="selectedProviderId"
                @change="onChangeProvider(Number(($event.target as HTMLSelectElement).value))"
                class="og-input w-full border rounded-lg px-2.5 py-1.5 cursor-pointer"
              >
                <option v-if="!providers.length" :value="0" disabled>暂无可用供应商</option>
                <option v-for="p in providers" :key="p.id" :value="p.id">
                  {{ p.name }}{{ p.ready ? '' : ' (缺Key)' }}
                </option>
              </select>
            </div>
            <div>
              <label class="block og-muted mb-1">绑定主 API Key</label>
              <select
                v-if="selectedProvider?.api_keys.length"
                :value="boundKeyId === null ? '' : String(boundKeyId)"
                @change="onChangeBoundKey(($event.target as HTMLSelectElement).value)"
                class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono cursor-pointer"
              >
                <option value="">默认首选（按优先级/权重池）</option>
                <option
                  v-for="k in selectedProvider.api_keys"
                  :key="k.id"
                  :value="String(k.id)"
                  :disabled="!k.enabled"
                >
                  {{ k.label }} (#{{ k.priority }}{{ !k.enabled ? ' · 已停用' : !k.ready ? ' · 未填密钥' : '' }})
                </option>
              </select>
              <div v-else class="og-card border rounded-lg px-2.5 py-1.5 og-muted font-mono">
                {{ selectedProvider?.requires_api_key ? '该供应商暂无 API Key' : '免 Key / 默认路由' }}
              </div>
            </div>
            <div>
              <label class="block og-muted mb-1">默认计费规则预设</label>
              <select
                v-model="selectedBillingPresetId"
                class="og-input w-full border rounded-lg px-2.5 py-1.5 cursor-pointer"
              >
                <option value="">默认标准 Token 计费（创建后可单独调价）</option>
                <option v-for="bp in videoFriendlyBillingPresets" :key="bp.id" :value="bp.id">
                  {{ bp.name }} ({{ bp.billing_mode }})
                </option>
              </select>
            </div>
          </div>

          <div class="grid grid-cols-1 md:grid-cols-3 gap-3 items-end">
            <div>
              <label class="block og-muted mb-1">模型名前缀（可选）</label>
              <input
                v-model="modelPrefix"
                maxlength="60"
                placeholder="如 th- / ark-（留空直接使用模板名）"
                class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono"
              />
            </div>
            <div>
              <label class="block og-muted mb-1">上游模型 ID 统一覆盖（可选）</label>
              <input
                v-model="upstreamModelOverride"
                maxlength="120"
                placeholder="留空沿用每个 SKU 默认上游模型 ID"
                class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono"
              />
            </div>
            <div class="pb-1.5">
              <label class="inline-flex items-center gap-2 cursor-pointer">
                <input v-model="fallbackToBackupKeys" type="checkbox" />
                <span>主 Key 异常时自动切备 Key 兜底</span>
              </label>
            </div>
          </div>

          <div v-if="selectedBillingPreset" class="og-card border rounded-lg px-3 py-2 text-[11px] og-muted">
            已选计费预设 <span class="font-medium text-[var(--og-text)]">{{ selectedBillingPreset.name }}</span>：{{ selectedBillingPreset.description }}
          </div>
        </div>

        <!-- Step 2: SKU Family Template Selector -->
        <div class="space-y-2">
          <div class="font-semibold">2. 选择多模态能力家族模板</div>
          <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5">
            <button
              v-for="fam in skuFamilies"
              :key="fam.id"
              type="button"
              @click="selectFamily(fam.id)"
              :class="selectedFamilyId === fam.id ? 'og-seg-active' : 'og-surface og-row-hover'"
              :style="selectedFamilyId === fam.id ? 'border-color: var(--og-accent)' : ''"
              class="text-left border rounded-xl p-3 space-y-1.5 cursor-pointer transition"
            >
              <div class="flex items-center justify-between gap-1.5">
                <span class="og-badge-accent px-1.5 py-0.5 rounded text-[10px] font-medium">{{ fam.vendor }}</span>
                <span class="font-mono text-[10px] og-muted">{{ fam.skus.length }} SKUs</span>
              </div>
              <div class="font-semibold leading-snug">{{ fam.label }}</div>
              <div class="text-[11px] og-muted line-clamp-2 leading-relaxed">{{ fam.description }}</div>
            </button>
          </div>
        </div>

        <!-- Step 3: Interactive SKU Checklist -->
        <div v-if="selectedFamily" class="space-y-2.5">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2">
              <span class="font-semibold">3. 确认并微调待创建的 SKU 清单</span>
              <span class="og-surface border px-2 py-0.5 rounded-full font-mono text-[10px] og-muted">
                已选 {{ selectedSkuCount }} / {{ skuDrafts.length }}
              </span>
            </div>
            <button
              type="button"
              @click="toggleSelectAll"
              class="og-btn-ghost px-2.5 py-1 rounded-lg border text-[11px] cursor-pointer"
            >
              {{ allChecked ? '取消全选' : '全部勾选' }}
            </button>
          </div>

          <!-- Shared Poll & Cancel Preview -->
          <div class="og-surface border rounded-xl px-3.5 py-2.5 flex flex-wrap items-center gap-x-4 gap-y-1.5 text-[11px]">
            <span class="og-muted font-medium">共享异步轮询与取消端点：</span>
            <span class="font-mono">
              <span class="og-badge-success px-1.5 py-0.5 rounded text-[10px] mr-1">{{ sharedLifecyclePreview.pollMethod }}</span>
              <span>{{ sharedLifecyclePreview.pollUrl || '未配置轮询端点' }}</span>
            </span>
            <span v-if="sharedLifecyclePreview.cancelUrl" class="font-mono">
              <span class="og-badge-warn px-1.5 py-0.5 rounded text-[10px] mr-1">{{ sharedLifecyclePreview.cancelMethod }}</span>
              <span>{{ sharedLifecyclePreview.cancelUrl }}</span>
            </span>
          </div>

          <div class="space-y-2">
            <div
              v-for="(sku, idx) in skuDrafts"
              :key="selectedFamilyId + '-' + idx"
              :class="sku.checked ? '' : 'opacity-55'"
              class="og-surface border rounded-xl p-3 space-y-2 transition"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <label class="inline-flex items-center gap-2 cursor-pointer font-medium">
                  <input v-model="sku.checked" type="checkbox" class="cursor-pointer" />
                  <span>{{ sku.capability_label }}</span>
                </label>
                <div class="flex items-center gap-1.5 text-[10px] font-mono">
                  <span class="og-card border px-1.5 py-0.5 rounded og-muted">
                    入: {{ sku.input_modalities.join('+') }} → 出: {{ sku.output_modalities.join('+') }}
                  </span>
                  <span class="og-badge-accent px-1.5 py-0.5 rounded">
                    上游: {{ upstreamModelOverride.trim() || sku.upstream_model }}
                  </span>
                </div>
              </div>

              <div class="grid grid-cols-1 md:grid-cols-12 gap-2.5 items-center">
                <div class="md:col-span-5">
                  <label class="block og-muted text-[10px] mb-1">对外模型名</label>
                  <input
                    v-model="sku.model_name"
                    :disabled="!sku.checked"
                    class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono"
                  />
                  <div v-if="modelPrefix.trim()" class="text-[10px] og-muted font-mono mt-0.5">
                    最终创建名：{{ previewFinalModelName(sku.model_name) }}
                  </div>
                </div>
                <div class="md:col-span-7">
                  <label class="block og-muted text-[10px] mb-1">提交任务路径（Submit Endpoint Override）</label>
                  <div class="flex items-center gap-1.5">
                    <span class="og-badge-success px-1.5 py-1 rounded font-mono text-[10px] shrink-0">
                      {{ sku.execution_config?.submit?.method || 'POST' }}
                    </span>
                    <input
                      v-model="sku.upstream_endpoint_override"
                      :disabled="!sku.checked"
                      placeholder="/v1/vidu/img2video"
                      class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono"
                    />
                  </div>
                </div>
              </div>
            </div>
          </div>
        </div>

        <div v-if="submitError" class="og-badge-danger rounded-xl px-3.5 py-2.5 text-[11px] leading-relaxed">
          {{ submitError }}
        </div>
      </div>

      <!-- Footer -->
      <div class="px-5 py-3.5 border-t og-border flex flex-wrap items-center justify-between gap-2 shrink-0">
        <span class="og-muted">
          已选供应商：<span class="font-medium text-[var(--og-text)]">{{ selectedProvider?.name || '未选择' }}</span>
          · 将批量创建 <span class="font-mono font-semibold text-[var(--og-text)]">{{ selectedSkuCount }}</span> 个异步模型
        </span>
        <div class="flex items-center gap-2">
          <button
            type="button"
            :disabled="submitting"
            @click="$emit('close')"
            class="og-btn-ghost px-3.5 py-1.5 rounded-lg border cursor-pointer disabled:opacity-40"
          >
            取消
          </button>
          <button
            type="button"
            :disabled="submitting || !selectedProviderId || selectedSkuCount === 0"
            @click="submitBatchSku"
            class="og-btn-primary px-4 py-1.5 rounded-lg font-medium cursor-pointer disabled:opacity-45"
          >
            {{ submitting ? '批量创建中...' : `一键创建 ${selectedSkuCount} 个 SKU` }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
