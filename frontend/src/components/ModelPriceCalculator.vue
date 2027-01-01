<script setup lang="ts">
import { computed, ref, watch } from 'vue'

const props = defineProps<{
  priceIn: number
  priceOut: number
  priceCacheHit: number
  discountRate: number
  offPeakEnabled: boolean
  offPeakDiscount: number
}>()

const inputK = ref(1000) // 1000K = 1M input tokens
const outputK = ref(200) // 200K output tokens
const cacheHitPct = ref(40) // 40% cached input
const simulateOffPeak = ref(props.offPeakEnabled)

watch(
  () => props.offPeakEnabled,
  (enabled) => {
    simulateOffPeak.value = enabled
  }
)

const calc = computed(() => {
  const inM = Math.max(0, Number(inputK.value) || 0) / 1000
  const outM = Math.max(0, Number(outputK.value) || 0) / 1000
  const hitRatio = Math.min(100, Math.max(0, Number(cacheHitPct.value) || 0)) / 100
  const cachedInM = inM * hitRatio
  const freshInM = inM - cachedInM

  const pIn = Number.isFinite(Number(props.priceIn)) ? Math.max(0, Number(props.priceIn)) : 0
  const pOut = Number.isFinite(Number(props.priceOut)) ? Math.max(0, Number(props.priceOut)) : 0
  const pCache = Number.isFinite(Number(props.priceCacheHit)) ? Math.max(0, Number(props.priceCacheHit)) : 0
  const disc = Number.isFinite(Number(props.discountRate)) && Number(props.discountRate) >= 0 ? Number(props.discountRate) : 1
  const offDisc =
    Number.isFinite(Number(props.offPeakDiscount)) && Number(props.offPeakDiscount) >= 0 ? Number(props.offPeakDiscount) : 1

  const baseCost = inM * pIn + outM * pOut
  const rawWithCache = freshInM * pIn + cachedInM * pCache + outM * pOut
  const effectiveMultiplier = props.offPeakEnabled && simulateOffPeak.value ? disc * offDisc : disc
  const offPeakFold = (disc * offDisc * 10).toFixed(1)
  const finalCost = rawWithCache * effectiveMultiplier
  const saved = Math.max(0, baseCost - finalCost)
  const savedPct = baseCost > 0 ? Math.round((saved / baseCost) * 100) : 0
  return { baseCost, finalCost, saved, savedPct, effectiveMultiplier, offPeakFold }
})
</script>

<template>
  <div class="og-surface border rounded-xl p-4 space-y-3 text-xs">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="font-semibold">实时成本试算器（验证缓存命中与高低峰折扣）</div>
      <label v-if="offPeakEnabled" class="inline-flex items-center gap-1.5 cursor-pointer">
        <input v-model="simulateOffPeak" type="checkbox" />
        <span>按低峰期折上折 ({{ calc.offPeakFold }}折)</span>
      </label>
    </div>

    <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
      <div>
        <label class="block og-muted mb-1">输入量 (K tokens)</label>
        <input v-model.number="inputK" type="number" min="0" step="100" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
      </div>
      <div>
        <label class="block og-muted mb-1">输出量 (K tokens)</label>
        <input v-model.number="outputK" type="number" min="0" step="50" class="og-input w-full border rounded-lg px-2.5 py-1.5 font-mono" />
      </div>
      <div>
        <label class="block og-muted mb-1">缓存命中率 ({{ cacheHitPct }}%)</label>
        <input v-model.number="cacheHitPct" type="range" min="0" max="100" step="5" class="w-full mt-2 cursor-pointer" />
      </div>
    </div>

    <div class="og-card border rounded-lg px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 font-mono og-tabular">
      <div class="flex flex-wrap items-center gap-x-4 gap-y-1">
        <span class="og-muted">原价：¥{{ calc.baseCost.toFixed(4) }}</span>
        <span class="font-semibold text-sm" style="color: var(--og-accent-text)">折后实付：¥{{ calc.finalCost.toFixed(4) }}</span>
      </div>
      <span v-if="calc.saved > 0" class="og-badge-success px-2 py-0.5 rounded">
        节省 ¥{{ calc.saved.toFixed(4) }} (-{{ calc.savedPct }}%)
      </span>
    </div>
  </div>
</template>
