<script setup lang="ts">
defineProps<{
  title: string
  message: string
  detail?: string
  confirmText: string
  tone: 'danger' | 'warn' | 'accent'
}>()

defineEmits<{
  (e: 'confirm'): void
  (e: 'cancel'): void
}>()
</script>

<template>
  <div
    @click.self="$emit('cancel')"
    class="fixed inset-0 z-[60] flex items-center justify-center bg-slate-950/50 backdrop-blur-[3px] p-4 text-xs"
  >
    <div class="og-card og-modal-panel border rounded-2xl max-w-md w-full p-5 space-y-4">
      <div class="flex items-start gap-3">
        <div
          :class="
            tone === 'danger'
              ? 'og-badge-danger'
              : tone === 'warn'
                ? 'og-badge-warn'
                : 'og-badge-accent'
          "
          class="w-9 h-9 rounded-xl flex items-center justify-center shrink-0"
        >
          <svg class="w-4.5 h-4.5" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z" />
            <line x1="12" y1="9" x2="12" y2="13" />
            <line x1="12" y1="17" x2="12.01" y2="17" />
          </svg>
        </div>
        <div class="min-w-0 flex-1 space-y-1.5">
          <h3 class="font-semibold text-sm">{{ title }}</h3>
          <p class="leading-relaxed">{{ message }}</p>
          <p v-if="detail" class="og-surface border rounded-lg px-3 py-2 og-muted leading-relaxed">
            {{ detail }}
          </p>
        </div>
      </div>
      <div class="flex items-center justify-end gap-2 pt-1">
        <button @click="$emit('cancel')" class="og-btn-ghost px-3.5 py-1.5 rounded-lg border cursor-pointer">
          取消 (Esc)
        </button>
        <button
          @click="$emit('confirm')"
          :class="
            tone === 'danger'
              ? 'bg-rose-600 hover:bg-rose-500 text-white'
              : tone === 'warn'
                ? 'bg-amber-600 hover:bg-amber-500 text-white'
                : 'og-btn-primary'
          "
          class="px-4 py-1.5 rounded-lg font-medium cursor-pointer transition"
        >
          {{ confirmText }}
        </button>
      </div>
    </div>
  </div>
</template>
