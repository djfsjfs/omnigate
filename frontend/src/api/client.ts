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
  stage?: string
  stage_order?: number
  stage_title?: string
  stage_priority_min?: number
  stage_priority_max?: number
  kernel_invariant?: boolean
  hooks: string[]
  priority: number
  default_priority?: number
  fail_mode: 'closed' | 'open'
  default_fail_mode?: 'closed' | 'open'
  enabled: boolean
  overridden: boolean
  config: Record<string, unknown>
  default_config?: Record<string, unknown>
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
  endpoint_hints?: Record<string, string>
}

export interface ProviderApiKeyItem {
  id: number
  label: string
  has_api_key: boolean
  api_key_masked: string
  encrypted?: boolean
  priority: number
  weight?: number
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
  endpoint_overrides?: Record<string, string>
  default_endpoints?: Record<string, string>
  timeout_sec: number
  region_tag?: string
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

export interface AsyncLifecycleEndpoint {
  method?: string
  url?: string
  headers?: Record<string, string>
  body_template?: Record<string, unknown> | unknown[] | string | null
}

export interface ModelExecutionConfig {
  execution_mode?: 'sync' | 'async'
  protocol_preset?: string
  response_mode?: 'normalized' | 'passthrough'
  wait_mode?: 'async_only' | 'sync_wait' | 'async'
  sync_wait_timeout_sec?: number
  poll_interval_sec?: number
  task_ttl_sec?: number
  min_async_reserve_cny?: number
  omit_model_field?: boolean
  submit?: AsyncLifecycleEndpoint
  poll?: AsyncLifecycleEndpoint
  cancel?: AsyncLifecycleEndpoint
  content?: AsyncLifecycleEndpoint
  extractors?: Record<string, string[]>
  status_map?: Record<string, string>
}

export interface AsyncProtocolPresetItem {
  id: string
  label: string
  vendor: string
  description: string
  execution_config: ModelExecutionConfig
  sample_submit_response?: Record<string, unknown>
  sample_poll_response?: Record<string, unknown>
}

export interface SkuFamilySkuItem {
  model_name: string
  upstream_model: string
  capability_label: string
  upstream_endpoint_override: string
  input_modalities: string[]
  output_modalities: string[]
  execution_config: ModelExecutionConfig
}

export interface SkuFamilyTemplateItem {
  id: string
  label: string
  vendor: string
  protocol_preset: string
  description: string
  skus: SkuFamilySkuItem[]
}

export interface AsyncProtocolPresetsResponse {
  presets: AsyncProtocolPresetItem[]
  sku_families: SkuFamilyTemplateItem[]
  default_extractors: Record<string, string[]>
  default_status_map: Record<string, string>
}

export interface AsyncProtocolSimulatePayload {
  execution_config: ModelExecutionConfig
  sample_request?: Record<string, unknown>
  sample_submit_response?: Record<string, unknown>
  sample_poll_response?: Record<string, unknown>
  base_url?: string
  upstream_model?: string
}

export interface AsyncProtocolSimulateResult {
  valid: boolean
  merged_config: ModelExecutionConfig
  submit_extracted: Record<string, unknown>
  poll_extracted: Record<string, unknown>
  passthrough_submit_preview: Record<string, unknown>
  passthrough_poll_preview: Record<string, unknown>
  resolved_urls: Record<string, string>
  poll_body_preview?: unknown
  cancel_body_preview?: unknown
}

export interface BatchSkuInputItem {
  model_name: string
  upstream_model?: string | null
  upstream_endpoint_override?: string
  input_modalities?: string[]
  output_modalities?: string[]
  billing_mode?: string | null
  billing_config?: Record<string, unknown> | null
  execution_config?: ModelExecutionConfig | null
  is_always_free?: boolean
  priority?: number
  enabled?: boolean
}

export interface BatchSkuCreatePayload {
  provider_id: number
  family_template_id?: string
  bound_key_id?: number | null
  fallback_to_backup_keys?: boolean
  model_prefix?: string
  upstream_model_override?: string
  billing_mode?: string
  billing_config?: Record<string, unknown>
  execution_config_override?: ModelExecutionConfig
  skus?: BatchSkuInputItem[]
}

export interface BatchSkuCreateResult {
  ok: boolean
  provider_id: number
  family_template_id: string
  created_count: number
  skipped: string[]
  created: ManagedModelItem[]
}

export interface GatewayTaskOutput {
  video_url?: string
  file_id?: string
  resolution?: string
  duration?: number | null
}

export interface GatewayTaskItem {
  id: string
  task_id: string
  db_id?: number
  object?: string
  request_id: string
  capability: string
  model: string
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'canceled' | 'expired' | string
  upstream_status: string
  progress: number
  billing_status: 'reserved' | 'settled' | 'refunded' | 'unbilled' | string
  reserved_cny: number
  final_cost_cny: number
  cost_cny: number
  output?: GatewayTaskOutput
  usage?: Record<string, unknown>
  error?: { message?: string } | null
  error_message?: string
  app_key_id?: number
  app_name?: string
  department?: string
  caller_user?: string
  cost_tags?: string[]
  provider_id?: number
  provider_model_id?: number
  provider_key_id?: number | null
  provider_name?: string
  provider_key_label?: string
  protocol_preset?: string
  upstream_task_id?: string
  upstream_poll_method?: string
  upstream_poll_url?: string
  upstream_cancel_method?: string
  upstream_cancel_url?: string
  upstream_content_url?: string
  billing_breakdown?: BillingBreakdownData | Record<string, unknown>
  poll_attempts?: number
  last_polled_at?: string | null
  next_poll_at?: string | null
  expires_at?: string | null
  created_at: string | null
  updated_at?: string | null
  finished_at?: string | null
  upstream_raw?: Record<string, unknown>
}

export interface AsyncTasksSummary {
  queued: number
  running: number
  succeeded: number
  failed: number
  canceled: number
  expired: number
  total_reserved_cny: number
  total_settled_cny: number
}

export interface AsyncTasksListResponse {
  items: GatewayTaskItem[]
  total: number
  limit: number
  offset: number
  summary: AsyncTasksSummary
}

export interface ManagedModelItem {
  id: number
  provider_id: number
  provider_name: string
  provider_enabled: boolean
  adapter_type: string
  model_name: string
  upstream_model: string
  upstream_endpoint_override?: string
  effective_endpoints?: Record<string, string>
  execution_config?: ModelExecutionConfig
  bound_key_id: number | null
  bound_key_label: string | null
  bound_key_ready: boolean
  fallback_to_backup_keys: boolean
  backup_key_count: number
  priority: number
  traffic_weight?: number
  ttft_timeout_sec?: number
  price_in_per_1m: number
  price_out_per_1m: number
  price_cache_hit_per_1m: number
  price_cache_write_per_1m: number
  discount_rate: number
  billing_mode?: string
  billing_config?: Record<string, unknown>
  off_peak_enabled: boolean
  off_peak_mode: 'peak' | 'off_peak'
  off_peak_rules: ScheduleRule[]
  off_peak_start: string
  off_peak_end: string
  off_peak_discount: number
  currently_off_peak: boolean
  is_always_free?: boolean
  free_quota_tokens: number
  used_free_tokens: number
  stop_on_free_exhausted: boolean
  context_length: number
  max_input_tokens: number
  max_output_tokens: number
  input_modalities: string[]
  output_modalities: string[]
  capabilities: string[]
  sunset_at?: string | null
  sunset_notice_hours?: number
  sunset_notify_channels?: 'both' | 'in_app' | 'email'
  sunset_replacement_model?: string
  sunset_note?: string
  sunset_notified_at?: string | null
  sunset_auto_disable?: boolean
  enabled: boolean
  routable: boolean
  run_status: string
}

export interface BillingRulePluginItem {
  name: string
  title: string
  description: string
  supported_modes: string[]
  default_config: Record<string, unknown>
  config_schema: Array<Record<string, unknown>>
  external: boolean
}

export interface BillingRulePresetItem {
  id: string
  name: string
  category: string
  billing_mode: string
  description: string
  billing_config: Record<string, unknown>
  sample_input: Record<string, unknown>
}

export interface BillingSimulateResult {
  ok: boolean
  billing_mode: string
  plugin_name: string
  matched_tier: string
  formula_used: string
  extracted_metrics: Record<string, unknown>
  extracted_sources?: Record<string, string>
  base_cost_cny: number
  applied_discount: number
  in_off_peak: boolean
  cost_cny: number
  summary: string
}

export interface CleanupPreviewData {
  retention_days: number
  include_admin_audit: boolean
  clear_all: boolean
  cutoff_at: string
  audit_logs_count: number
  admin_audit_logs_count: number
  quality_eval_count: number
  shadow_compare_count: number
  total_records_count: number
  will_archive: boolean
  archive_on_cleanup_default: boolean
  object_store_backend: string
  doc_store_backend: string
  will_cleanup_doc_store: boolean
}

export interface BillingBreakdownData {
  source?: 'recorded' | 'synthesized' | string
  billing_mode?: string
  plugin_name?: string
  matched_tier?: string
  formula_used?: string
  extracted_metrics?: Record<string, unknown>
  extracted_sources?: Record<string, string>
  base_cost_cny?: number
  applied_discount?: number
  in_off_peak?: boolean
  free_tokens_consumed?: number
  cutoff_reason?: string
  cost_cny?: number
  summary?: string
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
  has_secondary_key?: boolean
  secondary_key_masked?: string
  secondary_key_expires_at?: string | null
  plain_key?: string
  name: string
  allowed_models: string
  allowed_regions?: string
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
  reserved_cny?: number
  soft_budget_pct?: number
  downgrade_model?: string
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

export interface PluginStageSpec {
  id: string
  order: number
  phase: 'pre' | 'post'
  title: string
  short_title: string
  description: string
  priority_min: number
  priority_max: number
  color: string
}

export interface KernelStatusSnapshot {
  pipeline_stages: number
  stage_order: string[]
  invariants: string[]
  pending_finalize_tasks: number
}

export interface InboundProtocolItem {
  name: string
  title: string
  protocol_family: string
  endpoints: string[]
  transport: 'http' | 'sse' | 'websocket' | string
  streaming_supported: boolean
  multimodal_supported: boolean
  description: string
  is_external: boolean
  custom_dispatch: boolean
}

export interface DataPlaneContractSnapshot {
  contract_version: string
  revision: string
  generated_at: string
  runtime: {
    json_engine: string
    tokenizer_engine: string
    kernel: KernelStatusSnapshot
  }
  pipeline_stages: PluginStageSpec[]
  plugins: Array<Record<string, unknown>>
  protocols: InboundProtocolItem[]
  providers: Array<Record<string, unknown>>
  models: Array<Record<string, unknown>>
  routing_rules: Array<Record<string, unknown>>
  apps: Array<Record<string, unknown>>
  department_budgets: Array<Record<string, unknown>>
  billing_modes: string[]
  async_tasks_contract: Record<string, unknown>
  redis_contract: Record<string, unknown>
}

export interface PluginTraceItem {
  plugin: string
  priority: number
  phase: string
  stage?: string
  status: 'ok' | 'warn' | 'error' | 'skipped'
  detail: string
  duration_ms: number
}

export interface PlaygroundMessage {
  role: 'system' | 'user' | 'assistant'
  content: string
}

export interface PlaygroundToolCall {
  id?: string
  type?: string
  function?: {
    name?: string
    arguments?: string | Record<string, unknown>
  }
}

export interface PlaygroundResult {
  ok: boolean
  request_id: string
  status_code: number
  content?: string
  reasoning_content?: string | null
  tool_calls?: PlaygroundToolCall[] | null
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
  cached_tokens?: number
  cache_write_tokens?: number
  free_tokens_consumed?: number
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
  cached_tokens?: number
  cache_write_tokens?: number
  free_tokens_consumed?: number
  cost_cny: number
  department?: string
  caller_user?: string
  caller_trace_id?: string
  cost_tags?: string[]
  prompt_preview: string
  payload_uri?: string
  trace_ref?: string
  async_task_id?: string
  task_phase?: string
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
  email?: string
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

export interface PaginatedAdminAuditLogsResponse {
  items: AdminAuditLogItem[]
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

export interface StorageTierStatus {
  backend: string
  ok: boolean
  detail?: string
  stats?: Record<string, unknown>
}

export interface LogStorageConfigData {
  source: 'database' | 'env'
  relational_backend: string
  doc_store_backend: string
  mongo_url_masked: string
  has_mongo_url: boolean
  mongo_db: string
  es_url: string
  has_es_api_key: boolean
  es_index_prefix: string
  doc_ttl_days: number
  object_store_backend: string
  object_local_dir: string
  s3_endpoint: string
  s3_bucket: string
  s3_region: string
  s3_access_key: string
  has_s3_secret_key: boolean
  s3_prefix: string
  s3_addressing_style: 'auto' | 'path' | 'virtual'
  archive_on_cleanup: boolean
  capture_full_response: boolean
  available_backends: {
    document: string[]
    object: string[]
  }
}

export interface LogStorageSettingsPayload {
  doc_store_backend: string
  mongo_url?: string
  clear_mongo_url?: boolean
  mongo_db?: string
  es_url?: string
  es_api_key?: string
  clear_es_api_key?: boolean
  es_index_prefix?: string
  doc_ttl_days?: number
  object_store_backend: string
  object_local_dir?: string
  s3_endpoint?: string
  s3_bucket?: string
  s3_region?: string
  s3_access_key?: string
  s3_secret_key?: string
  clear_s3_secret_key?: boolean
  s3_prefix?: string
  s3_addressing_style?: 'auto' | 'path' | 'virtual'
  archive_on_cleanup?: boolean
  capture_full_response?: boolean
}

export interface StorageInfoData {
  audit_logs_count: number
  admin_audit_logs_count: number
  oldest_audit_at: string | null
  db_size_bytes: number
  db_size_kb: number
  log_storage?: {
    relational: { backend: string; ok: boolean; detail?: string }
    document: StorageTierStatus
    object: StorageTierStatus
    available_backends?: { document: string[]; object: string[] }
  }
  archive_on_cleanup_default?: boolean
  capture_full_response?: boolean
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
  total_prompt_tokens?: number
  total_completion_tokens?: number
  total_cached_tokens?: number
  total_free_tokens_consumed?: number
  total_tokens?: number
  timeseries_granularity?: 'hour' | 'day'
  timezone_offset_hours?: number
  avg_ttft_ms: number
  active_concurrency?: number
  by_provider: {
    provider: string
    requests: number
    cost_cny: number
    prompt_tokens?: number
    completion_tokens?: number
    tokens?: number
  }[]
  by_model?: {
    model: string
    requests: number
    tokens: number
    prompt_tokens?: number
    completion_tokens?: number
    cost_cny: number
  }[]
  by_department?: {
    department: string
    requests: number
    tokens: number
    prompt_tokens?: number
    completion_tokens?: number
    cost_cny: number
  }[]
  provider_health?: {
    provider_id: number
    provider_name: string
    adapter_type: string
    circuit_state: string
    last_health_status: string
    last_health_latency_ms: number
    last_checked_at: string | null
  }[]
  timeseries?: {
    label: string
    bucket_start?: string
    bucket_end?: string
    requests: number
    errors: number
    avg_ttft_ms: number
    cost_cny: number
    prompt_tokens?: number
    completion_tokens?: number
    tokens?: number
  }[]
  latency_percentiles?: {
    p50_ttft_ms: number
    p95_ttft_ms: number
    p99_ttft_ms: number
    avg_tps: number
    sample_count: number
    by_model: {
      model: string
      count: number
      p50_ttft_ms: number
      p95_ttft_ms: number
      p99_ttft_ms: number
      avg_tps: number
    }[]
  }
  error_breakdown?: {
    status_code: number
    category: string
    count: number
    share_pct: number
  }[]
}

export interface InAppNotificationItem {
  id: number
  title: string
  content: string
  level: 'info' | 'warning' | 'critical' | string
  category: string
  related_model: string
  is_read: boolean
  created_at: string | null
}

export interface UpcomingSunsetItem {
  model_id: number
  model_name: string
  provider_name: string
  sunset_at: string
  hours_left: number
  notice_hours: number
  replacement_model: string
  note: string
  notified: boolean
}

export interface NotificationsResponse {
  items: InAppNotificationItem[]
  unread_count: number
  upcoming_sunsets: UpcomingSunsetItem[]
}

export interface SmtpSettingsItem {
  enabled: boolean
  configured: boolean
  host: string
  port: number
  username: string
  password?: string
  has_password?: boolean
  from_email: string
  use_tls: boolean
  use_ssl: boolean
  extra_recipients: string
  recipient_count: number
  recipient_preview: string[]
}

const ADMIN_TOKEN_KEY = 'omnigate_admin_token'
let unauthorizedHandler: (() => void) | null = null
const networkStatusListeners = new Set<(online: boolean, reason?: string) => void>()

export function onNetworkStatusChange(cb: (online: boolean, reason?: string) => void): () => void {
  networkStatusListeners.add(cb)
  return () => {
    networkStatusListeners.delete(cb)
  }
}

function notifyNetworkStatus(online: boolean, reason?: string) {
  networkStatusListeners.forEach((cb) => {
    try {
      cb(online, reason)
    } catch {
      // ignore listener errors
    }
  })
}

function isNetworkFetchError(err: unknown): boolean {
  if (err instanceof DOMException && err.name === 'AbortError') return false
  return err instanceof TypeError
}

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

export function triggerBlobDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

function parseContentDispositionFilename(header: string | null, fallback: string): string {
  if (!header) return fallback
  const utf8Match = header.match(/filename\*=UTF-8''([^;\r\n]+)/i)
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1].trim().replace(/^["']|["']$/g, '')) || fallback
    } catch {
      // fall through
    }
  }
  const plainMatch = header.match(/filename="?([^";\r\n]+)"?/i)
  if (plainMatch?.[1]) {
    return plainMatch[1].trim() || fallback
  }
  return fallback
}

export async function parseErrorResponse(res: Response): Promise<string> {
  let msg = `HTTP ${res.status}`
  let raw = ''
  try {
    raw = await res.text()
  } catch {
    return msg
  }
  if (!raw) return msg
  try {
    const err = JSON.parse(raw)
    if (Array.isArray(err.detail)) {
      msg = err.detail
        .map((d: { loc?: unknown[]; msg?: string }) => {
          const loc = Array.isArray(d.loc) ? d.loc.filter((x) => x !== 'body').join('.') : ''
          return loc ? `${loc}: ${d.msg || '参数不合法'}` : d.msg || '参数不合法'
        })
        .join('；')
    } else if (typeof err.detail === 'string' && err.detail) {
      msg = err.detail
    } else if (err.error?.message) {
      msg = String(err.error.message)
    } else {
      msg = raw.slice(0, 240)
    }
  } catch {
    msg = raw.slice(0, 240) || msg
  }
  return msg
}

function buildMergedHeaders(base: Record<string, string>, extra?: HeadersInit): Headers {
  const headers = new Headers(base)
  if (extra) {
    new Headers(extra).forEach((value, key) => {
      headers.set(key, value)
    })
  }
  return headers
}

function shouldTriggerUnauthorized(url: string): boolean {
  const path = url.split('?')[0]
  return path !== '/api/auth/login' && !path.startsWith('/api/auth/sso/')
}

let _lastUnauthorizedTs = 0
function notifyUnauthorizedOnce() {
  const hadToken = Boolean(getAdminToken())
  clearAdminToken()
  const now = Date.now()
  if (unauthorizedHandler && (hadToken || now - _lastUnauthorizedTs > 1500)) {
    _lastUnauthorizedTs = now
    unauthorizedHandler()
  }
}

export async function authFetch(url: string, init?: RequestInit, timeoutMs?: number): Promise<Response> {
  const controller = timeoutMs && timeoutMs > 0 ? new AbortController() : null
  const extSignal = init?.signal
  const onExtAbort = () => controller?.abort(extSignal?.reason)
  let timedOut = false
  let timer: ReturnType<typeof setTimeout> | null = null
  if (controller) {
    if (extSignal) {
      if (extSignal.aborted) controller.abort(extSignal.reason)
      else extSignal.addEventListener('abort', onExtAbort, { once: true })
    }
    timer = setTimeout(() => {
      timedOut = true
      controller.abort()
    }, timeoutMs)
  }
  let res: Response
  try {
    res = await fetch(url, {
      ...init,
      headers: buildMergedHeaders(getAuthHeaders(), init?.headers),
      signal: controller ? controller.signal : init?.signal,
    })
    notifyNetworkStatus(true)
  } catch (err: unknown) {
    if (timedOut && err instanceof DOMException && err.name === 'AbortError') {
      throw new Error(`请求超时（超过 ${Math.round((timeoutMs || 0) / 1000)} 秒），请检查网关服务状态`)
    }
    if (isNetworkFetchError(err)) {
      notifyNetworkStatus(false, err instanceof Error ? err.message : undefined)
      throw new Error('无法连接 OmniGate 网关，请检查网络或后端服务状态')
    }
    throw err
  } finally {
    if (timer) clearTimeout(timer)
    if (controller) extSignal?.removeEventListener('abort', onExtAbort)
  }
  if (res.status === 401 && shouldTriggerUnauthorized(url)) {
    notifyUnauthorizedOnce()
  }
  return res
}

async function req<T>(url: string, init?: RequestInit, timeoutMs?: number): Promise<T> {
  const path = url.split('?')[0]
  let defaultTimeout = 30_000
  if (path.endsWith('/run-now')) {
    defaultTimeout = 300_000
  } else if (
    path.startsWith('/api/playground/') ||
    path.startsWith('/api/providers/health-check') ||
    path.endsWith('/test') ||
    path === '/api/quality-evals/run'
  ) {
    defaultTimeout = 120_000
  }
  const effectiveMs = timeoutMs ?? defaultTimeout
  const controller = new AbortController()
  const extSignal = init?.signal
  const onExtAbort = () => controller.abort(extSignal?.reason)
  if (extSignal) {
    if (extSignal.aborted) {
      controller.abort(extSignal.reason)
    } else {
      extSignal.addEventListener('abort', onExtAbort, { once: true })
    }
  }
  let timedOut = false
  const timer = setTimeout(() => {
    timedOut = true
    controller.abort()
  }, effectiveMs)

  let res: Response
  try {
    res = await fetch(url, {
      ...init,
      headers: buildMergedHeaders({ 'Content-Type': 'application/json', ...getAuthHeaders() }, init?.headers),
      signal: controller.signal,
    })
    notifyNetworkStatus(true)
  } catch (err: unknown) {
    if (timedOut && err instanceof DOMException && err.name === 'AbortError') {
      throw new Error(`请求超时（超过 ${Math.round(effectiveMs / 1000)} 秒），请检查网关或上游服务状态`)
    }
    if (isNetworkFetchError(err)) {
      notifyNetworkStatus(false, err instanceof Error ? err.message : undefined)
      throw new Error('无法连接 OmniGate 网关，请检查网络或后端服务状态')
    }
    throw err
  } finally {
    clearTimeout(timer)
    extSignal?.removeEventListener('abort', onExtAbort)
  }

  if (res.status === 401 && shouldTriggerUnauthorized(url)) {
    notifyUnauthorizedOnce()
  }
  if (!res.ok) {
    throw new Error(await parseErrorResponse(res))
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
      totp_enabled?: boolean
    }>('/api/auth/status'),
  login: (username: string, password: string, totp_code = '') =>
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
      totp_enabled?: boolean
    }>('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password, totp_code }),
    }),
  setupTotp: () =>
    req<{ secret: string; otpauth_uri: string; totp_enabled: boolean }>('/api/auth/totp/setup', {
      method: 'POST',
    }),
  enableTotp: (code: string) =>
    req<{ ok: boolean; totp_enabled: boolean; access_token?: string; expires_in?: number }>('/api/auth/totp/enable', {
      method: 'POST',
      body: JSON.stringify({ code }),
    }),
  disableTotp: (password: string, code = '') =>
    req<{ ok: boolean; totp_enabled: boolean; access_token?: string; expires_in?: number }>('/api/auth/totp/disable', {
      method: 'POST',
      body: JSON.stringify({ password, code }),
    }),
  changePassword: (old_password: string, new_password: string) =>
    req<{ ok: boolean; access_token?: string; expires_in?: number }>('/api/auth/change-password', {
      method: 'POST',
      body: JSON.stringify({ old_password, new_password }),
    }),
  logout: () => req<{ ok: boolean; revoked: boolean }>('/api/auth/logout', { method: 'POST' }),
  getPlugins: (scope = 'global') => req<PluginItem[]>(`/api/plugins?scope=${encodeURIComponent(scope)}`),
  getPluginStages: () => req<{ stages: PluginStageSpec[]; kernel: KernelStatusSnapshot }>('/api/plugins/stages'),
  getInboundProtocols: () => req<{ protocols: InboundProtocolItem[] }>('/api/protocols'),
  getDataplaneContract: () => req<DataPlaneContractSnapshot>('/api/dataplane/contract'),
  dryRunPlugins: (body: {
    model: string
    app_id?: number | null
    prompt?: string
    messages?: { role: string; content: string }[]
  }) => req<DryRunResult>('/api/plugins/dry-run', { method: 'POST', body: JSON.stringify(body) }),
  updatePlugin: (
    name: string,
    body: Partial<{ enabled: boolean; priority: number; fail_mode: string; config: Record<string, unknown> }>
  ) => req(`/api/plugins/${encodeURIComponent(name)}`, { method: 'PATCH', body: JSON.stringify(body) }),
  setPluginOverride: (name: string, app_id: number, enabled: boolean | null) =>
    req(`/api/plugins/${encodeURIComponent(name)}/override`, { method: 'PUT', body: JSON.stringify({ app_id, enabled }) }),
  clearCache: () => req('/api/plugins/cache/clear', { method: 'POST' }),
  reloadExternalPlugins: () =>
    req<{
      ok: boolean
      plugins_dir: string
      loaded: { name: string; title: string; file: string }[]
      errors: { file: string; error: string }[]
    }>('/api/plugins/reload', { method: 'POST' }),

