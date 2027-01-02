# OmniGate 架构演进路线图（阶段 1 → 阶段 2）

> **当前状态**：✅ **阶段 1 已全部完成并封版（`24 / 24`，详见 [PHASE1_EXECUTION_PLAN.md](PHASE1_EXECUTION_PLAN.md)）** · 下一阶段：阶段 2（Go 数据面双平面演进）
> **最后更新**：2027-01-02

本文档记录 OmniGate 从「全栈 Python 插件化单/集群网关」向「Python 控制平面 + Go 高性能数据平面」双平面架构平滑演进的分阶段目标、改造清单与验收标准。

---

## 演进总览

| 维度 | 阶段 1（当前阶段） | 阶段 2（后续演进） |
| --- | --- | --- |
| **定位** | 全栈 Python 微内核强契约化与单机/中小集群性能夯实 | 双平面解耦：Go 数据面（极速流量代理）+ Python/Vue 控制面 |
| **目标体量** | 日百万级调用 / 3,000 以内并发连接 | 万级 QPS / 万级并发 SSE & Realtime WebSocket 长连接 |
| **核心引擎** | FastAPI + SQLAlchemy 2.0 Async + 6 阶段强契约管线 | Go 独立数据面服务（`gateway-go/`）+ Redis Pub/Sub 配置热同步 |
| **插件形态** | 15 内置 Python 插件 + `plugins_ext/*.py` 在线 IDE + 协议/计费插件 | Go 编译期内置核心插件 + **wazero (WASM)** 外部沙箱 + **CEL** 规则引擎 |
| **网关额外开销** | P99 < 5ms（热路径 C/Rust 绑定加速） | P99 < 1.5ms，单节点内存 < 128MB，无 GIL 瓶颈 |

---

## 阶段 1（当前阶段）：微内核强契约化、全协议插件化与性能夯实

> **核心原则**：暂不引入跨语言 Go 插件（避免 Python ↔ Go 逐 Token FFI/RPC 性能倒退与双栈割裂），在现有 Python 全栈高速迭代优势下，把**插件边界、阶段契约、协议抽象与配置下发协议**彻底固化，同时为阶段 2 无缝接入 Go 数据面打好地基。

### 1.1 升级为「微内核 + 6 阶段强契约插件管线」（Phased Microkernel）
- [x] 将当前平铺式 `priority` 插件列表升级为 **6 个固定执行阶段（Stage）**，阶段间顺序锁死，阶段内支持自由插拔、排序与热重载：
  1. `Stage 1 · Auth & Quota`：App Key 鉴权、CIDR IP、模型白名单、终端用户配额、异常熔断。
  2. `Stage 2 · Rate & Guard`：智能改模、Agent 死循环保护、Prompt 模板注入、RPM/TPM 滑窗限流、Context Guard 裁剪、防提示词注入与 PII 脱敏。
  3. `Stage 3 · Cache`：精确缓存、Embedding 语义缓存（强制位于 PII 脱敏之后，杜绝脱敏前明文入缓存导致跨租户泄露）。
  4. `Stage 4 · Route & Upstream`：条件路由规则、合规地域过滤、灰度加权（Canary）、EWMA 自适应选路、主备 Key 与三态熔断。
  5. `Stage 5 · Stream Filter`：流式跨分片 PII 还原、Output Guard 实时打码/阻断、TTFT 首字统计。
  6. `Stage 6 · Billing & Telemetry`：多模态精准计费落账、三层日志写入、Prometheus/OTel 指标、异步影子流量与质量抽检。
- [x] 控制台「策略中心」UI 按 6 阶段分组展示，并校验阶段内优先级范围，禁止越界排序。

### 1.2 固化微内核不可绕过骨架（Kernel Invariants）
- [x] 抽离 `app/core/kernel.py`（`GatewayKernel`），固化并发槽释放、两阶段预算预占/核销、流式断连 `499` 的 `asyncio.shield` 托管结算及 shutdown 优雅排空机制，并在 `/health` 与 `/api/plugins/stages` 暴露内核不变量状态。

### 1.3 协议适配层完全插件化（Protocol Adapter Plugin）
- [x] 抽离 `app/core/protocol_plugins.py`（`BaseInboundProtocolPlugin` + `InboundProtocolRegistry`），对称注册 10 个内置入站协议，并暴露 `GET /api/protocols`。
- [x] 支持通过 `plugins_ext/*.py` 热加载自定义厂商协议插件，并在 `POST /v1/protocols/{name}` 直连 6 阶段微内核完成鉴权、脱敏、路由、计费与审计。

### 1.4 Python 热点路径原生加速（不改架构提速 3~5x）
- [x] 新增 `app/core/fast_json.py`（优先 `orjson`，无安装时自动回退 stdlib）用于高频 SSE 分片与配置快照序列化，并在 `pyproject.toml` 提供 `[perf]` 可选加速依赖组。
- [x] 优化 `pii_guard.py` 模块级预编译正则；优化 `output_guard.py` 增加密钥前导快速短路与 `@lru_cache` 单次合体 DFA 敏感词扫描（50 敏感词 P50=0.012ms / P99=0.034ms）。
- [x] 新增 `app/core/tokenizer.py`（优先 `tiktoken`，回退 CJK 感知估算器）与基准脚本 `backend/scripts/benchmark_phase1.py`。

