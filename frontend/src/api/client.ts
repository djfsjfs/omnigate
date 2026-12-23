export interface PluginConfigField {
  key: string
  label: string
  type: 'boolean' | 'integer' | 'number' | 'string' | 'select' | 'string_list'
  description: string
  unit?: string
  min?: number
  max?: number
  step?: number
  options?: { value: string; label: string }[]
}

export interface PluginItem {
  name: string
  title: string
  file_path: string
  description: string
  phase: 'pre' | 'post'
  hooks: string[]
  priority: number
  fail_mode: 'closed' | 'open'
  enabled: boolean
  overridden: boolean
  config: Record<string, unknown>
  config_schema: PluginConfigField[]
  default_error_code: string
  default_error_message: string
  is_external?: boolean
}

export interface ProviderPreset {
  adapter_type: string
  label: string
  default_base_url: string
  requires_api_key: boolean
  suggested_models: string[]
  default_price_in: number
  default_price_out: number
  description: string
  default_headers: Record<string, string>
}

export interface ProviderApiKeyItem {
  id: number
  label: string
  has_api_key: boolean
  api_key_masked: string
  encrypted?: boolean
  priority: number
  enabled: boolean
  ready: boolean
  circuit_state: 'CLOSED' | 'OPEN' | 'HALF_OPEN'
  last_health_status?: 'unknown' | 'ok' | 'error'
  last_health_latency_ms?: number
  last_checked_at?: string | null
}

export interface ProviderItem {
  id: number
  name: string
  adapter_type: string
  adapter_label: string
  base_url: string
  requires_api_key: boolean
  extra_headers: Record<string, string>
  timeout_sec: number
  description: string
  enabled: boolean
  ready: boolean
  ready_key_count: number
  model_count: number
  avg_ttft_ms: number
  suggested_models: string[]
  api_keys: ProviderApiKeyItem[]
}

export interface ScheduleRule {
  days: number[]
  start: string
  end: string
}

export interface ManagedModelItem {
  id: number
  provider_id: number
  provider_name: string
  provider_enabled: boolean
  adapter_type: string
  model_name: string
  upstream_model: string
  bound_key_id: number | null
  bound_key_label: string | null
  bound_key_ready: boolean
  fallback_to_backup_keys: boolean
  backup_key_count: number
  priority: number
  traffic_weight?: number
  price_in_per_1m: number
  price_out_per_1m: number
  price_cache_hit_per_1m: number
  price_cache_write_per_1m: number
  discount_rate: number
  off_peak_enabled: boolean
  off_peak_mode: 'peak' | 'off_peak'
  off_peak_rules: ScheduleRule[]
  off_peak_start: string
  off_peak_end: string
  off_peak_discount: number
  currently_off_peak: boolean
  free_quota_tokens: number
  used_free_tokens: number
  stop_on_free_exhausted: boolean
  context_length: number
  max_input_tokens: number
  max_output_tokens: number
  input_modalities: string[]
  output_modalities: string[]
  capabilities: string[]
  enabled: boolean
  routable: boolean
  run_status: string
}

export interface ModelSummaryItem {
  model: string
  ready_providers: number
  targets: string[]
}

export interface AppModelGrantItem {
  id?: number
  model_name: string
  enabled: boolean
  rpm_limit_override: number | null
  tpm_limit_override: number | null
  current_rpm?: number
  current_tpm?: number
}

export interface VirtualKeyItem {
  id: number
  key_masked: string
  plain_key?: string
  name: string
  allowed_models: string
  model_access_mode: 'all' | 'restricted'
  model_grants: AppModelGrantItem[]
  granted_model_count: number
  override_limit_count: number
  rpm_limit: number
  tpm_limit: number
  current_rpm?: number
  current_tpm?: number
  budget_cny: number
  used_cny: number
  budget_period?: 'total' | 'daily' | 'monthly'
  budget_reset_at?: string | null
  department?: string
  owner_email?: string
  max_concurrency?: number
  current_concurrency?: number
  expires_at?: string | null
  ip_whitelist?: string
  active: boolean
  created_at: string | null
}

export interface PluginTraceItem {
  plugin: string
  priority: number
  phase: string
  status: 'ok' | 'warn' | 'error' | 'skipped'
  detail: string
  duration_ms: number
}

