<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  api,
  type BatchSkuCreatePayload,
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
  existingModelsByProvider?: Record<number, string[]>
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'created', payload: { provider_id: number; created_count: number; skipped: string[] }): void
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

// Expandable & editable shared poll/cancel lifecycle endpoints (UE-06)
const showLifecycleEditor = ref(false)
const sharedPollMethod = ref('GET')
const sharedPollUrl = ref('')
const sharedCancelMethod = ref('POST')
const sharedCancelUrl = ref('')
const defaultPollMethod = ref('GET')
const defaultPollUrl = ref('')
const defaultCancelMethod = ref('POST')
const defaultCancelUrl = ref('')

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

const existingModelSet = computed(() => {
  const raw = props.existingModelsByProvider?.[selectedProviderId.value] || []
  return new Set(raw.map((n) => String(n).trim()).filter(Boolean))
})

function previewFinalModelName(baseName: string): string {
  const clean = baseName.trim()
  const prefix = modelPrefix.value.trim()
  if (!clean) return ''
  return prefix ? `${prefix}${clean}` : clean
}

const skuConflictStatuses = computed<Array<'duplicate' | 'exists' | 'ok'>>(() => {
  const counts = new Map<string, number>()
  for (const s of skuDrafts.value) {
    if (!s.checked) continue
    const finalName = previewFinalModelName(s.model_name)
    if (!finalName) continue
    counts.set(finalName, (counts.get(finalName) || 0) + 1)
  }
  return skuDrafts.value.map((s) => {
    const finalName = previewFinalModelName(s.model_name)
    if (!finalName) return 'ok'
    if (s.checked && (counts.get(finalName) || 0) > 1) return 'duplicate'
    if (existingModelSet.value.has(finalName)) return 'exists'
    return 'ok'
  })
})

const selectedSkuCount = computed(() => skuDrafts.value.filter((s) => s.checked).length)

const checkedDuplicateCount = computed(
  () => skuDrafts.value.filter((s, idx) => s.checked && skuConflictStatuses.value[idx] === 'duplicate').length
)

const checkedExistingCount = computed(
  () => skuDrafts.value.filter((s, idx) => s.checked && skuConflictStatuses.value[idx] === 'exists').length
)

const effectiveCreateCount = computed(
  () => skuDrafts.value.filter((s, idx) => s.checked && skuConflictStatuses.value[idx] === 'ok').length
)

const allChecked = computed(
  () => skuDrafts.value.length > 0 && skuDrafts.value.every((s) => s.checked)
)

const isLifecycleCustomized = computed(
  () =>
    sharedPollMethod.value !== defaultPollMethod.value ||
    sharedPollUrl.value.trim() !== defaultPollUrl.value.trim() ||
    sharedCancelMethod.value !== defaultCancelMethod.value ||
    sharedCancelUrl.value.trim() !== defaultCancelUrl.value.trim()
)

const submitButtonLabel = computed(() => {
  if (submitting.value) return '批量创建中...'
  if (checkedExistingCount.value > 0) {
    return `一键创建 ${effectiveCreateCount.value} 个 SKU（跳过 ${checkedExistingCount.value} 个）`
  }
  return `一键创建 ${selectedSkuCount.value} 个 SKU`
})

function pickDefaultKeyForProvider(prov: ProviderItem | null): number | null {
  if (!prov || !prov.api_keys?.length) return null
  const preferred = prov.api_keys.find((k) => k.enabled && k.ready) || prov.api_keys.find((k) => k.enabled)
  return preferred ? preferred.id : null
}

function resetLifecycleDefaultsFromDrafts() {
  const first = skuDrafts.value[0]?.execution_config
  const pm = (first?.poll?.method || 'GET').toUpperCase()
  const pu = first?.poll?.url || ''
  const cm = (first?.cancel?.method || 'POST').toUpperCase()
  const cu = first?.cancel?.url || ''
  defaultPollMethod.value = pm
  defaultPollUrl.value = pu
  defaultCancelMethod.value = cm
  defaultCancelUrl.value = cu
  sharedPollMethod.value = pm
  sharedPollUrl.value = pu
  sharedCancelMethod.value = cm
  sharedCancelUrl.value = cu
}

