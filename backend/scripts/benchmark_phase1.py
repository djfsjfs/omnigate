"""Phase 1 microkernel overhead, hot-path & E2E ASGI concurrency benchmark.

Usage:
    cd backend
    python scripts/benchmark_phase1.py          # micro-benchmarks only
    python scripts/benchmark_phase1.py --e2e    # micro + E2E ASGI concurrency & zero-leak audit
"""
from __future__ import annotations

import argparse
import asyncio
import statistics
import time

import httpx

from app.config import settings
from app.core.concurrency import concurrency_limiter
from app.core.fast_json import JSON_ENGINE, fast_dumps
from app.core.kernel import gateway_kernel
from app.core.plugin_engine import PluginContext
from app.core.tokenizer import TOKENIZER_ENGINE, estimate_tokens
from app.plugins.output_guard import OutputGuardPlugin
from app.plugins.pii_guard import PiiGuardPlugin


def _pct(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(len(sorted_vals) * p))
    return sorted_vals[idx]


def run_micro_benchmarks() -> None:
    sample_payload = {
        "id": "req_bench_001",
        "object": "chat.completion.chunk",
        "created": 1735780000,
        "model": "chat-smart",
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": "你好，这是 OmniGate 性能基准测试分片。"},
                "finish_reason": None,
            }
        ],
    }
    n_json = 5000
    t0 = time.perf_counter()
    for _ in range(n_json):
        fast_dumps(sample_payload)
    json_ms = (time.perf_counter() - t0) * 1000

    og = OutputGuardPlugin()
    cfg = {"redact_secrets": True, "action": "redact", "forbidden_words": [f"敏感词{i}" for i in range(50)]}
    text = "这是一段正常的大模型流式返回文本，包含业务说明与代码示例，不触发敏感词。" * 8
    ctx = PluginContext(api_key="bench", logical_model="chat-smart", messages=[])
    latencies: list[float] = []
    for _ in range(500):
        s = time.perf_counter()
        og._scrub_text(ctx, text, cfg)
        latencies.append((time.perf_counter() - s) * 1000)

    latencies.sort()
    tok_t0 = time.perf_counter()
    for _ in range(500):
        estimate_tokens(text)
    tok_ms = (time.perf_counter() - tok_t0) * 1000

    print("[OmniGate Phase 1 Micro-Benchmark]")
    print(f"  JSON engine      : {JSON_ENGINE} ({n_json} dumps in {json_ms:.2f} ms, {json_ms / n_json * 1000:.2f} us/op)")
    print(f"  Tokenizer engine : {TOKENIZER_ENGINE} (500 estimates in {tok_ms:.2f} ms)")
    print(
        f"  OutputGuard 50w  : P50={statistics.median(latencies):.3f}ms  "
        f"P95={_pct(latencies, 0.95):.3f}ms  P99={_pct(latencies, 0.99):.3f}ms"
    )
    print(f"  PiiGuard stage   : {PiiGuardPlugin.stage}")


async def run_e2e_benchmark(total_requests: int = 60, concurrency: int = 10) -> None:
    from app.main import app

    prev_auth = settings.omnigate_admin_auth_enabled
    settings.omnigate_admin_auth_enabled = False
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://bench") as client:
                kr = await client.post(
                    "/api/keys",
                    json={"name": "phase1-bench-app", "budget_cny": 1000.0, "max_concurrency": concurrency * 2},
                )
                assert kr.status_code == 200
                app_id = kr.json()["id"]
                app_key = kr.json()["plain_key"]
                headers = {"Authorization": f"Bearer {app_key}"}

                # Warmup (populates exact cache / DB pool)
                await client.post(
                    "/v1/chat/completions",
                    json={"model": "chat-fast", "messages": [{"role": "user", "content": "warmup"}], "stream": False},
                    headers=headers,
                )

                # 1. Concurrent non-stream cache-hit / mock gateway overhead benchmark
                sem = asyncio.Semaphore(concurrency)
                non_stream_ms: list[float] = []

                async def _one_req(i: int) -> None:
                    async with sem:
                        t0 = time.perf_counter()
                        r = await client.post(
                            "/v1/chat/completions",
                            json={
                                "model": "chat-fast",
                                "messages": [{"role": "user", "content": "warmup"}],
                                "stream": False,
                            },
                            headers=headers,
                        )
                        assert r.status_code == 200, r.text
                        non_stream_ms.append((time.perf_counter() - t0) * 1000)

                wall_t0 = time.perf_counter()
                await asyncio.gather(*(_one_req(i) for i in range(total_requests)))
                wall_sec = max(1e-6, time.perf_counter() - wall_t0)
                non_stream_ms.sort()

                # 2. Concurrent SSE streaming benchmark
                sse_ms: list[float] = []

                async def _one_sse(i: int) -> None:
                    async with sem:
                        t0 = time.perf_counter()
                        async with client.stream(
                            "POST",
                            "/v1/chat/completions",
                            json={
                                "model": "chat-fast",
                                "messages": [{"role": "user", "content": "warmup"}],
                                "stream": True,
                            },
                            headers=headers,
                        ) as resp:
                            assert resp.status_code == 200
                            async for _ in resp.aiter_lines():
                                pass
                        sse_ms.append((time.perf_counter() - t0) * 1000)

                await asyncio.gather(*(_one_sse(i) for i in range(max(10, total_requests // 3))))
                sse_ms.sort()

                await gateway_kernel.drain_detached_tasks(timeout_sec=3.0)
                active_slots = concurrency_limiter.get_active(app_id)
                pending_fin = gateway_kernel.status_snapshot()["pending_finalize_tasks"]

                print("\n[OmniGate Phase 1 E2E ASGI Benchmark]")
                print(
                    f"  Non-stream ({total_requests} reqs @ c={concurrency}): "
                    f"QPS={total_requests / wall_sec:.1f}  "
                    f"P50={statistics.median(non_stream_ms):.2f}ms  "
                    f"P95={_pct(non_stream_ms, 0.95):.2f}ms  "
                    f"P99={_pct(non_stream_ms, 0.99):.2f}ms"
                )
                print(
                    f"  SSE stream ({len(sse_ms)} reqs @ c={concurrency}): "
                    f"P50={statistics.median(sse_ms):.2f}ms  "
                    f"P95={_pct(sse_ms, 0.95):.2f}ms  "
                    f"P99={_pct(sse_ms, 0.99):.2f}ms"
                )
                print(f"  Zero-leak check  : active_slots={active_slots}  pending_finalize_tasks={pending_fin}")
                assert active_slots == 0, f"Concurrency slot leak detected: {active_slots}"
                assert pending_fin == 0, f"Pending finalize task leak: {pending_fin}"
                await client.delete(f"/api/keys/{app_id}")
    finally:
        settings.omnigate_admin_auth_enabled = prev_auth


def main() -> None:
    parser = argparse.ArgumentParser(description="OmniGate Phase 1 Performance & Invariant Benchmark")
    parser.add_argument("--e2e", action="store_true", help="Run E2E ASGI concurrency & zero-leak benchmark")
    parser.add_argument("--requests", type=int, default=60, help="Total E2E requests")
    parser.add_argument("--concurrency", type=int, default=10, help="Concurrent workers")
    args = parser.parse_args()

    run_micro_benchmarks()
    if args.e2e:
        asyncio.run(run_e2e_benchmark(total_requests=args.requests, concurrency=args.concurrency))


if __name__ == "__main__":
    main()
