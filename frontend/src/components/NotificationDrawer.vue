<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import {
  api,
  type InAppNotificationItem,
  type SmtpSettingsItem,
  type UpcomingSunsetItem,
} from '../api/client'

const props = defineProps<{
  items: InAppNotificationItem[]
  unreadCount: number
  upcomingSunsets: UpcomingSunsetItem[]
  canManageModels: boolean
  canManageSmtp?: boolean
  canReadModels?: boolean
  canReadApps?: boolean
  canAccessHub?: boolean
  initialTab?: 'inbox' | 'smtp'
  formatTime: (iso: string | null) => string
  confirmAction?: (opts: {
    title: string
    message: string
    detail?: string
    confirmText?: string
    tone?: 'danger' | 'warn' | 'primary'
  }) => Promise<boolean>
}>()

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'refresh'): void
  (e: 'jump-model', modelName: string): void
  (e: 'jump-enterprise-hub', tab: string): void
  (e: 'jump-near-budget'): void
  (e: 'toast', msg: string, tone?: 'success' | 'error' | 'warn' | 'info'): void
}>()

const allowSmtp = computed(() => props.canManageSmtp ?? props.canManageModels)

const activeSubTab = ref<'inbox' | 'smtp'>(
  props.initialTab === 'smtp' && allowSmtp.value ? 'smtp' : 'inbox'
)
watch(
  () => props.initialTab,
  (next) => {
    if (!next) return
    const resolved = next === 'smtp' && allowSmtp.value ? 'smtp' : 'inbox'
    if (resolved !== activeSubTab.value) {
      activeSubTab.value = resolved
      if (resolved === 'smtp') loadSmtp(false)
    }
  }
)
const inboxFilter = ref<'all' | 'unread' | 'sunset' | 'approval' | 'finops_report'>('all')
const inboxSearchQuery = ref('')
const checkingSunsets = ref(false)
const markingAll = ref(false)

const isSunsetCategory = (cat?: string | null) =>
  cat === 'sunset' || cat === 'model_sunset' || cat === 'deprecation'

const categoryCounts = computed(() => {
  let sunset = 0
  let approval = 0
  let finops = 0
  for (const it of props.items) {
    if (it.category === 'approval') approval++
    else if (it.category === 'finops_report') finops++
    else if (isSunsetCategory(it.category)) sunset++
  }
  return { sunset, approval, finops }
})

const hasActiveInboxFilter = computed(
  () => inboxFilter.value !== 'all' || inboxSearchQuery.value.trim().length > 0
)

function resetInboxFilters() {
  inboxFilter.value = 'all'
  inboxSearchQuery.value = ''
}

const filteredNotifications = computed(() => {
  const q = inboxSearchQuery.value.trim().toLowerCase()
  return props.items.filter((it) => {
    if (inboxFilter.value === 'unread' && it.is_read) return false
    if (inboxFilter.value === 'sunset' && !isSunsetCategory(it.category)) return false
    if (inboxFilter.value === 'approval' && it.category !== 'approval') return false
    if (inboxFilter.value === 'finops_report' && it.category !== 'finops_report') return false
    if (!q) return true
    return (
      (it.title || '').toLowerCase().includes(q) ||
      (it.content || '').toLowerCase().includes(q) ||
      (it.related_model || '').toLowerCase().includes(q)
    )
  })
})

async function guardLeaveSmtp(): Promise<boolean> {
  if (activeSubTab.value !== 'smtp' || !smtpDirty.value) return true
  if (props.confirmAction) {
    return await props.confirmAction({
      title: '放弃未保存的 SMTP 配置？',
      message: '当前邮件服务器设置存在未保存修改，离开后修改将丢失。',
      confirmText: '放弃修改',
      tone: 'warn',
    })
  }
  return true
}

async function handleClose() {
  if (!(await guardLeaveSmtp())) return
  emit('close')
}

defineExpose({ requestClose: handleClose })