### 1.5 控制面与数据面契约前置解耦（为阶段 2 铺路）
- [x] 新增 `app/core/dataplane_contract.py` 与 `GET /api/dataplane/contract`，导出版本化 `DataPlaneConfigBundle v1`（含 SHA-256 `revision` 指纹、6 阶段定义、插件/协议/模型/多模态计费规则、应用密钥哈希与配额、Redis Pub/Sub 与 Lua 协调契约）。

### 阶段 1 验收标准
- 现有及新增自动化测试全量通过（保持 100% 回归绿灯）。
- 6 阶段强契约管线 + 协议插件注册表上线，控制台配置无破坏性变更。
- 压测下网关自身附加延迟 **P99 < 5ms**，持续压测 30 分钟无并发槽泄漏、无预算漂移、无内存持续增长。

---

## 阶段 2（后续演进）：双平面解耦 —— Go 高性能数据平面 + Python 控制平面

> **核心原则**：**控制面不动（继续发挥 Python + Vue 3 的快速业务迭代优势），数据面独立使用 Go 重写**，承接全部高并发 `/v1/*` 推理流量（HTTP / SSE / WebSocket）。

### 2.1 双平面职责清晰划分
- **控制平面（保留现有 Python FastAPI + Vue 3）**：
  - 管理控制台 API（`/api/*`）、RBAC 权限与动态菜单、TOTP MFA / 企业 SSO；
  - 供应商/模型/应用/多模态计费规则管理、自助审批流、配置快照与回滚；
  - FinOps 部门报表、供应商账单对账、LLM-as-a-Judge 异步质量抽检、Model Arena / Prompt Eval、离线 Batch 编排；
  - 将生效配置编译为版本化快照写入 PostgreSQL / Redis，并通过 Redis Pub/Sub 广播给所有 Go 数据面节点。
- **数据平面（新建 `gateway-go/` 独立 Go 服务）**：
  - 接管全部高并发代理入口：`/v1/chat/completions`、`/v1/responses`、`/v1/messages`、`/v1beta/models/*`、`/v1/embeddings`、`/v1/images/*`、`/v1/audio/*`、`/v1/realtime`（WebSocket）、`/mcp/*`；
  - 内存常驻只读配置镜像（通过 Redis Pub/Sub 毫秒级原子热切换），请求路径**零数据库查询**；
  - 异步批量写入审计账本与三层日志存储（关系型库 + MongoDB/ES + S3/MinIO），不阻塞响应链路。

### 2.2 Go 数据面微内核与三层插件体系
严格复用阶段 1 固化的 **6 阶段强契约管线**，采用工业界成熟的 **三层混合插件架构**：
- [ ] **第 1 层：Go 编译期内置核心插件**
  - 用 Go 接口实现全部 15 个核心内置插件与主流协议适配器（OpenAI / Azure / Anthropic / Gemini / Bedrock SigV4 / Realtime WS），零 FFI、微秒级执行、单二进制交付。
- [ ] **第 2 层：WASM 强沙箱外部插件（基于 `wazero`）**
  - 选用纯 Go 无 `cgo` 的 **wazero** 运行时在进程内加载 `.wasm` 插件；
  - 支持开发者使用 **Go (TinyGo) / Rust** 编写企业自定义策略、协议转换或计费插件；
  - 全平台兼容（Windows / Linux / macOS）、真正支持热加载与内存卸载、严格限制 CPU 指令配额与内存上限（安全性远超 AST 静态检查）。
- [ ] **第 3 层：嵌入式轻量规则引擎（Google CEL）**
  - 直接兼容阶段 1 的多模态计费公式、条件路由表达式与轻量拦截规则；
  - 保留控制台「可视化表单 + 公式在线编辑 + 秒级热生效」的极简体验，无需编译即可在 Go 数据面以纳秒~微秒级安全执行。

### 2.3 Go 高并发连接与流控优化
- [ ] 基于 Go 原生 goroutine + 细粒度连接池重写 SSE 流式透传与 Realtime WebSocket 双向转发，单节点稳定支撑 **10,000+ 并发长连接**。
- [ ] 复用阶段 1 固化的 Redis Lua 脚本，实现跨节点毫秒级并发限流、TPM/RPM 滑窗与预算硬熔断。
- [ ] 内置原生 Prometheus `/metrics` 与 OpenTelemetry OTLP 链路导出，无缝复用现有 `deploy/grafana/omnigate-dashboard.json` 与 Helm Chart。

### 2.4 灰度平滑切流与一致性验证
- [ ] 通过 Nginx / K8s Ingress 按路径与流量比例分阶段切流：
  1. 先切无状态高频文本与 Embedding 流量（10% → 50% → 100%）；
  2. 再切 SSE 流式、多模态与 `/v1/realtime` WebSocket 长连接；
  3. 保留控制面 Python 代理作为一键回退兜底开关。
- [ ] 使用同一套黑盒契约测试套件（覆盖现有 98+ 测试场景：鉴权、容灾、PII 跨分片还原、Output Guard、多模态计费、WS 预算熔断）对 Go 数据面做 **100% 行为一致性回归**。

### 阶段 2 验收标准
- **吞吐与并发**：单节点稳定承载 **10,000+ 并发 SSE / Realtime WS 长连接** 与万级 QPS 短连接。
- **延迟与资源**：网关自身附加延迟 **P99 < 1.5ms**，常驻内存占用 **< 128MB**。
- **兼容性**：100% 复用阶段 1 控制面、数据库表结构、Redis 协调协议与多模态计费配置，平滑升级零数据迁移成本。
