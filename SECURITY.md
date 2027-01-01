# 安全政策 (Security Policy)

OmniGate 作为企业级 AI 模型代理网关，高度重视凭证保护、访问控制与数据隔离安全。

## 支持的版本

当前仅对 `main` 分支最新稳定代码提供安全修复支持。

## 报告安全漏洞

**请勿通过公开 Issue 披露疑似安全漏洞。**

如发现任何安全隐患（包括但不限于鉴权绕过、密钥泄露、SSRF、注入风险、RBAC 越权等），请通过以下方式私密联系维护者：

1. 使用本仓库 GitHub 页面上的 **Security → Report a vulnerability**（Private Vulnerability Reporting）功能提交报告；
2. 报告中请尽量包含：受影响的模块与接口、最小复现步骤、潜在影响范围及修复建议（如有）。

我们会在收到报告后的 **72 小时内** 确认并评估影响，修复验证后协调发布安全更新与致谢。

## 生产部署安全检查清单

在生产环境部署 OmniGate 前，请务必确认以下配置：

- 修改默认管理员密码 `OMNIGATE_ADMIN_PASSWORD`（切勿使用默认 `omnigate123`）。
- 设置高强度随机 `OMNIGATE_SECRET_KEY`（用于 JWT 签名与上游密钥/存储凭据的 Fernet 加密）。
- 保持 `OMNIGATE_ALLOW_PRIVATE_UPSTREAM_URLS=false`（除非明确需要访问内网模型节点），防止 SSRF。
- 仅在 `OMNIGATE_TRUSTED_PROXIES` 中配置可信反向代理 IP。
- 若开放 `/metrics`，请配置 `OMNIGATE_METRICS_TOKEN` 或依赖管理员权限校验。
- 开启 HTTPS 终止（通过 Nginx / Caddy / Ingress）并定期轮换 App Key 与上游供应商密钥。
