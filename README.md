# OmniGate — 企业级插件化 AI 模型代理网关

[![CI](https://github.com/djfsjfs/omnigate/actions/workflows/ci.yml/badge.svg)](https://github.com/djfsjfs/omnigate/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](backend/pyproject.toml)
[![Vue 3](https://img.shields.io/badge/Vue-3.5-42b883.svg)](frontend/package.json)
[![Docker Ready](https://img.shields.io/badge/Docker-Compose-2496ED.svg)](docker-compose.yml)

**简体中文** | [English](README_EN.md)

**OmniGate** 是一款面向 AI Agent 与企业级大模型应用的 **插件化 AI 模型代理网关**（Python 3.13 + FastAPI + SQLAlchemy 2.0 Async + Vue 3 + TypeScript + Tailwind CSS v4）。

它提供原生兼容 **OpenAI (`/v1/chat/completions`, `/v1/embeddings`, `/v1/models`)** 与 **Anthropic (`/v1/messages`)** 双协议的统一代理入口，将多供应商接入、主备 API Key 熔断容灾、智能路由、语义缓存、Prompt Hub、多维精细化计费、隐私脱敏、周期预算、细粒度 RBAC 与动态菜单管理整合在统一控制台中。

---

## 系统架构

```mermaid
flowchart LR
    Client["AI Agent / 业务应用\n(OpenAI SDK / Claude Code / cURL)"] -->|"Bearer App Key / x-api-key\n/v1/chat/completions | /v1/messages | /v1/embeddings"| Entry["FastAPI 统一代理网关\n(X-Request-Id / 耗时观测)"]
    Entry --> P10["P10 应用鉴权与周期预算\n日/月自动重置 + 并发预占 + 模型白名单"]
    P10 --> P20["P20 滑动窗口限流\n模型级 RPM / TPM (Memory / Redis Lua)"]
    P20 --> P25["P25/P28 安全护栏\n防提示词注入 + 热加载扩展合规插件"]
    P25 --> P29["P29/P30 Prompt Hub & PII 脱敏\n变量模板注入 + 流式跨分片脱敏还原"]
    P29 --> P35["P35 智能路由\nauto-route 复杂度分级调度"]
    P35 --> P40["P40 精确 / 语义缓存\nJaccard 语义命中短路 ¥0"]
    P40 --> P50["P50 主备 Key 路由与熔断\n429/5xx 无缝切备 Key"]
    P50 --> Upstream["上游模型供应商\n阿里云百炼 / DeepSeek / 智谱 / Kimi / 火山 / Ollama / 自定义"]
    Upstream --> P90["P90 多维计费与审计\n高低峰折扣 / 缓存价 / 免费额度 / Webhook 告警"]
    P90 --> Client

    AdminUI["Vue 3 控制台\n(亮/暗双主题 · 动态菜单 · 权限中心)"] --> AdminAPI["/api/* 管理接口\n(JWT + jti 登出吊销 · 脱敏配置迁移)"]
    AdminAPI --> DB[("SQLite WAL / SQLAlchemy\nFernet 密文密钥存储")]
    AdminAPI --> ExtDir["plugins_ext/*.py\n在线 IDE + AST 校验热重载"]
    Entry --> Obs["/metrics (Prometheus)\n/health & /health/ready (K8s 探针)"]
```

---

## 核心能力矩阵

| 领域 | 核心功能 |
| --- | --- |
| **多协议与多模态代理** | 原生兼容 OpenAI（`/v1/chat/completions`、`/v1/responses`、`/v1/embeddings`、`/v1/batches`、`/v1/images/generations`、`/v1/audio/speech`、`/v1/audio/transcriptions`）、Anthropic（`/v1/messages`）与 **Google Gemini 原生协议（`/v1beta/models/{model}:generateContent` & `:streamGenerateContent`）**；完整透传 `tools`/`tool_calls`、多模态 `image_url`、`response_format` 及深度思考 `reasoning_content`。 |
| **供应商与容灾熔断** | 内置 **Azure OpenAI**、**Google Gemini（原生）**、**AWS Bedrock（Converse 纯异步 SigV4）**、阿里云百炼、DeepSeek、智谱、月之暗面、火山方舟、Ollama、内置 Mock 及自定义 OpenAI 兼容供应商；支持多 API Key 主备优先级队列、三态熔断器、一键主动健康巡检矩阵、上游模型探测与批量导入、自适应 EWMA 路由与可视化条件降级链。 |
| **模型计费与灰度分流** | 独立全页式模型编辑器，支持**同名模型多通道灰度加权分流（Canary Routing）**、输入/输出/缓存命中/显式缓存创建多维单价、常规折扣、免费额度池、按星期+多时段高低峰分时计费，内置实时费用试算器。 |
| **策略中心与双向护栏** | 内置 **15 个可编排策略插件**（鉴权与并发/IP 校验、终端用户配额、费用异常熔断、Agent 死循环保护、RPM/TPM 限流、**上下文窗口裁剪 `context_guard`**、防提示词注入、Prompt Hub、PII 脱敏、智能路由、精确/语义缓存、主备与灰度路由、**输出安全护栏 `output_guard`**、多维计费），支持在线插件源码编辑器热重载、**动态错误码手册**与 **¥0 成本仿真演练 (`Dry-Run`)**。 |
| **应用管理与 FinOps** | App Key 创建/重置仅展示一次；支持「全部/白名单」模型授权及单模型 RPM/TPM 覆盖；支持**总限额/日/月周期预算**、**应用级最大并发数保护**、**密钥有效期与 CIDR IP 白名单**、**所属部门（FinOps 成本中心）**与 `X-OmniGate-User` / `X-OmniGate-Trace-Id` 归因透传。 |
| **Apifox 调试台 / Arena / Eval** | 支持流式/非流式切换、停止中断、深度思考折叠区、`tool_calls` 卡片、实时插件链路透视；支持 **Model Arena 多模型流式对比** 与 **批量评测集（Prompt Eval Runner）**（支持关键词断言、通过率汇总与报告 CSV 导出）。 |
| **可观测性与三层可插拔日志存储** | 监控大盘支持时间范围筛选、10 秒自动刷新、**FinOps 部门成本归因**、**上游健康巡检矩阵**、对账单 CSV 导出、飞书/钉钉/企微 Webhook 告警、OpenTelemetry OTLP 导出与 `/metrics`；日志存储采用**注册表式三层可插拔架构**（关系型主库 SQLite/PG/MySQL + 文档检索库 `inline`/`mongodb`/`elasticsearch` + 对象存储 `inline`/`local`/`s3` 通吃 MinIO/阿里云 OSS/腾讯云 COS/AWS S3/R2），支持**控制台加密在线配置、测试连接与免重启热切换**，以及清理前 `.jsonl.gz` 冷归档与可选完整响应留存。 |
| **企业级 RBAC 与动态菜单** | 支持多成员账号、系统预置/自定义角色、19+ 细粒度菜单与按钮权限点、`all / own` 应用级数据范围隔离、**免发版动态菜单与 iframe 内嵌页管理**、管理操作审计与 CSV 导出、**JWT `jti` 服务端登出吊销**及**脱敏配置 JSON 一键导入/导出（支持 Dry-Run 预览）**。 |
| **可插拔分布式存储** | 默认零依赖本地内存模式；配置 `OMNIGATE_REDIS_URL` 后自动切换为 **Redis 原子 Lua 脚本** 分布式限流与集中式缓存，支持多实例水平扩展。 |

---

## 快速启动

### 方式一：本地开发运行（零外部依赖）

**1. 启动后端**

```bash
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate  |  macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
uvicorn app.main:app --host 127.0.0.1 --port 8080
```

**2. 构建或启动前端**

```bash
cd frontend
npm install
npm run build   # 构建后由 FastAPI 直接在 http://127.0.0.1:8080 提供服务
# 或开发热更新模式: npm run dev (http://127.0.0.1:5173)
```

访问控制台：http://127.0.0.1:8080
- 默认根管理员账号：`admin` / `omnigate123`（可通过环境变量 `OMNIGATE_ADMIN_USER` / `OMNIGATE_ADMIN_PASSWORD` 修改）
- OpenAPI 文档：http://127.0.0.1:8080/docs
- 健康与就绪探针：http://127.0.0.1:8080/health 与 http://127.0.0.1:8080/health/ready
- Prometheus 指标：http://127.0.0.1:8080/metrics

### 方式二：Docker Compose 单节点部署（含 Redis）

```bash
cp .env.example .env
# 按需修改 .env 中的 OMNIGATE_ADMIN_PASSWORD 与 OMNIGATE_SECRET_KEY
docker compose up -d --build
```

### 方式三：一键可插拔分布式集群部署（Nginx LB + 双副本 + PostgreSQL + Redis + MinIO）

开发阶段默认零外部依赖（SQLite + 内存协调）；生产需要高可用多副本时**无需修改代码**，通过配置切换分布式组件即可自动激活全集群并发限流、预算预占、JWT 跨节点吊销、告警去重、定时任务选主与 Redis Pub/Sub 配置热同步：

```bash
docker compose -f docker-compose.cluster.yml up -d --build
```

### 方式四：Kubernetes Helm Chart 与 Grafana / Alembic 运维配套

```bash
# K8s 集群一键部署（含 HPA 自动扩缩容、SSE Ingress 配置与 /health/ready 探针）
helm install omnigate ./deploy/helm/omnigate

# Grafana 监控面板：直接导入 deploy/grafana/omnigate-dashboard.json 对接 /metrics
# Alembic 正式数据库迁移：cd backend && pip install -e ".[migrations]" && alembic upgrade head
```

---

## SDK 接入示例

### OpenAI Python SDK

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8080/v1",
    api_key="<在控制台「应用管理」创建的应用 App Key>",
)

resp = client.chat.completions.create(
    model="chat-smart",  # 或 "auto-route" 启用智能分级路由
    messages=[{"role": "user", "content": "帮我查询北京今天的天气"}],
    extra_body={"enable_thinking": True},
    stream=True,
)
for chunk in resp:
    delta = chunk.choices[0].delta
    if delta.content:
        print(delta.content, end="", flush=True)
```

### Anthropic SDK / Claude Code

```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:8080"
export ANTHROPIC_API_KEY="<在控制台「应用管理」创建的应用 App Key>"
```

---

## 编写外部热插拔插件

在 `backend/plugins_ext/` 下新建 `.py` 文件（或直接在控制台「策略中心 → 插件源码编辑器」在线编写保存），继承 `BasePlugin` 即可免重启热重载生效：

```python
from app.core.plugin_engine import BasePlugin, PluginContext

class MyCustomPolicy(BasePlugin):
    name = "my_custom_policy"
    title = "我的自定义业务策略"
    description = "示例外部热插拔策略插件"
    default_priority = 35
    phase = "pre"
    default_fail_mode = "closed"
    hooks = ["before_request"]
    default_config = {"max_chars": 4000}

    async def before_request(self, ctx: PluginContext, config: dict) -> str | None:
        return "校验通过"
```

---

## 运行自动化测试

```bash
cd backend
pytest -v
```

当前覆盖 **70+ 组端到端集成与单元测试**，全面验证：
- 多供应商、主备 Key 容灾熔断、**灰度加权分流（Canary Routing）**、主动健康巡检与批量导入模型
- 多维高低峰计费、免费额度池、日/月周期预算自动清零与 **FinOps 部门成本中心归因**
- 隐私脱敏、防提示词注入、**输出安全护栏（跨分片密钥/敏感词打码）**、**上下文窗口裁剪/拦截**与精确/语义缓存
- OpenAI `/v1/chat/completions`、`/v1/embeddings`、`/v1/batches` 与 Anthropic `/v1/messages` 双协议透传（Tool Calling / 多模态 / 深度思考）
- 智能路由、Prompt Hub 模板注入、Webhook 告警、Prometheus 指标、动态错误码手册与策略中心 0 成本仿真 (`Dry-Run`)
- **三层可插拔日志存储**（`inline` / `mongodb` / `elasticsearch` 文档库与 `inline` / `local` / `s3` 对象存储）、Fail-Open 降级、冷归档与控制台加密热切换
- 完整 RBAC 角色权限树、数据范围隔离、免发版动态菜单与按钮、管理操作审计 CSV 导出与日志保留清理维护
- 零信任安全加固（应用并发数限流、App Key 过期与 CIDR IP 白名单、SSRF 防护、登录防爆破、Fernet 密文存储、JWT `jti` 登出吊销、脱敏配置迁移与 K8s `/health/ready` 探针）

---

## 贡献、安全与开源协议

- 参与贡献请参阅 [CONTRIBUTING.md](CONTRIBUTING.md)
- 安全漏洞反馈请参阅 [SECURITY.md](SECURITY.md)
- 版本变更记录请参阅 [CHANGELOG.md](CHANGELOG.md)
- 本项目基于 [MIT License](LICENSE) 开源
