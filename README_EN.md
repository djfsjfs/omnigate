# OmniGate — Enterprise Pluggable AI Model Proxy Gateway

[![CI](https://github.com/djfsjfs/omnigate/actions/workflows/ci.yml/badge.svg)](https://github.com/djfsjfs/omnigate/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](backend/pyproject.toml)
[![Vue 3](https://img.shields.io/badge/Vue-3.5-42b883.svg)](frontend/package.json)
[![Docker Ready](https://img.shields.io/badge/Docker-Compose-2496ED.svg)](docker-compose.yml)

**English** | [简体中文](README.md)

**OmniGate** is an open-source, MIT-licensed, pluggable **Enterprise AI Model Proxy Gateway** built with Python 3.13, FastAPI, SQLAlchemy 2.0 Async, Vue 3, TypeScript, and Tailwind CSS v4.

It unifies **OpenAI (`/v1/chat/completions`, `/v1/responses`, `/v1/embeddings`, `/v1/batches`, `/v1/images/generations`, `/v1/audio/speech`, `/v1/audio/transcriptions`, `/v1/realtime` WebSocket)**, **Anthropic (`/v1/messages`)**, and **Google Gemini (`/v1beta/models/{model}:generateContent` & `:streamGenerateContent`)** protocols behind a single zero-trust, FinOps-aware, horizontally scalable gateway — complete with a built-in full-featured admin console and **zero enterprise paywalls**.

---

## System Architecture

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/architecture-en-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/architecture-en-light.svg" />
    <img alt="OmniGate System Architecture" src="docs/architecture-en-light.svg" width="100%" />
  </picture>
</p>

---

## Key Capabilities

| Area | Highlights |
| :--- | :--- |
| **Multi-Protocol & Multimodal Proxy** | OpenAI Chat / Responses / Embeddings / Batches / Images / Audio (TTS & STT), Anthropic Messages, and native Google Gemini REST/SSE protocols; full passthrough for `tools`/`tool_calls`, vision `image_url`, `response_format`, and chain-of-thought `reasoning_content`. |
| **Multi-Provider & Resilient Routing** | Built-in adapters for **Azure OpenAI**, **Google Gemini (Native)**, **AWS Bedrock (Converse SigV4, zero boto3)**, Aliyun DashScope, DeepSeek, Zhipu, Moonshot Kimi, Volcengine Ark, Ollama, Mock, and custom OpenAI-compatible servers. Primary/backup key pools, 3-state circuit breakers, canary weighting, adaptive EWMA latency routing, and visual conditional fallback chains. |
| **15 Built-in Plugins + Hot-Reload IDE** | Auth/concurrency/budget reservation, end-user quotas, cost anomaly freeze, agent loop guard, RPM/TPM rate limiting, context window guard, prompt injection guard, Prompt Hub, cross-chunk streaming PII redaction/restoration, smart router, exact cache, **dense Embedding & hybrid semantic cache**, failover router, cross-chunk output guard, and multi-tier billing. Includes an in-browser plugin IDE with AST validation & hot reload. |
| **Enterprise FinOps & Governance** | 4-tier pricing (input / output / cache hit / cache write), peak/off-peak schedules, free quota pools, periodic budgets with soft-cap auto-downgrade, shared department budget pools, provider invoice reconciliation, **LLM-as-a-Judge** online quality evaluation, shadow traffic comparison, Model Arena, Prompt Eval Runner, model sunset notifications, MCP Tool Gateway proxy, self-service approval workflows, and config snapshot rollback. |
| **Zero-Trust Security & RBAC** | One-time App Key display + SHA-256 hashed storage + dual-key grace-period rotation + CIDR IP & region allowlists; Fernet-encrypted upstream & storage secrets; SSRF guard, login brute-force lockout, TOTP MFA, JWT `jti` revocation, SSO, custom RBAC roles, data-scope isolation, and dynamic menus. |
| **3-Tier Pluggable Log Storage** | Registry-based log tiering: Relational ledger (SQLite / PostgreSQL / MySQL) + Document/Search store (`inline` / `mongodb` / `elasticsearch`) + Object storage (`inline` / `local` / `s3` for MinIO, Aliyun OSS, Tencent COS, AWS S3, Cloudflare R2). Supports encrypted console configuration, live connection testing, zero-restart hot-switching, and `.jsonl.gz` cold archiving before cleanup. |
| **Standalone Dev → One-Switch Cluster** | Zero external dependencies in local dev; switch to multi-node distributed mode purely via config (`Memory` ↔ `Redis` atomic Lua concurrency/budget/rate-limit/JWT revocation/alert dedupe/scheduler leader election + Redis Pub/Sub config hot-sync + worker-leased batch jobs). Ships with `docker-compose.cluster.yml`, **Kubernetes Helm Chart**, **Grafana Dashboard JSON**, and **Alembic** migrations. |

---

## Quick Start

### 1. Local Zero-Dependency Mode

```bash
# Backend
cd backend
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
uvicorn app.main:app --host 127.0.0.1 --port 8080

# Frontend (builds into frontend/dist, auto-served by FastAPI on :8080)
cd ../frontend
npm install
npm run build
```

Open **http://127.0.0.1:8080** (default root admin: `admin` / `omnigate123`).

### 2. Multi-Node Distributed Cluster (Docker Compose)

```bash
# Launches Nginx (SSE-ready LB) + 2x OmniGate + PostgreSQL 16 + Redis 7 + MinIO
docker compose -f docker-compose.cluster.yml up -d --build
```

### 3. Kubernetes (Helm Chart) & Observability

```bash
helm install omnigate ./deploy/helm/omnigate \
  --set secrets.databaseUrl="postgresql+asyncpg://user:pass@postgres:5432/omnigate" \
  --set secrets.redisUrl="redis://redis:6379/0" \
  --set secrets.secretKey="your-strong-unified-cluster-secret"
```

- **Grafana Dashboard**: import [`deploy/grafana/omnigate-dashboard.json`](deploy/grafana/omnigate-dashboard.json) and connect your Prometheus scraping `/metrics`.
- **Alembic Migrations**: `cd backend && pip install -e ".[migrations]" && alembic upgrade head`.

---

## Contributing, Security & License

- Contributions: [CONTRIBUTING.md](CONTRIBUTING.md)
- Security disclosures: [SECURITY.md](SECURITY.md)
- Release notes: [CHANGELOG.md](CHANGELOG.md)
- Licensed under the [MIT License](LICENSE).
