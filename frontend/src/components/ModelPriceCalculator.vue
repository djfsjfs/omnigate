<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import type { ManagedModelItem } from '../api/client'

const props = defineProps<{
  priceIn: number
  priceOut: number
  priceCacheHit: number
  priceCacheWrite?: number
  discountRate: number
  offPeakEnabled: boolean
  offPeakDiscount: number
  modelName?: string
  compareModels?: ManagedModelItem[]
}>()

const emit = defineEmits<{
  (e: 'copy', text: string, label: string): void
}>()

interface ScenarioPreset {
  id: string
  label: string
  inputK: number
  outputK: number
  cacheHitPct: number
  cacheWritePct: number
}

const SCENARIO_PRESETS: ScenarioPreset[] = [
  { id: 'short_qa', label: '短问答 2K/0.5K', inputK: 2, outputK: 0.5, cacheHitPct: 0, cacheWritePct: 0 },
  { id: 'rag_10k', label: '10K RAG', inputK: 10, outputK: 1, cacheHitPct: 60, cacheWritePct: 10 },
  { id: 'summary_64k', label: '长文总结 64K', inputK: 64, outputK: 4, cacheHitPct: 20, cacheWritePct: 0 },
  { id: 'agent_128k', label: 'Agent 多轮 128K', inputK: 128, outputK: 8, cacheHitPct: 75, cacheWritePct: 15 },
]

const MULTIPLIERS: { value: number; label: string }[] = [
  { value: 1, label: '1次' },
  { value: 10_000, label: '1万次/月' },
  { value: 100_000, label: '10万次/月' },
]

const inputK = ref(1000)
const outputK = ref(200)
const cacheHitPct = ref(40)
const cacheWritePct = ref(0)
const callMultiplier = ref(1)
const simulateOffPeak = ref(props.offPeakEnabled)
const showCompare = ref(false)
const selectedCompareIds = ref<number[]>([])
const copiedReport = ref(false)
let copiedTimer: ReturnType<typeof setTimeout> | null = null

watch(
  () => props.offPeakEnabled,
  (enabled) => {
    simulateOffPeak.value = enabled
  }
)

watch(
  () => props.compareModels,
  (list) => {
    const validIds = new Set((list || []).map((m) => m.id))
    selectedCompareIds.value = selectedCompareIds.value.filter((id) => validIds.has(id))
  }
)

const hasCacheWritePrice = computed(() => Number(props.priceCacheWrite || 0) > 0)

watch(cacheHitPct, (hit) => {
  if (hit + cacheWritePct.value > 100) {
    cacheWritePct.value = Math.max(0, 100 - hit)
  }
})

watch(cacheWritePct, (write) => {
  if (cacheHitPct.value + write > 100) {
    cacheHitPct.value = Math.max(0, 100 - write)
  }
})

function applyScenario(p: ScenarioPreset) {
  inputK.value = p.inputK
  outputK.value = p.outputK
  cacheHitPct.value = p.cacheHitPct
  cacheWritePct.value = hasCacheWritePrice.value ? p.cacheWritePct : 0
}

function isPresetActive(p: ScenarioPreset): boolean {
  const expectedWrite = hasCacheWritePrice.value ? p.cacheWritePct : 0
  return (
    Number(inputK.value) === p.inputK &&
    Number(outputK.value) === p.outputK &&
    Number(cacheHitPct.value) === p.cacheHitPct &&
    Number(cacheWritePct.value) === expectedWrite
  )
}

function sanitizeNonNeg(val: unknown, fallback = 0): number {
  const n = Number(val)
  return Number.isFinite(n) && n >= 0 ? n : fallback
}

