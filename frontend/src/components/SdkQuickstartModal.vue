<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import type { ModelSummaryItem } from '../api/client'

export interface SdkModelMeta {
  billingMode?: string
  executionMode?: string
  outputModalities?: string[]
}

const props = defineProps<{
  visible?: boolean
  appName: string
  keyHint: string
  gatewayOrigin: string
  models: ModelSummaryItem[]
  accessMode?: 'all' | 'restricted'
  allowedModels?: string[]
  billingModeMap?: Record<string, string>
  modelMetaMap?: Record<string, SdkModelMeta>
  initialModel?: string
  initialTab?: string
  canUseTester?: boolean
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'copy', text: string, label: string): void
  (e: 'open-playground', payload: { model: string }): void
}>()

type SdkTab = 'python' | 'node' | 'responses' | 'anthropic' | 'realtime' | 'multimodal' | 'curl'
type MultimodalSubTab = 'video' | 'image' | 'tts' | 'stt' | 'embeddings'

const SDK_TABS: { id: SdkTab; label: string; lang: string }[] = [
  { id: 'python', label: 'Python SDK', lang: 'Python' },
  { id: 'node', label: 'Node.js / TS', lang: 'TypeScript' },
  { id: 'responses', label: 'Responses API', lang: 'Python' },
  { id: 'anthropic', label: 'Anthropic', lang: 'Shell / Python' },
  { id: 'realtime', label: 'Realtime WS', lang: 'Python WebSocket' },
  { id: 'multimodal', label: '多模态 / Embed', lang: 'cURL' },
  { id: 'curl', label: 'cURL', lang: 'Shell' },
]

const VALID_SDK_TABS = new Set<string>(SDK_TABS.map((t) => t.id))

const MULTIMODAL_SUBTABS: { id: MultimodalSubTab; label: string }[] = [
  { id: 'video', label: '视频生成 / 异步' },
  { id: 'image', label: '文生图' },
  { id: 'tts', label: 'TTS 语音合成' },
  { id: 'stt', label: 'STT 语音转写' },
  { id: 'embeddings', label: 'Embeddings' },
]

const tab = ref<SdkTab>('python')
const multimodalSubTab = ref<MultimodalSubTab>('video')
const selectedModel = ref(props.initialModel || props.models[0]?.model || 'chat-fast')
const includeGovernanceHeaders = ref(false)
const tempPlainKey = ref('')

const allowedSet = computed(() => {
  if (props.accessMode !== 'restricted') return null
  return new Set(props.allowedModels || [])
})

function isModelAllowed(modelName: string): boolean {
  if (!allowedSet.value) return true
  return allowedSet.value.has(modelName)
}

const orderedModels = computed(() => {
  const list = props.models || []
  if (!allowedSet.value) return list
  const permitted = list.filter((m) => allowedSet.value!.has(m.model))
  const restricted = list.filter((m) => !allowedSet.value!.has(m.model))
  return [...permitted, ...restricted]
})

function inferMultimodalSubTab(modelName: string): MultimodalSubTab {
  const meta = props.modelMetaMap?.[modelName]
  const bm = meta?.billingMode || props.billingModeMap?.[modelName] || 'token'
  const outMods = meta?.outputModalities || []
  const lower = modelName.toLowerCase()
  if (meta?.executionMode === 'async' || outMods.includes('video') || lower.includes('video') || lower.includes('vidu') || lower.includes('sora')) {
    return 'video'
  }
  if (bm === 'per_image' || outMods.includes('image') || lower.includes('dall') || lower.includes('flux') || lower.includes('image')) {
    return 'image'
  }
  if (bm === 'per_10k_chars' || outMods.includes('audio') || lower.includes('tts')) {
    return 'tts'
  }
  if (bm === 'per_minute' || lower.includes('whisper') || lower.includes('asr') || lower.includes('stt')) {
    return 'stt'
  }
  if (lower.includes('embed') || lower.includes('bge') || lower.includes('rerank')) {
    return 'embeddings'
  }
  return 'video'
}

