<script setup lang="ts">
import { computed, onUnmounted, ref } from 'vue'
import type { AuditLogItem, PluginTraceItem } from '../api/client'

const props = defineProps<{
  visible: boolean
  logA: AuditLogItem | null
  logB: AuditLogItem | null
}>()

const emit = defineEmits<{
  close: []
  copy: [text: string, label: string]
}>()

const copiedMd = ref(false)
let copiedTimer: ReturnType<typeof setTimeout> | null = null

onUnmounted(() => {
  if (copiedTimer) clearTimeout(copiedTimer)
})

function totalTokensOf(log: AuditLogItem): number {
  return (Number(log.prompt_tokens) || 0) + (Number(log.completion_tokens) || 0)
}

function providerPair(log: AuditLogItem): string {
  const p = log.provider_name || '-'
  const k = log.provider_key_label ? ` / ${log.provider_key_label}` : ''
  return `${p}${k}`
}

function formatSignedDelta(delta: number, unit: string, decimals = 0): string {
  const sign = delta > 0 ? '+' : delta < 0 ? '-' : ''
  const absVal = Math.abs(delta)
  const formatted = decimals > 0 ? absVal.toFixed(decimals) : Math.round(absVal).toLocaleString()
  return `${sign}${formatted}${unit}`
}

function pctDeltaLabel(a: number, b: number): string {
  if (!a || a <= 0) return ''
  const pct = ((b - a) / a) * 100
  if (!Number.isFinite(pct)) return ''
  const sign = pct > 0 ? '+' : ''
  return `${sign}${pct.toFixed(1)}%`
}

function deltaToneClass(delta: number): string {
  if (delta < 0) return 'og-badge-success'
  if (delta > 0) return 'og-badge-danger'
  return 'og-surface border og-muted'
}

interface DeltaKpiCard {
  id: string
  label: string
  valA: string
  valB: string
  deltaText: string
  pctText: string
  toneClass: string
  deltaNum: number
}

const kpiCards = computed<DeltaKpiCard[]>(() => {
  if (!props.logA || !props.logB) return []
  const a = props.logA
  const b = props.logB
  const ttftA = Number(a.ttft_ms) || 0
  const ttftB = Number(b.ttft_ms) || 0
  const totalA = Number(a.total_ms) || 0
  const totalB = Number(b.total_ms) || 0
  const tokA = totalTokensOf(a)
  const tokB = totalTokensOf(b)
  const costA = Number(a.cost_cny) || 0
  const costB = Number(b.cost_cny) || 0

  return [
    {
      id: 'ttft',
      label: 'Δ TTFT (ms)',
      valA: `${ttftA} ms`,
      valB: `${ttftB} ms`,
      deltaText: formatSignedDelta(ttftB - ttftA, ' ms'),
      pctText: pctDeltaLabel(ttftA, ttftB),
      toneClass: deltaToneClass(ttftB - ttftA),
      deltaNum: ttftB - ttftA,
    },
    {
      id: 'total_ms',
      label: 'Δ 总耗时 (ms)',
      valA: `${totalA} ms`,
      valB: `${totalB} ms`,
      deltaText: formatSignedDelta(totalB - totalA, ' ms'),
      pctText: pctDeltaLabel(totalA, totalB),
      toneClass: deltaToneClass(totalB - totalA),
      deltaNum: totalB - totalA,
    },
    {
      id: 'tokens',
      label: 'Δ 总 Token',
      valA: tokA.toLocaleString(),
      valB: tokB.toLocaleString(),
      deltaText: formatSignedDelta(tokB - tokA, ''),
      pctText: pctDeltaLabel(tokA, tokB),
      toneClass: deltaToneClass(tokB - tokA),
      deltaNum: tokB - tokA,
    },
    {
      id: 'cost',
      label: 'Δ 费用 (CNY)',
      valA: `¥${costA.toFixed(4)}`,
      valB: `¥${costB.toFixed(4)}`,
      deltaText: formatSignedDelta(costB - costA, ' ¥', 4).replace(/([+-]?)([\d.]+)\s¥/, '$1¥$2'),
      pctText: pctDeltaLabel(costA, costB),
      toneClass: deltaToneClass(costB - costA),
      deltaNum: costB - costA,
    },
  ]
})

