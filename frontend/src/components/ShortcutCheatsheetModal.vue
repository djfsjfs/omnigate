<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'

const props = defineProps<{
  visible: boolean
}>()

defineEmits<{
  close: []
}>()

const closeBtnRef = ref<HTMLButtonElement | null>(null)
let prevActiveEl: HTMLElement | null = null

function focusModalOpen() {
  if (!prevActiveEl && document.activeElement instanceof HTMLElement) {
    prevActiveEl = document.activeElement
  }
  nextTick(() => {
    closeBtnRef.value?.focus()
  })
}

function restoreModalFocus() {
  if (prevActiveEl) {
    const el = prevActiveEl
    prevActiveEl = null
    el.focus?.()
  }
}

watch(
  () => props.visible,
  (isVisible) => {
    if (isVisible) focusModalOpen()
    else restoreModalFocus()
  },
  { immediate: true }
)

onMounted(() => {
  if (props.visible) focusModalOpen()
})

onUnmounted(() => {
  restoreModalFocus()
})

interface ShortcutRow {
  keys: string[]
  joiner?: '+' | 'then' | '/'
  label: string
}

interface ShortcutGroup {
  id: string
  title: string
  subtitle?: string
  rows: ShortcutRow[]
}

const isMac = computed(() => {
  if (typeof navigator === 'undefined') return false
  const nav = navigator as Navigator & { userAgentData?: { platform?: string } }
  const platform = nav.userAgentData?.platform || navigator.platform || navigator.userAgent || ''
  return /mac|iphone|ipad|ipod/i.test(platform)
})

const modKey = computed(() => (isMac.value ? '⌘' : 'Ctrl'))

const groups = computed<ShortcutGroup[]>(() => [
  {
    id: 'global',
    title: '全局快捷操作',
    rows: [
      { keys: [modKey.value, 'K'], joiner: '+', label: '打开快捷命令面板' },
      { keys: [modKey.value, 'S'], joiner: '+', label: '保存当前表单 / 抽屉' },
      { keys: ['?'], label: '打开 / 关闭快捷键速查' },
      { keys: ['/'], label: '聚焦当前页搜索框' },
      { keys: ['Esc'], label: '逐层关闭弹窗 / 抽屉' },
    ],
  },
  {
    id: 'chords',
    title: '页面和弦导航',
    subtitle: 'g 后按单键',
    rows: [
      { keys: ['g', 'd'], joiner: 'then', label: '监控大盘' },
      { keys: ['g', 'l'], joiner: 'then', label: '审计日志' },
      { keys: ['g', 'p'], joiner: 'then', label: '供应商' },
      { keys: ['g', 'm'], joiner: 'then', label: '模型管理' },
      { keys: ['g', 's'], joiner: 'then', label: '策略中心' },
      { keys: ['g', 'h'], joiner: 'then', label: 'Prompt' },
      { keys: ['g', 'k'], joiner: 'then', label: '应用管理' },
      { keys: ['g', 't'], joiner: 'then', label: '在线调试' },
      { keys: ['g', 'r'], joiner: 'then', label: '权限中心' },
      { keys: ['g', 'e'], joiner: 'then', label: '企业治理中心' },
    ],
  },
  {
    id: 'playground',
    title: '在线调试与 Arena',
    rows: [
      { keys: [modKey.value, '↵'], joiner: '+', label: '发送请求 / 并发对比' },
      { keys: ['Esc'], label: '停止流式生成 / 关闭弹层' },
    ],
  },
  {
    id: 'logs-palette',
    title: '审计日志与命令面板',
    rows: [
      { keys: ['↑', '↓'], joiner: '/', label: '切换日志行或命令项' },
      { keys: ['↵'], label: '打开详情抽屉 / 执行命令' },
      { keys: ['Esc'], label: '收起抽屉或命令面板' },
    ],
  },
])
</script>

<template>
  <div
    v-if="visible"
    @click.self="$emit('close')"
    role="dialog"
    aria-modal="true"
    aria-labelledby="og-shortcut-modal-title"
    class="fixed inset-0 z-[58] flex items-center justify-center og-backdrop p-4 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-2xl w-full max-h-[90vh] flex flex-col overflow-hidden">
      <!-- Header -->
      <div class="px-5 py-4 border-b og-border flex items-start justify-between gap-3 shrink-0">
        <div class="min-w-0">
          <div class="flex items-center gap-2 flex-wrap">
            <h3 id="og-shortcut-modal-title" class="font-semibold text-sm">键盘快捷键速查</h3>
            <span class="og-badge-accent px-2 py-0.5 rounded-full font-mono text-[10px]">
              {{ isMac ? 'macOS · ⌘' : 'Windows / Linux · Ctrl' }}
            </span>
          </div>
          <div class="og-muted mt-0.5">
            在非输入状态下直接使用，可显著提升跨模块巡检与排障效率。
          </div>
        </div>
        <button
          ref="closeBtnRef"
          type="button"
          aria-label="关闭快捷键速查"
          @click="$emit('close')"
          class="og-icon-btn shrink-0"
        >
          ✕
        </button>
      </div>

      <!-- Grouped Cards -->
      <div class="grid grid-cols-1 sm:grid-cols-2 gap-3 p-5 flex-1 min-h-0 overflow-y-auto og-scrollbar">
        <section
          v-for="group in groups"
          :key="group.id"
          :class="group.id === 'chords' ? 'sm:col-span-2' : ''"
          class="og-surface border rounded-xl p-3.5 flex flex-col gap-2.5"
        >
          <div class="flex items-center justify-between gap-2 pb-1.5 border-b og-border">
            <h4 class="font-semibold text-[12px]">{{ group.title }}</h4>
            <span v-if="group.subtitle" class="og-muted text-[10px] font-mono">{{ group.subtitle }}</span>
          </div>
          <ul :class="group.id === 'chords' ? 'grid grid-cols-1 sm:grid-cols-2 gap-x-5 gap-y-1.5' : 'space-y-1.5'">
            <li
              v-for="row in group.rows"
              :key="`${group.id}-${row.label}`"
              class="flex items-center justify-between gap-2 py-0.5"
            >
              <span class="og-muted truncate">{{ row.label }}</span>
              <span class="inline-flex items-center gap-1 shrink-0">
                <template v-for="(k, ki) in row.keys" :key="ki">
                  <span
                    v-if="ki > 0 && row.joiner === '+'"
                    class="og-muted text-[10px] select-none"
                  >+</span>
                  <span
                    v-else-if="ki > 0 && row.joiner === '/'"
                    class="og-muted text-[10px] select-none"
                  >/</span>
                  <span
                    v-else-if="ki > 0 && row.joiner === 'then'"
                    class="og-muted text-[10px] select-none"
                  >→</span>
                  <kbd class="og-kbd">{{ k }}</kbd>
                </template>
              </span>
            </li>
          </ul>
        </section>
      </div>

      <!-- Footer -->
      <div class="px-5 py-2.5 border-t og-border og-surface flex flex-wrap items-center justify-between gap-2 text-[11px] og-muted shrink-0">
        <span>输入焦点位于文本框、下拉框或代码编辑器时自动暂停单键快捷键。</span>
        <span class="inline-flex items-center gap-1 shrink-0">
          <kbd class="og-kbd">Esc</kbd>
          <span>关闭</span>
        </span>
      </div>
    </div>
  </div>
</template>
