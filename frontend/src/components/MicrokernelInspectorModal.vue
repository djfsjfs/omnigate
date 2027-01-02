<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import {
  api,
  type DataPlaneContractSnapshot,
  type InboundProtocolItem,
  type KernelStatusSnapshot,
  type PluginItem,
  type PluginStageSpec,
} from '../api/client'

const props = defineProps<{
  isSuperAdmin: boolean
  gatewayOrigin: string
  plugins?: PluginItem[]
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'copy', text: string, label: string): void
  (e: 'open-plugin', plugin: PluginItem): void
}>()

const activeTab = ref<'stages' | 'protocols' | 'contract'>('stages')
const loading = ref(false)
const errorMsg = ref('')

const stages = ref<PluginStageSpec[]>([])
const kernel = ref<KernelStatusSnapshot | null>(null)
const protocols = ref<InboundProtocolItem[]>([])
const contract = ref<DataPlaneContractSnapshot | null>(null)
const contractLoading = ref(false)
const contractError = ref('')
const showRawContractJson = ref(false)

const closeBtnRef = ref<HTMLButtonElement | null>(null)
let prevFocusedEl: HTMLElement | null = null

const INVARIANT_LABELS: Record<string, { title: string; desc: string }> = {
  locked_6_stage_order: {
    title: '6 阶段锁定顺序',
    desc: 'Auth → Guard → Cache → Route → Stream → Billing 阶段顺序在内核锁死，杜绝跨阶段越界误排。',
  },
  atomic_concurrency_slot_release: {
    title: '并发槽原子释放',
    desc: '前置拦截、上游报错或异常退出均在 finally 强制释放应用并发槽，防止并发泄漏。',
  },
  two_phase_budget_reservation: {
    title: '两阶段预算预占与核销',
    desc: '请求前原子预占估算额度，完成后按实际费用核销并退回差额，防并发击穿硬上限。',
  },
  shielded_499_disconnect_settlement: {
    title: '499 断连托管结算',
    desc: '流式/WebSocket 客户端中途断开时通过 asyncio.shield 后台完成落账与审计，不丢单。',
  },
}

const STAGE_BADGE_MAP: Record<string, string> = {
  indigo: 'og-badge-accent',
  cyan: 'og-badge-info',
  amber: 'og-badge-warn',
  emerald: 'og-badge-success',
  rose: 'og-badge-danger',
  violet: 'og-badge-violet',
}

const preStages = computed(() =>
  [...stages.value].filter((s) => s.phase === 'pre').sort((a, b) => a.order - b.order)
)

const postStages = computed(() =>
  [...stages.value].filter((s) => s.phase === 'post').sort((a, b) => a.order - b.order)
)

const pluginsByStageId = computed<Record<string, PluginItem[]>>(() => {
  const map: Record<string, PluginItem[]> = {}
  const list = props.plugins || []
  for (const st of stages.value) {
    const matched = list
      .filter((p) => {
        if (p.stage) return p.stage === st.id
        if (p.stage_order !== undefined) return p.stage_order === st.order
        return p.phase === st.phase && p.priority >= st.priority_min && p.priority <= st.priority_max
      })
      .sort((a, b) => a.priority - b.priority)
    map[st.id] = matched
  }
  return map
})

const redisContractPretty = computed(() => {
  if (!contract.value) return '{}'
  try {
    return JSON.stringify(contract.value.redis_contract, null, 2)
  } catch {
    return '{}'
  }
})

const asyncTasksContractPretty = computed(() => {
  if (!contract.value) return '{}'
  try {
    return JSON.stringify(contract.value.async_tasks_contract, null, 2)
  } catch {
    return '{}'
  }
})

const contractJsonPretty = computed(() => {
  if (!contract.value) return '{}'
  try {
    return JSON.stringify(contract.value, null, 2)
  } catch {
    return '{}'
  }
})

function formatByteSize(text: string): string {
  const bytes = new Blob([text]).size
  if (bytes < 1024) return `${bytes} B`
  return `${(bytes / 1024).toFixed(1)} KB`
}