interface ContextCompareRow {
  key: string
  label: string
  valA: string
  valB: string
  differs: boolean
  isStatus?: boolean
}

const contextRows = computed<ContextCompareRow[]>(() => {
  if (!props.logA || !props.logB) return []
  const a = props.logA
  const b = props.logB
  const rawRows: { key: string; label: string; valA: string; valB: string; isStatus?: boolean }[] = [
    { key: 'status_code', label: 'HTTP 状态码', valA: String(a.status_code), valB: String(b.status_code), isStatus: true },
    { key: 'logical_model', label: '逻辑模型', valA: a.logical_model || '-', valB: b.logical_model || '-' },
    { key: 'provider', label: '上游供应商 / Key', valA: providerPair(a), valB: providerPair(b) },
    { key: 'key_value', label: '应用凭证 (App Key)', valA: a.key_value || '-', valB: b.key_value || '-' },
    { key: 'department', label: '所属部门', valA: a.department || '-', valB: b.department || '-' },
    { key: 'caller_user', label: '终端调用人', valA: a.caller_user || '-', valB: b.caller_user || '-' },
  ]
  return rawRows.map((r) => ({ ...r, differs: r.valA !== r.valB }))
})

const differingFieldCount = computed(() => contextRows.value.filter((r) => r.differs).length)

const tagsDiff = computed(() => {
  const setA = new Set<string>(props.logA?.tags || [])
  const setB = new Set<string>(props.logB?.tags || [])
  const onlyA: string[] = []
  const shared: string[] = []
  const onlyB: string[] = []
  for (const t of setA) {
    if (setB.has(t)) shared.push(t)
    else onlyA.push(t)
  }
  for (const t of setB) {
    if (!setA.has(t)) onlyB.push(t)
  }
  return { onlyA, shared, onlyB }
})

interface AlignedTraceRow {
  plugin: string
  phase: string
  a: PluginTraceItem | null
  b: PluginTraceItem | null
  statusDiffers: boolean
  deltaMs: number | null
}

const alignedTraces = computed<AlignedTraceRow[]>(() => {
  const listA = props.logA?.plugin_trace || []
  const listB = props.logB?.plugin_trace || []
  const mapA = new Map<string, PluginTraceItem>()
  const mapB = new Map<string, PluginTraceItem>()
  const order: string[] = []
  for (const item of listA) {
    if (!mapA.has(item.plugin)) {
      mapA.set(item.plugin, item)
      order.push(item.plugin)
    }
  }
  for (const item of listB) {
    if (!mapB.has(item.plugin)) {
      mapB.set(item.plugin, item)
      if (!mapA.has(item.plugin)) order.push(item.plugin)
    }
  }
  return order.map((plugin) => {
    const a = mapA.get(plugin) ?? null
    const b = mapB.get(plugin) ?? null
    const statusDiffers = (a?.status ?? 'missing') !== (b?.status ?? 'missing')
    const deltaMs = a && b ? Math.round((Number(b.duration_ms) || 0) - (Number(a.duration_ms) || 0)) : null
    return {
      plugin,
      phase: a?.phase || b?.phase || 'pre',
      a,
      b,
      statusDiffers,
      deltaMs,
    }
  })
})

function statusBadgeClass(codeStr: string): string {
  const code = Number(codeStr)
  if (code >= 200 && code < 300) return 'og-badge-success'
  if (code >= 400 && code < 500) return 'og-badge-warn'
  if (code >= 500) return 'og-badge-danger'
  return 'og-surface border og-muted'
}

