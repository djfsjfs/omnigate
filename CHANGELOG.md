# Changelog

本文件记录 OmniGate 的主要版本演进与核心变更（遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 风格）。

## [Unreleased]

### Added
- **多协议与上游供应商生态补齐**：
  - 新增 **Azure OpenAI**（`api-key` + Deployment 路径）、**Google Gemini 原生协议**（`x-goog-api-key` + `:generateContent` / `:streamGenerateContent`）与 **AWS Bedrock Converse**（零 `boto3` 纯异步 SigV4）上游适配器。
  - 新增 **OpenAI Responses API**（`POST /v1/responses`，流式/非流式）、**Google Gemini 原生入口**（`POST /v1beta/models/{model}:generateContent` & `:streamGenerateContent`）以及多模态端点 **`/v1/images/generations`**、**`/v1/audio/speech`**、**`/v1/audio/transcriptions`**（零外部依赖标准库 multipart 解析）。
- **语义缓存与质量裁判真 AI 升级**：
  - 语义缓存（`semantic_cache`）新增 `embedding` / `hybrid` 稠密向量余弦相似度模式，支持调用网关上游 Embedding 模型并在异常时自动 Fail-Open 回落轻量稀疏向量。
  - 线上质量抽检（`quality_judge`）支持配置真实逻辑模型执行 **LLM-as-a-Judge** 四维 JSON 裁判评分，失败时优雅降级为启发式评分并如实标注 `judge_model`。
- **可插拔分布式集群协调层**（`backend/app/core/cluster/`）：
  - 开发默认零依赖 `memory`，生产仅改配置自动切换 `redis`（Lua 原子并发/预算预占/JWT 吊销/登录防爆破/告警去重/定时任务选主 + Redis Pub/Sub 10 类配置热广播 + 外部插件入库同步 + `BatchJob` 心跳租约防滚动发布误杀 + 跨库迁移）。
  - 提供开箱即用的 `docker-compose.cluster.yml` + `deploy/nginx.cluster.conf`。
- **工程模块化与云原生运维配套**：
  - 拆出 `backend/app/api/admin_maintenance.py` 模块化子路由；新增 **Kubernetes Helm Chart**（`deploy/helm/omnigate/`）、**Grafana Dashboard JSON**（`deploy/grafana/omnigate-dashboard.json`）、**Alembic** 异步迁移骨架（`backend/alembic/`）及英文文档 **`README_EN.md`**。
- **三层可插拔日志存储架构**（`backend/app/core/log_storage/`）：
  - 注册表式可插拔文档/检索库：`inline`（默认零依赖）、`mongodb`（异步 + TTL 索引）、`elasticsearch`（零额外 SDK 依赖，按月索引 + 全文检索），支持 `register_document_store()` 扩展自定义后端。
  - 注册表式可插拔对象存储：`inline`（默认零依赖）、`local`（本地目录 + gzip + 原子写）、`s3`（零额外 SDK 依赖的纯异步 AWS SigV4 客户端，支持 `auto/path/virtual` 寻址风格，兼容 MinIO / 阿里云 OSS / 腾讯云 COS / 华为云 OBS / AWS S3 / Cloudflare R2），支持 `register_object_store()` 扩展自定义后端。
  - 控制台可视化在线配置、Fernet 密钥加密持久化（`SystemSetting`）、连通性一键测试与免重启热切换（`GET/PUT /api/settings/log-storage`、`POST /api/settings/log-storage/test`）。
  - 审计日志清理前自动打包冷数据归档至对象存储（`.jsonl.gz`）、可选脱敏完整响应与深度思考留存、以及 `batch_jobs` 大载荷外置对象存储与历史双读兼容。
  - 可配置结构化 JSON 运行日志格式（`OMNIGATE_RUNTIME_LOG_FORMAT=json`）与 `/health`、`/health/ready` 三层存储探针。
- **开源工程化标准**：补齐 `LICENSE`（MIT）、GitHub Actions CI 工作流（后端测试 + 前端构建 + Docker 构建校验）、`SECURITY.md`、`CONTRIBUTING.md`、Issue/PR 模板与 `CHANGELOG.md`。

### Fixed
- 修复 `backend/pyproject.toml` 平铺布局下 `pip install -e ".[dev]"` 多顶层包发现报错，补充 `mongodb` 可选依赖与 `requirements.txt` 缺失的 `cryptography`。
- 完成 CC1–CC5 与 DD1–DD5 深度缺陷修复（Anthropic 用量统计、批处理低谷窗口、注入护栏、异常花费统计、快照回滚、回放与导航同步等）。

## [3.0.0] - 2026-12

### Added
- **双协议代理与多供应商治理**：原生兼容 OpenAI（`/v1/chat/completions`、`/v1/embeddings`、`/v1/models`、`/v1/batches`）与 Anthropic（`/v1/messages`），支持 15 个内置策略插件与 `plugins_ext/` 在线 IDE 热重载。
- **企业级治理套件（v2）**：自适应 EWMA 路由、影子流量镜像对比、终端用户日/月配额、供应商账单对账、离线批处理队列、配置快照 Diff 与一键回滚、MCP 工具网关代理、线上质量抽检、SSO、OTLP 链路导出、条件路由规则、部门硬预算池与审批流。
- **零信任与可观测性**：App Key 哈希存储与双 Key 宽限期轮换、IP CIDR 白名单、TOTP 双因素认证、RBAC 细粒度权限与动态菜单、Fernet 密文密钥存储、Prometheus `/metrics` 与 K8s `/health/ready`。
