<script setup lang="ts">
import { ref } from 'vue'
import { api } from '../api/client'

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'imported'): void
  (e: 'toast', msg: string, tone?: 'success' | 'error' | 'warn' | 'info'): void
}>()

const tab = ref<'export' | 'import'>('export')
const jsonDraft = ref('')
const busy = ref(false)
const dryRunSummary = ref<{
  plugins_updated: number
  prompts_upserted: number
  roles_upserted: number
  menus_upserted: number
} | null>(null)

async function downloadExport() {
  busy.value = true
  try {
    const bundle = await api.exportConfigBundle()
    const text = JSON.stringify(bundle, null, 2)
    const blob = new Blob([text], { type: 'application/json;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `omnigate_config_${new Date().toISOString().slice(0, 10)}.json`
    a.click()
    URL.revokeObjectURL(url)
    emit('toast', '已导出脱敏配置快照 JSON（不含密钥与密码）', 'success')
  } catch (e: unknown) {
    emit('toast', `导出失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    busy.value = false
  }
}

function handleFileSelect(ev: Event) {
  const file = (ev.target as HTMLInputElement).files?.[0]
  if (!file) return
  const reader = new FileReader()
  reader.onload = () => {
    jsonDraft.value = String(reader.result || '')
    dryRunSummary.value = null
  }
  reader.readAsText(file, 'utf-8')
}

async function runImport(dryRun: boolean) {
  let parsed: Record<string, unknown>
  try {
    parsed = JSON.parse(jsonDraft.value)
  } catch {
    emit('toast', 'JSON 格式有误，请检查后重试', 'error')
    return
  }
  busy.value = true
  try {
    const res = await api.importConfigBundle(parsed, dryRun)
    dryRunSummary.value = res.summary
    if (!dryRun) {
      emit('toast', '配置快照已成功导入并同步生效', 'success')
      emit('imported')
      emit('close')
    } else {
      emit('toast', '预检通过，可点击「确认应用导入」写入配置', 'info')
    }
  } catch (e: unknown) {
    emit('toast', `导入失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div
    @click.self="$emit('close')"
    class="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/45 backdrop-blur-[3px] p-4 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-2xl w-full overflow-hidden">
      <div class="px-5 py-4 border-b og-border flex items-center justify-between gap-3">
        <div>
          <h3 class="font-semibold text-sm">配置快照导出 / 跨环境导入</h3>
          <div class="og-muted mt-0.5">用于开发 → 测试 → 生产环境一键迁移策略参数、Prompt 模板、角色矩阵与动态菜单。</div>
        </div>
        <button @click="$emit('close')" class="og-icon-btn">✕</button>
      </div>

      <div class="p-5 space-y-4">
        <div class="flex p-0.5 rounded-lg og-surface border w-fit">
          <button
            @click="tab = 'export'"
            :class="tab === 'export' ? 'bg-indigo-600 text-white' : 'og-muted'"
            class="px-3.5 py-1 rounded-md cursor-pointer font-medium transition"
          >
            导出快照
          </button>
          <button
            @click="tab = 'import'"
            :class="tab === 'import' ? 'bg-indigo-600 text-white' : 'og-muted'"
            class="px-3.5 py-1 rounded-md cursor-pointer font-medium transition"
          >
            导入快照
          </button>
        </div>

        <div v-if="tab === 'export'" class="og-surface border rounded-xl p-4 space-y-3">
          <div class="font-semibold">导出内容清单（`omnigate.config.v1`）</div>
          <ul class="space-y-1.5 og-muted list-disc pl-5">
            <li>策略中心全部插件开关、优先级、容错模式与 JSON 参数配置</li>
            <li>Prompt Hub 全部系统提示词模板与作用范围</li>
            <li>RBAC 自定义/预置角色权限矩阵与数据范围</li>
            <li>动态菜单与按钮资源树（含自定义内嵌页与外链）</li>
          </ul>
          <div class="og-badge-success px-3 py-2 rounded-lg">
            安全保障：自动剥离上游供应商 API Key、应用 App Key 与成员密码哈希，可安全纳入 Git 或交付运维。
          </div>
          <div class="pt-1">
            <button @click="downloadExport" :disabled="busy" class="og-btn-primary px-4 py-2 rounded-lg font-medium cursor-pointer disabled:opacity-50">
              {{ busy ? '生成快照中...' : '下载配置快照 (.json)' }}
            </button>
          </div>
        </div>

        <div v-else class="space-y-3">
          <div class="flex items-center justify-between gap-2">
            <span class="og-muted">上传 `.json` 快照文件或直接粘贴内容：</span>
            <label class="og-btn-ghost px-3 py-1 rounded-lg border cursor-pointer font-medium">
              选择 JSON 文件
              <input type="file" accept=".json,application/json" @change="handleFileSelect" class="hidden" />
            </label>
          </div>
          <textarea
            v-model="jsonDraft"
            rows="9"
            placeholder='{ "schema_version": "omnigate.config.v1", ... }'
            class="og-code w-full border rounded-xl p-3 font-mono text-[11px] leading-relaxed"
          />

          <div v-if="dryRunSummary" class="og-surface border rounded-xl p-3 grid grid-cols-2 sm:grid-cols-4 gap-2 text-center">
            <div>
              <div class="og-muted">更新策略</div>
              <div class="font-mono font-semibold text-sm">{{ dryRunSummary.plugins_updated }}</div>
            </div>
            <div>
              <div class="og-muted">同步 Prompt</div>
              <div class="font-mono font-semibold text-sm">{{ dryRunSummary.prompts_upserted }}</div>
            </div>
            <div>
              <div class="og-muted">同步角色</div>
              <div class="font-mono font-semibold text-sm">{{ dryRunSummary.roles_upserted }}</div>
            </div>
            <div>
              <div class="og-muted">同步菜单</div>
              <div class="font-mono font-semibold text-sm">{{ dryRunSummary.menus_upserted }}</div>
            </div>
          </div>

          <div class="flex items-center justify-end gap-2">
            <button
              @click="runImport(true)"
              :disabled="busy || !jsonDraft.trim()"
              class="og-btn-ghost px-3.5 py-2 rounded-lg border cursor-pointer disabled:opacity-50"
            >
              预检变更 (Dry-Run)
            </button>
            <button
              @click="runImport(false)"
              :disabled="busy || !jsonDraft.trim()"
              class="og-btn-primary px-4 py-2 rounded-lg font-medium cursor-pointer disabled:opacity-50"
            >
              确认应用导入
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