export interface PlaygroundMessage {
  role: 'system' | 'user' | 'assistant'
  content: string
}

export interface PlaygroundResult {
  ok: boolean
  request_id: string
  status_code: number
  content?: string
  reasoning_content?: string | null
  tool_calls?: Record<string, unknown>[] | null
  error_code?: string
  error_message?: string
  provider_name: string
  provider_key_label: string
  cache_hit?: boolean
  fallback_triggered?: boolean
  tags: string[]
  ttft_ms: number
  total_ms: number
  prompt_tokens: number
  completion_tokens: number
  cost_cny: number
  pii_diff: { original: string; masked: string; replacements: Record<string, string> } | null
  plugin_trace: PluginTraceItem[]
  raw_response?: Record<string, unknown> | null
  response_headers?: Record<string, string>
}

export interface AuditLogItem {
  id: number
  request_id: string
  key_value: string
  logical_model: string
  provider_name: string
  provider_key_label: string
  status_code: number
  tags: string[]
  ttft_ms: number
  total_ms: number
  prompt_tokens: number
  completion_tokens: number
  cost_cny: number
  department?: string
  caller_user?: string
  caller_trace_id?: string
  prompt_preview: string
  plugin_trace: PluginTraceItem[]
  created_at: string | null
}

export interface PermissionItem {
  code: string
  label: string
  description: string
}

export interface PermissionGroup {
  group: string
  items: PermissionItem[]
}

export interface RoleItem {
  id: number
  code: string
  name: string
  description: string
  is_system: boolean
  data_scope: 'all' | 'own'
  permissions: string[]
  is_wildcard: boolean
  member_count: number
  updated_at: string | null
  created_at: string | null
}

export interface AdminUserItem {
  id: number
  username: string
  display_name: string
  role: string
  role_name: string
  data_scope: 'all' | 'own'
  allowed_app_ids: number[]
  active: boolean
  last_login_at: string | null
  created_at: string | null
}

export interface AdminAuditLogItem {
  id: number
  actor_username: string
  actor_role: string
  action: string
  resource_type: string
  resource_name: string
  detail: string
  client_ip: string
  created_at: string | null
}

export interface ExternalPluginFileItem {
  filename: string
  code: string
  size_bytes: number
}

export interface PromptTemplateItem {
  id: number
  name: string
  description: string
  version: number
  content: string
  target_scope: string
  inject_mode: 'prepend' | 'append' | 'replace'
  enabled: boolean
  updated_at: string | null
  created_at: string | null
}

export interface AlertWebhookItem {
  id: number
  name: string
  channel_type: 'feishu' | 'dingtalk' | 'wecom' | 'generic'
  webhook_url: string
  enabled: boolean
  on_budget_warn: boolean
  on_budget_exhausted: boolean
  on_circuit_open: boolean
  on_security_block: boolean
  cooldown_seconds: number
  last_triggered_at: string | null
  created_at: string | null
}

export interface MenuTreeNode {
  id: number
  parent_id: number | null
  code: string
  name: string
  node_type: 'directory' | 'menu' | 'button'
  route_type: 'builtin' | 'iframe' | 'external'
  component_key: string
  external_url: string
  perm_code: string
  icon: string
  sort_order: number
  visible: boolean
  enabled: boolean
  is_system: boolean
  description: string
  children: MenuTreeNode[]
}

export interface PaginatedLogsResponse {
  items: AuditLogItem[]
  total: number
  limit: number
  offset: number
}

export interface DryRunResult {
  blocked: boolean
  status_code: number
  error_code: string
  error_message: string
  original_model: string
  routed_model: string
  routed_target: string
  candidate_count: number
  pii_diff: { masked_items: { placeholder: string; original: string }[] } | null
  final_messages: { role: string; content: unknown }[]
  tags: string[]
  plugin_trace: PluginTraceItem[]
}

export interface ErrorCatalogEntry {
  code: string
  http_status: number
  source: 'gateway' | 'upstream'
  plugin: string
  retryable: boolean
  message: string
  suggestion: string
  customized: boolean
}

export interface StorageInfoData {
  audit_logs_count: number
  admin_audit_logs_count: number
  oldest_audit_at: string | null
  db_size_bytes: number
  db_size_kb: number
}

