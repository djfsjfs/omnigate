<script setup lang="ts">
import { computed, nextTick, onBeforeUpdate, onMounted, ref, watch } from 'vue'

export interface CommandPaletteItem {
  id: string
  group: string
  label: string
  hint: string
  run: () => void
}

const props = defineProps<{
  query: string
  items: CommandPaletteItem[]
}>()

const emit = defineEmits<{
  (e: 'update:query', val: string): void
  (e: 'execute', item: CommandPaletteItem): void
  (e: 'close'): void
}>()

const activeIndex = ref(0)
const inputRef = ref<HTMLInputElement | null>(null)
const itemEls = ref<HTMLElement[]>([])

onBeforeUpdate(() => {
  itemEls.value = []
})

onMounted(() => {
  nextTick(() => inputRef.value?.focus())
})

watch(
  () => [props.query, props.items.length],
  () => {
    activeIndex.value = 0
  }
)

const groupedData = computed(() => {
  const groups: { group: string; entries: { item: CommandPaletteItem; visualIdx: number }[] }[] = []
  const map = new Map<string, CommandPaletteItem[]>()
  for (const item of props.items) {
    let arr = map.get(item.group)
    if (!arr) {
      arr = []
      map.set(item.group, arr)
    }
    arr.push(item)
  }
  const flat: CommandPaletteItem[] = []
  let idx = 0
  for (const [group, list] of map.entries()) {
    const entries = list.map((item) => {
      flat.push(item)
      return { item, visualIdx: idx++ }
    })
    groups.push({ group, entries })
  }
  return { groups, flat }
})

const groupedItems = computed(() => groupedData.value.groups)
const flatVisualItems = computed(() => groupedData.value.flat)

const activeItemId = computed(() => {
  const chosen = flatVisualItems.value[activeIndex.value]
  return chosen ? `og-cmd-opt-${activeIndex.value}` : undefined
})

function highlightParts(text: string): { text: string; hit: boolean }[] {
  const q = props.query.trim()
  if (!q) return [{ text, hit: false }]
  const lower = text.toLowerCase()
  const qLower = q.toLowerCase()
  const out: { text: string; hit: boolean }[] = []
  let pos = 0
  while (pos < text.length) {
    const idx = lower.indexOf(qLower, pos)
    if (idx === -1) {
      out.push({ text: text.slice(pos), hit: false })
      break
    }
    if (idx > pos) out.push({ text: text.slice(pos, idx), hit: false })
    out.push({ text: text.slice(idx, idx + q.length), hit: true })
    pos = idx + q.length
  }
  return out
}

function moveSelection(delta: number) {
  const total = flatVisualItems.value.length
  if (!total) return
  activeIndex.value = (activeIndex.value + delta + total) % total
  nextTick(() => {
    const el = itemEls.value[activeIndex.value]
    if (el && typeof el.scrollIntoView === 'function') {
      el.scrollIntoView({ block: 'nearest' })
    }
  })
}

function executeSelected(ev?: KeyboardEvent) {
  if (ev && (ev.isComposing || ev.keyCode === 229)) return
  const chosen = flatVisualItems.value[activeIndex.value] || flatVisualItems.value[0]
  if (chosen) emit('execute', chosen)
}
</script>

<template>
  <div
    @click.self="$emit('close')"
    role="dialog"
    aria-modal="true"
    aria-label="快捷命令面板"
    class="fixed inset-0 z-[55] flex items-start justify-center pt-[12vh] og-backdrop p-4 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-lg w-full overflow-hidden">
      <div class="p-3 border-b og-border flex items-center gap-2">
        <svg class="w-4 h-4 og-muted shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <circle cx="11" cy="11" r="7" />
          <path d="m20 20-3.5-3.5" />
        </svg>
        <input
          ref="inputRef"
          role="combobox"
          aria-expanded="true"
          aria-controls="og-cmd-listbox"
          :aria-activedescendant="activeItemId"
          :value="query"
          @input="$emit('update:query', ($event.target as HTMLInputElement).value)"
          autofocus
          placeholder="搜索页面、企业治理、供应商、模型、插件或应用..."
          class="w-full bg-transparent focus:outline-none text-sm"
          @keydown.down.prevent="moveSelection(1)"
          @keydown.up.prevent="moveSelection(-1)"
          @keydown.tab.prevent="moveSelection($event.shiftKey ? -1 : 1)"
          @keydown.enter.prevent="executeSelected($event)"
        />
        <button
          v-if="query"
          type="button"
          aria-label="清空搜索"
          @click="$emit('update:query', ''); inputRef?.focus()"
          class="og-icon-btn shrink-0 text-[11px]"
        >
          ✕
        </button>
        <kbd class="og-kbd shrink-0">ESC</kbd>
      </div>
      <div id="og-cmd-listbox" role="listbox" class="max-h-80 overflow-y-auto og-scrollbar p-2 space-y-2">
        <div v-if="!items.length" class="og-muted py-8 text-center">无匹配项，请尝试其他关键词</div>
        <div v-for="grp in groupedItems" :key="grp.group" class="space-y-0.5">
          <div
            class="px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider og-muted sticky top-0 z-10 backdrop-blur-xs"
            style="background-color: color-mix(in srgb, var(--og-card) 94%, transparent)"
          >
            {{ grp.group }}
          </div>
          <button
            v-for="entry in grp.entries"
            :id="`og-cmd-opt-${entry.visualIdx}`"
            :key="entry.item.id"
            type="button"
            role="option"
            :aria-selected="entry.visualIdx === activeIndex"
            :ref="(el) => { if (el) itemEls[entry.visualIdx] = el as HTMLElement }"
            @mouseenter="activeIndex = entry.visualIdx"
            @click="$emit('execute', entry.item)"
            :class="entry.visualIdx === activeIndex ? 'og-nav-active' : 'og-row-hover border-transparent'"
            class="w-full px-3 py-2 rounded-lg border flex items-center justify-between gap-2 text-left cursor-pointer"
          >
            <div class="flex items-center gap-2 min-w-0">
              <span class="font-medium truncate">
                <template v-for="(seg, si) in highlightParts(entry.item.label)" :key="si">
                  <mark v-if="seg.hit" class="rounded px-0.5 font-semibold" style="background-color: var(--og-accent-soft); color: var(--og-accent-text)">{{ seg.text }}</mark>
                  <template v-else>{{ seg.text }}</template>
                </template>
              </span>
            </div>
            <span class="font-mono og-muted text-[11px] truncate max-w-[190px]">{{ entry.item.hint }}</span>
          </button>
        </div>
      </div>
      <div class="px-3 py-2 border-t og-border og-surface flex flex-wrap items-center justify-between gap-2 text-[11px] og-muted">
        <span class="flex items-center gap-1.5 flex-wrap">
          <kbd class="og-kbd">↑</kbd><kbd class="og-kbd">↓</kbd><span>选择</span>
          <kbd class="og-kbd">Tab</kbd><span>下一项</span>
          <kbd class="og-kbd">↵</kbd><span>跳转</span>
          <kbd class="og-kbd">Esc</kbd><span>关闭</span>
        </span>
        <span class="font-mono og-tabular">共 {{ items.length }} 项</span>
      </div>
    </div>
  </div>
</template>
