# OmniGate 阶段 1 项目实施计划与验收清单（五专家联合评审版）

> **规划目标**：高质量完成 [ARCHITECTURE_ROADMAP.md](ARCHITECTURE_ROADMAP.md) 中的 **阶段 1（Python 微内核强契约化、全协议插件化、热路径加速与阶段 2 契约前置解耦）**，为后续阶段 2（Go 数据面双平面演进）打下零返工地基。
> **维护规则**：本清单为活文档，**每次开发并验证通过后，立即将对应条目勾选为 `[x]` 并补充验证记录**。
> **当前进度**：✅ **`24 / 24` 项全部完成（阶段 1 正式封版交付，已具备切入阶段 2 Go 数据面条件）**。

---

## 一、五位领域专家联合评审共识

| 专家角色 | 核心关注点 | 阶段 1 架构与落地要求 |
| --- | --- | --- |
| **需求分析专家** | 业务扩展成本、向后兼容性、多模态/异步任务无缝衔接 | 新增自定义协议与计费规则必须零代码侵入主干；所有已有 App Key、模型价格、异步视频任务配置 100% 兼容不中断；阶段 1 结束即可直接对接阶段 2 Go 数据面契约。 |
| **UI / UE 专家** | 策略心智清晰、防误操作、零压迫感、扩展门槛低 | 策略中心必须直观传达「6 阶段锁定顺序 + 阶段内可排序」心智；明确区分「内核刚性保障」与「可插拔策略」；插件 IDE 提供 3 类模板一键生成，降低编写扩展插件成本。 |
| **前端专家** | 类型完备、组件解耦、防越界校验、构建轻量 | `PluginItem` 强类型对接阶段元数据；优先级输入前置边界校验；可视化展示入站协议注册表与数据面契约快照指纹（带复制与脱敏保护）；确保 Vite 构建零报错。 |
| **后端专家** | 零资源泄漏、统一内核骨架、热路径低开销、契约完备 | 全部 15 个内置插件显式声明 `stage`；所有代理入口（Chat/Anthropic/Gemini/Responses/Multimodal/Async/WS）收敛至统一 `GatewayKernel`；高频 SSE/WS 全部走 `fast_json`；数据面契约补齐异步多模态任务字段。 |
| **测试专家（QA）** | 回归零退化、并发不变量压测、安全脱敏校验、性能基线 | 全量自动化测试保持 100% 绿灯；专项覆盖 `499` 断连不变量与并发槽零泄漏测试；验证契约永不泄露明文密钥；输出可复现的阶段 1 压测基线报告（网关附加延迟 P99 < 5ms）。 |

---

## 二、阶段 1 分里程碑任务清单（开发完成后逐项勾选）

### Milestone 1：6 阶段强契约微内核管线（Phased Microkernel）
- [x] **P1-01（后端）**：在 `backend/app/core/plugin_engine.py` 定义不可变 6 阶段契约 `PIPELINE_STAGES`（`auth_quota` / `rate_guard` / `cache` / `route_upstream` / `stream_filter` / `billing_telemetry`），运行时强制按 `(stage_order, priority, name)` 排序，杜绝跨阶段误排。
- [x] **P1-02（后端）**：在 `backend/app/api/admin.py` 新增 `GET /api/plugins/stages`，`GET /api/plugins` 返回阶段元数据与 `kernel_invariant` 标识，`PATCH /api/plugins/{name}` 拦截跨阶段越界优先级（HTTP 400）。
- [x] **P1-03（前端）**：`frontend/src/api/client.ts` 与 `App.vue` 策略中心按 6 阶段分组展示插件，并在策略配置抽屉按阶段动态锁定优先级输入范围与提交校验。
- [x] **P1-04（后端）**：为其余 11 个内置插件（`end_user_quota` / `cost_anomaly_guard` / `smart_router` / `agent_loop_guard` / `prompt_inject` / `rate_limit` / `context_guard` / `prompt_injection_guard` / `response_cache` / `semantic_cache` / `router_fallback`）全部显式声明 `stage = "..."`，消除隐式推断依赖，并在 `run_after_response` 中补全 `stage` 轨迹字段。
- [x] **P1-05（UI/UE + 前端）**：升级策略中心交互体验：
  - 在 `kernel_invariant` 插件卡片与抽屉头部展示「🔒 内核刚性」徽章与锁形说明；
  - 将「查看执行顺序」预览条升级为 **6 阶段可视化管线流图**（清晰标出 Stage 1~4 前置 → 上游模型 → Stage 5~6 后置与阶段分隔锁）；卡片快捷调序同步锁死在阶段边界内。