function traceStatusBadgeClass(status?: string): string {
  if (status === 'ok') return 'og-badge-success'
  if (status === 'warn') return 'og-badge-warn'
  if (status === 'error') return 'og-badge-danger'
  return 'og-surface border og-muted'
}

function buildMarkdownSummary(): string {
  if (!props.logA || !props.logB) return ''
  const a = props.logA
  const b = props.logB
  const lines: string[] = [
    `### OmniGate 审计日志 A/B 对比结论`,
    ``,
    `- **基准请求 A**: \`${a.request_id}\` (#${a.id}, HTTP ${a.status_code}, 模型 \`${a.logical_model}\`)`,
    `- **对比请求 B**: \`${b.request_id}\` (#${b.id}, HTTP ${b.status_code}, 模型 \`${b.logical_model}\`)`,
    ``,
    `#### 核心性能与成本差值 (B - A)`,
    `| 指标 | 请求 A | 请求 B | 差值 (Δ) |`,
    `| --- | ---: | ---: | ---: |`,
    ...kpiCards.value.map(
      (k) => `| ${k.label} | ${k.valA} | ${k.valB} | ${k.deltaText}${k.pctText ? ` (${k.pctText})` : ''} |`
    ),
    ``,
    `#### 路由与上下文差异`,
    `| 字段 | 请求 A | 请求 B | 状态 |`,
    `| --- | --- | --- | --- |`,
    ...contextRows.value.map((r) => `| ${r.label} | ${r.valA} | ${r.valB} | ${r.differs ? '有差异' : '一致'} |`),
    ``,
    `#### 标签差异`,
    `- 仅 A：${tagsDiff.value.onlyA.length ? tagsDiff.value.onlyA.join(', ') : '无'}`,
    `- 共有：${tagsDiff.value.shared.length ? tagsDiff.value.shared.join(', ') : '无'}`,
    `- 仅 B：${tagsDiff.value.onlyB.length ? tagsDiff.value.onlyB.join(', ') : '无'}`,
  ]
  if (alignedTraces.value.length) {
    lines.push(
      ``,
      `#### 插件执行轨迹对比`,
      `| 插件 | A 状态 / 耗时 | B 状态 / 耗时 | Δ 耗时 |`,
      `| --- | --- | --- | ---: |`,
      ...alignedTraces.value.map((tr) => {
        const aCol = tr.a ? `${tr.a.status} (${tr.a.duration_ms}ms)` : '未执行'
        const bCol = tr.b ? `${tr.b.status} (${tr.b.duration_ms}ms)` : '未执行'
        const dCol = tr.deltaMs === null ? '-' : formatSignedDelta(tr.deltaMs, 'ms')
        return `| \`${tr.plugin}\` | ${aCol} | ${bCol} | ${dCol} |`
      })
    )
  }
  return lines.join('\n')
}

function copyMarkdown() {
  const md = buildMarkdownSummary()
  if (!md) return
  emit('copy', md, 'Markdown 对比结论')
  copiedMd.value = true
  if (copiedTimer) clearTimeout(copiedTimer)
  copiedTimer = setTimeout(() => {
    copiedMd.value = false
    copiedTimer = null
  }, 1600)
}

defineExpose({
  requestClose: () => emit('close'),
})
</script>

