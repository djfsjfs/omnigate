<script setup lang="ts">
export interface CommandPaletteItem {
  id: string
  group: string
  label: string
  hint: string
  run: () => void
}

defineProps<{
  query: string
  items: CommandPaletteItem[]
}>()

defineEmits<{
  (e: 'update:query', val: string): void
  (e: 'execute', item: CommandPaletteItem): void
  (e: 'close'): void
}>()
</script>

<template>
  <div
    @click.self="$emit('close')"
    class="fixed inset-0 z-50 flex items-start justify-center pt-[12vh] bg-slate-950/45 backdrop-blur-[3px] p-4 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-lg w-full overflow-hidden shadow-2xl">
      <div class="p-3 border-b og-border flex items-center gap-2">
        <svg class="w-4 h-4 og-muted shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <circle cx="11" cy="11" r="7" />
          <path d="m20 20-3.5-3.5" />
        </svg>
        <input
          :value="query"
          @input="$emit('update:query', ($event.target as HTMLInputElement).value)"
          autofocus
          placeholder="输入页面、供应商、模型或操作名快速跳转..."
          class="w-full bg-transparent focus:outline-none text-sm"
          @keydown.enter="items[0] && $emit('execute', items[0])"
        />
        <kbd class="og-surface border px-1.5 py-0.5 rounded font-mono text-[10px] og-muted">ESC</kbd>
      </div>
      <div class="max-h-80 overflow-y-auto p-2 space-y-1">
        <div v-if="!items.length" class="og-muted py-8 text-center">无匹配项</div>
        <button
          v-for="item in items"
          :key="item.id"
          @click="$emit('execute', item)"
          class="w-full px-3 py-2 rounded-lg og-row-hover flex items-center justify-between gap-2 text-left cursor-pointer"
        >
          <div class="flex items-center gap-2 min-w-0">
            <span class="og-surface border px-1.5 py-0.5 rounded text-[10px] og-muted shrink-0">{{ item.group }}</span>
            <span class="font-medium truncate">{{ item.label }}</span>
          </div>
          <span class="font-mono og-muted text-[11px] truncate max-w-[180px]">{{ item.hint }}</span>
        </button>
      </div>
    </div>
  </div>
</template>