function fullEndpointUrl(ep: string, transport: string): string {
  const origin = (props.gatewayOrigin || (typeof window !== 'undefined' ? window.location.origin : 'http://127.0.0.1:8081')).replace(/\/+$/, '')
  if (transport === 'websocket') {
    return origin.replace(/^https:\/\//i, 'wss://').replace(/^http:\/\//i, 'ws://') + ep
  }
  return origin + ep
}

function buildProtocolCurl(p: InboundProtocolItem, ep: string): string {
  const url = fullEndpointUrl(ep, p.transport)
  if (ep.includes('{task_id}')) {
    return `curl -X GET "${url.replace('{task_id}', 'og_task_xxx')}" \\\n  -H "Authorization: Bearer sk-omni-your-app-key"`
  }
  if (ep.includes('transcriptions')) {
    return `curl -X POST "${url}" \\\n  -H "Authorization: Bearer sk-omni-your-app-key" \\\n  -F "model=whisper-1" -F "file=@sample.wav"`
  }
  if (ep.includes('embeddings')) {
    return `curl -X POST "${url}" \\\n  -H "Content-Type: application/json" \\\n  -H "Authorization: Bearer sk-omni-your-app-key" \\\n  -d '{"model":"text-embedding-3-small","input":"Hello OmniGate"}'`
  }
  if (ep.includes('images')) {
    return `curl -X POST "${url}" \\\n  -H "Content-Type: application/json" \\\n  -H "Authorization: Bearer sk-omni-your-app-key" \\\n  -d '{"model":"dall-e-3","prompt":"Cyberpunk skyline","n":1,"size":"1024x1024"}'`
  }
  if (ep.includes('videos')) {
    return `curl -X POST "${url}" \\\n  -H "Content-Type: application/json" \\\n  -H "Authorization: Bearer sk-omni-your-app-key" \\\n  -d '{"model":"vidu-img2video","prompt":"Sunrise over snow mountains","duration":5}'`
  }
  if (ep.includes('speech')) {
    return `curl -X POST "${url}" \\\n  -H "Content-Type: application/json" \\\n  -H "Authorization: Bearer sk-omni-your-app-key" \\\n  -d '{"model":"tts-1","input":"Hello OmniGate","voice":"alloy"}' --output speech.mp3`
  }
  if (ep.includes('messages')) {
    return `curl -X POST "${url}" \\\n  -H "Content-Type: application/json" \\\n  -H "x-api-key: sk-omni-your-app-key" \\\n  -H "anthropic-version: 2023-06-01" \\\n  -d '{"model":"claude-sonnet-4","max_tokens":512,"messages":[{"role":"user","content":"Hello"}]}'`
  }
  if (ep.includes('responses')) {
    return `curl -X POST "${url}" \\\n  -H "Content-Type: application/json" \\\n  -H "Authorization: Bearer sk-omni-your-app-key" \\\n  -d '{"model":"gpt-4o-mini","input":"Hello OmniGate"}'`
  }
  return `curl -X POST "${url}" \\\n  -H "Content-Type: application/json" \\\n  -H "Authorization: Bearer sk-omni-your-app-key" \\\n  -d '{"model":"chat-fast","messages":[{"role":"user","content":"Hello OmniGate"}]}'`
}

function downloadContractJson() {
  if (!contract.value) return
  const filename = `omnigate-dataplane-contract-${contract.value.revision}.json`
  const blob = new Blob([contractJsonPretty.value], { type: 'application/json;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  URL.revokeObjectURL(url)
}

async function loadCoreData() {
  loading.value = true
  errorMsg.value = ''
  try {
    const [stRes, prRes] = await Promise.all([api.getPluginStages(), api.getInboundProtocols()])
    stages.value = stRes.stages || []
    kernel.value = stRes.kernel || null
    protocols.value = prRes.protocols || []
  } catch (e: unknown) {
    errorMsg.value = e instanceof Error ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

async function loadContract(force = false) {
  if (!props.isSuperAdmin) return
  if (contract.value && !force) return
  contractLoading.value = true
  contractError.value = ''
  try {
    contract.value = await api.getDataplaneContract()
  } catch (e: unknown) {
    contractError.value = e instanceof Error ? e.message : String(e)
  } finally {
    contractLoading.value = false
  }
}

function selectTab(tab: 'stages' | 'protocols' | 'contract') {
  activeTab.value = tab
  if (tab === 'contract') {
    loadContract(false)
  }
}

onMounted(() => {
  prevFocusedEl = document.activeElement instanceof HTMLElement ? document.activeElement : null
  nextTick(() => closeBtnRef.value?.focus())
  loadCoreData()
})

onUnmounted(() => {
  prevFocusedEl?.focus?.()
})
</script>

<template>
  <div
    @click.self="$emit('close')"
    role="dialog"
    aria-modal="true"
    aria-labelledby="og-mk-inspector-title"
    class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/50 backdrop-blur-[3px] p-4 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-4xl w-full max-h-[86vh] flex flex-col overflow-hidden shadow-2xl">
      <!-- Header -->
      <div class="px-5 py-4 border-b og-border flex items-start justify-between gap-3 shrink-0">
        <div class="space-y-2">
          <div class="flex items-center gap-2 flex-wrap">
            <h3 id="og-mk-inspector-title" class="font-semibold text-sm">微内核架构、入站协议与数据面契约</h3>
            <span class="og-badge-accent px-2 py-0.5 rounded-full font-mono text-[10px]">Phase 1 Microkernel</span>
          </div>
          <div role="tablist" aria-label="微内核检视视图" class="inline-flex items-center gap-1 p-0.5 rounded-lg og-surface border">
            <button
              type="button"
              role="tab"
              :aria-selected="activeTab === 'stages'"
              @click="selectTab('stages')"
              :class="activeTab === 'stages' ? 'og-seg-active' : 'og-muted hover:opacity-90'"
              class="px-3 py-1 rounded-md font-medium cursor-pointer transition"
            >
              6 阶段微内核 ({{ stages.length || 6 }})
            </button>
            <button
              type="button"
              role="tab"
              :aria-selected="activeTab === 'protocols'"
              @click="selectTab('protocols')"
              :class="activeTab === 'protocols' ? 'og-seg-active' : 'og-muted hover:opacity-90'"
              class="px-3 py-1 rounded-md font-medium cursor-pointer transition"
            >
              入站协议注册表 ({{ protocols.length }})
            </button>
            <button
              v-if="isSuperAdmin"
              type="button"
              role="tab"
              :aria-selected="activeTab === 'contract'"
              @click="selectTab('contract')"
              :class="activeTab === 'contract' ? 'og-seg-active' : 'og-muted hover:opacity-90'"
              class="px-3 py-1 rounded-md font-medium cursor-pointer transition"
            >
              阶段 2 数据面契约 v1
            </button>
          </div>
        </div>
        <button ref="closeBtnRef" type="button" aria-label="关闭" @click="$emit('close')" class="og-icon-btn">✕</button>
      </div>

      <!-- Body -->
      <div role="tabpanel" class="p-5 overflow-y-auto flex-1 space-y-4">
        <!-- Skeleton placeholders while loading core data (UI-03) -->
        <div v-if="loading" class="space-y-4">
          <div class="og-surface border rounded-xl p-4 space-y-3">
            <div class="og-skeleton h-4 w-56 rounded" />
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
              <div v-for="n in 4" :key="'inv-sk-' + n" class="og-card border rounded-lg p-3 space-y-2">
                <div class="og-skeleton h-3.5 w-32 rounded" />
                <div class="og-skeleton h-3 w-full rounded" />
              </div>
            </div>
          </div>
          <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
            <div v-for="n in 6" :key="'st-sk-' + n" class="og-card border rounded-xl p-3.5 space-y-2">
              <div class="og-skeleton h-4 w-40 rounded" />
              <div class="og-skeleton h-3 w-full rounded" />
              <div class="og-skeleton h-3 w-2/3 rounded" />
            </div>
          </div>
        </div>
        <div v-else-if="errorMsg" class="og-badge-danger rounded-xl px-4 py-3">{{ errorMsg }}</div>

        <!-- TAB 1: 6-Stage Pipeline & Kernel Invariants -->
        <template v-else-if="activeTab === 'stages'">
          <div v-if="kernel" class="og-surface border rounded-xl p-4 space-y-3">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="font-semibold flex items-center gap-2">
                <svg class="w-3.5 h-3.5 shrink-0" style="color: var(--og-accent-text)" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <rect x="3" y="11" width="18" height="11" rx="2" ry="2" />
                  <path d="M7 11V7a5 5 0 0 1 10 0v4" />
                </svg>
                <span>微内核刚性不变量（Kernel Invariants）</span>
                <span class="og-badge-success px-2 py-0.5 rounded-full text-[10px]">不可绕过</span>
              </div>
              <span class="font-mono og-tabular og-muted text-[11px]">
                托管中后台结算任务：{{ kernel.pending_finalize_tasks }}
              </span>
            </div>
            <div class="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
              <div
                v-for="inv in kernel.invariants"
                :key="inv"
                class="og-card border rounded-lg p-3 space-y-1"
              >
                <div class="font-semibold flex items-center justify-between gap-2">
                  <span class="truncate">{{ INVARIANT_LABELS[inv]?.title || inv }}</span>
                  <span class="font-mono text-[10px] og-muted truncate max-w-[160px] shrink-0" :title="inv">{{ inv }}</span>
                </div>
                <div class="og-muted leading-relaxed text-[11px]">
                  {{ INVARIANT_LABELS[inv]?.desc || '内核级强制保障项。' }}
                </div>
              </div>
            </div>
          </div>

          <!-- Compact 6-stage visual pipeline summary bar (UI-03) -->
          <div v-if="stages.length" class="og-surface border rounded-xl px-3.5 py-2.5 overflow-x-auto">
            <div class="flex items-center gap-1.5 whitespace-nowrap text-[11px]">
              <template v-for="(st, idx) in preStages" :key="'bar-pre-' + st.id">
                <span :class="STAGE_BADGE_MAP[st.color] || 'og-badge-accent'" class="px-2 py-0.5 rounded-md font-mono font-semibold">
                  S{{ st.order }} {{ st.short_title || st.title }}
                </span>
                <span v-if="idx < preStages.length - 1" class="og-muted">→</span>
              </template>

              <span class="og-muted mx-1">|</span>
              <span class="og-card border px-2.5 py-0.5 rounded-md font-semibold">上游模型</span>
              <span class="og-muted mx-1">|</span>

              <template v-for="(st, idx) in postStages" :key="'bar-post-' + st.id">
                <span :class="STAGE_BADGE_MAP[st.color] || 'og-badge-accent'" class="px-2 py-0.5 rounded-md font-mono font-semibold">
                  S{{ st.order }} {{ st.short_title || st.title }}
                </span>
                <span v-if="idx < postStages.length - 1" class="og-muted">→</span>
              </template>
            </div>
          </div>

          <div class="space-y-2.5">
            <div class="font-semibold">锁定执行阶段契约（跨阶段顺序锁死，阶段内可自由排序与热插拔）</div>
            <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
              <div
                v-for="st in stages"
                :key="st.id"
                class="og-card border rounded-xl p-3.5 space-y-2"
              >
                <div class="flex items-center justify-between gap-2">
                  <div class="flex items-center gap-2 min-w-0">
                    <span :class="STAGE_BADGE_MAP[st.color] || 'og-badge-accent'" class="px-2 py-0.5 rounded font-mono text-[10px] font-semibold shrink-0">
                      S{{ st.order }}
                    </span>
                    <span class="font-semibold truncate">{{ st.title }}</span>
                  </div>
                  <div class="flex items-center gap-1.5 shrink-0 font-mono text-[10px]">
                    <span class="og-surface border px-1.5 py-0.5 rounded og-muted og-tabular">P{{ st.priority_min }}~P{{ st.priority_max }}</span>
                    <span :class="st.phase === 'pre' ? 'og-badge-accent' : 'og-badge-success'" class="px-1.5 py-0.5 rounded">
                      {{ st.phase === 'pre' ? '前置' : '后置' }}
                    </span>
                  </div>
                </div>
                <div class="og-muted leading-relaxed text-[11px]">{{ st.description }}</div>

                <!-- Mounted plugins for this stage (UE-09) -->
                <div v-if="plugins !== undefined" class="pt-1.5 border-t og-border flex flex-wrap items-center gap-1.5">
                  <button
                    v-for="pl in pluginsByStageId[st.id] || []"
                    :key="pl.name"
                    type="button"
                    @click="$emit('open-plugin', pl)"
                    :title="`点击跳转配置插件：${pl.title || pl.name}（${pl.enabled ? '已启用' : '已停用'}）`"
                    class="og-surface og-row-hover border rounded-md px-2 py-0.5 text-[10px] inline-flex items-center gap-1.5 cursor-pointer transition"
                  >
                    <span
                      class="w-1.5 h-1.5 rounded-full shrink-0"
                      :style="{ backgroundColor: pl.enabled ? 'var(--og-success-text)' : 'var(--og-border-strong)' }"
                    />
                    <span class="font-mono og-tabular og-muted">P{{ pl.priority }}</span>
                    <span class="font-medium truncate max-w-[140px]">{{ pl.title || pl.name }}</span>
                  </button>
                  <span v-if="!(pluginsByStageId[st.id] || []).length" class="text-[10px] og-muted">
                    当前阶段无挂载插件
                  </span>
                </div>
              </div>
            </div>
          </div>
        </template>

        <!-- TAB 2: Inbound Protocol Registry -->
        <template v-else-if="activeTab === 'protocols'">
          <div class="og-surface border rounded-xl px-4 py-3 flex flex-wrap items-center justify-between gap-2 text-[11px]">
            <span class="og-muted">
              内置协议与通过 <code class="font-mono">plugins_ext/*.py</code> 热加载的自定义入站协议均在此统一注册；外部协议自动挂载于
              <code class="font-mono">POST /v1/protocols/&lt;name&gt;</code>。
            </span>
            <button type="button" @click="loadCoreData" class="og-btn-ghost border px-2.5 py-1 rounded-lg cursor-pointer shrink-0">
              刷新列表
            </button>
          </div>

          <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
            <div
              v-for="p in protocols"
              :key="p.name"
              class="og-card border rounded-xl p-4 space-y-2.5"
            >
              <div class="flex items-start justify-between gap-2">
                <div class="min-w-0">
                  <div class="font-semibold flex items-center gap-1.5 flex-wrap">
                    <span>{{ p.title }}</span>
                    <span v-if="p.is_external" class="og-badge-warn px-1.5 py-0.5 rounded text-[10px]">外部热加载</span>
                  </div>
                  <div class="font-mono og-muted text-[11px] mt-0.5">{{ p.name }} · {{ p.protocol_family }}</div>
                </div>
                <div class="flex items-center gap-1 shrink-0 text-[10px] font-mono">
                  <span class="og-badge-accent px-1.5 py-0.5 rounded uppercase">{{ p.transport }}</span>
                  <span v-if="p.streaming_supported" class="og-badge-success px-1.5 py-0.5 rounded">SSE/流式</span>
                  <span v-if="p.multimodal_supported" class="og-surface border px-1.5 py-0.5 rounded og-muted">多模态</span>
                </div>
              </div>
              <div class="og-muted leading-relaxed text-[11px]">{{ p.description }}</div>
              <div class="space-y-1">
                <div
                  v-for="ep in p.endpoints"
                  :key="ep"
                  class="og-code border rounded-lg px-2.5 py-1.5 font-mono text-[11px] flex items-center justify-between gap-2"
                >
                  <span class="truncate" :title="fullEndpointUrl(ep, p.transport)">{{ ep }}</span>
                  <div class="flex items-center gap-1 shrink-0">
                    <button
                      v-if="p.transport !== 'websocket'"
                      type="button"
                      @click="$emit('copy', buildProtocolCurl(p, ep), `${p.title} cURL 示例`)"
                      class="og-btn-ghost px-1.5 py-0.5 rounded border text-[10px] cursor-pointer"
                    >
                      复制 cURL
                    </button>
                    <button
                      type="button"
                      @click="$emit('copy', fullEndpointUrl(ep, p.transport), `${p.title} 接入地址`)"
                      class="og-action-link text-[10px]"
                      style="color: var(--og-accent-text)"
                    >
                      复制地址
                    </button>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </template>

        <!-- TAB 3: Phase 2 DataPlane Config Contract v1 -->
        <template v-else-if="activeTab === 'contract'">
          <div v-if="contractLoading" class="space-y-4">
            <div class="og-surface border rounded-xl p-4 space-y-3">
              <div class="og-skeleton h-4 w-64 rounded" />
              <div class="grid grid-cols-2 sm:grid-cols-4 gap-2.5">
                <div v-for="n in 4" :key="'ct-sk-' + n" class="og-card border rounded-lg p-2.5 space-y-1.5">
                  <div class="og-skeleton h-3 w-20 rounded" />
                  <div class="og-skeleton h-4 w-12 rounded" />
                </div>
              </div>
            </div>
            <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
              <div class="og-card border rounded-xl p-3.5 space-y-2">
                <div class="og-skeleton h-4 w-36 rounded" />
                <div class="og-skeleton h-28 w-full rounded-lg" />
              </div>
              <div class="og-card border rounded-xl p-3.5 space-y-2">
                <div class="og-skeleton h-4 w-44 rounded" />
                <div class="og-skeleton h-28 w-full rounded-lg" />
              </div>
            </div>
          </div>
          <div v-else-if="contractError" class="og-badge-danger rounded-xl px-4 py-3">{{ contractError }}</div>
          <template v-else-if="contract">
            <div class="og-surface border rounded-xl p-4 space-y-3">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex items-center gap-2 flex-wrap">
                  <span class="font-semibold">DataPlaneConfigBundle v{{ contract.contract_version }}</span>
                  <span class="og-badge-success px-2 py-0.5 rounded-full font-mono text-[10px]">
                    revision: {{ contract.revision }}
                  </span>
                  <span class="og-surface border px-2 py-0.5 rounded font-mono text-[10px] og-muted">
                    JSON: {{ contract.runtime.json_engine }} · Tok: {{ contract.runtime.tokenizer_engine }}
                  </span>
                </div>
                <div class="flex items-center gap-2 flex-wrap">
                  <button type="button" @click="loadContract(true)" class="og-btn-ghost border px-2.5 py-1 rounded-lg cursor-pointer">
                    重新计算快照
                  </button>
                  <button
                    type="button"
                    @click="downloadContractJson"
                    class="og-btn-ghost border px-2.5 py-1 rounded-lg font-medium cursor-pointer"
                  >
                    下载契约 JSON
                  </button>
                  <button
                    type="button"
                    @click="$emit('copy', contractJsonPretty, 'DataPlaneConfigBundle v1 JSON')"
                    class="og-badge-accent px-2.5 py-1 rounded-lg font-medium cursor-pointer"
                  >
                    复制脱敏契约 JSON
                  </button>
                </div>
              </div>
              <div class="og-muted text-[11px]">
                供阶段 2 Go 高性能数据面通过 Redis Pub/Sub 增量热同步消费，严格脱敏（仅含 App Key SHA-256 哈希与上游 Key ID，不含明文密钥）。
              </div>
              <div class="grid grid-cols-2 sm:grid-cols-4 gap-2.5 font-mono">
                <div class="og-card border rounded-lg p-2.5">
                  <div class="og-muted text-[10px]">锁定阶段 / 插件</div>
                  <div class="text-sm font-semibold mt-0.5 og-tabular">{{ contract.pipeline_stages.length }} / {{ contract.plugins.length }}</div>
                </div>
                <div class="og-card border rounded-lg p-2.5">
                  <div class="og-muted text-[10px]">入站协议</div>
                  <div class="text-sm font-semibold mt-0.5 og-tabular">{{ contract.protocols.length }}</div>
                </div>
                <div class="og-card border rounded-lg p-2.5">
                  <div class="og-muted text-[10px]">活跃模型 / 供应商</div>
                  <div class="text-sm font-semibold mt-0.5 og-tabular">{{ contract.models.length }} / {{ contract.providers.length }}</div>
                </div>
                <div class="og-card border rounded-lg p-2.5">
                  <div class="og-muted text-[10px]">应用 / 路由规则</div>
                  <div class="text-sm font-semibold mt-0.5 og-tabular">{{ contract.apps.length }} / {{ contract.routing_rules.length }}</div>
                </div>
              </div>
            </div>

            <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
              <div class="og-code-frame">
                <div class="og-code-frame-bar">
                  <span class="font-semibold">Redis 集群协调契约</span>
                  <div class="flex items-center gap-2">
                    <span class="og-muted font-mono og-tabular text-[10px]">{{ formatByteSize(redisContractPretty) }}</span>
                    <button
                      type="button"
                      @click="$emit('copy', redisContractPretty, 'Redis 集群协调契约')"
                      class="og-btn-ghost px-2 py-0.5 rounded border text-[10px] cursor-pointer"
                    >
                      复制
                    </button>
                  </div>
                </div>
                <pre class="og-code p-3 font-mono text-[11px] overflow-x-auto leading-relaxed">{{ redisContractPretty }}</pre>
              </div>

              <div class="og-code-frame">
                <div class="og-code-frame-bar">
                  <span class="font-semibold">异步多模态任务契约（GatewayTask）</span>
                  <div class="flex items-center gap-2">
                    <span class="og-muted font-mono og-tabular text-[10px]">{{ formatByteSize(asyncTasksContractPretty) }}</span>
                    <button
                      type="button"
                      @click="$emit('copy', asyncTasksContractPretty, '异步多模态任务契约')"
                      class="og-btn-ghost px-2 py-0.5 rounded border text-[10px] cursor-pointer"
                    >
                      复制
                    </button>
                  </div>
                </div>
                <pre class="og-code p-3 font-mono text-[11px] overflow-x-auto leading-relaxed">{{ asyncTasksContractPretty }}</pre>
              </div>
            </div>

            <div class="og-code-frame">
              <div class="og-code-frame-bar">
                <button
                  type="button"
                  @click="showRawContractJson = !showRawContractJson"
                  class="og-muted hover:text-[var(--og-text)] cursor-pointer font-medium"
                >
                  {{ showRawContractJson ? '▾ 收起完整契约 JSON' : '▸ 展开查看完整 DataPlaneConfigBundle v1 JSON' }}
                </button>
                <div class="flex items-center gap-2">
                  <span class="og-muted font-mono og-tabular text-[10px]">{{ formatByteSize(contractJsonPretty) }}</span>
                  <button
                    type="button"
                    @click="$emit('copy', contractJsonPretty, '完整契约 JSON')"
                    class="og-btn-ghost px-2 py-0.5 rounded border text-[10px] cursor-pointer"
                  >
                    复制
                  </button>
                </div>
              </div>
              <pre
                v-if="showRawContractJson"
                class="og-code p-3 font-mono text-[11px] overflow-auto max-h-72 leading-relaxed"
              >{{ contractJsonPretty }}</pre>
            </div>
          </template>
        </template>
      </div>

      <!-- Footer -->
      <div class="px-5 py-3 border-t og-border flex items-center justify-end shrink-0">
        <button type="button" @click="$emit('close')" class="og-btn-ghost px-4 py-1.5 rounded-lg border cursor-pointer">
          关闭 (Esc)
        </button>
      </div>
    </div>
  </div>
</template>