  playgroundChat: (body: Record<string, unknown>, signal?: AbortSignal) =>
    req<PlaygroundResult>('/api/playground/chat', { method: 'POST', body: JSON.stringify(body), signal }),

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
  healthCheckProviders: (providerId?: number, allKeys?: boolean) => {
    const qs = new URLSearchParams()
    if (providerId !== undefined && providerId !== null) qs.set('provider_id', String(providerId))
    if (allKeys) qs.set('all_keys', 'true')
    const suffix = qs.toString() ? `?${qs.toString()}` : ''
    return req<{
      checked_count: number
      healthy_count: number
      checked_at: string
      results: {
        provider_id: number
        provider_name: string
        key_id?: number
        key_label: string
        ok: boolean
        latency_ms: number
        detail: string
      }[]
    }>(`/api/providers/health-check${suffix}`, { method: 'POST' })
  },
  probeProvidersHealth: (providerId?: number, allKeys?: boolean) =>
    api.healthCheckProviders(providerId, allKeys),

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
  batchSetModelsStatus: (modelIds: number[], enabled: boolean) =>
    req<{ ok: boolean; updated_count: number; enabled: boolean; model_ids: number[] }>('/api/models/batch-status', {
      method: 'POST',
      body: JSON.stringify({ model_ids: modelIds, enabled }),
    }),
  getBillingRulePlugins: () =>
    req<{ plugins: BillingRulePluginItem[]; presets: BillingRulePresetItem[] }>('/api/billing-rules/plugins'),
  simulateBillingRule: (body: Record<string, unknown>) =>
    req<BillingSimulateResult>('/api/billing-rules/simulate', { method: 'POST', body: JSON.stringify(body) }),
  getAsyncProtocolPresets: () => req<AsyncProtocolPresetsResponse>('/api/async-protocols/presets'),
  simulateAsyncProtocol: (body: AsyncProtocolSimulatePayload) =>
    req<AsyncProtocolSimulateResult>('/api/async-protocols/simulate', { method: 'POST', body: JSON.stringify(body) }),
  batchCreateSkuModels: (body: BatchSkuCreatePayload) =>
    req<BatchSkuCreateResult>('/api/models/batch-sku', { method: 'POST', body: JSON.stringify(body) }),
  getAsyncTasks: (params?: {
    status?: string
    capability?: string
    model?: string
    q?: string
    limit?: number
    offset?: number
  }) => {
    const qs = new URLSearchParams()
    if (params?.status && params.status !== 'all') qs.set('status', params.status)
    if (params?.capability?.trim()) qs.set('capability', params.capability.trim())
    if (params?.model?.trim()) qs.set('model', params.model.trim())
    if (params?.q?.trim()) qs.set('q', params.q.trim())
    qs.set('limit', String(params?.limit ?? 50))
    qs.set('offset', String(params?.offset ?? 0))
    return req<AsyncTasksListResponse>(`/api/async-tasks?${qs.toString()}`)
  },
  reconcileAsyncTask: (taskId: string) =>
    req<GatewayTaskItem>(`/api/async-tasks/${encodeURIComponent(taskId)}/reconcile`, { method: 'POST' }),
  reconcileActiveAsyncTasks: () =>
    req<{ ok: boolean; reconciled: number; settled: number; still_active: number; failed_errors: string[] }>(
      '/api/async-tasks/reconcile-active',
      { method: 'POST' }
    ),
  cancelAsyncTask: (taskId: string) =>
    req<GatewayTaskItem>(`/api/async-tasks/${encodeURIComponent(taskId)}/cancel`, { method: 'POST' }),
  triggerModelSunsetNotify: (modelId: number) =>
    req<{
      ok: boolean
      model_name: string
      in_app_created: boolean
      email_sent: boolean
      email_recipients: string[]
      email_detail: string
      title: string
    }>(`/api/models/${modelId}/sunset-notify`, { method: 'POST' }),

