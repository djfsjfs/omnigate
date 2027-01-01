<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import type { ModelSummaryItem } from '../api/client'

const props = defineProps<{
  appName: string
  keyHint: string
  gatewayOrigin: string
  models: ModelSummaryItem[]
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'copy', text: string, label: string): void
}>()

const tab = ref<'python' | 'anthropic' | 'curl' | 'realtime' | 'multimodal'>('python')
const selectedModel = ref(props.models[0]?.model || 'chat-fast')

watch(
  () => props.models,
  (list) => {
    if (list.length && !list.some((m) => m.model === selectedModel.value)) {
      selectedModel.value = list[0].model
    }
  },
  { immediate: true }
)

const cleanOrigin = computed(() => (props.gatewayOrigin || 'http://127.0.0.1:8081').replace(/\/+$/, ''))
const wsOrigin = computed(() => cleanOrigin.value.replace(/^https:\/\//i, 'wss://').replace(/^http:\/\//i, 'ws://'))
const isMaskedKey = computed(() => !props.keyHint || /[•*]/.test(props.keyHint))

const code = computed(() => {
  const origin = cleanOrigin.value
  const key = props.keyHint || 'sk-omni-your-app-key'
  const keyNote = isMaskedKey.value ? '  # 请替换为创建/重置时保存的完整明文 App Key' : ''
  const model = selectedModel.value || 'chat-fast'
  if (tab.value === 'python') {
    return `from openai import OpenAI

client = OpenAI(
    base_url="${origin}/v1",
    api_key="${key}",${keyNote}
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
  if (tab.value === 'anthropic') {
    return `# 方式一：Claude Code / Anthropic CLI 环境变量直接接入
export ANTHROPIC_BASE_URL="${origin}"
export ANTHROPIC_API_KEY="${key}"${keyNote}

# 方式二：Python anthropic SDK
import anthropic

client = anthropic.Anthropic(
    base_url="${origin}",
    api_key="${key}",${keyNote}
)
msg = client.messages.create(
    model="${model}",
    max_tokens=1024,
    messages=[{"role": "user", "content": "你好，帮我审查这段代码"}],
)
print(msg.content[0].text)`
  }
  if (tab.value === 'realtime') {
    return `# Python asyncio + websockets 接入 OmniGate /v1/realtime 全双工实时语音
import asyncio, json, websockets

async def main():
    url = "${wsOrigin.value}/v1/realtime?model=${model}"
    headers = {"Authorization": "Bearer ${key}"}${keyNote}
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
    return `# 1. 文生图 (/v1/images/generations)
curl -X POST "${origin}/v1/images/generations" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer ${key}" \\
  -d '{"model":"${model}","prompt":"赛博朋克未来城市","n":1,"size":"1024x1024","quality":"hd"}'

# 2. 语音合成 TTS (/v1/audio/speech)
curl -X POST "${origin}/v1/audio/speech" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer ${key}" \\
  -d '{"model":"${model}","input":"欢迎使用 OmniGate 多模态网关","voice":"alloy","response_format":"wav"}' \\
  --output speech.wav

# 3. 语音转写 STT (/v1/audio/transcriptions)
curl -X POST "${origin}/v1/audio/transcriptions" \\
  -H "Authorization: Bearer ${key}" \\
  -F "model=${model}" -F "file=@speech.wav"`
  }
  return `${isMaskedKey.value ? '# 注意：请将下方 Authorization 中的脱敏 Key 替换为真实明文 App Key\n' : ''}curl -X POST "${origin}/v1/chat/completions" \\
  -H "Content-Type: application/json" \\
  -H "Authorization: Bearer ${key}" \\
  -d '{
    "model": "${model}",
    "stream": false,
    "messages": [{"role": "user", "content": "你好，测试连通性"}]
  }'`
})
const copied = ref(false)
let copiedTimer: ReturnType<typeof setTimeout> | null = null

function copyCode() {
  emit('copy', code.value, '接入代码')
  copied.value = true
  if (copiedTimer) clearTimeout(copiedTimer)
  copiedTimer = setTimeout(() => {
    copied.value = false
    copiedTimer = null
  }, 1500)
}

onUnmounted(() => {
  if (copiedTimer) {
    clearTimeout(copiedTimer)
    copiedTimer = null
  }
})
</script>

<template>
  <div
    @click.self="$emit('close')"
    role="dialog"
    aria-modal="true"
    aria-labelledby="og-sdk-guide-title"
    class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/45 backdrop-blur-[3px] p-4 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-2xl w-full max-h-[88vh] flex flex-col overflow-hidden">
      <div class="px-5 py-4 border-b og-border flex items-center justify-between gap-3 shrink-0">
        <div class="min-w-0">
          <h3 id="og-sdk-guide-title" class="font-semibold text-sm truncate">快速接入代码 · {{ appName }}</h3>
          <div class="og-muted mt-0.5">网关原生兼容 OpenAI 与 Anthropic 双协议，修改 base_url 与 api_key 即可零改造接入。</div>
        </div>
        <button type="button" aria-label="关闭接入代码引导" @click="$emit('close')" class="og-icon-btn">✕</button>
      </div>

      <div class="p-5 overflow-y-auto flex-1 space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap p-0.5 rounded-lg og-surface border gap-0.5">
            <button
              v-for="t in [
                { id: 'python' as const, label: 'Python SDK' },
                { id: 'anthropic' as const, label: 'Anthropic' },
                { id: 'realtime' as const, label: 'Realtime WS' },
                { id: 'multimodal' as const, label: '多模态 (图/音)' },
                { id: 'curl' as const, label: 'cURL' },
              ]"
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
            <select v-model="selectedModel" class="og-input border rounded-lg px-2.5 py-1 font-mono cursor-pointer">
              <option v-if="!models.length" value="chat-fast">chat-fast (默认)</option>
              <option v-for="m in models" :key="m.model" :value="m.model">{{ m.model }}</option>
            </select>
          </div>
        </div>

        <div v-if="isMaskedKey" class="og-badge-warn rounded-xl px-3 py-2 text-[11px] leading-relaxed">
          当前示例中的 <code class="font-mono">{{ keyHint }}</code> 为脱敏占位值，直接执行将返回 401；请替换为创建/重置该应用时保存的完整明文 App Key。
        </div>

        <pre class="og-code border rounded-xl p-4 font-mono text-xs overflow-x-auto leading-relaxed">{{ code }}</pre>
      </div>

      <div class="px-5 py-3.5 border-t og-border flex flex-wrap items-center justify-between gap-2 shrink-0">
        <span class="og-muted font-mono truncate max-w-full">
          Base URL: {{ tab === 'anthropic' ? cleanOrigin : tab === 'realtime' ? `${wsOrigin}/v1/realtime` : `${cleanOrigin}/v1` }}
        </span>
        <div class="flex items-center gap-2">
          <button type="button" @click="$emit('close')" class="og-btn-ghost px-3.5 py-1.5 rounded-lg border cursor-pointer">关闭</button>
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