watch(
  () => [props.visible, props.initialModel, props.initialTab] as const,
  ([vis, initModel, initTab]) => {
    if (vis === false) return
    if (initModel && initModel.trim()) {
      selectedModel.value = initModel.trim()
      multimodalSubTab.value = inferMultimodalSubTab(initModel.trim())
    }
    if (initTab && VALID_SDK_TABS.has(initTab)) {
      tab.value = initTab as SdkTab
    }
  },
  { immediate: true }
)

watch(
  () => [props.models, props.accessMode, props.allowedModels] as const,
  () => {
    const list = orderedModels.value
    if (!list.length) return
    if (props.initialModel && selectedModel.value === props.initialModel.trim()) {
      return
    }
    const firstAllowed = list.find((m) => isModelAllowed(m.model)) || list[0]
    if (!list.some((m) => m.model === selectedModel.value) || !isModelAllowed(selectedModel.value)) {
      selectedModel.value = firstAllowed.model
    }
  },
  { immediate: true }
)

watch(
  () => [selectedModel.value, props.modelMetaMap, props.billingModeMap] as const,
  ([modelName]) => {
    if (modelName) {
      multimodalSubTab.value = inferMultimodalSubTab(modelName)
    }
  },
  { immediate: true }
)

const selectedModelMeta = computed<SdkModelMeta>(() => props.modelMetaMap?.[selectedModel.value] || {})
const selectedModelBillingMode = computed(
  () => selectedModelMeta.value.billingMode || props.billingModeMap?.[selectedModel.value] || 'token'
)

const recommendedTabHint = computed<{ target: SdkTab; label: string } | null>(() => {
  const bm = selectedModelBillingMode.value
  const execMode = selectedModelMeta.value.executionMode
  const outMods = selectedModelMeta.value.outputModalities || []

  if (bm === 'realtime_ws' && tab.value !== 'realtime') {
    return { target: 'realtime', label: '该模型为 Realtime WebSocket 实时语音模型，点此切换到 Realtime WS 示例 →' }
  }
  if ((execMode === 'async' || outMods.includes('video')) && tab.value !== 'multimodal') {
    return { target: 'multimodal', label: '该模型为异步 / 视频生成模型，点此切换到多模态异步调用示例 →' }
  }
  if (['per_image', 'per_10k_chars', 'per_minute'].includes(bm) && tab.value !== 'multimodal') {
    return { target: 'multimodal', label: '该模型为多模态媒体计费模型，点此切换到多模态接口示例 →' }
  }
  return null
})

