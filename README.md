# OmniGate — 插件化 AI 模型代理网关

**OmniGate** 是一款面向智能体（AI Agent）与企业级大模型应用的 **插件化 AI 模型代理网关**（Python FastAPI + Vue 3 + TypeScript）。它提供完全兼容 OpenAI 协议的统一入口（`/v1/chat/completions`、`/v1/models`），将上游多供应商接入、主备 API Key 容灾兜底、多维精细化计费、安全脱敏与拦截、模型级授权与 RPM/TPM 滑动窗口限流以及全链路审计抽象为可热插拔、可可视化编排的策略插件管线。

---

## 系统架构

```mermaid
flowchart LR
    Client["AI Agent / 业务应用\n(OpenAI SDK / cURL)"] -->|"Bearer App Key\n/v1/chat/completions"| Entry["FastAPI 统一代理入口"]
    Entry --> P10["P10 应用鉴权\n模型白名单 + 预算"]
    P10 --> P20["P20 滑动限流\nRPM / TPM (Memory/Redis)"]
    P20 --> P25["P25/P28 安全防护\n防注入 + 外部扩展合规插件"]
    P25 --> P30["P30 隐私脱敏\n流式占位符实时还原"]
    P30 --> P40["P40 响应缓存\n精确命中短路 ¥0"]
    P40 --> P50["P50 路由与兜底\n绑定主 Key + 429/5xx 切备 Key"]
    P50 --> Upstream["上游模型供应商\n阿里云百炼 / DeepSeek / 智谱 / Ollama / 自定义"]
    Upstream --> P90["P90 多维计费与审计\n高低峰折扣 / 缓存命中价 / 免费额度 / 落库"]
    P90 --> Client

    AdminUI["Vue 3 可视化控制台\n(JWT 认证 + 亮/暗双主题)"] --> AdminAPI["/api/* 管理接口"]
    AdminAPI --> DB[("SQLite / SQLAlchemy\n上游 API Key Fernet 密文存储")]
    AdminAPI --> ExtDir["plugins_ext/*.py\n动态扫描 & 一键热重载"]
```

---

## 核心特性

1. **完整 Agent 协议透传（流式 & 非流式）**
   - 原生支持 `tools` / `tool_choice` / `tool_calls`（含流式增量拼接与多轮 `role="tool"` 回传）、多模态 `content` 数组（文本 + `image_url`）、`response_format`（JSON / JSON Schema）及深度思考 `reasoning_content` / `enable_thinking` / `reasoning_effort`。
   - 统一 OpenAI 兼容 & Agent 可识别异常协议（`error.code` / `source` / `retryable` / `retry_after` / `request_id` + `X-OmniGate-Request-Id` / `Retry-After` 响应头）。
2. **供应商管理与主备 Key 失败兜底**
   - 内置阿里云百炼、DeepSeek、智谱、月之暗面、火山方舟、Ollama、内置 Mock 及任意自定义 OpenAI 兼容供应商模板。
   - 单个供应商支持多 API Key 优先级队列与熔断器（`CLOSED / OPEN / HALF_OPEN`），模型提前绑定首选主 Key，主 Key 触发 429/5xx 时按优先级无缝切换备 Key。
   - 上游 API Key 落库采用 **Fernet (AES-128-CBC + HMAC-SHA256)** 密文加密存储，前端与日志全程脱敏。
3. **独立模型管理与多维计费引擎**
   - 全页式模型编辑器：基础信息与 Key 绑定、上下文与多模态能力标签、免费额度池（支持耗尽自动停用）、多维价格（输入 / 输出 / 缓存命中 / 显式缓存创建）、常规折扣及 **按星期 + 多时段的高低峰分时计费**（如工作日高峰 09:00–12:00 & 14:00–18:00，其余含周末低峰 5 折）。
4. **策略中心 & 动态外部插件热加载（`plugins_ext/`）**
   - 内置 7 大策略插件，全部具备声明式 `config_schema`（自动渲染可视化配置表单 / JSON 双模式）、优先级动态调整、应用级开关覆盖以及自定义错误码 / 错误信息覆盖。
   - 支持将自定义 `.py` 插件（继承 `BasePlugin`）放入 `backend/plugins_ext/` 目录，点击策略中心「热重载扩展插件」即可免重启生效（内置示例插件 `compliance_keyword_guard.py`）。
5. **应用管理与模型级细粒度授权 / 限流**
   - 应用 App Key 创建/重置仅展示一次，全链路脱敏；支持「全部模型可用」与「白名单授权」双模式，`/v1/models` 按调用应用授权动态过滤。
   - **模型级 RPM & TPM 滑动窗口限流**：请求前置估算并预占 Token，响应后按真实 Token 精准校准（缓存命中与上游报错自动释放预占）。
6. **可插拔存储后端（Memory / Redis）**
   - 默认零依赖本地内存模式；配置 `OMNIGATE_REDIS_URL` 后无缝切换至 **Redis 原子 Lua 脚本** 分布式滑动窗口限流与集中式响应缓存，支持多实例水平扩展。
7. **Apifox 风格在线调试、监控大盘与全链路审计**
   - 在线调试支持实时 SSE 流式打字机输出、停止中断、深度思考折叠区、`tool_calls` 结构化卡片、一键复制 cURL / Python OpenAI SDK 代码。
   - 监控大盘内置按小时请求量 / 异常数 / 平均 TTFT 趋势图与热门模型分布；审计日志支持点击任意记录展开右侧全链路抽屉查看完整插件轨迹与耗时。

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

访问控制台：`http://127.0.0.1:8080`
- 默认管理员账号：`admin` / `omnigate123`（可通过环境变量 `OMNIGATE_ADMIN_USER` / `OMNIGATE_ADMIN_PASSWORD` 修改）

### 方式二：Docker Compose 一键部署（含 Redis 分布式限流与缓存）

```bash
cp .env.example .env
# 按需修改 .env 中的 OMNIGATE_ADMIN_PASSWORD 与 OMNIGATE_SECRET_KEY
docker compose up -d --build
```

---

## Python OpenAI SDK 接入示例

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8080/v1",
    api_key="<在控制台「应用管理」创建的应用 App Key>",
)

resp = client.chat.completions.create(
    model="chat-smart",
    messages=[{"role": "user", "content": "帮我查询北京今天的天气"}],
    extra_body={"enable_thinking": True},
    stream=True,
)
for chunk in resp:
    delta = chunk.choices[0].delta
    if delta.content:
        print(delta.content, end="", flush=True)
```

---

## 编写外部热插拔插件

在 `backend/plugins_ext/` 下新建任意 `.py` 文件，继承 `BasePlugin` 并在控制台点击「热重载扩展插件」即可自动出现在「策略中心 → 扩展策略」：

```python
from app.core.plugin_engine import BasePlugin, PluginBlockError, PluginContext

class MyCustomPolicy(BasePlugin):
    name = "my_custom_policy"
    title = "我的自定义业务策略"
    description = "示例外部插件"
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

当前覆盖 19 组端到端集成测试：多供应商与主备 Key 兜底、多维高低峰计费、隐私脱敏与流式还原、响应缓存、RPM/TPM 限流、App Key 脱敏轮换、模型级白名单授权、Agent Tool Calling / 多模态 / 深度思考透传、外部插件热加载、Admin JWT 登录与上游 Key 密文落库、Memory/Redis 可插拔存储适配。
