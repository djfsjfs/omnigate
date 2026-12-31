from __future__ import annotations

import json

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.rbac import DEFAULT_SYSTEM_MENUS, DEFAULT_SYSTEM_ROLES
from app.core.security import is_hashed_app_key, make_stored_app_key
from app.db.models import (
    AppModelGrant,
    KeyPluginOverride,
    MenuItem,
    Provider,
    ProviderApiKey,
    ProviderModel,
    Role,
    VirtualKey,
)


async def seed_initial_data(db: AsyncSession) -> None:
    """首次启动写入默认供应商、主备 API Key（兜底优先级）以及独立的模型绑定配置"""
    prov_count = await db.scalar(select(func.count(Provider.id)))
    if not prov_count:
        deepseek_key = settings.deepseek_api_key.strip()
        dashscope_key = settings.dashscope_api_key.strip()
        zhipu_key = settings.zhipu_api_key.strip()

        p_mock = Provider(
            name="内置 Mock 演示供应商",
            adapter_type="mock",
            base_url="mock://omnigate-local",
            description="免外部 Key 本地演示：预置主/备两个 Key，用于体验提前绑定主 Key 与 429 自动兜底切备 Key",
            enabled=True,
            avg_ttft_ms=95,
        )
        p_aliyun = Provider(
            name="阿里云百炼 (DashScope)",
            adapter_type="aliyun_dashscope",
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            description="阿里云百炼 OpenAI 兼容接口（支持配置多个主备 Key，在「模型管理」页为每个模型绑定主 Key）",
            enabled=bool(dashscope_key),
            avg_ttft_ms=380,
        )
        p_deepseek = Provider(
            name="DeepSeek 官方",
            adapter_type="deepseek",
            base_url="https://api.deepseek.com/v1",
            description="DeepSeek 官方接口",
            enabled=bool(deepseek_key),
            avg_ttft_ms=360,
        )
        p_zhipu = Provider(
            name="智谱 BigModel",
            adapter_type="zhipu",
            base_url="https://open.bigmodel.cn/api/paas/v4",
            description="智谱开放平台（GLM-4 系列）",
            enabled=bool(zhipu_key),
            avg_ttft_ms=240,
        )
        db.add_all([p_mock, p_aliyun, p_deepseek, p_zhipu])
        await db.flush()

        # API Keys (priority: 1 = 首选, 2 = 第一顺位兜底备 Key)
        k_mock_primary = ProviderApiKey(
            provider_id=p_mock.id, label="演示主Key", api_key="mock-key-primary", priority=1, enabled=True
        )
        k_mock_backup = ProviderApiKey(
            provider_id=p_mock.id, label="演示兜底备Key", api_key="mock-key-backup", priority=2, enabled=True
        )
        k_aliyun_main = ProviderApiKey(
            provider_id=p_aliyun.id, label="生产主Key", api_key=dashscope_key, priority=1, enabled=True
        )
        k_aliyun_backup = ProviderApiKey(
            provider_id=p_aliyun.id, label="备用兜底Key", api_key="", priority=2, enabled=True
        )
        k_ds_main = ProviderApiKey(
            provider_id=p_deepseek.id, label="默认主Key", api_key=deepseek_key, priority=1, enabled=True
        )
        k_zhipu_main = ProviderApiKey(
            provider_id=p_zhipu.id, label="默认主Key", api_key=zhipu_key, priority=1, enabled=True
        )
        db.add_all([k_mock_primary, k_mock_backup, k_aliyun_main, k_aliyun_backup, k_ds_main, k_zhipu_main])
        await db.flush()

        # 独立模型管理表：每个模型明确提前绑定具体的主 API Key
        db.add_all(
            [
                ProviderModel(
                    provider_id=p_mock.id,
                    model_name="chat-smart",
                    upstream_model="mock-smart-v1",
                    bound_key_id=k_mock_primary.id,
                    fallback_to_backup_keys=True,
                    priority=1,
                    price_in_per_1m=2.0,
                    price_out_per_1m=8.0,
                    enabled=True,
                ),
                ProviderModel(
                    provider_id=p_mock.id,
                    model_name="chat-fast",
                    upstream_model="mock-fast-v1",
                    bound_key_id=k_mock_primary.id,
                    fallback_to_backup_keys=True,
                    priority=1,
                    price_in_per_1m=0.3,
                    price_out_per_1m=0.6,
                    enabled=True,
                ),
                ProviderModel(
                    provider_id=p_aliyun.id,
                    model_name="qwen-max",
                    upstream_model="qwen-max",
                    bound_key_id=k_aliyun_main.id,
                    fallback_to_backup_keys=True,
                    priority=1,
                    price_in_per_1m=10.0,
                    price_out_per_1m=30.0,
                    price_cache_hit_per_1m=0.5,
                    price_cache_write_per_1m=12.5,
                    discount_rate=1.0,
                    free_quota_tokens=1_000_000,
                    used_free_tokens=0,
                    stop_on_free_exhausted=False,
                    context_length=1_000_000,
                    max_input_tokens=991_000,
                    max_output_tokens=128_000,
                    input_modalities="text,image,video",
                    output_modalities="text",
                    capabilities_json='["reasoning","function_calling","structured_output","web_search","cache"]',
                    enabled=True,
                ),
                ProviderModel(
                    provider_id=p_aliyun.id,
                    model_name="qwen-turbo",
                    upstream_model="qwen-turbo",
                    bound_key_id=k_aliyun_main.id,
                    fallback_to_backup_keys=True,
                    priority=1,
                    price_in_per_1m=0.3,
                    price_out_per_1m=0.6,
                    enabled=True,
                ),
                ProviderModel(
                    provider_id=p_deepseek.id,
                    model_name="deepseek-chat",
                    upstream_model="deepseek-chat",
                    bound_key_id=k_ds_main.id,
                    fallback_to_backup_keys=True,
                    priority=1,
                    price_in_per_1m=2.0,
                    price_out_per_1m=8.0,
                    price_cache_hit_per_1m=0.5,
                    price_cache_write_per_1m=0.0,
                    discount_rate=1.0,
                    off_peak_enabled=True,
                    off_peak_mode="peak",
                    off_peak_rules_json='[{"days":[1,2,3,4,5],"start":"09:00","end":"12:00"},{"days":[1,2,3,4,5],"start":"14:00","end":"18:00"}]',
                    off_peak_start="09:00",
                    off_peak_end="18:00",
                    off_peak_discount=0.5,
                    context_length=128_000,
                    max_input_tokens=128_000,
                    max_output_tokens=8_192,
                    input_modalities="text",
                    output_modalities="text",
                    capabilities_json='["function_calling","structured_output","cache"]',
                    enabled=True,
                ),
                ProviderModel(
                    provider_id=p_deepseek.id,
                    model_name="deepseek-reasoner",
                    upstream_model="deepseek-reasoner",
                    bound_key_id=k_ds_main.id,
                    fallback_to_backup_keys=True,
                    priority=1,
                    price_in_per_1m=4.0,
                    price_out_per_1m=16.0,
                    price_cache_hit_per_1m=1.0,
                    price_cache_write_per_1m=0.0,
                    discount_rate=1.0,
                    off_peak_enabled=True,
                    off_peak_mode="off_peak",
                    off_peak_rules_json='[{"days":[1,2,3,4,5,6,7],"start":"00:30","end":"08:30"}]',
                    off_peak_start="00:30",
                    off_peak_end="08:30",
                    off_peak_discount=0.25,
                    context_length=128_000,
                    max_input_tokens=128_000,
                    max_output_tokens=64_000,
                    input_modalities="text",
                    output_modalities="text",
                    capabilities_json='["reasoning","function_calling","structured_output","cache"]',
                    enabled=True,
                ),
                ProviderModel(
                    provider_id=p_zhipu.id,
                    model_name="glm-4-flash",
                    upstream_model="glm-4-flash",
                    bound_key_id=k_zhipu_main.id,
                    fallback_to_backup_keys=True,
                    priority=1,
                    price_in_per_1m=0.1,
                    price_out_per_1m=0.1,
                    enabled=True,
                ),
            ]
        )

    key_count = await db.scalar(select(func.count(VirtualKey.id)))
    if not key_count:
        demo_val, demo_hash, demo_mask = make_stored_app_key("sk-omni-demo-88a1")
        cs_val, cs_hash, cs_mask = make_stored_app_key("sk-omni-cs-41f9")
        test_val, test_hash, test_mask = make_stored_app_key("sk-omni-test-00e2")
        app_demo = VirtualKey(
            key_value=demo_val,
            key_hash=demo_hash,
            key_masked=demo_mask,
            name="订单研发组-后端服务",
            allowed_models="*",
            model_access_mode="all",
            rpm_limit=60,
            tpm_limit=100000,
            budget_cny=50.0,
            used_cny=0.0,
            active=True,
        )
        app_cs = VirtualKey(
            key_value=cs_val,
            key_hash=cs_hash,
            key_masked=cs_mask,
            name="智能客服工单系统",
            allowed_models="chat-smart,chat-fast",
            model_access_mode="restricted",
            rpm_limit=120,
            tpm_limit=200000,
            budget_cny=30.0,
            used_cny=0.0,
            active=True,
        )
        app_test = VirtualKey(
            key_value=test_val,
            key_hash=test_hash,
            key_masked=test_mask,
            name="临时压测应用（已停用）",
            allowed_models="chat-fast",
            model_access_mode="restricted",
            rpm_limit=10,
            tpm_limit=10000,
            budget_cny=5.0,
            used_cny=0.0,
            active=False,
        )
        db.add_all([app_demo, app_cs, app_test])
        await db.flush()

        db.add_all(
            [
                AppModelGrant(
                    app_id=app_cs.id,
                    model_name="chat-smart",
                    enabled=True,
                    rpm_limit_override=30,
                    tpm_limit_override=None,
                ),
                AppModelGrant(
                    app_id=app_cs.id,
                    model_name="chat-fast",
                    enabled=True,
                    rpm_limit_override=None,
                    tpm_limit_override=None,
                ),
                AppModelGrant(
                    app_id=app_test.id,
                    model_name="chat-fast",
                    enabled=True,
                ),
            ]
        )
        db.add(
            KeyPluginOverride(
                key_value=cs_val,
                plugin_name="prompt_injection_guard",
                enabled=True,
            )
        )
    else:
        # Transparently migrate legacy plaintext VirtualKey rows to hashed at-rest storage
        legacy_vks = (await db.execute(select(VirtualKey))).scalars().all()
        for vk in legacy_vks:
            if not is_hashed_app_key(vk.key_value):
                old_plain = vk.key_value
                stored_val, k_hash, k_mask = make_stored_app_key(old_plain)
                vk.key_value = stored_val
                vk.key_hash = k_hash
                vk.key_masked = k_mask
                ovs = (
                    await db.execute(select(KeyPluginOverride).where(KeyPluginOverride.key_value == old_plain))
                ).scalars().all()
                for ov in ovs:
                    ov.key_value = stored_val
            elif not vk.key_hash:
                vk.key_hash = vk.key_value.split(":", 1)[1]
                if not vk.key_masked:
                    vk.key_masked = f"sk-omni-••••{vk.key_hash[-4:]}"

    # Idempotently seed built-in RBAC system roles (never overwrites user edits)
    existing_role_codes = set((await db.execute(select(Role.code))).scalars().all())
    for rdef in DEFAULT_SYSTEM_ROLES:
        if rdef["code"] not in existing_role_codes:
            db.add(
                Role(
                    code=rdef["code"],
                    name=rdef["name"],
                    description=rdef["description"],
                    is_system=bool(rdef["is_system"]),
                    data_scope=rdef["data_scope"],
                    permissions_json=json.dumps(rdef["permissions"], ensure_ascii=False),
                )
            )

    # Idempotently seed built-in Menu & Button resource tree (never overwrites user edits)
    existing_menus = {m.code: m for m in (await db.execute(select(MenuItem))).scalars().all()}
    for mdef in DEFAULT_SYSTEM_MENUS:
        if mdef["code"] in existing_menus:
            continue
        pcode = mdef.get("parent_code")
        parent_id = existing_menus[pcode].id if (pcode and pcode in existing_menus) else None
        item = MenuItem(
            parent_id=parent_id,
            code=mdef["code"],
            name=mdef["name"],
            node_type=mdef["node_type"],
            route_type=mdef.get("route_type", "builtin"),
            component_key=mdef.get("component_key", ""),
            external_url=mdef.get("external_url", ""),
            perm_code=mdef.get("perm_code", ""),
            icon=mdef.get("icon", ""),
            sort_order=int(mdef.get("sort_order", 100)),
            visible=True,
            enabled=True,
            is_system=True,
            description=mdef.get("description", ""),
        )
        db.add(item)
        await db.flush()
        existing_menus[item.code] = item

    await db.commit()