### Milestone 2：微内核不可绕过骨架收敛（Kernel Invariants）
- [x] **P1-06（后端）**：抽离 `backend/app/core/kernel.py`（`GatewayKernel`），提供 `run_before_request_guarded`、`finalize_shielded`、`drain_detached_tasks` 与 `status_snapshot`，并接入 `/health` 与 lifespan shutdown。
- [x] **P1-07（后端）**：将 `proxy.py`、`protocols.py`、`protocols_ext.py` 与 `realtime_ws.py` 各自维护的 `_DETACHED_*_FINALIZE_TASKS` 与断连 `499` 结算逻辑统一收敛到 `gateway_kernel`，消除多处重复清理代码，实现真正单一微内核骨架。
- [x] **P1-08（后端）**：将 `app/core/upstream.py` 的 `estimate_tokens` 与 `context_guard.py` 统一接入阶段 1 新增的 `app/core/tokenizer.py`（支持 `tiktoken` / CJK 感知估算），同步提升 `context_guard` 裁剪精度与 `rate_limit` TPM 预占准确度。

### Milestone 3：全协议适配层插件化与扩展体验（Protocol Adapter Registry）
- [x] **P1-09（后端）**：创建 `backend/app/core/protocol_plugins.py`（`BaseInboundProtocolPlugin` + `InboundProtocolRegistry`），注册 10 个内置入站协议，暴露 `GET /api/protocols` 与 `POST /v1/protocols/{protocol_name}` 扩展分发入口。
- [x] **P1-10（后端）**：升级 `plugin_loader.py` 与 Plugin IDE AST 白名单，支持 `plugins_ext/*.py` 免重启热加载外部协议插件并禁止覆盖内置协议。
- [x] **P1-11（后端）**：在 `InboundProtocolRegistry` 中补充刚合入的 **视频/异步多模态任务协议（`openai_videos_async`：`/v1/videos/generations`、`/v1/videos/generations/{task_id}`、`/v1/tasks/{task_id}`）** 注册信息，与 `/v1/models` 最新发现元数据（`execution_mode` / `endpoints`）保持 100% 对齐；并为自定义协议插件新增可选 **SSE 流式分发能力（`format_stream_chunk`）**，支持非标厂商流式协议插件。
- [x] **P1-12（UI/UE + 前端）**：升级在线插件源码 IDE（`plugins_ext/*.py`）：新建文件时提供 **3 种一键代码模板切换**（① 策略插件 `BasePlugin` / ② 多模态计费插件 `BaseBillingRulePlugin` / ③ 自定义入站协议插件 `BaseInboundProtocolPlugin`），并标注热加载后对应的生效入口。
- [x] **P1-13（UI/UE + 前端）**：在策略中心「维护工具」新增 **「微内核架构与协议注册表」只读弹窗**（`MicrokernelInspectorModal.vue`），可视化查看 6 阶段契约、内核不变量状态、全部内置/扩展入站协议清单（含地址一键复制）与超管可见的数据面契约 `revision` 快照预览。

### Milestone 4：热点路径原生加速与基准压测（Hot-Path Performance）
- [x] **P1-14（后端）**：新增 `fast_json.py`、`tokenizer.py`、`pyproject.toml` `[perf]` 可选依赖组，并将 `proxy.py` SSE 热路径接入 `fast_dumps`；优化 `pii_guard.py` 模块级预编译正则与 `output_guard.py` 密钥前导短路 + `@lru_cache` 单次 DFA 合体敏感词扫描。
- [x] **P1-15（后端）**：创建基础微基准脚本 `backend/scripts/benchmark_phase1.py`（已验证 50 敏感词 OutputGuard P50=0.012ms / P99=0.034ms）。
- [x] **P1-16（后端）**：将 `fast_dumps` / `fast_loads` 全面推广到 `protocols.py`（Anthropic SSE）、`protocols_ext.py`（Responses & Gemini SSE）与 `realtime_ws.py`（高频 WebSocket 帧转发）所有流式热路径。
- [x] **P1-17（后端 + QA）**：扩展 `backend/scripts/benchmark_phase1.py`，增加 **端到端 ASGI 并发压测模式**（`--e2e` 非流式 HTTP + SSE 流式并发压测与 `active_slots=0` / `pending_finalize_tasks=0` 零泄漏自检）。