export interface StatsData {
  total_requests: number
  success_rate: number
  cache_hits: number
  cache_hit_rate: number
  fallback_count: number
  pii_count: number
  blocked_count: number
  total_cost_cny: number
  avg_ttft_ms: number
  active_concurrency?: number
  by_provider: { provider: string; requests: number; cost_cny: number }[]
  by_model?: { model: string; requests: number; tokens: number; cost_cny: number }[]
  by_department?: { department: string; requests: number; tokens: number; cost_cny: number }[]
  provider_health?: {
    provider_id: number
    provider_name: string
    adapter_type: string
    circuit_state: string
    last_health_status: string
    last_health_latency_ms: number
    last_checked_at: string | null
  }[]
  timeseries?: { label: string; requests: number; errors: number; avg_ttft_ms: number; cost_cny: number }[]
}

const ADMIN_TOKEN_KEY = 'omnigate_admin_token'
let unauthorizedHandler: (() => void) | null = null

export function getAdminToken(): string {
  return localStorage.getItem(ADMIN_TOKEN_KEY) || ''
}

export function setAdminToken(token: string) {
  localStorage.setItem(ADMIN_TOKEN_KEY, token)
}

export function clearAdminToken() {
  localStorage.removeItem(ADMIN_TOKEN_KEY)
}

export function onUnauthorized(cb: () => void) {
  unauthorizedHandler = cb
}

export function getAuthHeaders(): Record<string, string> {
  const token = getAdminToken()
  return token ? { Authorization: `Bearer ${token}` } : {}
}

async function req<T>(url: string, init?: RequestInit, timeoutMs?: number): Promise<T> {
  const defaultTimeout =
    url.startsWith('/api/playground/') || url.startsWith('/api/providers/health-check') ? 120_000 : 30_000
  const effectiveMs = timeoutMs ?? defaultTimeout
  const controller = !init?.signal ? new AbortController() : null
  const timer = controller ? setTimeout(() => controller.abort(), effectiveMs) : null

  let res: Response
  try {
    res = await fetch(url, {
      headers: { 'Content-Type': 'application/json', ...getAuthHeaders(), ...(init?.headers || {}) },
      ...init,
      signal: init?.signal ?? controller?.signal,
    })
  } catch (err: unknown) {
    if (err instanceof DOMException && err.name === 'AbortError') {
      throw new Error(`请求超时（超过 ${Math.round(effectiveMs / 1000)} 秒），请检查网关或上游服务状态`)
    }
    throw err
  } finally {
    if (timer) clearTimeout(timer)
  }

  if (res.status === 401 && !url.startsWith('/api/auth/')) {
    clearAdminToken()
    if (unauthorizedHandler) unauthorizedHandler()
  }
  if (!res.ok) {
    let msg = `HTTP ${res.status}`
    try {
      const err = await res.json()
      msg = err.detail || err.error?.message || msg
    } catch {
      msg = (await res.text()) || msg
    }
    throw new Error(msg)
  }
  return res.json() as Promise<T>
}

