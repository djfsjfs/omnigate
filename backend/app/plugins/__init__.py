from __future__ import annotations

from app.core.plugin_engine import plugin_manager
from app.plugins.agent_loop_guard import AgentLoopGuardPlugin
from app.plugins.auth_quota import AuthQuotaPlugin
from app.plugins.billing_audit import BillingAuditPlugin
from app.plugins.context_guard import ContextGuardPlugin
from app.plugins.cost_anomaly_guard import CostAnomalyGuardPlugin
from app.plugins.end_user_quota import EndUserQuotaPlugin
from app.plugins.output_guard import OutputGuardPlugin
from app.plugins.pii_guard import PiiGuardPlugin
from app.plugins.prompt_inject import PromptInjectPlugin
from app.plugins.prompt_injection_guard import PromptInjectionGuardPlugin
from app.plugins.rate_limit import RateLimitPlugin
from app.plugins.response_cache import ResponseCachePlugin
from app.plugins.router_fallback import RouterFallbackPlugin
from app.plugins.semantic_cache import SemanticCachePlugin
from app.plugins.smart_router import SmartRouterPlugin

auth_quota_plugin = AuthQuotaPlugin()
end_user_quota_plugin = EndUserQuotaPlugin()
cost_anomaly_guard_plugin = CostAnomalyGuardPlugin()
agent_loop_guard_plugin = AgentLoopGuardPlugin()
smart_router_plugin = SmartRouterPlugin()
prompt_inject_plugin = PromptInjectPlugin()
rate_limit_plugin = RateLimitPlugin()
context_guard_plugin = ContextGuardPlugin()
prompt_injection_guard_plugin = PromptInjectionGuardPlugin()
pii_guard_plugin = PiiGuardPlugin()
response_cache_plugin = ResponseCachePlugin()
semantic_cache_plugin = SemanticCachePlugin()
router_fallback_plugin = RouterFallbackPlugin()
output_guard_plugin = OutputGuardPlugin()
billing_audit_plugin = BillingAuditPlugin()


def register_builtin_plugins() -> None:
    for plugin in [
        auth_quota_plugin,
        end_user_quota_plugin,
        cost_anomaly_guard_plugin,
        agent_loop_guard_plugin,
        smart_router_plugin,
        prompt_inject_plugin,
        rate_limit_plugin,
        context_guard_plugin,
        prompt_injection_guard_plugin,
        pii_guard_plugin,
        response_cache_plugin,
        semantic_cache_plugin,
        router_fallback_plugin,
        output_guard_plugin,
        billing_audit_plugin,
    ]:
        plugin_manager.register(plugin)