### Milestone 5：阶段 2 数据面契约完备性与全量验收（Phase 2 Readiness & QA）
- [x] **P1-18（后端）**：新增 `backend/app/core/dataplane_contract.py` 与 `GET /api/dataplane/contract`，导出版本化 `DataPlaneConfigBundle v1`（SHA-256 `revision`、6 阶段定义、插件/协议/供应商/模型/多模态计费规则、应用密钥哈希与配额、Redis 协调契约）。
- [x] **P1-19（测试）**：新增 `backend/tests/test_phase1_microkernel.py`（4 组端到端回归测试），全量 `113+` 测试与前端构建通过。
- [x] **P1-20（后端）**：将 `DataPlaneConfigBundle v1` 补齐最新合入的异步多模态模型配置（`execution_config` / `execution_mode`、`upstream_endpoint_override`、`input_modalities` / `output_modalities`、`free_quota_tokens` / `stop_on_free_exhausted`）及 `gateway_tasks` 异步任务契约，确保阶段 2 Go 数据面消费配置与 `/v1/models` 发现元数据零缺失。
- [x] **P1-21（测试）**：新增 **内核不变量专项压测与异常回归测试**：模拟前置异常、SSE 客户端中途 `499` 断连、高并发突刺请求，断言并发槽 100% 归零、托管任务 100% 排空无泄漏。
- [x] **P1-22（测试）**：新增 **自定义流式协议插件端到端测试** 与 **数据面契约安全与变更指纹测试**（验证配置修改后 `revision` 必变、无明文密钥泄露、包含异步多模态与免费额度字段）。
- [x] **P1-23（前端 + QA）**：全量运行前端 `npm run build`（`4.18s` 零错误）、后端全量 `pytest -q`（**121 passed**）及 `benchmark_phase1.py --e2e`（OutputGuard 50 词 P99=0.017ms、JSON 5.31μs/op、零并发槽/任务泄漏）。
- [x] **P1-24（发布）**：同步 `origin/main` 解决潜在冲突，更新 [ARCHITECTURE_ROADMAP.md](ARCHITECTURE_ROADMAP.md) 阶段 1 验收状态，提交并推送阶段 1 完整交付物，正式具备切入阶段 2（Go 数据面）条件。

---

## 三、推荐推进节奏（按 Sprint 滚动勾选）

| 批次 | 包含任务 | 预计目标 |
| --- | --- | --- |
| **Sprint 1A（内核与热路径收敛）** | `P1-04`, `P1-07`, `P1-08`, `P1-11`, `P1-16`, `P1-20` | 后端微内核彻底统一、全流式热路径加速、协议注册表与阶段 2 契约 100% 完备 |
| **Sprint 1B（UI/UE 可视化与 IDE 模板）** | `P1-05`, `P1-12`, `P1-13` | 6 阶段可视化流图、内核刚性徽章、3 类插件模板与微内核/契约只读面板上线 |
| **Sprint 1C（压测基线、专项测试与封版）** | `P1-17`, `P1-21`, `P1-22`, `P1-23`, `P1-24` | 完成不变量零泄漏验证、端到端 P99 压测报告与阶段 1 全量提交推送 |

---

## 四、变更与勾选记录日志

| 日期 | 完成项 | 验证记录 |
| --- | --- | --- |
| 2027-01-02 | `P1-01` ~ `P1-03`, `P1-06`, `P1-09` ~ `P1-10`, `P1-14` ~ `P1-15`, `P1-18` ~ `P1-19` | 完成阶段 1 基础底座落地并与远端 `8237721` 无损合并；前端 `npm run build` 通过；核心回归与异步任务测试全绿。 |
| 2027-01-02 | 计划核对与同步（`568a48b`） | 无冲突拉取 `b0695cf`（异步任务 `poll_url/cancel_url/Location` 与 `/v1/models` 发现元数据）；校准 `P1-08`、`P1-11`、`P1-20` 精确字段名（`execution_config_json`、`upstream_endpoint_override`、`gateway_tasks`）。 |
| 2027-01-02 | **Sprint 1A 完成**：`P1-04`, `P1-07`, `P1-08`, `P1-11`, `P1-16`, `P1-20` + 前端契约类型同步 | 全部 15 插件显式声明 `stage`；4 路托管任务收敛至 `GatewayKernel`；全流式 SSE/WS 接入 `fast_json`；新增 `openai_videos_async` 与自定义流式 SSE 协议插件；`DataPlaneConfigBundle v1` 补齐异步多模态与免费额度契约；同步前端 `client.ts` 接口类型。定向回归 33 项全绿，`npm run build` 通过。 |
| 2027-01-02 | **Sprint 1B & 1C 开发验收完成**：`P1-05`, `P1-12`, `P1-13`, `P1-17`, `P1-21`, `P1-22`, `P1-23` | 新增 `MicrokernelInspectorModal.vue`、6 阶段可视化流图、内核刚性徽章与 3 类 IDE 插件模板；`benchmark_phase1.py --e2e` 验证零泄漏（`active_slots=0`, `pending_finalize_tasks=0`, OutputGuard 50w P99=0.017ms）；后端全量 **121 passed**，前端 `npm run build` 通过。 |
| 2027-01-02 | **阶段 1 封版发布**：`P1-24`（`24 / 24` 全勾） | 同步 `origin/main`，全量交付物提交至 `next-dev` 并推送到远端 `origin/main`，阶段 1 圆满收官。 |