function computeModelCost(params: {
  priceIn: number
  priceOut: number
  priceCacheHit: number
  priceCacheWrite: number
  discountRate: number
  offPeakEnabled: boolean
  offPeakDiscount: number
}) {
  const inM = Math.max(0, Number(inputK.value) || 0) / 1000
  const outM = Math.max(0, Number(outputK.value) || 0) / 1000
  const hitRatio = Math.min(100, Math.max(0, Number(cacheHitPct.value) || 0)) / 100
  const rawWriteRatio = params.priceCacheWrite > 0 ? Math.min(100, Math.max(0, Number(cacheWritePct.value) || 0)) / 100 : 0
  const writeRatio = Math.min(rawWriteRatio, Math.max(0, 1 - hitRatio))
  const freshRatio = Math.max(0, 1 - hitRatio - writeRatio)

  const cachedInM = inM * hitRatio
  const writeInM = inM * writeRatio
  const freshInM = inM * freshRatio

  const pIn = sanitizeNonNeg(params.priceIn, 0)
  const pOut = sanitizeNonNeg(params.priceOut, 0)
  const pCache = sanitizeNonNeg(params.priceCacheHit, 0)
  const pWrite = sanitizeNonNeg(params.priceCacheWrite, 0)
  const disc = sanitizeNonNeg(params.discountRate, 1)
  const offDisc = sanitizeNonNeg(params.offPeakDiscount, 1)

  const effectiveMultiplier = params.offPeakEnabled && simulateOffPeak.value ? disc * offDisc : disc
  const offPeakFold = (disc * offDisc * 10).toFixed(1)

  const baseUnitCost = inM * pIn + outM * pOut
  const freshCost = freshInM * pIn * effectiveMultiplier
  const cacheHitCost = cachedInM * pCache * effectiveMultiplier
  const cacheWriteCost = writeInM * pWrite * effectiveMultiplier
  const outputCost = outM * pOut * effectiveMultiplier
  const finalUnitCost = freshCost + cacheHitCost + cacheWriteCost + outputCost

  const mult = callMultiplier.value
  const baseCost = baseUnitCost * mult
  const finalCost = finalUnitCost * mult
  const saved = Math.max(0, baseCost - finalCost)
  const savedPct = baseCost > 0 ? Math.round((saved / baseCost) * 100) : 0

  const totalBreak = freshCost + cacheHitCost + cacheWriteCost + outputCost
  const pct = (part: number) => (totalBreak > 0 ? (part / totalBreak) * 100 : 0)

  return {
    baseUnitCost,
    finalUnitCost,
    baseCost,
    finalCost,
    saved,
    savedPct,
    effectiveMultiplier,
    offPeakFold,
    freshCost: freshCost * mult,
    cacheHitCost: cacheHitCost * mult,
    cacheWriteCost: cacheWriteCost * mult,
    outputCost: outputCost * mult,
    freshPct: pct(freshCost),
    cacheHitPctShare: pct(cacheHitCost),
    cacheWritePctShare: pct(cacheWriteCost),
    outputPct: pct(outputCost),
    cacheInversion: pCache > pIn,
  }
}

const calc = computed(() =>
  computeModelCost({
    priceIn: props.priceIn,
    priceOut: props.priceOut,
    priceCacheHit: props.priceCacheHit,
    priceCacheWrite: props.priceCacheWrite || 0,
    discountRate: props.discountRate,
    offPeakEnabled: props.offPeakEnabled,
    offPeakDiscount: props.offPeakDiscount,
  })
)

const availableCompareModels = computed<ManagedModelItem[]>(() => {
  const list = props.compareModels || []
  if (!props.modelName) return list
  return list.filter((m) => m.model_name !== props.modelName)
})

function toggleCompareModel(id: number) {
  const idx = selectedCompareIds.value.indexOf(id)
  if (idx >= 0) {
    selectedCompareIds.value.splice(idx, 1)
  } else if (selectedCompareIds.value.length < 3) {
    selectedCompareIds.value.push(id)
  }
}