export const api = {
  getHealth: () => req<{ status: string; service: string; storage_backend?: string }>('/health'),
  getAuthStatus: () =>
    req<{
      auth_enabled: boolean
      authenticated: boolean
      user: string | null
      display_name?: string
      role?: string | null
      role_name?: string
      data_scope?: 'all' | 'own'
      permissions?: string[]
      menus?: MenuTreeNode[]
      is_super_admin?: boolean
      is_env_root?: boolean
    }>('/api/auth/status'),
  login: (username: string, password: string) =>
    req<{
      access_token: string
      token_type: string
      expires_in: number
      user: string
      display_name?: string
      role?: string
      role_name?: string
      data_scope?: 'all' | 'own'
      permissions?: string[]
      menus?: MenuTreeNode[]
      is_super_admin?: boolean
      is_env_root?: boolean
    }>('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  changePassword: (old_password: string, new_password: string) =>
    req<{ ok: boolean }>('/api/auth/change-password', {
      method: 'POST',
      body: JSON.stringify({ old_password, new_password }),
    }),
  logout: () => req<{ ok: boolean; revoked: boolean }>('/api/auth/logout', { method: 'POST' }),
  getPlugins: (scope = 'global') => req<PluginItem[]>(`/api/plugins?scope=${encodeURIComponent(scope)}`),
  dryRunPlugins: (body: { model: string; app_id?: number | null; prompt: string }) =>
    req<DryRunResult>('/api/plugins/dry-run', { method: 'POST', body: JSON.stringify(body) }),
  updatePlugin: (
    name: string,
    body: Partial<{ enabled: boolean; priority: number; fail_mode: string; config: Record<string, unknown> }>
  ) => req(`/api/plugins/${name}`, { method: 'PATCH', body: JSON.stringify(body) }),
  setPluginOverride: (name: string, app_id: number, enabled: boolean | null) =>
    req(`/api/plugins/${name}/override`, { method: 'PUT', body: JSON.stringify({ app_id, enabled }) }),
  clearCache: () => req('/api/plugins/cache/clear', { method: 'POST' }),
  reloadExternalPlugins: () =>
    req<{
      ok: boolean
      plugins_dir: string
      loaded: { name: string; title: string; file: string }[]
      errors: { file: string; error: string }[]
    }>('/api/plugins/reload', { method: 'POST' }),

  playgroundChat: (body: Record<string, unknown>) =>
    req<PlaygroundResult>('/api/playground/chat', { method: 'POST', body: JSON.stringify(body) }),

  getProviderPresets: () => req<ProviderPreset[]>('/api/providers/presets'),
  getProviders: () => req<ProviderItem[]>('/api/providers'),
  createProvider: (body: Record<string, unknown>) =>
    req<ProviderItem>('/api/providers', { method: 'POST', body: JSON.stringify(body) }),
  updateProvider: (id: number, body: Record<string, unknown>) =>
    req<ProviderItem>(`/api/providers/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteProvider: (id: number) => req(`/api/providers/${id}`, { method: 'DELETE' }),
  testProvider: (id: number, keyId?: number) =>
    req<{ ok: boolean; latency_ms: number; detail: string; models: string[]; provider: ProviderItem }>(
      `/api/providers/${id}/test${keyId ? `?key_id=${keyId}` : ''}`,
      { method: 'POST' }
    ),
  healthCheckProviders: (providerId?: number) =>
    req<{
      checked_count: number
      healthy_count: number
      checked_at: string
      results: {
        provider_id: number
        provider_name: string
        key_label: string
        ok: boolean
        latency_ms: number
        detail: string
      }[]
    }>(`/api/providers/health-check${providerId ? `?provider_id=${providerId}` : ''}`, { method: 'POST' }),

  addProviderKey: (providerId: number, body: Record<string, unknown>) =>
    req<ProviderItem>(`/api/providers/${providerId}/keys`, { method: 'POST', body: JSON.stringify(body) }),
  updateProviderKey: (providerId: number, keyId: number, body: Record<string, unknown>) =>
    req<ProviderItem>(`/api/providers/${providerId}/keys/${keyId}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteProviderKey: (providerId: number, keyId: number) =>
    req<ProviderItem>(`/api/providers/${providerId}/keys/${keyId}`, { method: 'DELETE' }),
  toggleKeyCircuit: (providerId: number, keyId: number, action: 'open' | 'close') =>
    req<ProviderItem>(`/api/providers/${providerId}/keys/${keyId}/circuit?action=${action}`, { method: 'POST' }),

  // Standalone Model Management
  getModels: (providerId?: number) =>
    req<ManagedModelItem[]>(providerId ? `/api/models?provider_id=${providerId}` : '/api/models'),
  createModel: (body: Record<string, unknown>) =>
    req<ManagedModelItem>('/api/models', { method: 'POST', body: JSON.stringify(body) }),
  updateModel: (modelId: number, body: Record<string, unknown>) =>
    req<ManagedModelItem>(`/api/models/${modelId}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteModel: (modelId: number) => req(`/api/models/${modelId}`, { method: 'DELETE' }),
  batchImportModels: (body: {
    provider_id: number
    bound_key_id?: number | null
    fallback_to_backup_keys?: boolean
    models: {
      model_name: string
      upstream_model?: string
      context_length?: number
      max_output_tokens?: number
      price_in_per_1m?: number
      price_out_per_1m?: number
      price_cache_hit_per_1m?: number
    }[]
  }) => req<{ ok: boolean; created: string[]; skipped: string[] }>('/api/models/batch', { method: 'POST', body: JSON.stringify(body) }),
  getModelsSummary: () => req<ModelSummaryItem[]>('/api/models-summary'),

  getKeys: () => req<VirtualKeyItem[]>('/api/keys'),
  createKey: (body: {
    name: string
    budget_cny: number
    budget_period?: 'total' | 'daily' | 'monthly'
    department?: string
    owner_email?: string
    max_concurrency?: number
    expires_at?: string | null
    ip_whitelist?: string
  }) => req<VirtualKeyItem>('/api/keys', { method: 'POST', body: JSON.stringify(body) }),
  updateKey: (
    id: number,
    body: Partial<{
      name: string
      active: boolean
      budget_cny: number
      budget_period: 'total' | 'daily' | 'monthly'
      department: string
      owner_email: string
      max_concurrency: number
      expires_at: string | null
      clear_expires_at: boolean
      ip_whitelist: string
    }>
  ) => req<VirtualKeyItem>(`/api/keys/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  updateKeyGrants: (
    id: number,
    body: {
      model_access_mode: 'all' | 'restricted'
      grants: {
        model_name: string
        enabled: boolean
        rpm_limit_override: number | null
        tpm_limit_override: number | null
      }[]
    }
  ) => req<VirtualKeyItem>(`/api/keys/${id}/grants`, { method: 'PUT', body: JSON.stringify(body) }),
  rotateKey: (id: number) => req<VirtualKeyItem>(`/api/keys/${id}/rotate`, { method: 'POST' }),
  resetKeyBudget: (id: number) => req<VirtualKeyItem>(`/api/keys/${id}/reset-budget`, { method: 'POST' }),

  getLogs: (tag = 'all') => req<AuditLogItem[]>(`/api/logs?tag=${encodeURIComponent(tag)}`),
  getLogsPaginated: (params: {
    tag?: string
    status?: string
    q?: string
    model?: string
    limit?: number
    offset?: number
  }) => {
    const qs = new URLSearchParams({ paginated: 'true' })
    if (params.tag && params.tag !== 'all') qs.set('tag', params.tag)
    if (params.status && params.status !== 'all') qs.set('status', params.status)
    if (params.q && params.q.trim()) qs.set('q', params.q.trim())
    if (params.model && params.model.trim()) qs.set('model', params.model.trim())
    qs.set('limit', String(params.limit ?? 25))
    qs.set('offset', String(params.offset ?? 0))
    return req<PaginatedLogsResponse>(`/api/logs?${qs.toString()}`)
  },
  getStats: (params?: { hours?: number; days?: number }) => {
    const qs = new URLSearchParams()
    if (params?.hours) qs.set('hours', String(params.hours))
    else if (params?.days) qs.set('days', String(params.days))
    const q = qs.toString()
    return req<StatsData>(q ? `/api/stats?${q}` : '/api/stats')
  },

  getAlerts: () => req<AlertWebhookItem[]>('/api/alerts'),
  createAlert: (body: Record<string, unknown>) =>
    req<AlertWebhookItem>('/api/alerts', { method: 'POST', body: JSON.stringify(body) }),
  updateAlert: (id: number, body: Record<string, unknown>) =>
    req<AlertWebhookItem>(`/api/alerts/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteAlert: (id: number) => req(`/api/alerts/${id}`, { method: 'DELETE' }),
  testAlert: (id: number) => req<{ ok: boolean; detail: string }>(`/api/alerts/${id}/test`, { method: 'POST' }),

  getPrompts: () => req<PromptTemplateItem[]>('/api/prompts'),
  createPrompt: (body: Record<string, unknown>) =>
    req<PromptTemplateItem>('/api/prompts', { method: 'POST', body: JSON.stringify(body) }),
  updatePrompt: (id: number, body: Record<string, unknown>) =>
    req<PromptTemplateItem>(`/api/prompts/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deletePrompt: (id: number) => req(`/api/prompts/${id}`, { method: 'DELETE' }),

  getPermissionCatalog: () => req<PermissionGroup[]>('/api/rbac/permissions'),
  getRoles: () => req<RoleItem[]>('/api/rbac/roles'),
  createRole: (body: { code: string; name: string; description: string; data_scope: 'all' | 'own'; permissions: string[] }) =>
    req<RoleItem>('/api/rbac/roles', { method: 'POST', body: JSON.stringify(body) }),
  updateRole: (
    id: number,
    body: Partial<{ name: string; description: string; data_scope: 'all' | 'own'; permissions: string[] }>
  ) => req<RoleItem>(`/api/rbac/roles/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteRole: (id: number) => req(`/api/rbac/roles/${id}`, { method: 'DELETE' }),

  getPermissionTree: () => req<MenuTreeNode[]>('/api/rbac/permission-tree'),
  getMenus: () => req<{ items: MenuTreeNode[]; tree: MenuTreeNode[] }>('/api/rbac/menus'),
  createMenu: (body: {
    parent_id?: number | null
    code: string
    name: string
    node_type: 'directory' | 'menu' | 'button'
    route_type?: 'builtin' | 'iframe' | 'external'
    component_key?: string
    external_url?: string
    perm_code?: string
    icon?: string
    sort_order?: number
    visible?: boolean
    enabled?: boolean
    description?: string
  }) => req<MenuTreeNode>('/api/rbac/menus', { method: 'POST', body: JSON.stringify(body) }),
  updateMenu: (
    id: number,
    body: Partial<{
      parent_id: number | null
      clear_parent: boolean
      name: string
      route_type: 'builtin' | 'iframe' | 'external'
      component_key: string
      external_url: string
      perm_code: string
      icon: string
      sort_order: number
      visible: boolean
      enabled: boolean
      description: string
    }>
  ) => req<MenuTreeNode>(`/api/rbac/menus/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteMenu: (id: number) => req(`/api/rbac/menus/${id}`, { method: 'DELETE' }),

  getUsers: () => req<AdminUserItem[]>('/api/users'),
  createUser: (body: { username: string; display_name?: string; password: string; role: string; allowed_app_ids?: number[] }) =>
    req<AdminUserItem>('/api/users', { method: 'POST', body: JSON.stringify(body) }),
  updateUser: (
    id: number,
    body: Partial<{ display_name: string; password: string; role: string; allowed_app_ids: number[]; active: boolean }>
  ) => req<AdminUserItem>(`/api/users/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteUser: (id: number) => req(`/api/users/${id}`, { method: 'DELETE' }),

  getAdminAuditLogs: (resourceType = 'all') =>
    req<AdminAuditLogItem[]>(`/api/admin-audit-logs?resource_type=${encodeURIComponent(resourceType)}`),
  exportConfigBundle: () => req<Record<string, unknown>>('/api/config/export'),
  importConfigBundle: (bundle: Record<string, unknown>, dry_run = false) =>
    req<{
      ok: boolean
      dry_run: boolean
      summary: { plugins_updated: number; prompts_upserted: number; roles_upserted: number; menus_upserted: number }
    }>('/api/config/import', { method: 'POST', body: JSON.stringify({ bundle, dry_run }) }),

  getErrorCatalog: () =>
    req<{ schema_sample: Record<string, unknown>; items: ErrorCatalogEntry[] }>('/api/diagnostics/error-catalog'),
  getStorageInfo: () => req<StorageInfoData>('/api/maintenance/storage-info'),
  cleanupLogs: (body: { retention_days: number; include_admin_audit?: boolean; optimize_db?: boolean }) =>
    req<{
      ok: boolean
      retention_days: number
      deleted_audit_logs: number
      deleted_admin_audit_logs: number
      db_size_before_kb: number
      db_size_after_kb: number
    }>('/api/maintenance/cleanup-logs', { method: 'POST', body: JSON.stringify(body) }),

  getExternalPluginFiles: () => req<ExternalPluginFileItem[]>('/api/plugins/external-files'),
  saveExternalPluginFile: (filename: string, code: string) =>
    req<{ ok: boolean; filename: string; reload: { loaded: { name: string }[]; errors: { file: string; error: string }[] } }>(
      `/api/plugins/external-files/${encodeURIComponent(filename)}`,
      { method: 'PUT', body: JSON.stringify({ code }) }
    ),
  deleteExternalPluginFile: (filename: string) =>
    req(`/api/plugins/external-files/${encodeURIComponent(filename)}`, { method: 'DELETE' }),
}
