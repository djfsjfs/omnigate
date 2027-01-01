# 参与贡献 (Contributing to OmniGate)

欢迎向 OmniGate 提交 Issue、Bug 修复、插件扩展、存储适配器或文档改进！

## 开发环境要求

- **Python**: `>= 3.11`（推荐 `3.13`）
- **Node.js**: `>= 20`（推荐 `22`）
- **可选组件**: Redis、PostgreSQL、MongoDB、Elasticsearch / OpenSearch、MinIO（本地开发默认零外部依赖）

## 本地启动与调试

### 1. 后端

```bash
cd backend
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS / Linux: source .venv/bin/activate
pip install -e ".[dev]"
uvicorn app.main:app --host 127.0.0.1 --port 8080 --reload
```

### 2. 前端

```bash
cd frontend
npm install
npm run dev      # 默认 http://127.0.0.1:5173，可通过 VITE_BACKEND_URL 指定后端地址
# 生产构建（输出至 frontend/dist，由 FastAPI 自动托管）
npm run build
```

## 提交前验证

在发起 Pull Request 前，请确保本地通过全量自动化测试与前端构建：

```bash
# 后端全量测试
cd backend
pytest -v

# 前端生产构建
cd ../frontend
npm run build
```

## 代码与提交规范

- **分支策略**：请从最新 `main` 拉取个人开发分支进行改动，提交前再次同步 `main` 并解决冲突。
- **Commit 风格**：推荐使用 Conventional Commits，例如：
  - `feat(log-storage): add custom blob store adapter`
  - `fix(proxy): handle upstream streaming timeout gracefully`
  - `docs: update deployment guide`
- **安全红线**：
  - 严禁提交真实 API Key、`.env`、本地 `omnigate.db*` 或 `data/objects/` 对象文件。
  - 新增外部网络请求入口需遵守 SSRF 校验规则；新增密钥字段须使用 Fernet 加密落库并脱敏返回。
- **可插拔优先**：
  - 新增策略优先以插件形式实现（`backend/app/plugins/` 或 `backend/plugins_ext/`）。
  - 新增日志存储驱动优先通过 `register_document_store()` / `register_object_store()` 注册。