const comparisonRows = computed(() => {
  const baseFinal = calc.value.finalCost
  return selectedCompareIds.value
    .map((id) => availableCompareModels.value.find((m) => m.id === id))
    .filter((m): m is ManagedModelItem => Boolean(m))
    .map((m) => {
      const c = computeModelCost({
        priceIn: m.is_always_free ? 0 : m.price_in_per_1m,
        priceOut: m.is_always_free ? 0 : m.price_out_per_1m,
        priceCacheHit: m.is_always_free ? 0 : m.price_cache_hit_per_1m,
        priceCacheWrite: m.is_always_free ? 0 : m.price_cache_write_per_1m,
        discountRate: m.discount_rate ?? 1,
        offPeakEnabled: Boolean(m.off_peak_enabled),
        offPeakDiscount: m.off_peak_discount ?? 1,
      })
      const diffPct = baseFinal > 0 ? Math.round(((c.finalCost - baseFinal) / baseFinal) * 100) : null
      return {
        id: m.id,
        label: `${m.model_name} (${m.provider_name})`,
        modelName: m.model_name,
        providerName: m.provider_name,
        finalCost: c.finalCost,
        diffPct,
        isFree: Boolean(m.is_always_free),
      }
    })
})

function formatCny(val: number): string {
  if (val >= 100) return val.toFixed(2)
  if (val >= 1) return val.toFixed(3)
  return val.toFixed(4)
}

function multiplierLabel(): string {
  return MULTIPLIERS.find((m) => m.value === callMultiplier.value)?.label || `${callMultiplier.value}次`
}

function copyMarkdownReport() {
  const c = calc.value
  const name = props.modelName || '当前配置模型'
  const lines: string[] = [
    `### FinOps 成本试算报表 · ${name}`,
    '',
    `- **输入 / 输出规模**：${inputK.value}K / ${outputK.value}K tokens`,
    `- **缓存命中率**：${cacheHitPct.value}%${hasCacheWritePrice.value ? ` · **缓存写入占比**：${cacheWritePct.value}%` : ''}`,
    `- **测算口径**：${multiplierLabel()}${props.offPeakEnabled && simulateOffPeak.value ? `（已启用低峰折上折 ${c.offPeakFold}折）` : ''}`,
    `- **原价**：¥${formatCny(c.baseCost)} · **折后实付**：**¥${formatCny(c.finalCost)}**${c.saved > 0 ? `（节省 ¥${formatCny(c.saved)} / -${c.savedPct}%）` : ''}`,
    '',
    '| 成本构成 | 预估费用 (CNY) | 占比 |',
    '| --- | ---: | ---: |',
    `| 常规输入 | ¥${formatCny(c.freshCost)} | ${c.freshPct.toFixed(1)}% |`,
    `| 缓存命中 | ¥${formatCny(c.cacheHitCost)} | ${c.cacheHitPctShare.toFixed(1)}% |`,
  ]
  if (c.cacheWriteCost > 0) {
    lines.push(`| 缓存写入 | ¥${formatCny(c.cacheWriteCost)} | ${c.cacheWritePctShare.toFixed(1)}% |`)
  }
  lines.push(`| 模型输出 | ¥${formatCny(c.outputCost)} | ${c.outputPct.toFixed(1)}% |`)

  if (comparisonRows.value.length) {
    lines.push('', '#### 跨模型横向对比', '', '| 对比模型 | 预估费用 (CNY) | 相对当前差异 |', '| --- | ---: | ---: |')
    lines.push(`| ${name}（基准） | ¥${formatCny(c.finalCost)} | 基准 |`)
    for (const row of comparisonRows.value) {
      const diffText =
        row.diffPct === null ? '—' : row.diffPct > 0 ? `+${row.diffPct}%` : `${row.diffPct}%`
      lines.push(`| ${row.label} | ¥${formatCny(row.finalCost)} | ${diffText} |`)
    }
  }

  emit('copy', lines.join('\n'), '成本试算报表 (Markdown)')
  copiedReport.value = true
  if (copiedTimer) clearTimeout(copiedTimer)
  copiedTimer = setTimeout(() => {
    copiedReport.value = false
  }, 1600)
}

onUnmounted(() => {
  if (copiedTimer) clearTimeout(copiedTimer)
})
</script>

