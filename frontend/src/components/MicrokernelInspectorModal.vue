<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  api,
  type DataPlaneContractSnapshot,
  type InboundProtocolItem,
  type KernelStatusSnapshot,
  type PluginStageSpec,
} from '../api/client'

const props = defineProps<{
  isSuperAdmin: boolean
  gatewayOrigin: string
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'copy', text: string, label: string): void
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
  cyan: 'og-badge-accent',
  amber: 'og-badge-warn',
  emerald: 'og-badge-success',
  rose: 'og-badge-danger',
  violet: 'og-badge-accent',
}

const contractJsonPretty = computed(() => {
  if (!contract.value) return '{}'
  try {
    return JSON.stringify(contract.value, null, 2)
  } catch {
    return '{}'
  }
})

function fullEndpointUrl(ep: string, transport: string): string {
  const origin = (props.gatewayOrigin || (typeof window !== 'undefined' ? window.location.origin : 'http://127.0.0.1:8081')).replace(/\/+$/, '')
  if (transport === 'websocket') {
    return origin.replace(/^https:\/\//i, 'wss://').replace(/^http:\/\//i, 'ws://') + ep
  }
  return origin + ep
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
  loadCoreData()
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
          <div class="inline-flex items-center gap-1 p-0.5 rounded-lg og-surface border">
            <button
              type="button"
              @click="selectTab('stages')"
              :class="activeTab === 'stages' ? 'og-seg-active' : 'og-muted hover:opacity-90'"
              class="px-3 py-1 rounded-md font-medium cursor-pointer transition"
            >
              6 阶段微内核 ({{ stages.length || 6 }})
            </button>
            <button
              type="button"
              @click="selectTab('protocols')"
              :class="activeTab === 'protocols' ? 'og-seg-active' : 'og-muted hover:opacity-90'"
              class="px-3 py-1 rounded-md font-medium cursor-pointer transition"
            >
              入站协议注册表 ({{ protocols.length }})
            </button>
            <button
              v-if="isSuperAdmin"
              type="button"
              @click="selectTab('contract')"
              :class="activeTab === 'contract' ? 'og-seg-active' : 'og-muted hover:opacity-90'"
              class="px-3 py-1 rounded-md font-medium cursor-pointer transition"
            >
              阶段 2 数据面契约 v1
            </button>
          </div>
        </div>
        <button type="button" aria-label="关闭" @click="$emit('close')" class="og-icon-btn">✕</button>
      </div>

      <!-- Body -->
      <div class="p-5 overflow-y-auto flex-1 space-y-4">
        <div v-if="loading" class="py-10 text-center og-muted">正在加载微内核与协议注册表...</div>
        <div v-else-if="errorMsg" class="og-badge-danger rounded-xl px-4 py-3">{{ errorMsg }}</div>

        <!-- TAB 1: 6-Stage Pipeline & Kernel Invariants -->
        <template v-else-if="activeTab === 'stages'">
          <div v-if="kernel" class="og-surface border rounded-xl p-4 space-y-3">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="font-semibold flex items-center gap-2">
                <span>🔒 微内核刚性不变量（Kernel Invariants）</span>
                <span class="og-badge-success px-2 py-0.5 rounded-full text-[10px]">不可绕过</span>
              </div>
              <span class="font-mono og-muted text-[11px]">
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
                  <span>{{ INVARIANT_LABELS[inv]?.title || inv }}</span>
                  <span class="font-mono text-[10px] og-muted">{{ inv }}</span>
                </div>
                <div class="og-muted leading-relaxed text-[11px]">
                  {{ INVARIANT_LABELS[inv]?.desc || '内核级强制保障项。' }}
                </div>
              </div>
            </div>
          </div>

          <div class="space-y-2.5">
            <div class="font-semibold">锁定执行阶段契约（跨阶段顺序锁死，阶段内可自由排序与热插拔）</div>
            <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
              <div
                v-for="st in stages"
                :key="st.id"
                class="og-card border rounded-xl p-3.5 space-y-1.5"
              >
                <div class="flex items-center justify-between gap-2">
                  <div class="flex items-center gap-2 min-w-0">
                    <span :class="STAGE_BADGE_MAP[st.color] || 'og-badge-accent'" class="px-2 py-0.5 rounded font-mono text-[10px] font-semibold shrink-0">
                      S{{ st.order }}
                    </span>
                    <span class="font-semibold truncate">{{ st.title }}</span>
                  </div>
                  <div class="flex items-center gap-1.5 shrink-0 font-mono text-[10px]">
                    <span class="og-surface border px-1.5 py-0.5 rounded og-muted">P{{ st.priority_min }}~P{{ st.priority_max }}</span>
                    <span :class="st.phase === 'pre' ? 'og-badge-accent' : 'og-badge-success'" class="px-1.5 py-0.5 rounded">
                      {{ st.phase === 'pre' ? '前置' : '后置' }}
                    </span>
                  </div>
                </div>
                <div class="og-muted leading-relaxed text-[11px]">{{ st.description }}</div>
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
                  <button
                    type="button"
                    @click="$emit('copy', fullEndpointUrl(ep, p.transport), `${p.title} 接入地址`)"
                    class="og-action-link shrink-0 text-[10px]"
                    style="color: var(--og-accent-text)"
                  >
                    复制地址
                  </button>
                </div>
              </div>
            </div>
          </div>
        </template>

        <!-- TAB 3: Phase 2 DataPlane Config Contract v1 -->
        <template v-else-if="activeTab === 'contract'">
          <div v-if="contractLoading" class="py-10 text-center og-muted">正在生成数据面契约快照...</div>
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
                <div class="flex items-center gap-2">
                  <button type="button" @click="loadContract(true)" class="og-btn-ghost border px-2.5 py-1 rounded-lg cursor-pointer">
                    重新计算快照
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
                  <div class="text-sm font-semibold mt-0.5">{{ contract.pipeline_stages.length }} / {{ contract.plugins.length }}</div>
                </div>
                <div class="og-card border rounded-lg p-2.5">
                  <div class="og-muted text-[10px]">入站协议</div>
                  <div class="text-sm font-semibold mt-0.5">{{ contract.protocols.length }}</div>
                </div>
                <div class="og-card border rounded-lg p-2.5">
                  <div class="og-muted text-[10px]">活跃模型 / 供应商</div>
                  <div class="text-sm font-semibold mt-0.5">{{ contract.models.length }} / {{ contract.providers.length }}</div>
                </div>
                <div class="og-card border rounded-lg p-2.5">
                  <div class="og-muted text-[10px]">应用 / 路由规则</div>
                  <div class="text-sm font-semibold mt-0.5">{{ contract.apps.length }} / {{ contract.routing_rules.length }}</div>
                </div>
              </div>
            </div>

            <div class="grid grid-cols-1 md:grid-cols-2 gap-3">
              <div class="og-card border rounded-xl p-3.5 space-y-1.5">
                <div class="font-semibold">Redis 集群协调契约</div>
                <pre class="og-code border rounded-lg p-2.5 font-mono text-[11px] overflow-x-auto leading-relaxed">{{
                  JSON.stringify(contract.redis_contract, null, 2)
                }}</pre>
              </div>
              <div class="og-card border rounded-xl p-3.5 space-y-1.5">
                <div class="font-semibold">异步多模态任务契约（GatewayTask）</div>
                <pre class="og-code border rounded-lg p-2.5 font-mono text-[11px] overflow-x-auto leading-relaxed">{{
                  JSON.stringify(contract.async_tasks_contract, null, 2)
                }}</pre>
              </div>
            </div>

            <div class="border og-border rounded-xl overflow-hidden">
              <div class="px-3.5 py-2 og-surface flex items-center justify-between">
                <button
                  type="button"
                  @click="showRawContractJson = !showRawContractJson"
                  class="og-muted hover:text-[var(--og-text)] cursor-pointer font-medium"
                >
                  {{ showRawContractJson ? '▾ 收起完整契约 JSON' : '▸ 展开查看完整 DataPlaneConfigBundle v1 JSON' }}
                </button>
                <span class="og-muted font-mono text-[10px]">{{ (contractJsonPretty.length / 1024).toFixed(1) }} KB</span>
              </div>
              <pre
                v-if="showRawContractJson"
                class="og-code border-t og-border p-3 font-mono text-[11px] overflow-auto max-h-72 leading-relaxed"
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