async function switchSubTab(nextTab: 'inbox' | 'smtp') {
  if (nextTab === activeSubTab.value) return
  if (nextTab === 'inbox' && !(await guardLeaveSmtp())) return
  activeSubTab.value = nextTab
  if (nextTab === 'smtp') loadSmtp(false)
}

function handleNotificationCardClick(item: InAppNotificationItem) {
  if (typeof window !== 'undefined' && window.getSelection()?.toString().trim()) {
    return
  }
  markRead(item)
}

function handleJumpRelatedModel(item: InAppNotificationItem) {
  markRead(item)
  emit('jump-model', item.related_model)
}

function handleJumpEnterpriseHub(item: InAppNotificationItem, tab: string) {
  markRead(item)
  emit('jump-enterprise-hub', tab)
}

function handleJumpNearBudget(item: InAppNotificationItem) {
  markRead(item)
  emit('jump-near-budget')
}

// SMTP config state
const smtpLoading = ref(false)
const smtpLoaded = ref(false)
const smtpLoadError = ref('')
const smtpSaving = ref(false)
const smtpTesting = ref(false)
const smtpSnapshot = ref('')
const markingIds = ref<Set<number>>(new Set())
const testToEmail = ref('')
const smtpForm = ref({
  enabled: false,
  host: '',
  port: 587,
  username: '',
  password: '',
  from_email: '',
  use_tls: true,
  use_ssl: false,
  extra_recipients: '',
})
const smtpDirty = computed(
  () => smtpLoaded.value && Boolean(smtpSnapshot.value) && JSON.stringify(smtpForm.value) !== smtpSnapshot.value
)
const smtpMeta = ref<Pick<SmtpSettingsItem, 'configured' | 'has_password' | 'recipient_count' | 'recipient_preview'>>({
  configured: false,
  has_password: false,
  recipient_count: 0,
  recipient_preview: [],
})

async function loadSmtp(force = false) {
  if (!allowSmtp.value) return
  if (smtpLoaded.value && !force) return
  smtpLoading.value = true
  smtpLoadError.value = ''
  try {
    const res = await api.getSmtpSettings()
    smtpForm.value = {
      enabled: res.enabled,
      host: res.host || '',
      port: res.port || 587,
      username: res.username || '',
      password: '',
      from_email: res.from_email || '',
      use_tls: res.use_tls,
      use_ssl: res.use_ssl,
      extra_recipients: res.extra_recipients || '',
    }
    smtpMeta.value = {
      configured: res.configured,
      has_password: !!res.has_password,
      recipient_count: res.recipient_count || 0,
      recipient_preview: res.recipient_preview || [],
    }
    smtpLoaded.value = true
    smtpSnapshot.value = JSON.stringify(smtpForm.value)
  } catch (e: unknown) {
    const msg = e instanceof Error ? e.message : String(e)
    smtpLoadError.value = msg
    emit('toast', `加载 SMTP 配置失败：${msg}`, 'error')
  } finally {
    smtpLoading.value = false
  }
}