  getNotifications: (limit = 40) => req<NotificationsResponse>(`/api/notifications?limit=${limit}`),
  markNotificationRead: (id: number) => req<{ ok: boolean }>(`/api/notifications/${id}/read`, { method: 'POST' }),
  markAllNotificationsRead: () => req<{ ok: boolean; marked: number }>('/api/notifications/read-all', { method: 'POST' }),
  checkModelSunsetsNow: () =>
    req<{ checked_at: string; scanned_models: number; notified: unknown[]; disabled: unknown[] }>(
      '/api/notifications/check-sunsets',
      { method: 'POST' }
    ),

  getSmtpSettings: () => req<SmtpSettingsItem>('/api/settings/smtp'),
  updateSmtpSettings: (body: {
    enabled: boolean
    host: string
    port: number
    username: string
    password?: string
    from_email: string
    use_tls: boolean
    use_ssl: boolean
    extra_recipients: string
  }) => req<SmtpSettingsItem>('/api/settings/smtp', { method: 'PUT', body: JSON.stringify(body) }),
  testSmtpSettings: (to_email = '') =>
    req<{ ok: boolean; detail: string; recipients: string[] }>('/api/settings/smtp/test', {
      method: 'POST',
      body: JSON.stringify({ to_email }),
    }),
  batchImportModels: (body: {
    provider_id: number
    bound_key_id?: number | null
    fallback_to_backup_keys?: boolean
    models: {
      model_name: string
      upstream_model?: string
      context_length?: number
      max_input_tokens?: number
      max_output_tokens?: number
      price_in_per_1m?: number
      price_out_per_1m?: number
      price_cache_hit_per_1m?: number
      is_always_free?: boolean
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
    rpm_limit?: number
    tpm_limit?: number
    expires_at?: string | null
    ip_whitelist?: string
    allowed_regions?: string
    soft_budget_pct?: number
    downgrade_model?: string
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
      rpm_limit: number
      tpm_limit: number
      expires_at: string | null
      clear_expires_at: boolean
      ip_whitelist: string
      allowed_regions: string
      soft_budget_pct: number
      downgrade_model: string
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
  rotateKey: (id: number, grace_hours = 0) =>
    req<VirtualKeyItem>(`/api/keys/${id}/rotate`, {
      method: 'POST',
      body: JSON.stringify({ grace_hours }),
    }),
  revokeSecondaryKey: (id: number) =>
    req<VirtualKeyItem>(`/api/keys/${id}/revoke-secondary`, { method: 'POST' }),
  deleteKey: (id: number) => req<{ ok: boolean; id: number; name: string }>(`/api/keys/${id}`, { method: 'DELETE' }),
  resetKeyBudget: (id: number) => req<VirtualKeyItem>(`/api/keys/${id}/reset-budget`, { method: 'POST' }),
  batchUpdateKeyStatus: (keyIds: number[], active: boolean) =>
    req<{ ok: boolean; updated_count: number; skipped_count: number; active: boolean; key_ids: number[] }>(
      '/api/keys/batch-status',
      {
        method: 'POST',
        body: JSON.stringify({ key_ids: keyIds, active }),
      }
    ),

  getLogs: (
    tag = 'all',
    task_phase?: string,
    status_code?: number | null,
    provider?: string,
    department?: string,
    caller_user?: string,
    start_time?: string,
    end_time?: string
  ) => {
    const qs = new URLSearchParams({ tag })
    if (task_phase && task_phase !== 'all') qs.set('task_phase', task_phase)
    if (typeof status_code === 'number' && status_code >= 100) {
      qs.set('status_code', String(Math.trunc(status_code)))
    }
    if (provider && provider.trim()) qs.set('provider', provider.trim())
    if (department && department.trim()) qs.set('department', department.trim())
    if (caller_user && caller_user.trim()) qs.set('caller_user', caller_user.trim())
    if (start_time && start_time.trim()) qs.set('start_time', start_time.trim())
    if (end_time && end_time.trim()) qs.set('end_time', end_time.trim())
    return req<AuditLogItem[]>(`/api/logs?${qs.toString()}`)
  },
  getLogsPaginated: (params: {
    tag?: string
    status?: string
    status_code?: number | null
    q?: string
    model?: string
    plugin?: string
    provider?: string
    department?: string
    caller_user?: string
    task_phase?: string
    hours?: number
    start_time?: string
    end_time?: string
    limit?: number
    offset?: number
  }) => {
    const qs = new URLSearchParams({ paginated: 'true' })
    if (params.tag && params.tag !== 'all') qs.set('tag', params.tag)
    if (params.status && params.status !== 'all') qs.set('status', params.status)
    if (typeof params?.status_code === 'number' && params.status_code >= 100) {
      qs.set('status_code', String(Math.trunc(params.status_code)))
    }
    if (params.q && params.q.trim()) qs.set('q', params.q.trim())
    if (params.model && params.model.trim()) qs.set('model', params.model.trim())
    if (params.plugin && params.plugin.trim()) qs.set('plugin', params.plugin.trim())
    if (params.provider && params.provider.trim()) qs.set('provider', params.provider.trim())
    if (params.department && params.department.trim()) qs.set('department', params.department.trim())
    if (params.caller_user && params.caller_user.trim()) qs.set('caller_user', params.caller_user.trim())
    if (params.task_phase && params.task_phase !== 'all') qs.set('task_phase', params.task_phase)
    if (params.hours && params.hours > 0) qs.set('hours', String(Math.trunc(params.hours)))
    if (params.start_time && params.start_time.trim()) qs.set('start_time', params.start_time.trim())
    if (params.end_time && params.end_time.trim()) qs.set('end_time', params.end_time.trim())
    qs.set('limit', String(params.limit ?? 25))
    qs.set('offset', String(params.offset ?? 0))
    return req<PaginatedLogsResponse>(`/api/logs?${qs.toString()}`)
  },
  exportFilteredLogs: async (
    params: {
      format?: 'csv' | 'json'
      q?: string
      tag?: string
      status?: string
      status_code?: number | null
      task_phase?: string
      model?: string
      plugin?: string
      provider?: string
      department?: string
      caller_user?: string
      hours?: number
      start_time?: string
      end_time?: string
      max_rows?: number
    } = {}
  ): Promise<{ blob: Blob; filename: string; truncated: boolean }> => {
    const fmt = params.format === 'json' ? 'json' : 'csv'
    const qs = new URLSearchParams({ format: fmt })
    if (params.q && params.q.trim()) qs.set('q', params.q.trim())
    if (params.tag && params.tag !== 'all') qs.set('tag', params.tag)
    if (params.status && params.status !== 'all') qs.set('status', params.status)
    if (typeof params.status_code === 'number' && params.status_code >= 100) {
      qs.set('status_code', String(Math.trunc(params.status_code)))
    }
    if (params.task_phase && params.task_phase !== 'all') qs.set('task_phase', params.task_phase)
    if (params.model && params.model.trim()) qs.set('model', params.model.trim())
    if (params.plugin && params.plugin.trim()) qs.set('plugin', params.plugin.trim())
    if (params.provider && params.provider.trim()) qs.set('provider', params.provider.trim())
    if (params.department && params.department.trim()) qs.set('department', params.department.trim())
    if (params.caller_user && params.caller_user.trim()) qs.set('caller_user', params.caller_user.trim())
    if (params.hours && params.hours > 0) qs.set('hours', String(Math.trunc(params.hours)))
    if (params.start_time && params.start_time.trim()) qs.set('start_time', params.start_time.trim())
    if (params.end_time && params.end_time.trim()) qs.set('end_time', params.end_time.trim())
    if (params.max_rows && params.max_rows > 0) qs.set('max_rows', String(Math.trunc(params.max_rows)))
    const res = await authFetch(`/api/logs/export?${qs.toString()}`, undefined, 120_000)
    if (!res.ok) {
      throw new Error(await parseErrorResponse(res))
    }
    const blob = await res.blob()
    const ext = fmt === 'json' ? 'json' : 'csv'
    const fallbackName = `omnigate_audit_logs_${new Date().toISOString().slice(0, 10)}.${ext}`
    const filename = parseContentDispositionFilename(res.headers.get('Content-Disposition'), fallbackName)
    const truncated = (res.headers.get('X-OmniGate-Truncated') || '').toLowerCase() === 'true'
    return { blob, filename, truncated }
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
  testAlert: (id: number) =>
    req<{ ok: boolean; detail: string; latency_ms?: number }>(`/api/alerts/${id}/test`, { method: 'POST' }),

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
  createUser: (body: { username: string; display_name?: string; email?: string; password: string; role: string; allowed_app_ids?: number[] }) =>
    req<AdminUserItem>('/api/users', { method: 'POST', body: JSON.stringify(body) }),
  updateUser: (
    id: number,
    body: Partial<{ display_name: string; email: string; password: string; role: string; allowed_app_ids: number[]; active: boolean }>
  ) => req<AdminUserItem>(`/api/users/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteUser: (id: number) => req(`/api/users/${id}`, { method: 'DELETE' }),

  getAdminAuditLogs: (resourceType = 'all') =>
    req<AdminAuditLogItem[]>(`/api/admin-audit-logs?resource_type=${encodeURIComponent(resourceType)}`),
  getAdminAuditLogsPaginated: (
    params: {
      resource_type?: string
      q?: string
      hours?: number
      limit?: number
      offset?: number
    } = {}
  ) => {
    const qs = new URLSearchParams({ paginated: 'true' })
    if (params.resource_type && params.resource_type !== 'all') qs.set('resource_type', params.resource_type)
    if (params.q && params.q.trim()) qs.set('q', params.q.trim())
    if (params.hours && params.hours > 0) qs.set('hours', String(Math.trunc(params.hours)))
    qs.set('limit', String(params.limit ?? 30))
    qs.set('offset', String(params.offset ?? 0))
    return req<PaginatedAdminAuditLogsResponse>(`/api/admin-audit-logs?${qs.toString()}`)
  },
  exportAdminAuditLogsCsv: async (
    resourceTypeOrParams:
      | string
      | { resource_type?: string; q?: string; hours?: number } = 'all',
    extra?: { q?: string; hours?: number }
  ): Promise<{ blob: Blob; filename: string; truncated: boolean }> => {
    const params =
      typeof resourceTypeOrParams === 'string'
        ? { resource_type: resourceTypeOrParams, ...extra }
        : resourceTypeOrParams || {}
    const qs = new URLSearchParams({
      resource_type: params.resource_type && params.resource_type !== 'all' ? params.resource_type : 'all',
    })
    if (params.q && params.q.trim()) qs.set('q', params.q.trim())
    if (params.hours && params.hours > 0) qs.set('hours', String(Math.trunc(params.hours)))
    const res = await authFetch(`/api/admin-audit-logs/export?${qs.toString()}`, undefined, 120_000)
    if (!res.ok) {
      throw new Error(await parseErrorResponse(res))
    }
    const blob = await res.blob()
    const fallbackName = `omnigate_admin_audit_${new Date().toISOString().slice(0, 10)}.csv`
    const filename = parseContentDispositionFilename(res.headers.get('Content-Disposition'), fallbackName)
    const truncated = (res.headers.get('X-OmniGate-Truncated') || '').toLowerCase() === 'true'
    return { blob, filename, truncated }
  },
  exportConfigBundle: (modules?: string[]) => {
    const qs = modules?.length ? `?modules=${encodeURIComponent(modules.join(','))}` : ''
    return req<Record<string, unknown>>(`/api/config/export${qs}`)
  },
  importConfigBundle: (bundle: Record<string, unknown>, dry_run = false) =>
    req<{
      ok: boolean
      dry_run: boolean
      summary: {
        plugins_updated: number
        prompts_upserted: number
        routing_rules_upserted?: number
        roles_upserted: number
        menus_upserted: number
      }
    }>('/api/config/import', { method: 'POST', body: JSON.stringify({ bundle, dry_run }) }),

  getErrorCatalog: () =>
    req<{ schema_sample: Record<string, unknown>; items: ErrorCatalogEntry[] }>('/api/diagnostics/error-catalog'),
  getStorageInfo: () => req<StorageInfoData>('/api/maintenance/storage-info'),
  getLogStorageSettings: () =>
    req<{
      config: LogStorageConfigData
      health: NonNullable<StorageInfoData['log_storage']>
    }>('/api/settings/log-storage'),
  testLogStorageSettings: (body: LogStorageSettingsPayload) =>
    req<{
      ok: boolean
      document: StorageTierStatus
      object: StorageTierStatus
    }>('/api/settings/log-storage/test', { method: 'POST', body: JSON.stringify(body) }),
  updateLogStorageSettings: (body: LogStorageSettingsPayload) =>
    req<{
      ok: boolean
      config: LogStorageConfigData
      health: NonNullable<StorageInfoData['log_storage']>
    }>('/api/settings/log-storage', { method: 'PUT', body: JSON.stringify(body) }),
  getCleanupPreview: (params: {
    retention_days: number
    include_admin_audit?: boolean
    archive_before_delete?: boolean
  }) => {
    const qs = new URLSearchParams({
      retention_days: String(params.retention_days),
      include_admin_audit: params.include_admin_audit ? 'true' : 'false',
    })
    if (typeof params.archive_before_delete === 'boolean') {
      qs.set('archive_before_delete', params.archive_before_delete ? 'true' : 'false')
    }
    return req<CleanupPreviewData>(`/api/maintenance/cleanup-preview?${qs.toString()}`)
  },
  cleanupLogs: (body: {
    retention_days: number
    include_admin_audit?: boolean
    optimize_db?: boolean
    archive_before_delete?: boolean
  }) =>
    req<{
      ok: boolean
      retention_days: number
      deleted_audit_logs: number
      deleted_admin_audit_logs: number
      deleted_doc_records?: Record<string, number>
      archived?: boolean
      archive_uris?: string[]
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

  // ---------- Enterprise Governance & MCP Gateway (#3 - #10) ----------
  getRoutingRules: () => req<{ items: RoutingRuleItem[] }>('/api/routing-rules'),
  createRoutingRule: (body: Record<string, unknown>) =>
    req<{ item: RoutingRuleItem }>('/api/routing-rules', { method: 'POST', body: JSON.stringify(body) }),
  updateRoutingRule: (id: number, body: Record<string, unknown>) =>
    req<{ item: RoutingRuleItem }>(`/api/routing-rules/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteRoutingRule: (id: number) => req(`/api/routing-rules/${id}`, { method: 'DELETE' }),

  getAnomalyFrozen: () => req<{ items: AnomalyFrozenItem[] }>('/api/anomaly/frozen'),
  unfreezeAnomalyApp: (appId: number) =>
    req<{ ok: boolean; unfrozen: boolean; app_id: number }>(`/api/anomaly/unfreeze/${appId}`, { method: 'POST' }),

  getDepartmentBudgets: (days = 7) => req<{ items: DepartmentBudgetItem[] }>(`/api/department-budgets?days=${days}`),
  createDepartmentBudget: (body: Record<string, unknown>) =>
    req<{ item: DepartmentBudgetItem }>('/api/department-budgets', { method: 'POST', body: JSON.stringify(body) }),
  updateDepartmentBudget: (id: number, body: Record<string, unknown>) =>
    req<{ item: DepartmentBudgetItem }>(`/api/department-budgets/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteDepartmentBudget: (id: number) => req(`/api/department-budgets/${id}`, { method: 'DELETE' }),
  sendDepartmentReport: (id: number, days = 7) =>
    req<{ ok: boolean; email_sent: boolean; email_detail: string; recipients: string[] }>(
      `/api/department-budgets/${id}/send-report?days=${days}`,
      { method: 'POST' }
    ),

  getApprovals: (status?: string) =>
    req<{ items: ApprovalRequestItem[]; pending_count: number; can_review: boolean }>(
      status ? `/api/approvals?status=${encodeURIComponent(status)}` : '/api/approvals'
    ),
  createApproval: (body: {
    request_type: 'model_grant' | 'budget_increase'
    app_id: number
    requested_models?: string[]
    requested_budget_cny?: number | null
    reason?: string
  }) => req<{ item: ApprovalRequestItem }>('/api/approvals', { method: 'POST', body: JSON.stringify(body) }),
  reviewApproval: (id: number, action: 'approve' | 'reject', note = '') =>
    req<{ item: ApprovalRequestItem }>(`/api/approvals/${id}/review`, {
      method: 'POST',
      body: JSON.stringify({ action, note }),
    }),

  getPublicSsoProviders: () =>
    req<{ enabled: boolean; provider_type: string; display_name: string; presets: Record<string, SsoPreset> }>(
      '/api/auth/sso/providers'
    ),
  startSsoLogin: () => req<{ authorize_url: string; state: string }>('/api/auth/sso/login'),
  getSsoSettings: () => req<{ config: SsoConfigItem; presets: Record<string, SsoPreset> }>('/api/settings/sso'),
  updateSsoSettings: (body: Record<string, unknown>) =>
    req<{ config: SsoConfigItem }>('/api/settings/sso', { method: 'PUT', body: JSON.stringify(body) }),

  getOtelSettings: () => req<{ config: OtelConfigItem }>('/api/settings/otel'),
  updateOtelSettings: (body: Record<string, unknown>) =>
    req<{ config: OtelConfigItem }>('/api/settings/otel', { method: 'PUT', body: JSON.stringify(body) }),

  getQualityEvalSettings: () => req<{ config: QualityEvalConfig }>('/api/settings/quality-eval'),
  updateQualityEvalSettings: (body: Record<string, unknown>) =>
    req<{ config: QualityEvalConfig }>('/api/settings/quality-eval', { method: 'PUT', body: JSON.stringify(body) }),
  getQualityEvals: (limit = 50) =>
    req<{ items: QualityEvalItem[]; by_model: QualityModelSummary[]; config: QualityEvalConfig }>(
      `/api/quality-evals?limit=${limit}`
    ),
  runManualQualityEval: (body: { logical_model: string; provider_name?: string; prompt: string; response: string }) =>
    req<{ ok: boolean; request_id: string }>('/api/quality-evals/run', { method: 'POST', body: JSON.stringify(body) }),

  getMcpServers: () => req<{ items: McpServerItem[] }>('/api/mcp-servers'),
  createMcpServer: (body: Record<string, unknown>) =>
    req<{ item: McpServerItem }>('/api/mcp-servers', { method: 'POST', body: JSON.stringify(body) }),
  updateMcpServer: (id: number, body: Record<string, unknown>) =>
    req<{ item: McpServerItem }>(`/api/mcp-servers/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteMcpServer: (id: number) => req(`/api/mcp-servers/${id}`, { method: 'DELETE' }),
  probeMcpServer: (id: number) =>
    req<{ ok: boolean; tools: { name: string; description: string }[]; item: McpServerItem }>(
      `/api/mcp-servers/${id}/probe`,
      { method: 'POST' }
    ),

  // ---------- Governance V2 (#1, #2, #6, #7, #8, #9, #10) ----------
  getAdaptiveRoutingMetrics: () => req<{ items: AdaptiveNodeMetric[] }>('/api/adaptive-routing/metrics'),
  resetAdaptiveRoutingMetrics: () => req<{ ok: boolean }>('/api/adaptive-routing/reset', { method: 'POST' }),

  getShadowCompares: (limit = 40) =>
    req<{ items: ShadowCompareItem[]; by_pair: ShadowPairSummary[]; config: ShadowConfigItem }>(
      `/api/shadow-compares?limit=${limit}`
    ),
  updateShadowConfig: (body: ShadowConfigItem) =>
    req<{ config: ShadowConfigItem }>('/api/shadow-compares/config', { method: 'PUT', body: JSON.stringify(body) }),

  getEndUserQuotas: () => req<{ items: EndUserQuotaItem[] }>('/api/end-user-quotas'),
  createEndUserQuota: (body: Record<string, unknown>) =>
    req<{ item: EndUserQuotaItem }>('/api/end-user-quotas', { method: 'POST', body: JSON.stringify(body) }),
  updateEndUserQuota: (id: number, body: Record<string, unknown>) =>
    req<{ item: EndUserQuotaItem }>(`/api/end-user-quotas/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteEndUserQuota: (id: number) => req(`/api/end-user-quotas/${id}`, { method: 'DELETE' }),
  getCostAllocationByTags: (days = 30) =>
    req<{ days: number; by_tag: CostTagBucket[]; by_user: CostUserBucket[] }>(`/api/finops/cost-tags?days=${days}`),

  previewReconciliation: (body: {
    provider_name: string
    period_start: string
    period_end: string
    official_cost_cny: number
  }) => req<{ preview: ReconciliationPreview }>('/api/finops/reconciliations/preview', { method: 'POST', body: JSON.stringify(body) }),
  getReconciliations: () => req<{ items: ProviderInvoiceItem[] }>('/api/finops/reconciliations'),
  createReconciliation: (body: {
    provider_name: string
    period_start: string
    period_end: string
    official_cost_cny: number
    note?: string
  }) => req<{ item: ProviderInvoiceItem }>('/api/finops/reconciliations', { method: 'POST', body: JSON.stringify(body) }),
  deleteReconciliation: (id: number) => req(`/api/finops/reconciliations/${id}`, { method: 'DELETE' }),

  getReplayCaptureSettings: () => req<{ config: ReplayCaptureConfig }>('/api/settings/replay-capture'),
  updateReplayCaptureSettings: (body: ReplayCaptureConfig) =>
    req<{ config: ReplayCaptureConfig }>('/api/settings/replay-capture', { method: 'PUT', body: JSON.stringify(body) }),
  getLogReplayPayload: (logId: number) =>
    req<{
      full_captured: boolean
      payload: {
        model: string
        messages: {
          role: string
          content: unknown
          tool_calls?: unknown[]
          tool_call_id?: string
          name?: string
        }[]
        temperature?: number | null
        max_tokens?: number | null
      }
      payload_uri?: string
      response_capture?: {
        response_text?: string
        reasoning_text?: string
        finish_reason?: string
      } | null
      billing_breakdown?: BillingBreakdownData | null
    }>(`/api/logs/${logId}/replay-payload`),

  getBatchJobs: () => req<{ items: BatchJobItem[] }>('/api/batches'),
  getBatchJob: (batchId: string) =>
    req<{ item: BatchJobItem & { results?: BatchJobResultItem[] } }>(
      `/api/batches/${encodeURIComponent(batchId)}`
    ),
  createBatchJob: (body: {
    name?: string
    app_id: number
    model_name: string
    off_peak_only?: boolean
    concurrency?: number
    items: { custom_id?: string; prompt?: string; messages?: { role: string; content: string }[] }[]
    run_immediately?: boolean
  }) => req<{ item: BatchJobItem }>('/api/batches', { method: 'POST', body: JSON.stringify(body) }),
  runBatchJobNow: (batchId: string) =>
    req<{ ok: boolean; item: BatchJobItem | null }>(`/api/batches/${encodeURIComponent(batchId)}/run-now`, { method: 'POST' }),
  cancelBatchJob: (batchId: string) =>
    req<{ ok: boolean; item: BatchJobItem }>(`/api/batches/${encodeURIComponent(batchId)}/cancel`, { method: 'POST' }),
  deleteBatchJob: (batchId: string) =>
    req<{ ok: boolean }>(`/api/batches/${encodeURIComponent(batchId)}`, { method: 'DELETE' }),

  getConfigSnapshots: () => req<{ items: ConfigSnapshotItem[] }>('/api/config/snapshots'),
  createConfigSnapshot: (change_summary: string) =>
    req<{ item: ConfigSnapshotItem }>('/api/config/snapshots', { method: 'POST', body: JSON.stringify({ change_summary }) }),
  diffConfigSnapshot: (id: number) =>
    req<{ snapshot: ConfigSnapshotItem; diff: { changed_count: number; changes: ConfigSnapshotDiffChange[] } }>(
      `/api/config/snapshots/${id}/diff`
    ),
  rollbackConfigSnapshot: (id: number) =>
    req<{ ok: boolean; restored_version: string; restored_plugins: number; restored_rules: number; restored_prompts: number }>(
      `/api/config/snapshots/${id}/rollback`,
      { method: 'POST' }
    ),
}

export interface RoutingRuleItem {
  id: number
  name: string
  description: string
  priority: number
  enabled: boolean
  match_model: string
  match_department: string
  match_app_id: number | null
  min_chars: number
  require_tools: boolean
  require_media: boolean
  target_models: string[]
  created_at: string | null
}

export interface AnomalyFrozenItem {
  app_id: number
  app_name: string
  reason: string
  remaining_seconds: number
}

export interface DepartmentBudgetItem {
  id: number
  department: string
  budget_cny: number
  used_cny: number
  reserved_cny?: number
  soft_budget_pct?: number
  downgrade_model?: string
  remaining_cny: number
  usage_pct: number
  budget_period: 'daily' | 'monthly' | 'total'
  owner_email: string
  report_schedule: 'none' | 'weekly' | 'monthly'
  enabled: boolean
  last_report_sent_at: string | null
  window_days: number
  window_requests: number
  window_tokens: number
  window_cost_cny: number
  daily_burn_cny: number
  projected_days_left: number | null
}

export interface ApprovalRequestItem {
  id: number
  applicant_username: string
  request_type: 'model_grant' | 'budget_increase'
  app_id: number
  app_name: string
  requested_models: string[]
  requested_budget_cny: number | null
  reason: string
  status: 'pending' | 'approved' | 'rejected'
  reviewer_username: string
  review_note: string
  reviewed_at: string | null
  created_at: string | null
  can_review_this?: boolean
  cannot_review_reason?: string
}

export interface SsoPreset {
  label: string
  authorize_url: string
  token_url: string
  userinfo_url: string
  scope: string
}

export interface SsoConfigItem {
  enabled: boolean
  configured: boolean
  provider_type: string
  display_name: string
  client_id: string
  client_secret: string
  has_secret?: boolean
  authorize_url: string
  token_url: string
  userinfo_url: string
  redirect_uri: string
  scope: string
  default_role: string
  auto_create_user: boolean
}

export interface OtelConfigItem {
  enabled: boolean
  endpoint: string
  service_name: string
  headers: string
  exported_spans: number
  export_errors: number
  last_error: string
}

export interface QualityEvalConfig {
  enabled: boolean
  sample_rate: number
  judge_model: string
  min_score_alert: number
}

export interface QualityEvalItem {
  id: number
  request_id: string
  logical_model: string
  provider_name: string
  judge_model: string
  score: number
  dimensions: Record<string, number>
  reason: string
  prompt_preview: string
  response_preview: string
  created_at: string | null
}

export interface QualityModelSummary {
  logical_model: string
  sample_count: number
  avg_score: number
  min_score: number
}

export interface McpServerItem {
  id: number
  name: string
  title: string
  description: string
  transport: 'streamable_http' | 'sse'
  upstream_url: string
  has_auth_header: boolean
  allowed_tools: string[]
  allowed_app_ids: number[]
  cached_tools: { name: string; description: string }[]
  call_count: number
  enabled: boolean
  endpoint_path: string
  created_at: string | null
}

export interface AdaptiveNodeMetric {
  provider_model_id: number
  label: string
  samples: number
  ewma_ms: number
  p95_ms: number
  error_rate: number
  health_score: number
}

export interface ShadowConfigItem {
  enabled: boolean
  source_model: string
  target_model: string
  sample_rate: number
}

export interface ShadowPairSummary {
  primary_model: string
  shadow_model: string
  sample_count: number
  avg_primary_ms: number
  avg_shadow_ms: number
  total_primary_cost_cny: number
  total_shadow_cost_cny: number
  cost_savings_pct: number
  avg_primary_score: number
  avg_shadow_score: number
}

export interface ShadowCompareItem {
  id: number
  primary_request_id: string
  primary_model: string
  shadow_model: string
  primary_ms: number
  shadow_ms: number
  primary_cost_cny: number
  shadow_cost_cny: number
  primary_tokens: number
  shadow_tokens: number
  primary_score: number
  shadow_score: number
  shadow_status: number
  prompt_preview: string
  primary_preview: string
  shadow_preview: string
  created_at: string | null
}

export interface EndUserQuotaItem {
  id: number
  user_id: string
  display_name: string
  department: string
  daily_budget_cny: number
  monthly_budget_cny: number
  used_daily_cny: number
  used_monthly_cny: number
  rpm_limit: number
  enabled: boolean
  created_at: string | null
}

export interface CostTagBucket {
  tag: string
  requests: number
  tokens: number
  cost_cny: number
}

export interface CostUserBucket {
  user_id: string
  requests: number
  tokens: number
  cost_cny: number
}

export interface ReconciliationPreview {
  provider_name: string
  period_start: string
  period_end: string
  official_cost_cny: number
  gateway_cost_cny: number
  diff_cny: number
  diff_pct: number
  gateway_requests: number
  gateway_tokens: number
  cached_tokens: number
  free_tokens_consumed: number
  diagnosis: string
  by_model: { logical_model: string; requests: number; tokens: number; cached_tokens: number; gateway_cost_cny: number }[]
}

export interface ProviderInvoiceItem {
  id: number
  provider_name: string
  period_start: string
  period_end: string
  official_cost_cny: number
  gateway_cost_cny: number
  diff_cny: number
  diff_pct: number
  gateway_requests: number
  gateway_tokens: number
  diagnosis: string
  note: string
  created_by: string
  created_at: string | null
}

export interface ReplayCaptureConfig {
  enabled: boolean
  max_bytes: number
  mask_pii: boolean
}

export interface BatchJobResultItem {
  custom_id: string
  status: 'ok' | 'error' | 'cancelled' | string
  status_code?: number
  content?: string
  error?: string
  prompt_tokens?: number
  completion_tokens?: number
  cost_cny?: number
}

export interface BatchJobItem {
  id: number
  batch_id: string
  name: string
  app_id: number
  app_name: string
  model_name: string
  status: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled' | 'paused_peak'
  off_peak_only: boolean
  concurrency: number
  total_items: number
  completed_items: number
  failed_items: number
  total_tokens: number
  total_cost_cny: number
  error_message: string
  created_by: string
  created_at: string | null
  finished_at: string | null
  results?: BatchJobResultItem[]
}

export interface ConfigSnapshotItem {
  id: number
  version_tag: string
  actor_username: string
  change_summary: string
  plugin_count: number
  rule_count: number
  prompt_count: number
  created_at: string | null
}

export interface ConfigSnapshotDiffChange {
  section: string
  name: string
  current: unknown
  snapshot: unknown
}