<template>
  <div
    v-if="visible && logA && logB"
    @click.self="$emit('close')"
    role="dialog"
    aria-modal="true"
    aria-labelledby="og-log-compare-title"
    class="fixed inset-0 z-50 flex items-center justify-center og-backdrop p-3 sm:p-5 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-4xl w-full max-h-[88vh] flex flex-col overflow-hidden">
      <!-- Header -->
      <div class="px-5 py-4 border-b og-border flex items-start justify-between gap-3 shrink-0">
        <div class="min-w-0 space-y-1">
          <div class="flex items-center gap-2 flex-wrap">
            <h3 id="og-log-compare-title" class="font-semibold text-sm">请求链路 A/B 对比分析</h3>
            <span v-if="differingFieldCount > 0" class="og-badge-warn px-2 py-0.5 rounded-full text-[10px] font-medium">
              {{ differingFieldCount }} 项上下文存在差异
            </span>
            <span v-else class="og-badge-success px-2 py-0.5 rounded-full text-[10px] font-medium">
              路由与上下文完全一致
            </span>
          </div>
          <div class="flex flex-wrap items-center gap-2 font-mono text-[11px] og-muted">
            <span class="og-badge-accent px-1.5 py-0.5 rounded text-[10px] font-semibold">A</span>
            <span class="truncate max-w-[200px]" :title="logA.request_id">{{ logA.request_id }}</span>
            <span>vs</span>
            <span class="og-badge-violet px-1.5 py-0.5 rounded text-[10px] font-semibold">B</span>
            <span class="truncate max-w-[200px]" :title="logB.request_id">{{ logB.request_id }}</span>
          </div>
        </div>
        <button type="button" aria-label="关闭请求对比" @click="$emit('close')" class="og-icon-btn">✕</button>
      </div>

      <!-- Body -->
      <div class="p-5 overflow-y-auto flex-1 space-y-4">
        <!-- Top Delta KPI Cards -->
        <div class="grid grid-cols-2 lg:grid-cols-4 gap-2.5 og-tabular">
          <div v-for="k in kpiCards" :key="k.id" class="og-surface border rounded-xl p-3 space-y-1.5">
            <div class="flex items-center justify-between gap-1">
              <span class="og-muted text-[11px] font-medium">{{ k.label }}</span>
              <span v-if="k.pctText" :class="k.toneClass" class="px-1.5 py-0 rounded font-mono text-[10px]">
                {{ k.pctText }}
              </span>
            </div>
            <div class="flex items-baseline gap-1.5">
              <span
                class="font-mono text-base font-bold"
                :style="
                  k.deltaNum < 0
                    ? 'color: var(--og-success-text)'
                    : k.deltaNum > 0
                      ? 'color: var(--og-danger-text)'
                      : 'color: var(--og-text)'
                "
              >
                {{ k.deltaText }}
              </span>
            </div>
            <div class="flex items-center justify-between gap-1 text-[10px] font-mono og-muted pt-1 border-t og-border">
              <span>A: {{ k.valA }}</span>
              <span>B: {{ k.valB }}</span>
            </div>
          </div>
        </div>

        <!-- Routing & Context Comparison -->
        <div class="og-card border rounded-xl overflow-hidden">
          <div class="px-3.5 py-2 og-surface border-b og-border flex items-center justify-between">
            <span class="font-semibold">路由与调用上下文对比</span>
            <span class="og-muted text-[11px]">高亮行表示 A 与 B 存在差异</span>
          </div>
          <div class="overflow-x-auto">
            <table class="w-full text-left border-collapse">
              <thead>
                <tr class="og-surface border-b og-border og-muted">
                  <th class="px-3.5 py-2 font-medium w-40">维度</th>
                  <th class="px-3.5 py-2 font-medium">
                    <span class="og-badge-accent px-1.5 py-0 rounded font-mono text-[10px] mr-1">A</span>基准请求
                  </th>
                  <th class="px-3.5 py-2 font-medium">
                    <span class="og-badge-violet px-1.5 py-0 rounded font-mono text-[10px] mr-1">B</span>对比请求
                  </th>
                </tr>
              </thead>
              <tbody class="divide-y og-border">
                <tr
                  v-for="row in contextRows"
                  :key="row.key"
                  :style="
                    row.differs
                      ? 'background-color: color-mix(in srgb, var(--og-warn-soft) 55%, transparent)'
                      : ''
                  "
                >
                  <td class="px-3.5 py-2 font-medium whitespace-nowrap">
                    <div class="flex items-center gap-1.5">
                      <span>{{ row.label }}</span>
                      <span v-if="row.differs" class="og-badge-warn px-1 py-0 rounded text-[9px] font-semibold">差异</span>
                    </div>
                  </td>
                  <td class="px-3.5 py-2 font-mono break-all">
                    <span v-if="row.isStatus" :class="statusBadgeClass(row.valA)" class="px-1.5 py-0.5 rounded font-semibold">
                      {{ row.valA }}
                    </span>
                    <span v-else>{{ row.valA }}</span>
                  </td>
                  <td class="px-3.5 py-2 font-mono break-all">
                    <span v-if="row.isStatus" :class="statusBadgeClass(row.valB)" class="px-1.5 py-0.5 rounded font-semibold">
                      {{ row.valB }}
                    </span>
                    <span v-else :class="row.differs ? 'font-semibold' : ''">{{ row.valB }}</span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>

        <!-- Tags Diff -->
        <div class="og-surface border rounded-xl p-3.5 space-y-2">
          <div class="font-semibold">请求标签差异 (Tags Diff)</div>
          <div class="grid grid-cols-1 md:grid-cols-3 gap-2.5">
            <div class="og-card border rounded-lg p-2.5 space-y-1.5">
              <div class="text-[11px] font-medium flex items-center justify-between">
                <span style="color: var(--og-accent-text)">仅 A 拥有</span>
                <span class="font-mono og-muted og-tabular">{{ tagsDiff.onlyA.length }}</span>
              </div>
              <div v-if="tagsDiff.onlyA.length" class="flex flex-wrap gap-1">
                <span v-for="t in tagsDiff.onlyA" :key="t" class="og-badge-accent px-1.5 py-0.5 rounded font-mono text-[10px]">
                  {{ t }}
                </span>
              </div>
              <div v-else class="og-muted text-[11px]">无</div>
            </div>

            <div class="og-card border rounded-lg p-2.5 space-y-1.5">
              <div class="text-[11px] font-medium flex items-center justify-between">
                <span style="color: var(--og-success-text)">A / B 共有</span>
                <span class="font-mono og-muted og-tabular">{{ tagsDiff.shared.length }}</span>
              </div>
              <div v-if="tagsDiff.shared.length" class="flex flex-wrap gap-1">
                <span v-for="t in tagsDiff.shared" :key="t" class="og-badge-success px-1.5 py-0.5 rounded font-mono text-[10px]">
                  {{ t }}
                </span>
              </div>
              <div v-else class="og-muted text-[11px]">无</div>
            </div>

            <div class="og-card border rounded-lg p-2.5 space-y-1.5">
              <div class="text-[11px] font-medium flex items-center justify-between">
                <span style="color: var(--og-violet-text)">仅 B 拥有</span>
                <span class="font-mono og-muted og-tabular">{{ tagsDiff.onlyB.length }}</span>
              </div>
              <div v-if="tagsDiff.onlyB.length" class="flex flex-wrap gap-1">
                <span v-for="t in tagsDiff.onlyB" :key="t" class="og-badge-violet px-1.5 py-0.5 rounded font-mono text-[10px]">
                  {{ t }}
                </span>
              </div>
              <div v-else class="og-muted text-[11px]">无</div>
            </div>
          </div>
        </div>

        <!-- Aligned Plugin Trace Comparison -->
        <div class="og-card border rounded-xl overflow-hidden">
          <div class="px-3.5 py-2 og-surface border-b og-border flex items-center justify-between">
            <span class="font-semibold">插件执行轨迹对齐对比 ({{ alignedTraces.length }})</span>
            <span class="og-muted text-[11px]">按插件名逐项对齐状态、耗时与明细</span>
          </div>
          <div v-if="!alignedTraces.length" class="p-5 text-center og-muted">两条日志均无插件轨迹记录</div>
          <div v-else class="overflow-x-auto">
            <table class="w-full text-left border-collapse">
              <thead>
                <tr class="og-surface border-b og-border og-muted">
                  <th class="px-3 py-2 font-medium w-44">插件</th>
                  <th class="px-3 py-2 font-medium">请求 A（状态 / 耗时 / 明细）</th>
                  <th class="px-3 py-2 font-medium">请求 B（状态 / 耗时 / 明细）</th>
                  <th class="px-3 py-2 font-medium text-right w-20">Δ 耗时</th>
                </tr>
              </thead>
              <tbody class="divide-y og-border og-tabular">
                <tr
                  v-for="tr in alignedTraces"
                  :key="tr.plugin"
                  :style="
                    tr.statusDiffers
                      ? 'background-color: color-mix(in srgb, var(--og-warn-soft) 45%, transparent)'
                      : ''
                  "
                >
                  <td class="px-3 py-2 align-top">
                    <div class="font-mono font-semibold break-all">{{ tr.plugin }}</div>
                    <div class="flex items-center gap-1 mt-0.5">
                      <span class="og-badge-info px-1 py-0 rounded font-mono text-[9px]">{{ tr.phase }}</span>
                      <span v-if="tr.statusDiffers" class="og-badge-warn px-1 py-0 rounded text-[9px]">状态差异</span>
                    </div>
                  </td>
                  <td class="px-3 py-2 align-top">
                    <template v-if="tr.a">
                      <div class="flex items-center gap-1.5 mb-0.5">
                        <span :class="traceStatusBadgeClass(tr.a.status)" class="px-1.5 py-0 rounded font-mono text-[10px]">
                          {{ tr.a.status }}
                        </span>
                        <span class="font-mono text-[11px] og-muted">{{ tr.a.duration_ms }}ms</span>
                      </div>
                      <div class="text-[11px] og-muted break-words leading-snug">{{ tr.a.detail || '-' }}</div>
                    </template>
                    <span v-else class="og-muted italic">未执行</span>
                  </td>
                  <td class="px-3 py-2 align-top">
                    <template v-if="tr.b">
                      <div class="flex items-center gap-1.5 mb-0.5">
                        <span :class="traceStatusBadgeClass(tr.b.status)" class="px-1.5 py-0 rounded font-mono text-[10px]">
                          {{ tr.b.status }}
                        </span>
                        <span class="font-mono text-[11px] og-muted">{{ tr.b.duration_ms }}ms</span>
                      </div>
                      <div class="text-[11px] og-muted break-words leading-snug">{{ tr.b.detail || '-' }}</div>
                    </template>
                    <span v-else class="og-muted italic">未执行</span>
                  </td>
                  <td class="px-3 py-2 align-top text-right font-mono whitespace-nowrap">
                    <span
                      v-if="tr.deltaMs !== null"
                      :style="
                        tr.deltaMs < 0
                          ? 'color: var(--og-success-text)'
                          : tr.deltaMs > 0
                            ? 'color: var(--og-danger-text)'
                            : 'color: var(--og-muted)'
                      "
                      class="font-semibold"
                    >
                      {{ formatSignedDelta(tr.deltaMs, 'ms') }}
                    </span>
                    <span v-else class="og-muted">-</span>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>

      <!-- Footer -->
      <div class="px-5 py-3.5 border-t og-border flex flex-wrap items-center justify-between gap-2 shrink-0">
        <span class="og-muted text-[11px]">绿色负值表示 B 相对 A 更省时/省费，红色正值表示上升</span>
        <div class="flex items-center gap-2">
          <button
            type="button"
            @click="copyMarkdown"
            class="og-btn-ghost px-3.5 py-1.5 rounded-lg border font-medium cursor-pointer"
            :style="copiedMd ? 'color: var(--og-success-text)' : ''"
          >
            {{ copiedMd ? '✓ 已复制 Markdown 对比结论' : '复制 Markdown 对比结论' }}
          </button>
          <button type="button" @click="$emit('close')" class="og-btn-primary px-4 py-1.5 rounded-lg font-medium cursor-pointer">
            关闭
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