<template>
  <div class="og-surface border rounded-xl p-4 space-y-3.5 text-xs">
    <!-- Header & Off-peak toggle / Export -->
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex items-center gap-2 flex-wrap">
        <span class="font-semibold">实时成本试算器</span>
        <span v-if="modelName" class="og-badge-accent px-1.5 py-0.5 rounded font-mono text-[10px]">{{ modelName }}</span>
        <span
          v-if="calc.cacheInversion"
          class="og-badge-warn px-2 py-0.5 rounded text-[10px] font-medium"
          title="缓存命中单价高于常规输入单价，请核对价格配置"
        >
          ⚠ 缓存价格倒挂（命中单价 &gt; 输入单价）
        </span>
      </div>
      <div class="flex items-center gap-2 flex-wrap">
        <label v-if="offPeakEnabled" class="inline-flex items-center gap-1.5 cursor-pointer select-none">
          <input v-model="simulateOffPeak" type="checkbox" />
          <span>低峰折上折 ({{ calc.offPeakFold }}折)</span>
        </label>
        <button
          type="button"
          @click="copyMarkdownReport"
          class="og-btn-ghost border px-2.5 py-1 rounded-lg text-[11px] font-medium cursor-pointer"
          :style="copiedReport ? 'color: var(--og-success-text)' : ''"
        >
          {{ copiedReport ? '✓ 已复制报表' : '复制试算报表' }}
        </button>
      </div>
    </div>

    <!-- Quick Scenario Presets + Call Multiplier -->
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex items-center gap-1.5 flex-wrap">
        <span class="og-muted text-[11px]">场景预设：</span>
        <button
          v-for="p in SCENARIO_PRESETS"
          :key="p.id"
          type="button"
          @click="applyScenario(p)"
          :class="isPresetActive(p) ? 'og-seg-active' : 'og-btn-ghost'"
          class="px-2 py-1 rounded-lg border text-[11px] cursor-pointer transition"
        >
          {{ p.label }}
        </button>
      </div>
      <div class="inline-flex items-center p-0.5 rounded-lg og-card border">
        <button
          v-for="m in MULTIPLIERS"
          :key="m.value"
          type="button"
          @click="callMultiplier = m.value"
          :class="callMultiplier === m.value ? 'og-seg-active' : 'og-muted'"
          class="px-2 py-0.5 rounded-md text-[11px] font-medium cursor-pointer transition"
        >
          {{ m.label }}
        </button>
      </div>
    </div>

    <!-- Parameter Controls -->
    <div class="grid grid-cols-1 sm:grid-cols-3 gap-3 items-stretch">
      <div class="og-card border rounded-xl p-3 flex flex-col justify-between">
        <label class="block og-muted mb-1.5 text-[11px]">输入量 (K tokens)</label>
        <input
          v-model.number="inputK"
          type="number"
          min="0"
          step="1"
          class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono og-tabular"
        />
      </div>
      <div class="og-card border rounded-xl p-3 flex flex-col justify-between">
        <label class="block og-muted mb-1.5 text-[11px]">输出量 (K tokens)</label>
        <input
          v-model.number="outputK"
          type="number"
          min="0"
          step="0.5"
          class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono og-tabular"
        />
      </div>
      <div class="og-card border rounded-xl p-3 flex flex-col justify-between">
        <div class="flex items-center justify-between gap-2 mb-1">
          <label class="og-muted text-[11px]">缓存命中率</label>
          <span class="font-mono font-semibold og-tabular" style="color: var(--og-accent-text)">{{ cacheHitPct }}%</span>
        </div>
        <input
          v-model.number="cacheHitPct"
          type="range"
          min="0"
          max="100"
          step="5"
          class="w-full cursor-pointer"
        />
        <div class="flex items-center justify-between text-[10px] font-mono og-muted og-tabular mt-0.5">
          <span>0%</span>
          <span>50%</span>
          <span>100%</span>
        </div>
      </div>
    </div>

    <!-- Optional Cache Write Control -->
    <div v-if="hasCacheWritePrice" class="og-card border rounded-xl px-3 py-2.5 flex flex-wrap items-center justify-between gap-3">
      <div class="flex items-center gap-2">
        <span class="og-muted text-[11px]">缓存写入占比（单价 ¥{{ Number(priceCacheWrite).toFixed(2) }}/1M）：</span>
        <span class="font-mono font-semibold og-tabular">{{ cacheWritePct }}%</span>
      </div>
      <div class="flex items-center gap-2 flex-1 max-w-xs">
        <input
          v-model.number="cacheWritePct"
          type="range"
          min="0"
          :max="Math.max(0, 100 - cacheHitPct)"
          step="5"
          class="w-full cursor-pointer"
        />
        <span class="text-[10px] font-mono og-muted og-tabular shrink-0">上限 {{ Math.max(0, 100 - cacheHitPct) }}%</span>
      </div>
    </div>

    <!-- FinOps Summary & 3-Segment Cost Breakdown Bar -->
    <div class="og-card border rounded-xl p-3.5 space-y-2.5">
      <div class="flex flex-wrap items-center justify-between gap-2 font-mono og-tabular">
        <div class="flex flex-wrap items-center gap-x-4 gap-y-1">
          <span class="og-muted">原价 ({{ multiplierLabel() }})：¥{{ formatCny(calc.baseCost) }}</span>
          <span class="font-semibold text-sm" style="color: var(--og-accent-text)">
            折后实付：¥{{ formatCny(calc.finalCost) }}
          </span>
          <span v-if="callMultiplier > 1" class="text-[11px] og-muted">
            (单次 ¥{{ calc.finalUnitCost.toFixed(6) }})
          </span>
        </div>
        <span v-if="calc.saved > 0" class="og-badge-success px-2 py-0.5 rounded">
          节省 ¥{{ formatCny(calc.saved) }} (-{{ calc.savedPct }}%)
        </span>
      </div>

      <!-- Stacked Cost Composition Bar -->
      <div class="space-y-1.5">
        <div class="h-2.5 rounded-full overflow-hidden flex og-surface-2">
          <div
            v-if="calc.freshPct > 0"
            class="h-full transition-all duration-200"
            style="background-color: #6366f1"
            :style="{ width: `${calc.freshPct}%` }"
            :title="`常规输入：¥${formatCny(calc.freshCost)} (${calc.freshPct.toFixed(1)}%)`"
          />
          <div
            v-if="calc.cacheHitPctShare > 0"
            class="h-full transition-all duration-200"
            style="background-color: #10b981"
            :style="{ width: `${calc.cacheHitPctShare}%` }"
            :title="`缓存命中：¥${formatCny(calc.cacheHitCost)} (${calc.cacheHitPctShare.toFixed(1)}%)`"
          />
          <div
            v-if="calc.cacheWriteCost > 0 && calc.cacheWritePctShare > 0"
            class="h-full transition-all duration-200"
            style="background-color: #8b5cf6"
            :style="{ width: `${calc.cacheWritePctShare}%` }"
            :title="`缓存写入：¥${formatCny(calc.cacheWriteCost)} (${calc.cacheWritePctShare.toFixed(1)}%)`"
          />
          <div
            v-if="calc.outputPct > 0"
            class="h-full transition-all duration-200"
            style="background-color: #f59e0b"
            :style="{ width: `${calc.outputPct}%` }"
            :title="`模型输出：¥${formatCny(calc.outputCost)} (${calc.outputPct.toFixed(1)}%)`"
          />
        </div>

        <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] font-mono og-tabular">
          <span class="inline-flex items-center gap-1.5">
            <span class="w-2 h-2 rounded-full shrink-0" style="background-color: #6366f1" />
            <span class="og-muted">常规输入</span>
            <span>¥{{ formatCny(calc.freshCost) }}</span>
            <span class="og-muted">({{ calc.freshPct.toFixed(0) }}%)</span>
          </span>
          <span class="inline-flex items-center gap-1.5">
            <span class="w-2 h-2 rounded-full shrink-0" style="background-color: #10b981" />
            <span class="og-muted">缓存命中</span>
            <span>¥{{ formatCny(calc.cacheHitCost) }}</span>
            <span class="og-muted">({{ calc.cacheHitPctShare.toFixed(0) }}%)</span>
          </span>
          <span v-if="calc.cacheWriteCost > 0" class="inline-flex items-center gap-1.5">
            <span class="w-2 h-2 rounded-full shrink-0" style="background-color: #8b5cf6" />
            <span class="og-muted">缓存写入</span>
            <span>¥{{ formatCny(calc.cacheWriteCost) }}</span>
            <span class="og-muted">({{ calc.cacheWritePctShare.toFixed(0) }}%)</span>
          </span>
          <span class="inline-flex items-center gap-1.5">
            <span class="w-2 h-2 rounded-full shrink-0" style="background-color: #f59e0b" />
            <span class="og-muted">模型输出</span>
            <span>¥{{ formatCny(calc.outputCost) }}</span>
            <span class="og-muted">({{ calc.outputPct.toFixed(0) }}%)</span>
          </span>
        </div>
      </div>
    </div>

    <!-- Collapsible Cross-Model Comparison -->
    <div v-if="availableCompareModels.length > 0" class="og-card border rounded-xl overflow-hidden">
      <button
        type="button"
        @click="showCompare = !showCompare"
        class="w-full px-3.5 py-2 flex items-center justify-between gap-2 text-left cursor-pointer"
      >
        <span class="font-medium flex items-center gap-2">
          <span>{{ showCompare ? '▾' : '▸' }}</span>
          <span>跨模型成本横向对比（最多选 3 个）</span>
          <span v-if="selectedCompareIds.length" class="og-badge-accent px-1.5 py-0 rounded font-mono text-[10px] og-tabular">
            已选 {{ selectedCompareIds.length }}/3
          </span>
        </span>
        <span class="og-muted text-[10px]">按当前输入/输出/缓存参数同口径对比</span>
      </button>

      <div v-if="showCompare" class="px-3.5 pb-3.5 pt-2 border-t og-border space-y-2.5">
        <div class="flex flex-wrap gap-1.5 max-h-24 overflow-y-auto pr-1">
          <button
            v-for="m in availableCompareModels"
            :key="m.id"
            type="button"
            @click="toggleCompareModel(m.id)"
            :disabled="!selectedCompareIds.includes(m.id) && selectedCompareIds.length >= 3"
            :class="selectedCompareIds.includes(m.id) ? 'og-seg-active' : 'og-btn-ghost'"
            class="px-2 py-0.5 rounded-lg border font-mono text-[11px] cursor-pointer transition disabled:opacity-45"
          >
            {{ m.model_name }} <span class="opacity-75">· {{ m.provider_name }}</span>
          </button>
        </div>

        <div v-if="comparisonRows.length" class="space-y-1.5">
          <div class="og-surface border rounded-lg px-3 py-2 flex items-center justify-between gap-2 font-mono og-tabular">
            <span class="font-semibold truncate">{{ modelName || '当前配置模型' }}</span>
            <div class="flex items-center gap-2 shrink-0">
              <span class="font-semibold" style="color: var(--og-accent-text)">¥{{ formatCny(calc.finalCost) }}</span>
              <span class="og-badge-accent px-1.5 py-0.5 rounded text-[10px]">基准</span>
            </div>
          </div>
          <div
            v-for="row in comparisonRows"
            :key="row.id"
            class="og-surface border rounded-lg px-3 py-2 flex items-center justify-between gap-2 font-mono og-tabular"
          >
            <div class="min-w-0 truncate">
              <span class="font-medium">{{ row.modelName }}</span>
              <span class="og-muted ml-1.5 text-[10px]">{{ row.providerName }}</span>
            </div>
            <div class="flex items-center gap-2 shrink-0">
              <span class="font-semibold">¥{{ formatCny(row.finalCost) }}</span>
              <span
                v-if="row.diffPct !== null"
                :class="row.diffPct <= 0 ? 'og-badge-success' : 'og-badge-warn'"
                class="px-1.5 py-0.5 rounded text-[10px]"
              >
                {{ row.diffPct > 0 ? `+${row.diffPct}%` : `${row.diffPct}%` }}
              </span>
              <span v-else class="og-muted text-[10px]">—</span>
            </div>
          </div>
        </div>
        <div v-else class="og-muted text-[11px]">点击上方模型标签选择最多 3 个模型进行同口径费用对比。</div>
      </div>
    </div>
  </div>
</template>
