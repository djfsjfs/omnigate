from __future__ import annotations

from app.core.plugin_engine import plugin_manager
from app.plugins.auth_quota import AuthQuotaPlugin
from app.plugins.billing_audit import BillingAuditPlugin
from app.plugins.pii_guard import PiiGuardPlugin
from app.plugins.prompt_injection_guard import PromptInjectionGuardPlugin
from app.plugins.rate_limit import RateLimitPlugin
from app.plugins.response_cache import ResponseCachePlugin
from app.plugins.router_fallback import RouterFallbackPlugin

auth_quota_plugin = AuthQuotaPlugin()
rate_limit_plugin = RateLimitPlugin()
prompt_injection_guard_plugin = PromptInjectionGuardPlugin()
pii_guard_plugin = PiiGuardPlugin()
response_cache_plugin = ResponseCachePlugin()
router_fallback_plugin = RouterFallbackPlugin()
billing_audit_plugin = BillingAuditPlugin()


def register_builtin_plugins() -> None:
    for plugin in [
        auth_quota_plugin,
        rate_limit_plugin,
        prompt_injection_guard_plugin,
        pii_guard_plugin,
        response_cache_plugin,
        router_fallback_plugin,
        billing_audit_plugin,
    ]:
        plugin_manager.register(plugin)