function hydrateFamilyDrafts(familyId: string) {
  const fam = props.skuFamilies.find((f) => f.id === familyId)
  if (!fam) {
    skuDrafts.value = []
    resetLifecycleDefaultsFromDrafts()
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
  showLifecycleEditor.value = false
  resetLifecycleDefaultsFromDrafts()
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

function uncheckExistingSkus() {
  skuDrafts.value.forEach((s, idx) => {
    if (skuConflictStatuses.value[idx] === 'exists') {
      s.checked = false
    }
  })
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
  if (checkedDuplicateCount.value > 0) {
    submitError.value = '已勾选的 SKU 中存在批内重名，请调整对外模型名后再创建'
    return
  }

  submitting.value = true
  try {
    const bp = selectedBillingPreset.value
    const lifecycleOverride: ModelExecutionConfig | undefined = isLifecycleCustomized.value
      ? {
          poll: {
            method: sharedPollMethod.value || 'GET',
            url: sharedPollUrl.value.trim(),
          },
          ...(sharedCancelUrl.value.trim() || defaultCancelUrl.value.trim()
            ? {
                cancel: {
                  method: sharedCancelMethod.value || 'POST',
                  url: sharedCancelUrl.value.trim(),
                },
              }
            : {}),
        }
      : undefined

    const payload: BatchSkuCreatePayload = {
      provider_id: selectedProviderId.value,
      family_template_id: selectedFamilyId.value,
      bound_key_id: boundKeyId.value,
      fallback_to_backup_keys: fallbackToBackupKeys.value,
      model_prefix: modelPrefix.value.trim(),
      upstream_model_override: upstreamModelOverride.value.trim(),
      billing_mode: bp ? bp.billing_mode : 'token',
      billing_config: bp ? JSON.parse(JSON.stringify(bp.billing_config || {})) : {},
      ...(lifecycleOverride ? { execution_config_override: lifecycleOverride } : {}),
      skus: chosen.map((s) => {
        const execCfg: ModelExecutionConfig = JSON.parse(JSON.stringify(s.execution_config || { execution_mode: 'async' }))
        const editedSubmitUrl = s.upstream_endpoint_override.trim()
        if (editedSubmitUrl) {
          execCfg.submit = {
            ...(execCfg.submit || { method: 'POST', headers: {} }),
            url: editedSubmitUrl,
          }
        }
        if (lifecycleOverride?.poll) {
          execCfg.poll = {
            ...(execCfg.poll || {}),
            method: lifecycleOverride.poll.method,
            url: lifecycleOverride.poll.url,
          }
        }
        if (lifecycleOverride?.cancel) {
          execCfg.cancel = {
            ...(execCfg.cancel || {}),
            method: lifecycleOverride.cancel.method,
            url: lifecycleOverride.cancel.url,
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
    emit('created', {
      provider_id: res.provider_id || selectedProviderId.value,
      created_count: res.created_count,
      skipped: res.skipped,
    })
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
    class="fixed inset-0 z-50 flex items-center justify-center og-backdrop p-4 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-4xl w-full max-h-[90vh] flex flex-col overflow-hidden">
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
      <div class="p-5 overflow-y-auto flex-1 space-y-5">
        <!-- Step 1: Provider & Key & Common Options -->
        <div class="og-step-item space-y-2.5">
          <span class="og-step-dot">1</span>
          <div class="font-semibold">归属供应商、Key 绑定与统一配置</div>
          <div class="og-surface border rounded-xl p-4 space-y-3">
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

            <div
              v-if="selectedProvider && !selectedProvider.ready && selectedProvider.requires_api_key"
              class="og-badge-warn rounded-lg px-3 py-2 text-[11px] leading-relaxed"
            >
              当前供应商「{{ selectedProvider.name }}」尚未配置可用 API Key，模型创建后暂不可路由，请随后前往供应商管理补充密钥。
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
        </div>

        <!-- Step 2: SKU Family Template Selector -->
        <div class="og-step-item space-y-2.5">
          <span class="og-step-dot">2</span>
          <div class="font-semibold">选择多模态能力家族模板</div>
          <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5">
            <button
              v-for="fam in skuFamilies"
              :key="fam.id"
              type="button"
              @click="selectFamily(fam.id)"
              :class="
                selectedFamilyId === fam.id
                  ? 'og-card-selected'
                  : 'og-card og-row-hover hover:border-[var(--og-border-strong)]'
              "
              class="text-left border rounded-xl p-3 space-y-1.5 cursor-pointer transition"
            >
              <div class="flex items-center justify-between gap-1.5">
                <div class="flex items-center gap-1.5 min-w-0">
                  <span class="og-badge-accent px-1.5 py-0.5 rounded text-[10px] font-medium shrink-0">{{ fam.vendor }}</span>
                  <span v-if="selectedFamilyId === fam.id" class="og-badge-accent px-1.5 py-0.5 rounded text-[10px] font-semibold shrink-0">
                    ✓ 已选
                  </span>
                </div>
                <span class="font-mono og-tabular text-[10px] og-muted shrink-0">{{ fam.skus.length }} SKUs</span>
              </div>
              <div class="font-semibold leading-snug">{{ fam.label }}</div>
              <div class="text-[11px] og-muted line-clamp-2 leading-relaxed">{{ fam.description }}</div>
            </button>
          </div>
        </div>

        <!-- Step 3: Interactive SKU Checklist -->
        <div v-if="selectedFamily" class="og-step-item space-y-2.5">
          <span class="og-step-dot">3</span>
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2 flex-wrap">
              <span class="font-semibold">确认并微调待创建的 SKU 清单</span>
              <span class="og-surface border px-2 py-0.5 rounded-full font-mono og-tabular text-[10px] og-muted">
                已选 {{ selectedSkuCount }} / {{ skuDrafts.length }}
              </span>
              <span v-if="checkedDuplicateCount > 0" class="og-badge-danger px-2 py-0.5 rounded-full text-[10px] font-medium">
                存在批内重名，请修改后再提交
              </span>
            </div>
            <div class="flex items-center gap-1.5">
              <button
                v-if="checkedExistingCount > 0"
                type="button"
                @click="uncheckExistingSkus"
                class="og-badge-warn px-2.5 py-1 rounded-lg text-[11px] font-medium cursor-pointer"
              >
                取消勾选已存在项 ({{ checkedExistingCount }})
              </button>
              <button
                type="button"
                @click="toggleSelectAll"
                class="og-btn-ghost px-2.5 py-1 rounded-lg border text-[11px] cursor-pointer"
              >
                {{ allChecked ? '取消全选' : '全部勾选' }}
              </button>
            </div>
          </div>

          <!-- Shared Poll & Cancel Preview / Inline Editor (UE-06) -->
          <div class="og-surface border rounded-xl px-3.5 py-2.5 space-y-2.5 text-[11px]">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex flex-wrap items-center gap-x-4 gap-y-1.5 min-w-0 flex-1">
                <span class="og-muted font-medium shrink-0">共享异步轮询与取消端点：</span>
                <span class="font-mono inline-flex items-center gap-1 min-w-0">
                  <span class="og-badge-success px-1.5 py-0.5 rounded text-[10px] shrink-0">{{ sharedPollMethod }}</span>
                  <span class="min-w-0 break-all">{{ sharedPollUrl || '未配置轮询端点' }}</span>
                </span>
                <span v-if="sharedCancelUrl" class="font-mono inline-flex items-center gap-1 min-w-0">
                  <span class="og-badge-warn px-1.5 py-0.5 rounded text-[10px] shrink-0">{{ sharedCancelMethod }}</span>
                  <span class="min-w-0 break-all">{{ sharedCancelUrl }}</span>
                </span>
                <span v-if="isLifecycleCustomized" class="og-badge-accent px-1.5 py-0.5 rounded text-[10px] shrink-0">
                  已自定义覆盖
                </span>
              </div>
              <div class="flex items-center gap-1.5 shrink-0">
                <button
                  v-if="isLifecycleCustomized"
                  type="button"
                  @click="resetLifecycleDefaultsFromDrafts"
                  class="og-btn-ghost px-2 py-0.5 rounded border text-[10px] cursor-pointer"
                >
                  恢复默认
                </button>
                <button
                  type="button"
                  @click="showLifecycleEditor = !showLifecycleEditor"
                  class="og-action-link text-[11px]"
                  style="color: var(--og-accent-text)"
                >
                  {{ showLifecycleEditor ? '收起端点编辑 ▴' : '编辑轮询/取消端点 ▾' }}
                </button>
              </div>
            </div>

            <div v-if="showLifecycleEditor" class="grid grid-cols-1 md:grid-cols-2 gap-2.5 pt-2 border-t og-border">
              <div class="space-y-1">
                <label class="block og-muted text-[10px]">共享轮询端点（Poll）</label>
                <div class="flex items-center gap-1.5">
                  <select
                    v-model="sharedPollMethod"
                    class="og-input border rounded-lg px-2 py-1.5 font-mono text-[11px] cursor-pointer shrink-0"
                  >
                    <option value="GET">GET</option>
                    <option value="POST">POST</option>
                  </select>
                  <input
                    v-model="sharedPollUrl"
                    placeholder="/v1/tasks/{task_id}"
                    class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono text-[11px]"
                  />
                </div>
              </div>
              <div class="space-y-1">
                <label class="block og-muted text-[10px]">共享取消端点（Cancel，可选）</label>
                <div class="flex items-center gap-1.5">
                  <select
                    v-model="sharedCancelMethod"
                    class="og-input border rounded-lg px-2 py-1.5 font-mono text-[11px] cursor-pointer shrink-0"
                  >
                    <option value="POST">POST</option>
                    <option value="DELETE">DELETE</option>
                    <option value="GET">GET</option>
                  </select>
                  <input
                    v-model="sharedCancelUrl"
                    placeholder="/v1/tasks/{task_id}/cancel"
                    class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono text-[11px]"
                  />
                </div>
              </div>
            </div>
          </div>

          <div class="space-y-2">
            <div
              v-for="(sku, idx) in skuDrafts"
              :key="selectedFamilyId + '-' + idx"
              :class="sku.checked ? 'og-card border-l-[3px]' : 'og-surface opacity-55'"
              :style="sku.checked ? 'border-left-color: var(--og-accent)' : ''"
              class="border rounded-xl p-3 space-y-2 transition"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex items-center gap-2 flex-wrap">
                  <label class="inline-flex items-center gap-2 cursor-pointer font-medium">
                    <input v-model="sku.checked" type="checkbox" class="cursor-pointer" />
                    <span>{{ sku.capability_label }}</span>
                  </label>
                  <span
                    v-if="skuConflictStatuses[idx] === 'duplicate'"
                    class="og-badge-danger px-1.5 py-0.5 rounded text-[10px] font-medium"
                  >
                    批内重名
                  </span>
                  <span
                    v-else-if="skuConflictStatuses[idx] === 'exists'"
                    class="og-badge-warn px-1.5 py-0.5 rounded text-[10px] font-medium"
                  >
                    已存在 · 将跳过
                  </span>
                </div>
                <div class="flex items-center gap-1.5 text-[10px] font-mono flex-wrap">
                  <span class="og-surface border px-1.5 py-0.5 rounded og-muted">
                    入: {{ sku.input_modalities.join('+') }} → 出: {{ sku.output_modalities.join('+') }}
                  </span>
                  <span
                    class="og-badge-accent px-1.5 py-0.5 rounded max-w-[240px] truncate"
                    :title="`上游: ${upstreamModelOverride.trim() || sku.upstream_model}`"
                  >
                    上游: {{ upstreamModelOverride.trim() || sku.upstream_model }}
                  </span>
                </div>
              </div>

              <div class="grid grid-cols-1 md:grid-cols-12 gap-2.5 items-start">
                <div class="md:col-span-5">
                  <label class="block og-muted text-[10px] mb-1">对外模型名</label>
                  <input
                    v-model="sku.model_name"
                    :disabled="!sku.checked"
                    :class="skuConflictStatuses[idx] === 'duplicate' ? 'og-input-error' : ''"
                    class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono"
                  />
                  <div v-if="modelPrefix.trim()" class="text-[10px] og-muted font-mono mt-1 flex items-center gap-1 flex-wrap">
                    <span>最终创建名：</span>
                    <code class="og-code px-1.5 py-0.5 rounded border break-all"><span style="color: var(--og-accent-text)">{{ modelPrefix.trim() }}</span>{{ sku.model_name.trim() }}</code>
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
        <span class="og-muted min-w-0">
          已选供应商：<span class="font-medium text-[var(--og-text)]">{{ selectedProvider?.name || '未选择' }}</span>
          · 预计新建 <span class="font-mono og-tabular font-semibold text-[var(--og-text)]">{{ effectiveCreateCount }}</span> 个
          <template v-if="checkedExistingCount > 0">
            （跳过 <span class="font-mono og-tabular font-semibold" style="color: var(--og-warn-text)">{{ checkedExistingCount }}</span> 个已存在）
          </template>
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
            :disabled="submitting || !selectedProviderId || selectedSkuCount === 0 || checkedDuplicateCount > 0"
            @click="submitBatchSku"
            class="og-btn-primary px-4 py-1.5 rounded-lg font-medium cursor-pointer disabled:opacity-45"
          >
            {{ submitButtonLabel }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