async function saveSmtp() {
  if (smtpSaving.value) return
  if (!smtpLoaded.value) {
    emit('toast', 'SMTP 配置尚未成功加载，已阻止保存以防覆盖已有设置，请先重试加载', 'warn')
    return
  }
  const portNum = Number(smtpForm.value.port)
  if (!Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
    emit('toast', 'SMTP 端口必须是 1 ~ 65535 之间的整数', 'warn')
    return
  }
  smtpSaving.value = true
  try {
    const res = await api.updateSmtpSettings({ ...smtpForm.value, port: portNum })
    smtpForm.value.password = ''
    smtpMeta.value = {
      configured: res.configured,
      has_password: !!res.has_password,
      recipient_count: res.recipient_count || 0,
      recipient_preview: res.recipient_preview || [],
    }
    smtpSnapshot.value = JSON.stringify(smtpForm.value)
    emit('toast', 'SMTP 邮件通知配置已保存', 'success')
  } catch (e: unknown) {
    emit('toast', `保存 SMTP 失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    smtpSaving.value = false
  }
}

async function sendTestEmail() {
  if (smtpTesting.value) return
  if (!smtpLoaded.value) {
    emit('toast', '请先成功加载 SMTP 配置后再发送测试邮件', 'warn')
    return
  }
  if (smtpDirty.value) {
    emit('toast', '检测到未保存的 SMTP 修改，请先点击「保存邮件配置」后再发送测试邮件', 'warn')
    return
  }
  const recipient = testToEmail.value.trim()
  if (!recipient) {
    emit('toast', '请输入测试收件人邮箱', 'warn')
    return
  }
  smtpTesting.value = true
  try {
    const res = await api.testSmtpSettings(recipient)
    emit('toast', res.detail, res.ok ? 'success' : 'warn')
  } catch (e: unknown) {
    emit('toast', `发送测试邮件失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    smtpTesting.value = false
  }
}

async function markRead(item: InAppNotificationItem) {
  if (item.is_read || markingIds.value.has(item.id)) return
  markingIds.value.add(item.id)
  try {
    await api.markNotificationRead(item.id)
    emit('refresh')
  } catch (e: unknown) {
    emit('toast', `标记已读失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    markingIds.value.delete(item.id)
  }
}

async function markAllRead() {
  if (markingAll.value) return
  markingAll.value = true
  try {
    await api.markAllNotificationsRead()
    emit('refresh')
    emit('toast', '已将全部通知标为已读', 'success')
  } catch (e: unknown) {
    emit('toast', `操作失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    markingAll.value = false
  }
}

async function triggerCheckNow() {
  if (checkingSunsets.value) return
  checkingSunsets.value = true
  try {
    const res = await api.checkModelSunsetsNow()
    emit('refresh')
    emit(
      'toast',
      `巡检完成：扫描 ${res.scanned_models} 个计划下线模型，触发预警 ${res.notified.length} 个、到期停用 ${res.disabled.length} 个`,
      'success'
    )
  } catch (e: unknown) {
    emit('toast', `巡检失败：${e instanceof Error ? e.message : String(e)}`, 'error')
  } finally {
    checkingSunsets.value = false
  }
}

function formatHoursLeft(h: number): string {
  if (h <= 0) return '已到期'
  if (h >= 24) {
    const d = Math.floor(h / 24)
    const rem = Math.round(h % 24)
    return rem > 0 ? `剩 ${d} 天 ${rem} 小时` : `剩 ${d} 天`
  }
  return `剩 ${Math.max(0.1, h).toFixed(1)} 小时`
}

onMounted(() => {
  if (activeSubTab.value === 'smtp' && allowSmtp.value) {
    loadSmtp()
  }
})
</script>

<template>
  <div
    @click.self="handleClose"
    role="dialog"
    aria-modal="true"
    aria-labelledby="og-notif-drawer-title"
    class="fixed inset-0 z-50 flex justify-end og-backdrop text-xs"
  >
    <div class="og-drawer-panel og-card w-full max-w-xl h-full border-l flex flex-col">
      <!-- Header -->
      <div class="px-5 py-4 border-b og-border flex items-center justify-between gap-2 shrink-0">
        <div class="flex items-center gap-2">
          <span id="og-notif-drawer-title" class="font-semibold text-sm">站内通知与邮件预警中心</span>
          <span v-if="unreadCount > 0" class="og-badge-danger px-2 py-0.5 rounded-full font-mono text-[11px]">
            {{ unreadCount }} 未读
          </span>
          <span v-if="activeSubTab === 'smtp' && smtpDirty" class="og-badge-warn px-2 py-0.5 rounded-full text-[10px]">
            未保存修改
          </span>
        </div>
        <button type="button" @click="handleClose" class="og-icon-btn" aria-label="关闭通知中心">✕</button>
      </div>

      <!-- Sub-tabs -->
      <div class="px-5 pt-2.5 border-b og-border flex items-center justify-between gap-2 shrink-0">
        <div class="flex items-center gap-1">
          <button
            type="button"
            @click="switchSubTab('inbox')"
            :class="activeSubTab === 'inbox' ? 'border-b-2 font-semibold' : 'og-muted border-b-2 border-transparent'"
            :style="activeSubTab === 'inbox' ? 'border-color: var(--og-accent); color: var(--og-accent-text)' : ''"
            class="px-3 py-2 cursor-pointer"
          >
            站内消息 ({{ items.length }})
          </button>
          <button
            v-if="allowSmtp"
            type="button"
            @click="switchSubTab('smtp')"
            :class="activeSubTab === 'smtp' ? 'border-b-2 font-semibold' : 'og-muted border-b-2 border-transparent'"
            :style="activeSubTab === 'smtp' ? 'border-color: var(--og-accent); color: var(--og-accent-text)' : ''"
            class="px-3 py-2 cursor-pointer flex items-center gap-1.5"
          >
            <span>邮件服务器 (SMTP)</span>
            <span
              v-if="smtpLoaded"
              class="w-1.5 h-1.5 rounded-full"
              :class="smtpMeta.configured ? 'bg-emerald-500' : 'bg-slate-400'"
              :title="smtpMeta.configured ? 'SMTP 已配置' : 'SMTP 未配置'"
            />
          </button>
        </div>

        <div v-if="activeSubTab === 'inbox'" class="flex items-center gap-1.5 pb-1.5">
          <button
            v-if="canManageModels"
            @click="triggerCheckNow"
            :disabled="checkingSunsets"
            class="og-btn-ghost px-2.5 py-1 rounded-lg border cursor-pointer disabled:opacity-50"
            title="立即扫描即将下线的模型并发送通知"
          >
            {{ checkingSunsets ? '巡检中...' : '立即巡检' }}
          </button>
          <button
            v-if="unreadCount > 0"
            @click="markAllRead"
            :disabled="markingAll"
            class="og-badge-accent px-2.5 py-1 rounded-lg cursor-pointer disabled:opacity-50"
          >
            全部已读
          </button>
        </div>
      </div>

      <!-- Body: Inbox -->
      <div v-if="activeSubTab === 'inbox'" class="p-5 overflow-y-auto flex-1 space-y-4">
        <!-- Upcoming Sunset Schedule Summary -->
        <div v-if="upcomingSunsets.length" class="og-badge-warn rounded-xl p-3.5 space-y-2">
          <div class="flex items-center justify-between font-semibold">
            <span>计划下线模型预告 ({{ upcomingSunsets.length }})</span>
            <span class="font-normal text-[11px]">到达提前窗口自动发邮件与站内通知</span>
          </div>
          <div class="space-y-1.5">
            <div
              v-for="u in upcomingSunsets"
              :key="u.model_id"
              :role="canReadModels !== false ? 'button' : undefined"
              :tabindex="canReadModels !== false ? 0 : undefined"
              @click="(canReadModels !== false) && $emit('jump-model', u.model_name)"
              @keydown.enter.prevent="(canReadModels !== false) && $emit('jump-model', u.model_name)"
              @keydown.space.prevent="(canReadModels !== false) && $emit('jump-model', u.model_name)"
              :class="canReadModels !== false ? 'cursor-pointer hover:border-[var(--og-accent-border)]' : ''"
              class="og-card border rounded-lg px-3 py-2 flex items-center justify-between gap-2 transition"
            >
              <div class="min-w-0 space-y-0.5">
                <div class="flex items-center gap-1.5 flex-wrap">
                  <span class="font-mono font-semibold" style="color: var(--og-text)">{{ u.model_name }}</span>
                  <span class="og-muted">({{ u.provider_name }})</span>
                  <span v-if="u.notified" class="og-badge-success px-1.5 py-0.5 rounded text-[10px]">已预警</span>
                </div>
                <div class="og-muted text-[11px]">
                  下线时间：{{ formatTime(u.sunset_at) }} · 提前 {{ u.notice_hours }}h 通知
                  <span v-if="u.replacement_model"> · 推荐切换：{{ u.replacement_model }}</span>
                </div>
              </div>
              <span
                :class="u.hours_left <= u.notice_hours ? 'og-badge-danger' : 'og-badge-warn'"
                class="px-2 py-0.5 rounded font-mono shrink-0"
              >
                {{ formatHoursLeft(u.hours_left) }}
              </span>
            </div>
          </div>
        </div>

        <!-- Inbox Search & Filter Pills -->
        <div v-if="items.length" class="space-y-2">
          <div class="og-search-box">
            <svg class="og-search-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <circle cx="11" cy="11" r="7" />
              <path d="m20 20-3.5-3.5" />
            </svg>
            <input
              v-model="inboxSearchQuery"
              placeholder="搜索通知标题、正文或关联模型..."
              class="og-input w-full border rounded-lg py-1.5"
            />
            <button
              v-if="inboxSearchQuery"
              type="button"
              aria-label="清空搜索"
              @click="inboxSearchQuery = ''"
              class="og-search-clear"
            >
              ✕
            </button>
          </div>
          <div class="flex flex-wrap items-center gap-1.5">
            <button
              v-for="ft in [
                { id: 'all' as const, label: `全部 (${items.length})` },
                { id: 'unread' as const, label: `仅未读 (${unreadCount})` },
                { id: 'sunset' as const, label: `下线预警 (${categoryCounts.sunset})` },
                { id: 'approval' as const, label: `审批通知 (${categoryCounts.approval})` },
                { id: 'finops_report' as const, label: `成本报表 (${categoryCounts.finops})` },
              ]"
              :key="ft.id"
              type="button"
              @click="inboxFilter = ft.id"
              :class="inboxFilter === ft.id ? 'og-seg-active' : 'og-btn-ghost'"
              class="px-2.5 py-1 rounded-lg border text-[11px] cursor-pointer transition"
            >
              {{ ft.label }}
            </button>
          </div>
        </div>

        <!-- Notification Feed -->
        <div v-if="!filteredNotifications.length" class="og-surface border rounded-xl py-12 text-center og-muted space-y-2">
          <div>{{ items.length ? '当前筛选条件下暂无通知' : '暂无站内通知' }}</div>
          <div class="text-[11px]">
            {{ items.length ? '可调整搜索关键词或切换上方筛选条件查看全部历史消息。' : '当模型到达下线提前预警窗口或发生重要状态变更时，所有用户将在这里收到实时通知。' }}
          </div>
          <div v-if="hasActiveInboxFilter" class="pt-1">
            <button
              type="button"
              @click="resetInboxFilters"
              class="og-btn-ghost border px-3 py-1 rounded-lg text-[11px] cursor-pointer"
            >
              重置筛选
            </button>
          </div>
        </div>

        <div v-else class="space-y-2.5">
          <article
            v-for="item in filteredNotifications"
            :key="item.id"
            @click="handleNotificationCardClick(item)"
            :class="[
              item.is_read ? 'og-surface opacity-80' : 'og-card border-[var(--og-accent-border)]',
              item.level === 'critical' ? 'border-l-[3px]' : '',
            ]"
            :style="item.level === 'critical' ? 'border-left-color: var(--og-danger-text)' : ''"
            class="border rounded-xl p-3.5 space-y-1.5 cursor-pointer transition"
          >
            <div class="flex items-start justify-between gap-2">
              <div class="flex items-center gap-2 min-w-0">
                <span v-if="!item.is_read" class="w-2 h-2 rounded-full bg-rose-500 shrink-0" title="未读" />
                <span
                  :class="
                    item.level === 'critical'
                      ? 'og-badge-danger'
                      : item.level === 'warning'
                        ? 'og-badge-warn'
                        : 'og-badge-accent'
                  "
                  class="px-1.5 py-0.5 rounded text-[10px] font-semibold shrink-0"
                >
                  {{
                    item.category === 'approval'
                      ? '审批通知'
                      : item.category === 'finops_report'
                        ? '成本报表'
                        : isSunsetCategory(item.category)
                          ? item.level === 'critical'
                            ? '已下线'
                            : '下线预警'
                          : '系统通知'
                  }}
                </span>
                <span class="font-semibold truncate">{{ item.title }}</span>
              </div>
              <span class="og-muted font-mono text-[10px] shrink-0">{{ formatTime(item.created_at) }}</span>
            </div>
            <div class="whitespace-pre-wrap og-muted leading-relaxed pl-1">{{ item.content }}</div>
            <div class="flex items-center justify-between gap-2 flex-wrap pt-1">
              <div class="flex items-center gap-2 flex-wrap">
                <button
                  v-if="item.related_model && canReadModels !== false"
                  type="button"
                  @click.stop="handleJumpRelatedModel(item)"
                  class="og-action-link text-[11px]"
                  style="color: var(--og-accent-text)"
                >
                  查看模型「{{ item.related_model }}」→
                </button>
                <button
                  v-if="item.category === 'approval' && canAccessHub !== false"
                  type="button"
                  @click.stop="handleJumpEnterpriseHub(item, 'approvals')"
                  class="og-action-link text-[11px]"
                  style="color: var(--og-accent-text)"
                >
                  前往审批流处理 →
                </button>
                <button
                  v-if="item.category === 'finops_report' && canAccessHub !== false"
                  type="button"
                  @click.stop="handleJumpEnterpriseHub(item, 'finops')"
                  class="og-action-link text-[11px]"
                  style="color: var(--og-accent-text)"
                >
                  查看部门预算池 →
                </button>
                <button
                  v-if="item.category === 'finops_report' && item.level === 'warning' && canReadApps !== false"
                  type="button"
                  @click.stop="handleJumpNearBudget(item)"
                  class="og-action-link text-[11px]"
                  style="color: var(--og-warn-text)"
                >
                  查看 ≥80% 高危应用 →
                </button>
              </div>
              <span v-if="item.is_read" class="text-[10px] og-muted">已读</span>
              <button
                v-else
                type="button"
                @click.stop="markRead(item)"
                class="og-action-link text-[10px]"
                style="color: var(--og-accent-text)"
              >
                标为已读
              </button>
            </div>
          </article>
        </div>
      </div>

      <!-- Body: SMTP Configuration -->
      <div v-else class="p-5 overflow-y-auto flex-1 space-y-4">
        <div class="og-surface border rounded-xl p-3.5 space-y-1">
          <div class="font-semibold">全员邮件收件人自动汇总</div>
          <div class="og-muted leading-relaxed">
            发送模型下线邮件时，系统会自动去重收集：<strong>所有启用应用的负责人邮箱 (owner_email)</strong> +
            <strong>控制台成员邮箱</strong> + 下方「附加抄送邮箱」。当前已识别
            <span class="font-mono font-semibold" style="color: var(--og-accent-text)">{{ smtpMeta.recipient_count }}</span> 个收件邮箱。
          </div>
          <div v-if="smtpMeta.recipient_preview.length" class="font-mono text-[11px] og-muted pt-1 break-all">
            预览：{{ smtpMeta.recipient_preview.join(', ') }}
          </div>
        </div>

        <div v-if="smtpLoading" class="space-y-3">
          <div class="og-skeleton h-10 rounded-lg" />
          <div class="og-skeleton h-10 rounded-lg" />
          <div class="og-skeleton h-20 rounded-lg" />
        </div>

        <div v-else-if="smtpLoadError && !smtpLoaded" class="og-badge-danger rounded-xl p-4 space-y-2.5">
          <div class="font-semibold">无法加载 SMTP 邮件配置</div>
          <div class="text-[11px] opacity-90">{{ smtpLoadError }}</div>
          <button
            type="button"
            @click="loadSmtp(true)"
            class="og-btn-ghost px-3 py-1.5 rounded-lg border cursor-pointer"
          >
            重新加载配置
          </button>
        </div>

        <div v-else class="space-y-3.5">
          <label class="og-surface border rounded-xl px-3.5 py-2.5 flex items-center justify-between cursor-pointer">
            <div>
              <div class="font-medium">启用 SMTP 邮件发送</div>
              <div class="og-muted text-[11px]">关闭时仍会正常发送站内通知，不会影响定时预警流程</div>
            </div>
            <button
              type="button"
              role="switch"
              :aria-checked="smtpForm.enabled"
              @click="smtpForm.enabled = !smtpForm.enabled"
              :data-on="String(smtpForm.enabled)"
              class="og-switch"
            >
              <span class="og-switch-knob" />
            </button>
          </label>

          <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div class="sm:col-span-2">
              <label class="block og-muted mb-1">SMTP 服务器地址 (Host)</label>
              <input v-model="smtpForm.host" placeholder="例如 smtp.qq.com / smtp.exmail.qq.com" class="og-input w-full border rounded-lg px-3 py-2 font-mono" />
            </div>
            <div>
              <label class="block og-muted mb-1">端口 (Port)</label>
              <input v-model.number="smtpForm.port" type="number" min="1" max="65535" class="og-input w-full border rounded-lg px-3 py-2 font-mono" />
            </div>
          </div>

          <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label class="block og-muted mb-1">SMTP 账号 (Username)</label>
              <input v-model="smtpForm.username" name="smtp_username" autocomplete="off" placeholder="noreply@company.com" class="og-input w-full border rounded-lg px-3 py-2 font-mono" />
            </div>
            <div>
              <label class="block og-muted mb-1">SMTP 密码 / 授权码</label>
              <input
                v-model="smtpForm.password"
                name="smtp_password"
                type="password"
                autocomplete="new-password"
                :placeholder="smtpMeta.has_password ? '已加密保存（留空保持不变）' : '输入密码或邮箱授权码'"
                class="og-input w-full border rounded-lg px-3 py-2 font-mono"
              />
            </div>
          </div>

          <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label class="block og-muted mb-1">发件人邮箱 (From)</label>
              <input v-model="smtpForm.from_email" placeholder="留空默认使用 SMTP 账号" class="og-input w-full border rounded-lg px-3 py-2 font-mono" />
            </div>
            <div class="flex items-end gap-4 pb-2">
              <label class="flex items-center gap-1.5 cursor-pointer">
                <input v-model="smtpForm.use_tls" type="checkbox" @change="smtpForm.use_tls && (smtpForm.use_ssl = false)" />
                <span>STARTTLS (587)</span>
              </label>
              <label class="flex items-center gap-1.5 cursor-pointer">
                <input v-model="smtpForm.use_ssl" type="checkbox" @change="smtpForm.use_ssl && (smtpForm.use_tls = false)" />
                <span>SSL (465)</span>
              </label>
            </div>
          </div>

          <div>
            <label class="block og-muted mb-1">附加全员通知邮箱 / 邮件组（逗号或换行分隔）</label>
            <textarea
              v-model="smtpForm.extra_recipients"
              rows="2"
              placeholder="all-dev@company.com, ai-ops@company.com"
              class="og-input w-full border rounded-lg px-3 py-2 font-mono"
            />
          </div>

          <div class="flex items-center justify-end gap-2 pt-1">
            <button @click="saveSmtp" :disabled="smtpSaving || !smtpLoaded" class="og-btn-primary px-4 py-2 rounded-lg font-medium cursor-pointer disabled:opacity-50">
              {{ smtpSaving ? '保存中...' : '保存邮件配置' }}
            </button>
          </div>

          <div class="pt-3 border-t og-border space-y-2">
            <div class="flex items-center justify-between">
              <span class="font-medium">测试邮件发送</span>
              <span v-if="smtpDirty" class="og-badge-warn px-1.5 py-0.5 rounded text-[10px]">有未保存修改</span>
            </div>
            <div class="flex items-center gap-2">
              <input
                v-model="testToEmail"
                placeholder="输入测试收件邮箱（必填，如 ops@company.com）"
                class="og-input flex-1 border rounded-lg px-3 py-2 font-mono"
              />
              <button
                type="button"
                @click="sendTestEmail"
                :disabled="smtpTesting || smtpSaving || !smtpLoaded || !testToEmail.trim()"
                class="og-btn-ghost px-3.5 py-2 rounded-lg border font-medium cursor-pointer disabled:opacity-50 shrink-0"
              >
                {{ smtpTesting ? '发送中...' : '发送测试邮件' }}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
