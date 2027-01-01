from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
from typing import Any
from urllib.parse import quote, urlparse
import uuid


# ==================== GOOGLE GEMINI TRANSLATION ====================


def openai_to_gemini_payload(
    messages: list[dict[str, Any]],
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
    extra_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Translate OpenAI Chat Completions messages & params into Google Gemini GenerateContent payload."""
    extra = extra_params or {}
    system_parts: list[dict[str, Any]] = []
    contents: list[dict[str, Any]] = []

    for msg in messages:
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if role in {"system", "developer"}:
            if isinstance(content, str) and content.strip():
                system_parts.append({"text": content})
            elif isinstance(content, list):
                for p in content:
                    if isinstance(p, dict) and p.get("type") in {"text", "input_text"} and p.get("text"):
                        system_parts.append({"text": str(p["text"])})
            continue

        gem_role = "model" if role == "assistant" else "user"
        parts: list[dict[str, Any]] = []
        if role == "tool":
            fn_name = str(msg.get("name") or "tool")
            raw_resp = content if isinstance(content, str) else json.dumps(content or "", ensure_ascii=False)
            try:
                parsed_resp = json.loads(raw_resp)
                if not isinstance(parsed_resp, dict):
                    parsed_resp = {"result": parsed_resp}
            except Exception:
                parsed_resp = {"result": raw_resp}
            parts.append({"functionResponse": {"name": fn_name, "response": parsed_resp}})
        elif isinstance(content, str):
            if content:
                parts.append({"text": content})
        elif isinstance(content, list):
            for p in content:
                if not isinstance(p, dict):
                    continue
                ptype = p.get("type")
                if ptype in {"text", "input_text"} and p.get("text"):
                    parts.append({"text": str(p["text"])})
                elif ptype == "image_url":
                    img = p.get("image_url") or {}
                    url_val = str(img.get("url") if isinstance(img, dict) else img or "")
                    if url_val.startswith("data:") and ";base64," in url_val:
                        header, b64_data = url_val.split(";base64,", 1)
                        mime = header[5:] or "image/png"
                        parts.append({"inlineData": {"mimeType": mime, "data": b64_data}})
                    elif url_val:
                        parts.append({"fileData": {"mimeType": "image/jpeg", "fileUri": url_val}})

        if role == "assistant" and isinstance(msg.get("tool_calls"), list):
            for tc in msg["tool_calls"]:
                fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                fname = str(fn.get("name") or "")
                if not fname:
                    continue
                raw_args = fn.get("arguments")
                try:
                    args_obj = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                except Exception:
                    args_obj = {"raw": str(raw_args or "")}
                parts.append({"functionCall": {"name": fname, "args": args_obj if isinstance(args_obj, dict) else {}}})

        if parts:
            contents.append({"role": gem_role, "parts": parts})

    payload: dict[str, Any] = {"contents": contents or [{"role": "user", "parts": [{"text": ""}]}]}
    if system_parts:
        payload["systemInstruction"] = {"parts": system_parts}

    gen_cfg: dict[str, Any] = {}
    if temperature is not None:
        gen_cfg["temperature"] = temperature
    if max_tokens is not None:
        gen_cfg["maxOutputTokens"] = max_tokens
    if extra.get("top_p") is not None:
        gen_cfg["topP"] = extra["top_p"]
    if extra.get("stop"):
        stop_v = extra["stop"]
        gen_cfg["stopSequences"] = stop_v if isinstance(stop_v, list) else [str(stop_v)]
    resp_fmt = extra.get("response_format")
    if isinstance(resp_fmt, dict) and resp_fmt.get("type") in {"json_object", "json_schema"}:
        gen_cfg["responseMimeType"] = "application/json"
    if gen_cfg:
        payload["generationConfig"] = gen_cfg

    tools = extra.get("tools")
    if isinstance(tools, list) and tools:
        decls = []
        for t in tools:
            fn = (t.get("function") or {}) if isinstance(t, dict) else {}
            if fn.get("name"):
                decl: dict[str, Any] = {
                    "name": str(fn["name"]),
                    "description": str(fn.get("description") or ""),
                }
                if isinstance(fn.get("parameters"), dict):
                    decl["parameters"] = fn["parameters"]
                decls.append(decl)
        if decls:
            payload["tools"] = [{"functionDeclarations": decls}]

    return payload


def parse_gemini_response_chunk(data: dict[str, Any]) -> tuple[str, str, list[dict[str, Any]], str | None, dict[str, int]]:
    """Parse a Gemini GenerateContent JSON response or SSE chunk into (text, reasoning, tool_calls, finish_reason, usage)."""
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    finish_reason: str | None = None

    candidates = data.get("candidates") or []
    if isinstance(candidates, list) and candidates:
        cand0 = candidates[0] if isinstance(candidates[0], dict) else {}
        content = cand0.get("content") or {}
        parts = content.get("parts") or []
        for p in parts:
            if not isinstance(p, dict):
                continue
            if "text" in p and p.get("text"):
                if p.get("thought") is True:
                    reasoning_parts.append(str(p["text"]))
                else:
                    text_parts.append(str(p["text"]))
            elif isinstance(p.get("functionCall"), dict):
                fc = p["functionCall"]
                tool_calls.append(
                    {
                        "id": f"call_{uuid.uuid4().hex[:10]}",
                        "type": "function",
                        "function": {
                            "name": str(fc.get("name") or "tool"),
                            "arguments": json.dumps(fc.get("args") or {}, ensure_ascii=False),
                        },
                    }
                )
        raw_fin = str(cand0.get("finishReason") or "").upper()
        if raw_fin:
            finish_reason = {
                "STOP": "tool_calls" if tool_calls else "stop",
                "MAX_TOKENS": "length",
                "SAFETY": "content_filter",
                "RECITATION": "content_filter",
            }.get(raw_fin, "stop")

    um = data.get("usageMetadata") or {}
    usage = {
        "prompt_tokens": int(um.get("promptTokenCount") or 0),
        "completion_tokens": int(um.get("candidatesTokenCount") or 0),
        "cached_tokens": int(um.get("cachedContentTokenCount") or 0),
    }
    return "".join(text_parts), "".join(reasoning_parts), tool_calls, finish_reason, usage


def gemini_to_openai_request(body: dict[str, Any]) -> tuple[list[dict[str, Any]], float | None, int | None, dict[str, Any]]:
    """Translate incoming Google Gemini native GenerateContent request into OmniGate OpenAI-style context fields."""
    messages: list[dict[str, Any]] = []
    sys_inst = body.get("systemInstruction") or body.get("system_instruction")
    if isinstance(sys_inst, dict):
        sys_txt = "\n".join(str(p.get("text", "")) for p in (sys_inst.get("parts") or []) if isinstance(p, dict) and p.get("text"))
        if sys_txt.strip():
            messages.append({"role": "system", "content": sys_txt.strip()})

    pending_call_ids: dict[str, list[str]] = {}
    for item in body.get("contents") or []:
        if not isinstance(item, dict):
            continue
        raw_role = str(item.get("role") or "user").lower()
        role = "assistant" if raw_role == "model" else "user"
        parts = item.get("parts") or []
        text_chunks: list[str] = []
        media_blocks: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        tool_resps: list[dict[str, Any]] = []

        for p in parts:
            if not isinstance(p, dict):
                continue
            if p.get("text") is not None:
                text_chunks.append(str(p["text"]))
                media_blocks.append({"type": "text", "text": str(p["text"])})
            elif isinstance(p.get("inlineData"), dict):
                inl = p["inlineData"]
                mime = str(inl.get("mimeType") or "image/png")
                b64 = str(inl.get("data") or "")
                media_blocks.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
            elif isinstance(p.get("functionCall"), dict):
                fc = p["functionCall"]
                fn_name = str(fc.get("name") or "tool")
                call_id = f"call_{uuid.uuid4().hex[:10]}"
                pending_call_ids.setdefault(fn_name, []).append(call_id)
                tool_calls.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": fn_name,
                            "arguments": json.dumps(fc.get("args") or {}, ensure_ascii=False),
                        },
                    }
                )
            elif isinstance(p.get("functionResponse"), dict):
                fr = p["functionResponse"]
                fn_name = str(fr.get("name") or "tool")
                q = pending_call_ids.get(fn_name)
                matched_id = q.pop(0) if q else f"call_{fn_name}"
                tool_resps.append(
                    {
                        "role": "tool",
                        "tool_call_id": matched_id,
                        "name": fn_name,
                        "content": json.dumps(fr.get("response") or {}, ensure_ascii=False),
                    }
                )

        if tool_resps:
            messages.extend(tool_resps)
        has_media = any(b.get("type") != "text" for b in media_blocks)
        if text_chunks or has_media or tool_calls or not tool_resps:
            msg_obj: dict[str, Any] = {
                "role": role,
                "content": media_blocks if has_media else "\n".join(text_chunks),
            }
            if tool_calls:
                msg_obj["tool_calls"] = tool_calls
            messages.append(msg_obj)

    gen_cfg = body.get("generationConfig") or body.get("generation_config") or {}
    temperature = float(gen_cfg["temperature"]) if gen_cfg.get("temperature") is not None else None
    max_tokens = int(gen_cfg["maxOutputTokens"]) if gen_cfg.get("maxOutputTokens") is not None else None
    extra: dict[str, Any] = {}
    if gen_cfg.get("topP") is not None:
        extra["top_p"] = float(gen_cfg["topP"])
    if gen_cfg.get("stopSequences"):
        extra["stop"] = list(gen_cfg["stopSequences"])
    if gen_cfg.get("responseMimeType") == "application/json":
        extra["response_format"] = {"type": "json_object"}

    oai_tools: list[dict[str, Any]] = []
    for t in body.get("tools") or []:
        if not isinstance(t, dict):
            continue
        for decl in t.get("functionDeclarations") or t.get("function_declarations") or []:
            if isinstance(decl, dict) and decl.get("name"):
                oai_tools.append(
                    {
                        "type": "function",
                        "function": {
                            "name": str(decl["name"]),
                            "description": str(decl.get("description") or ""),
                            "parameters": decl.get("parameters") or {"type": "object", "properties": {}},
                        },
                    }
                )
    if oai_tools:
        extra["tools"] = oai_tools

    return messages or [{"role": "user", "content": ""}], temperature, max_tokens, extra


def openai_result_to_gemini_response(
    *,
    model: str,
    text: str,
    reasoning: str = "",
    tool_calls: list[dict[str, Any]] | None = None,
    finish_reason: str | None = "stop",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
) -> dict[str, Any]:
    parts: list[dict[str, Any]] = []
    if reasoning:
        parts.append({"text": reasoning, "thought": True})
    if text:
        parts.append({"text": text})
    for tc in tool_calls or []:
        fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
        if fn.get("name"):
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {"raw": str(fn.get("arguments") or "")}
            parts.append({"functionCall": {"name": str(fn["name"]), "args": args if isinstance(args, dict) else {}}})
    if not parts:
        parts.append({"text": ""})
    cand_obj: dict[str, Any] = {
        "index": 0,
        "content": {"role": "model", "parts": parts},
    }
    if finish_reason is not None:
        cand_obj["finishReason"] = {
            "stop": "STOP",
            "tool_calls": "STOP",
            "length": "MAX_TOKENS",
            "content_filter": "SAFETY",
        }.get(finish_reason, "STOP")
    return {
        "candidates": [cand_obj],
        "usageMetadata": {
            "promptTokenCount": prompt_tokens,
            "candidatesTokenCount": completion_tokens,
            "totalTokenCount": prompt_tokens + completion_tokens,
        },
        "modelVersion": model,
    }


# ==================== AWS BEDROCK CONVERSE API + SIGV4 ====================


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sign_aws_bedrock_headers(
    *,
    method: str,
    url: str,
    payload_bytes: bytes,
    access_key: str,
    secret_key: str,
    region: str = "us-east-1",
    now: datetime | None = None,
) -> dict[str, str]:
    """Pure-Python AWS SigV4 signer for Amazon Bedrock Runtime (`service='bedrock'`)."""
    ts = now or datetime.now(timezone.utc)
    amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = ts.strftime("%Y%m%d")
    parsed = urlparse(url)
    host = parsed.netloc
    canonical_uri = "/".join(quote(seg, safe="-_.~") for seg in (parsed.path or "/").split("/"))
    payload_hash = hashlib.sha256(payload_bytes).hexdigest()

    headers_lower = {
        "content-type": "application/json",
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    sorted_keys = sorted(headers_lower.keys())
    canonical_headers = "".join(f"{k}:{headers_lower[k]}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)
    canonical_request = "\n".join(
        [method.upper(), canonical_uri, parsed.query or "", canonical_headers, signed_headers, payload_hash]
    )
    credential_scope = f"{date_stamp}/{region}/bedrock/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )
    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, "bedrock")
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    return {
        "Content-Type": "application/json",
        "Host": host,
        "X-Amz-Date": amz_date,
        "X-Amz-Content-Sha256": payload_hash,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }


def parse_bedrock_credentials(raw_secret: str, base_url: str) -> tuple[str, str, str]:
    """Parse Bedrock key string (`AK:SK` or `AK:SK:region`) and infer region from endpoint URL."""
    parts = [p.strip() for p in (raw_secret or "").split(":")]
    ak = parts[0] if len(parts) >= 2 else ""
    sk = parts[1] if len(parts) >= 2 else ""
    region = parts[2] if len(parts) >= 3 and parts[2] else ""
    if not region:
        host = (urlparse(base_url or "").hostname or "").lower()
        # bedrock-runtime.us-west-2.amazonaws.com -> us-west-2
        segs = host.split(".")
        if len(segs) >= 4 and segs[0].startswith("bedrock"):
            region = segs[1]
    return ak, sk, region or "us-east-1"


def openai_to_bedrock_converse_payload(
    messages: list[dict[str, Any]],
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
    extra_params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    extra = extra_params or {}
    system_blocks: list[dict[str, Any]] = []
    converse_msgs: list[dict[str, Any]] = []

    for msg in messages:
        role = str(msg.get("role") or "user")
        content = msg.get("content")
        if role in {"system", "developer"}:
            if isinstance(content, str):
                if content.strip():
                    system_blocks.append({"text": content})
            elif isinstance(content, list):
                joined = "\n".join(
                    str(p.get("text") or "")
                    for p in content
                    if isinstance(p, dict) and p.get("type") in {"text", "input_text"} and p.get("text")
                ).strip()
                if joined:
                    system_blocks.append({"text": joined})
            continue
        b_role = "assistant" if role == "assistant" else "user"
        blocks: list[dict[str, Any]] = []
        if role == "tool":
            blocks.append(
                {
                    "toolResult": {
                        "toolUseId": str(msg.get("tool_call_id") or "tool_0"),
                        "content": [{"text": str(content or "")}],
                    }
                }
            )
        elif isinstance(content, str):
            if content:
                blocks.append({"text": content})
        elif isinstance(content, list):
            for p in content:
                if isinstance(p, dict) and p.get("type") in {"text", "input_text"} and p.get("text"):
                    blocks.append({"text": str(p["text"])})
        if role == "assistant" and isinstance(msg.get("tool_calls"), list):
            for tc in msg["tool_calls"]:
                fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
                if fn.get("name"):
                    try:
                        inp = json.loads(fn.get("arguments") or "{}")
                    except Exception:
                        inp = {}
                    blocks.append(
                        {
                            "toolUse": {
                                "toolUseId": str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}"),
                                "name": str(fn["name"]),
                                "input": inp if isinstance(inp, dict) else {},
                            }
                        }
                    )
        if blocks:
            # Bedrock Converse strictly requires alternating user/assistant turns; merge consecutive same-role turns (e.g. parallel tool results)
            if converse_msgs and converse_msgs[-1]["role"] == b_role:
                converse_msgs[-1]["content"].extend(blocks)
            else:
                converse_msgs.append({"role": b_role, "content": blocks})

    payload: dict[str, Any] = {"messages": converse_msgs or [{"role": "user", "content": [{"text": ""}]}]}
    if system_blocks:
        payload["system"] = system_blocks
    inf_cfg: dict[str, Any] = {}
    if temperature is not None:
        inf_cfg["temperature"] = temperature
    if max_tokens is not None:
        inf_cfg["maxTokens"] = max_tokens
    if extra.get("top_p") is not None:
        inf_cfg["topP"] = extra["top_p"]
    if inf_cfg:
        payload["inferenceConfig"] = inf_cfg

    tools = extra.get("tools")
    if isinstance(tools, list) and tools:
        specs = []
        for t in tools:
            fn = (t.get("function") or {}) if isinstance(t, dict) else {}
            if fn.get("name"):
                specs.append(
                    {
                        "toolSpec": {
                            "name": str(fn["name"]),
                            "description": str(fn.get("description") or ""),
                            "inputSchema": {"json": fn.get("parameters") or {"type": "object", "properties": {}}},
                        }
                    }
                )
        if specs:
            payload["toolConfig"] = {"tools": specs}
    return payload


def parse_bedrock_converse_response(data: dict[str, Any]) -> tuple[str, list[dict[str, Any]], str, int, int]:
    msg = ((data.get("output") or {}).get("message") or {})
    text_parts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for blk in msg.get("content") or []:
        if not isinstance(blk, dict):
            continue
        if blk.get("text"):
            text_parts.append(str(blk["text"]))
        elif isinstance(blk.get("toolUse"), dict):
            tu = blk["toolUse"]
            tool_calls.append(
                {
                    "id": str(tu.get("toolUseId") or f"call_{uuid.uuid4().hex[:10]}"),
                    "type": "function",
                    "function": {
                        "name": str(tu.get("name") or "tool"),
                        "arguments": json.dumps(tu.get("input") or {}, ensure_ascii=False),
                    },
                }
            )
    stop_reason = str(data.get("stopReason") or "end_turn")
    fin = {
        "end_turn": "stop",
        "tool_use": "tool_calls",
        "max_tokens": "length",
        "content_filtered": "content_filter",
    }.get(stop_reason, "stop")
    usage = data.get("usage") or {}
    return (
        "".join(text_parts),
        tool_calls,
        fin,
        int(usage.get("inputTokens") or 0),
        int(usage.get("outputTokens") or 0),
    )