const cleanOrigin = computed(() => (props.gatewayOrigin || 'http://127.0.0.1:8080').replace(/\/+$/, ''))
const wsOrigin = computed(() => cleanOrigin.value.replace(/^https:\/\//i, 'wss://').replace(/^http:\/\//i, 'ws://'))
const isMaskedKey = computed(() => !props.keyHint || /[•*]/.test(props.keyHint))
const effectiveKey = computed(() => tempPlainKey.value.trim() || props.keyHint || 'sk-omni-your-app-key')
const effectiveKeyStillMasked = computed(() => !tempPlainKey.value.trim() && isMaskedKey.value)

const code = computed(() => {
  const origin = cleanOrigin.value
  const key = effectiveKey.value
  const keyNote = effectiveKeyStillMasked.value ? '  # 请替换为创建/重置时保存的完整明文 App Key' : ''
  const jsKeyNote = effectiveKeyStillMasked.value ? '  // 请替换为完整明文 App Key' : ''
  const model = selectedModel.value || 'chat-fast'
  const gov = includeGovernanceHeaders.value

  if (tab.value === 'python') {
    const pyHeaders = gov
      ? `\n    default_headers={\n        "X-OmniGate-User": "emp_10086",\n        "X-OmniGate-Tags": "project:crm,env:prod",\n    },`
      : ''
    return `from openai import OpenAI

client = OpenAI(
    base_url="${origin}/v1",
    api_key="${key}",${keyNote}${pyHeaders}
)

resp = client.chat.completions.create(
    model="${model}",
    messages=[{"role": "user", "content": "你好，介绍一下你自己"}],
    stream=True,
)
for chunk in resp:
    if chunk.choices and chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="", flush=True)`
  }

  if (tab.value === 'node') {
    const tsHeaders = gov
      ? `\n  defaultHeaders: {\n    "X-OmniGate-User": "emp_10086",\n    "X-OmniGate-Tags": "project:crm,env:prod",\n  },`
      : ''
    return `import OpenAI from "openai";

const client = new OpenAI({
  baseURL: "${origin}/v1",
  apiKey: "${key}",${jsKeyNote}${tsHeaders}
});

const stream = await client.chat.completions.create({
  model: "${model}",
  messages: [{ role: "user", content: "你好，介绍一下你自己" }],
  stream: true,
});

for await (const chunk of stream) {
  process.stdout.write(chunk.choices[0]?.delta?.content ?? "");
}`
  }

  if (tab.value === 'responses') {
    const pyHeaders = gov
      ? `\n    default_headers={"X-OmniGate-User": "emp_10086", "X-OmniGate-Tags": "project:agent"},`
      : ''
    return `# OpenAI Responses API (/v1/responses) 原生代理接入
from openai import OpenAI

client = OpenAI(
    base_url="${origin}/v1",
    api_key="${key}",${keyNote}${pyHeaders}
)

resp = client.responses.create(
    model="${model}",
    input="用三句话解释 AI 网关的熔断与降级机制",
)
print(resp.output_text)`
  }

  if (tab.value === 'anthropic') {
    const anthHeaders = gov
      ? `\n    default_headers={"X-OmniGate-User": "emp_10086", "X-OmniGate-Tags": "project:claude-code"},`
      : ''
    return `# 方式一：Claude Code / Anthropic CLI 环境变量直接接入
export ANTHROPIC_BASE_URL="${origin}"
export ANTHROPIC_API_KEY="${key}"${keyNote}

# 方式二：Python anthropic SDK
import anthropic

client = anthropic.Anthropic(
    base_url="${origin}",
    api_key="${key}",${keyNote}${anthHeaders}
)
msg = client.messages.create(
    model="${model}",
    max_tokens=1024,
    messages=[{"role": "user", "content": "你好，帮我审查这段代码"}],
)
print(msg.content[0].text)`
  }

  if (tab.value === 'realtime') {
    const wsGov = gov
      ? `,\n        "X-OmniGate-User": "emp_10086",\n        "X-OmniGate-Tags": "channel:voice"`
      : ''
    return `# Python asyncio + websockets 接入 OmniGate /v1/realtime 全双工实时语音
import asyncio, json, websockets

async def main():
    url = "${wsOrigin.value}/v1/realtime?model=${model}"
    headers = {
        "Authorization": "Bearer ${key}"${wsGov}
    }${keyNote}
    async with websockets.connect(url, additional_headers=headers) as ws:
        print("Connected:", await ws.recv())  # session.created
        await ws.send(json.dumps({
            "type": "conversation.item.create",
            "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "你好，开始语音对话"}]},
        }))
        await ws.send(json.dumps({"type": "response.create"}))
        async for raw in ws:
            evt = json.loads(raw)
            print(evt["type"])
            if evt["type"] in {"response.done", "error"}:
                break

asyncio.run(main())`
  }

  if (tab.value === 'multimodal') {
    const curlGov = gov
      ? ` \\\n  -H "X-OmniGate-User: emp_10086" \\\n  -H "X-OmniGate-Tags: project:media"`
      : ''
    const maskWarn = effectiveKeyStillMasked.value
      ? '# 注意：请将下方 Authorization 中的脱敏 Key 替换为真实明文 App Key\n'
      : ''

    if (multimodalSubTab.value === 'video') {
      return `${maskWarn}# 1. 提交异步视频生成任务 (/v1/videos/generations)
curl -X POST "${origin}/v1/videos/generations" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer ${key}"${curlGov} \\
  -d '{"model":"${model}","prompt":"航拍雪山日出延时摄影","resolution":"1080p","duration":5}'

# 2. 轮询任务状态与产物（将 og_task_xxx 替换为提交返回的 task_id）
curl -X GET "${origin}/v1/videos/generations/og_task_xxx" \\
  -H "Authorization: Bearer ${key}"${curlGov}

# 3. 取消任务并释放预冻结预算
curl -X DELETE "${origin}/v1/videos/generations/og_task_xxx" \\
  -H "Authorization: Bearer ${key}"${curlGov}`
    }

    if (multimodalSubTab.value === 'image') {
      return `${maskWarn}# 文生图 (/v1/images/generations)
curl -X POST "${origin}/v1/images/generations" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer ${key}"${curlGov} \\
  -d '{"model":"${model}","prompt":"赛博朋克未来城市","n":1,"size":"1024x1024","quality":"hd"}'`
    }

    if (multimodalSubTab.value === 'tts') {
      return `${maskWarn}# 语音合成 TTS (/v1/audio/speech)
curl -X POST "${origin}/v1/audio/speech" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer ${key}"${curlGov} \\
  -d '{"model":"${model}","input":"欢迎使用 OmniGate 多模态网关","voice":"alloy","response_format":"wav"}' \\
  --output speech.wav`
    }

    if (multimodalSubTab.value === 'stt') {
      return `${maskWarn}# 语音转写 STT (/v1/audio/transcriptions)
curl -X POST "${origin}/v1/audio/transcriptions" \\
  -H "Authorization: Bearer ${key}"${curlGov} \\
  -F "model=${model}" \\
  -F "file=@speech.wav"`
    }

    return `${maskWarn}# 文本向量化 Embeddings (/v1/embeddings)
curl -X POST "${origin}/v1/embeddings" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer ${key}"${curlGov} \\
  -d '{"model":"${model}","input":"OmniGate AI 模型网关"}'`
  }

  const curlGov = gov
    ? ` \\\n  -H "X-OmniGate-User: emp_10086" \\\n  -H "X-OmniGate-Tags: project:crm,env:prod"`
    : ''
  return `${effectiveKeyStillMasked.value ? '# 注意：请将下方 Authorization 中的脱敏 Key 替换为真实明文 App Key\n' : ''}curl -X POST "${origin}/v1/chat/completions" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer ${key}"${curlGov} \\
  -d '{
    "model": "${model}",
    "stream": false,
    "messages": [{"role": "user", "content": "你好，测试连通性"}]
  }'`
})

const currentTabMeta = computed(() => SDK_TABS.find((t) => t.id === tab.value) || SDK_TABS[0])
const codeLineCount = computed(() => code.value.split('\n').length)

const envSnippet = computed(() => {
  const lines = [
    `OPENAI_BASE_URL=${cleanOrigin.value}/v1`,
    `OPENAI_API_KEY=${effectiveKey.value}`,
    `OPENAI_MODEL=${selectedModel.value || 'chat-fast'}`,
  ]
  if (includeGovernanceHeaders.value) {
    lines.push('OMNIGATE_USER=emp_10086')
    lines.push('OMNIGATE_TAGS=project:crm,env:prod')
  }
  return lines.join('\n')
})

const copied = ref(false)
const copiedEnv = ref(false)
let copiedTimer: ReturnType<typeof setTimeout> | null = null
let copiedEnvTimer: ReturnType<typeof setTimeout> | null = null

function copyCode() {
  emit('copy', code.value, '接入代码')
  copied.value = true
  if (copiedTimer) clearTimeout(copiedTimer)
  copiedTimer = setTimeout(() => {
    copied.value = false
    copiedTimer = null
  }, 1500)
}

function copyEnv() {
  emit('copy', envSnippet.value, '.env 配置')
  copiedEnv.value = true
  if (copiedEnvTimer) clearTimeout(copiedEnvTimer)
  copiedEnvTimer = setTimeout(() => {
    copiedEnv.value = false
    copiedEnvTimer = null
  }, 1500)
}

onUnmounted(() => {
  if (copiedTimer) {
    clearTimeout(copiedTimer)
    copiedTimer = null
  }
  if (copiedEnvTimer) {
    clearTimeout(copiedEnvTimer)
    copiedEnvTimer = null
  }
})
</script>

<template>
  <div
    v-if="visible !== false"
    @click.self="$emit('close')"
    role="dialog"
    aria-modal="true"
    aria-labelledby="og-sdk-guide-title"
    class="fixed inset-0 z-50 flex items-center justify-center og-backdrop p-4 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-2xl w-full max-h-[88vh] flex flex-col overflow-hidden">
      <div class="px-5 py-4 border-b og-border flex items-center justify-between gap-3 shrink-0">
        <div class="min-w-0">
          <h3 id="og-sdk-guide-title" class="font-semibold text-sm truncate">快速接入代码 · {{ appName }}</h3>
          <div class="og-muted mt-0.5">原生兼容 OpenAI（Chat / Responses / Embeddings / Media / Realtime WS）与 Anthropic 协议，修改 base_url 即可零改造接入。</div>
        </div>
        <div class="flex items-center gap-2 shrink-0">
          <button
            v-if="canUseTester"
            type="button"
            @click="$emit('open-playground', { model: selectedModel || 'chat-fast' })"
            class="og-badge-accent px-2.5 py-1 rounded-lg font-medium cursor-pointer"
          >
            去在线调试实测 →
          </button>
          <button type="button" aria-label="关闭接入代码引导" @click="$emit('close')" class="og-icon-btn">✕</button>
        </div>
      </div>

      <div class="p-5 overflow-y-auto flex-1 space-y-3.5">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap p-0.5 rounded-lg og-surface border gap-0.5">
            <button
              v-for="t in SDK_TABS"
              :key="t.id"
              type="button"
              @click="tab = t.id"
              :class="tab === t.id ? 'og-seg-active' : 'og-muted'"
              class="px-2.5 py-1 rounded-md cursor-pointer font-medium transition"
            >
              {{ t.label }}
            </button>
          </div>
          <div class="flex items-center gap-2">
            <span class="og-muted">示例模型</span>
            <select v-model="selectedModel" class="og-input border rounded-lg px-2.5 py-1 font-mono cursor-pointer max-w-[200px]">
              <option v-if="!orderedModels.length" value="chat-fast">chat-fast (默认)</option>
              <option v-for="m in orderedModels" :key="m.model" :value="m.model">
                {{ m.model }}{{ isModelAllowed(m.model) ? '' : ' (未授权 · 403)' }}
              </option>
              <option
                v-if="selectedModel && !orderedModels.some((m) => m.model === selectedModel)"
                :value="selectedModel"
              >
                {{ selectedModel }}
              </option>
            </select>
          </div>
        </div>

        <!-- Unauthorized model warning or smart modality tab guidance (UE-05) -->
        <div v-if="!isModelAllowed(selectedModel)" class="og-badge-warn rounded-xl px-3 py-2 text-[11px]">
          当前应用为白名单授权模式，所选模型 <code class="font-mono font-semibold">{{ selectedModel }}</code> 尚未授权，直接运行将返回 <code class="font-mono">403 model_not_allowed</code>。
        </div>
        <div v-if="recommendedTabHint" class="og-callout-info rounded-xl px-3 py-2 text-[11px] flex items-center justify-between gap-2">
          <span>{{ recommendedTabHint.label }}</span>
          <button
            type="button"
            @click="tab = recommendedTabHint.target"
            class="og-badge-accent px-2 py-0.5 rounded font-medium cursor-pointer shrink-0"
          >
            立即切换
          </button>
        </div>

        <!-- Local in-memory plaintext key override + governance headers toggle (UE-05) -->
        <div class="og-surface border rounded-xl p-3 space-y-2.5">
          <div v-if="isMaskedKey" class="flex flex-col sm:flex-row sm:items-center gap-2">
            <div class="flex-1 min-w-0">
              <div class="text-[11px] font-medium flex items-center gap-1.5">
                <span :class="tempPlainKey.trim() ? 'og-badge-success' : 'og-badge-warn'" class="px-1.5 py-0.5 rounded text-[10px]">
                  {{ tempPlainKey.trim() ? '已本地注入明文 Key' : '当前为脱敏占位 Key' }}
                </span>
                <span class="og-muted">仅在浏览器内存中替换代码片段，不会上传或落盘</span>
              </div>
            </div>
            <div class="flex items-center gap-1.5 sm:w-64">
              <input
                v-model="tempPlainKey"
                type="password"
                autocomplete="off"
                placeholder="临时粘贴明文 App Key 即可复制即跑"
                class="og-input border rounded-lg px-2.5 py-1 font-mono text-[11px] w-full"
              />
              <button
                v-if="tempPlainKey"
                type="button"
                @click="tempPlainKey = ''"
                class="og-btn-ghost px-2 py-1 rounded-lg border text-[10px] cursor-pointer shrink-0"
              >
                清空
              </button>
            </div>
          </div>
          <label class="inline-flex items-center gap-2 cursor-pointer text-[11px]">
            <input v-model="includeGovernanceHeaders" type="checkbox" />
            <span>附带企业治理请求头（<code class="font-mono">X-OmniGate-User</code> / <code class="font-mono">X-OmniGate-Tags</code>，用于单员工配额与成本分摊）</span>
          </label>
        </div>

        <!-- Multimodal Capability Sub-Tab Pills (UE-05) -->
        <div v-if="tab === 'multimodal'" class="flex flex-wrap items-center gap-1.5">
          <span class="og-muted text-[11px] mr-0.5">能力接口：</span>
          <button
            v-for="sub in MULTIMODAL_SUBTABS"
            :key="sub.id"
            type="button"
            @click="multimodalSubTab = sub.id"
            :class="multimodalSubTab === sub.id ? 'og-badge-accent font-semibold' : 'og-surface border og-muted og-row-hover'"
            class="px-2.5 py-1 rounded-full text-[11px] cursor-pointer transition"
          >
            {{ sub.label }}
          </button>
        </div>

        <!-- Structured .og-code-frame chrome (UI-10) -->
        <div class="og-code-frame">
          <div class="og-code-frame-bar">
            <div class="flex items-center gap-2">
              <span class="og-badge-accent px-1.5 py-0.5 rounded font-mono text-[10px] font-semibold">{{ currentTabMeta.lang }}</span>
              <span class="og-muted font-mono text-[10px] og-tabular">{{ codeLineCount }} lines</span>
            </div>
            <button
              type="button"
              @click="copyCode"
              class="og-btn-ghost px-2 py-0.5 rounded border text-[11px] cursor-pointer"
              :style="copied ? 'color: var(--og-success-text)' : ''"
            >
              {{ copied ? '✓ 已复制' : '复制代码' }}
            </button>
          </div>
          <pre class="og-code p-4 font-mono text-xs overflow-x-auto leading-relaxed">{{ code }}</pre>
        </div>
      </div>

      <div class="px-5 py-3.5 border-t og-border flex flex-wrap items-center justify-between gap-2 shrink-0">
        <span class="og-muted font-mono truncate max-w-full">
          Base URL: {{ tab === 'anthropic' ? cleanOrigin : tab === 'realtime' ? `${wsOrigin}/v1/realtime` : `${cleanOrigin}/v1` }}
        </span>
        <div class="flex items-center gap-2">
          <button type="button" @click="$emit('close')" class="og-btn-ghost px-3.5 py-1.5 rounded-lg border cursor-pointer">关闭</button>
          <button
            type="button"
            @click="copyEnv"
            class="og-btn-ghost px-3.5 py-1.5 rounded-lg border font-medium cursor-pointer"
            :style="copiedEnv ? 'color: var(--og-success-text)' : ''"
          >
            {{ copiedEnv ? '✓ 已复制 .env' : '复制 .env' }}
          </button>
          <button
            type="button"
            @click="copyCode"
            class="og-btn-primary px-4 py-1.5 rounded-lg font-medium cursor-pointer"
          >
            {{ copied ? '✓ 已复制代码' : '一键复制代码' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
