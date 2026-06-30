import logging
import os
import secrets
import json
import codecs
import time
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from bucket_manager import BucketManager
from identity import identity_names
from utils import load_config, setup_logging

logger = logging.getLogger("ombre_brain.gateway")
RETRYABLE_UPSTREAM_STATUS_CODES = {401, 403, 429, 500, 502, 503, 504}


class GatewayService:
    """
    OpenAI-compatible gateway that forwards chat completions upstream.
    """

    def __init__(
        self,
        config: dict,
        bucket_mgr: BucketManager | None = None,
        http_client: httpx.AsyncClient | None = None,
    ):
        self.config = config
        self.identity = identity_names(config)
        self.gateway_cfg = config.get("gateway", {})
        self.bucket_mgr = bucket_mgr or BucketManager(config)
        self.gateway_token = os.environ.get("OMBRE_GATEWAY_TOKEN", "")
        self.upstream_api_key = os.environ.get("OMBRE_GATEWAY_UPSTREAM_API_KEY", "")
        self.upstream_base_url = self.gateway_cfg.get("upstream_base_url", "").rstrip("/")
        self.upstream_default_model = self.gateway_cfg.get("upstream_default_model", "")
        self.default_session_id = str(self.gateway_cfg.get("default_session_id") or "xiaoyu-main").strip()
        self.upstream_models = self._normalize_model_list(
            self.gateway_cfg.get("upstream_models", []),
            self.upstream_default_model,
        )
        self.upstreams = self._load_upstreams()
        self.upstream_models = self._aggregate_upstream_models()
        if not self.upstream_default_model:
            for upstream in self.upstreams:
                default_model = upstream.get("default_model") or ""
                if default_model:
                    self.upstream_default_model = default_model
                    break

        self.upstream_key_cooldown_seconds = max(
            0.0, float(self.gateway_cfg.get("upstream_key_cooldown_seconds", 300))
        )
        self.upstream_key_cooldowns: dict[tuple[str, str], float] = {}
        self.pending_tool_reasoning: dict[str, dict[tuple[str, ...], dict[str, Any]]] = {}

        self.http_client = http_client or httpx.AsyncClient(timeout=60.0)

    async def close(self) -> None:
        if self.http_client and not getattr(self.http_client, "is_closed", False):
            await self.http_client.aclose()

    async def health_payload(self) -> dict:
        stats = await self.bucket_mgr.get_stats()
        return {
            "status": "ok",
            "gateway": {
                "token_configured": bool(self.gateway_token),
                "upstream_ready": bool(self.upstreams) and all(
                    bool(upstream.get("base_url") and upstream.get("api_keys"))
                    for upstream in self.upstreams
                ),
                "upstream_base_url": self.upstream_base_url
                or (self.upstreams[0]["base_url"] if len(self.upstreams) == 1 else ""),
                "upstream_default_model": self.upstream_default_model,
                "upstream_models": self.upstream_models,
                "upstreams": [
                    {
                        "name": upstream["name"],
                        "base_url": upstream["base_url"],
                        "default_model": upstream["default_model"],
                        "models": upstream["models"],
                        "prompt_cache": upstream.get("prompt_cache", ""),
                        "prompt_cache_retention": upstream.get("prompt_cache_retention", ""),
                        "key_count": len(upstream.get("api_keys", [])),
                        "ready": bool(upstream.get("base_url") and upstream.get("api_keys")),
                    }
                    for upstream in self.upstreams
                ],
            },
            "buckets": stats,
        }

    async def handle_health(self, request: Request) -> JSONResponse:
        try:
            return JSONResponse(await self.health_payload())
        except Exception as exc:
            logger.exception("Gateway health check failed: %s", exc)
            return JSONResponse({"status": "error", "detail": str(exc)}, status_code=500)

    async def handle_chat(self, request: Request) -> Response:
        auth_result = self._authorize(request.headers.get("Authorization", ""))
        if auth_result is not None:
            return auth_result

        session_id = (request.headers.get("X-Ombre-Session-Id") or "").strip()
        if not session_id:
            return JSONResponse(
                {"error": {"message": "X-Ombre-Session-Id is required", "type": "invalid_request_error"}},
                status_code=400,
            )

        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(
                {"error": {"message": "Request body must be valid JSON", "type": "invalid_request_error"}},
                status_code=400,
            )

        if not isinstance(payload, dict):
            return JSONResponse(
                {"error": {"message": "Request body must be a JSON object", "type": "invalid_request_error"}},
                status_code=400,
            )

        logger.info(
            "Gateway incoming chat | session=%s model=%s stream=%s messages=%s",
            session_id,
            payload.get("model") or self.upstream_default_model,
            payload.get("stream") is True,
            self._summarize_messages_for_debug(payload.get("messages")),
        )

        try:
            forward_payload = await self.prepare_payload(payload, session_id)
        except ValueError as exc:
            return JSONResponse(
                {"error": {"message": str(exc), "type": "invalid_request_error"}},
                status_code=400,
            )
        except RuntimeError as exc:
            return JSONResponse(
                {"error": {"message": str(exc), "type": "server_error"}},
                status_code=503,
            )

        if forward_payload.get("stream") is True:
            try:
                return await self._stream_upstream(
                    forward_payload,
                    session_id,
                )
            except RuntimeError as exc:
                return JSONResponse(
                    {"error": {"message": str(exc), "type": "server_error"}},
                    status_code=503,
                )

        upstream_response = await self._forward_upstream(forward_payload)
        if 200 <= upstream_response.status_code < 300:
            self._log_cache_usage_from_response(
                session_id,
                forward_payload["model"],
                upstream_response,
                route="/v1/chat/completions",
            )
            self._capture_reasoning_from_response(session_id, upstream_response)

        return self._proxy_response(upstream_response)

    async def handle_anthropic_messages(self, request: Request) -> Response:
        auth_result = self._authorize_anthropic_request(request)
        if auth_result is not None:
            return auth_result

        session_id = (request.headers.get("X-Ombre-Session-Id") or self.default_session_id).strip()

        try:
            payload = await request.json()
        except Exception:
            return self._anthropic_error("Request body must be valid JSON", status_code=400)

        if not isinstance(payload, dict):
            return self._anthropic_error("Request body must be a JSON object", status_code=400)

        try:
            openai_payload = self._anthropic_request_to_openai(payload)
        except ValueError as exc:
            return self._anthropic_error(str(exc), status_code=400)

        logger.info(
            "Gateway incoming Anthropic messages | session=%s model=%s messages=%s",
            session_id,
            openai_payload.get("model") or self.upstream_default_model,
            self._summarize_messages_for_debug(openai_payload.get("messages")),
        )

        try:
            forward_payload = await self.prepare_payload(openai_payload, session_id)
        except ValueError as exc:
            return self._anthropic_error(str(exc), status_code=400)
        except RuntimeError as exc:
            return self._anthropic_error(str(exc), status_code=503, error_type="server_error")

        if forward_payload.get("stream") is True:
            return await self._stream_upstream_as_anthropic(
                forward_payload,
                session_id,
            )

        upstream_response = await self._forward_upstream(forward_payload)
        if 200 <= upstream_response.status_code < 300:
            self._log_cache_usage_from_response(
                session_id,
                forward_payload["model"],
                upstream_response,
                route="/v1/messages",
            )
            self._capture_reasoning_from_response(session_id, upstream_response)
            return self._openai_response_to_anthropic(upstream_response, forward_payload["model"])

        return self._proxy_anthropic_error_response(upstream_response)

    async def handle_models(self, request: Request) -> Response:
        auth_result = self._authorize(request.headers.get("Authorization", ""))
        if auth_result is not None:
            return auth_result

        return JSONResponse(
            {
                "object": "list",
                "data": [
                    {
                        "id": model,
                        "object": "model",
                        "created": 0,
                        "owned_by": "ombre-gateway",
                    }
                    for model in self.upstream_models
                ],
            }
        )

    async def prepare_payload(
        self,
        payload: dict,
        session_id: str,
    ) -> dict:
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            raise ValueError("messages must be a non-empty list")

        model = payload.get("model") or self.upstream_default_model
        if not model:
            raise ValueError("model is required when gateway.upstream_default_model is empty")
        self._get_upstream_for_model(model)

        forward_payload = deepcopy(payload)
        forward_payload["model"] = model
        self._restore_cached_reasoning_content(session_id, forward_payload.get("messages"))
        self._apply_prompt_cache_hints(forward_payload, session_id)
        forward_payload["stream"] = payload.get("stream") is True
        return forward_payload

    def _apply_prompt_cache_hints(self, payload: dict[str, Any], session_id: str) -> None:
        model = str(payload.get("model") or "").strip()
        route = self._resolve_upstream_for_model(model)
        upstream = route["upstream"]
        strategy = str(upstream.get("prompt_cache") or "").strip().lower()
        if strategy != "openai":
            return

        payload.setdefault("prompt_cache_key", session_id)
        retention = str(upstream.get("prompt_cache_retention") or "").strip()
        if retention:
            payload.setdefault("prompt_cache_retention", retention)

    def _authorize(self, auth_header: str) -> JSONResponse | None:
        if not self.gateway_token:
            return JSONResponse(
                {"error": {"message": "Gateway token is not configured", "type": "server_error"}},
                status_code=503,
            )

        scheme, _, token = auth_header.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return JSONResponse(
                {"error": {"message": "Authorization: Bearer token is required", "type": "authentication_error"}},
                status_code=401,
            )

        if not secrets.compare_digest(token, self.gateway_token):
            return JSONResponse(
                {"error": {"message": "Invalid gateway token", "type": "authentication_error"}},
                status_code=401,
            )
        return None

    def _authorize_anthropic_request(self, request: Request) -> JSONResponse | None:
        if not self.gateway_token:
            return self._anthropic_error(
                "Gateway token is not configured",
                status_code=503,
                error_type="server_error",
            )

        auth_header = request.headers.get("Authorization", "")
        scheme, _, bearer_token = auth_header.partition(" ")
        api_key = (request.headers.get("x-api-key") or "").strip()
        token = bearer_token.strip() if scheme.lower() == "bearer" else api_key
        if not token:
            return self._anthropic_error(
                "Authorization: Bearer token or x-api-key is required",
                status_code=401,
                error_type="authentication_error",
            )

        if not secrets.compare_digest(token, self.gateway_token):
            return self._anthropic_error(
                "Invalid gateway token",
                status_code=401,
                error_type="authentication_error",
            )

        return None

    async def _forward_upstream(self, payload: dict) -> httpx.Response:
        model = str(payload.get("model") or "").strip()
        route = self._resolve_upstream_for_model(model)
        upstream = route["upstream"]
        upstream_payload = self._payload_for_upstream_model(payload, route["upstream_model"])
        url = f"{upstream['base_url']}/chat/completions"
        key_entries = self._available_upstream_api_keys(upstream)
        last_error: Exception | None = None
        last_response: httpx.Response | None = None

        for attempt, key_entry in enumerate(key_entries, start=1):
            started_at = time.perf_counter()
            try:
                response = await self.http_client.post(
                    url,
                    headers={
                        "Authorization": f"Bearer {key_entry['value']}",
                        "Content-Type": "application/json",
                    },
                    json=upstream_payload,
                )
            except httpx.RequestError as exc:
                latency_ms = int((time.perf_counter() - started_at) * 1000)
                last_error = exc
                self._cool_down_upstream_key(upstream, key_entry)
                logger.warning(
                    "Gateway upstream request failed | upstream=%s key=%s model=%s upstream_model=%s "
                    "attempt=%s/%s latency_ms=%s error=%s",
                    upstream["name"],
                    key_entry["label"],
                    model,
                    route["upstream_model"],
                    attempt,
                    len(key_entries),
                    latency_ms,
                    exc,
                )
                continue

            latency_ms = int((time.perf_counter() - started_at) * 1000)
            last_response = response
            logger.info(
                "Gateway upstream response | upstream=%s key=%s model=%s upstream_model=%s "
                "status=%s attempt=%s/%s latency_ms=%s",
                upstream["name"],
                key_entry["label"],
                model,
                route["upstream_model"],
                response.status_code,
                attempt,
                len(key_entries),
                latency_ms,
            )
            if 200 <= response.status_code < 300:
                self._clear_upstream_key_cooldown(upstream, key_entry)
                return response
            if not self._should_retry_upstream_status(response.status_code):
                return response
            self._cool_down_upstream_key(upstream, key_entry)
            if attempt < len(key_entries):
                continue
            return response

        if last_response is not None:
            return last_response
        return self._upstream_request_error_response(upstream, model, last_error)

    async def _open_upstream_stream(
        self,
        route: dict[str, Any],
        payload: dict,
    ) -> httpx.Response:
        upstream = route["upstream"]
        model = route["public_model"]
        upstream_payload = self._payload_for_upstream_model(payload, route["upstream_model"])
        url = f"{upstream['base_url']}/chat/completions"
        key_entries = self._available_upstream_api_keys(upstream)
        last_error: Exception | None = None
        last_response: httpx.Response | None = None

        for attempt, key_entry in enumerate(key_entries, start=1):
            request = self.http_client.build_request(
                "POST",
                url,
                headers={
                    "Authorization": f"Bearer {key_entry['value']}",
                    "Content-Type": "application/json",
                },
                json=upstream_payload,
            )
            started_at = time.perf_counter()
            try:
                upstream_response = await self.http_client.send(request, stream=True)
            except httpx.RequestError as exc:
                latency_ms = int((time.perf_counter() - started_at) * 1000)
                last_error = exc
                self._cool_down_upstream_key(upstream, key_entry)
                logger.warning(
                    "Gateway upstream stream failed | upstream=%s key=%s model=%s upstream_model=%s "
                    "attempt=%s/%s latency_ms=%s error=%s",
                    upstream["name"],
                    key_entry["label"],
                    model,
                    route["upstream_model"],
                    attempt,
                    len(key_entries),
                    latency_ms,
                    exc,
                )
                continue

            latency_ms = int((time.perf_counter() - started_at) * 1000)
            logger.info(
                "Gateway upstream response | upstream=%s key=%s model=%s upstream_model=%s "
                "status=%s attempt=%s/%s latency_ms=%s",
                upstream["name"],
                key_entry["label"],
                model,
                route["upstream_model"],
                upstream_response.status_code,
                attempt,
                len(key_entries),
                latency_ms,
            )
            if 200 <= upstream_response.status_code < 300:
                self._clear_upstream_key_cooldown(upstream, key_entry)
                return upstream_response

            body = await upstream_response.aread()
            await upstream_response.aclose()
            last_response = httpx.Response(
                status_code=upstream_response.status_code,
                content=body,
                headers=upstream_response.headers,
            )
            if not self._should_retry_upstream_status(upstream_response.status_code):
                return last_response
            self._cool_down_upstream_key(upstream, key_entry)
            if attempt < len(key_entries):
                continue
            return last_response

        if last_response is not None:
            return last_response
        return self._upstream_request_error_response(upstream, model, last_error)

    async def _stream_upstream(
        self,
        payload: dict,
        session_id: str,
    ) -> Response:
        model = str(payload.get("model") or "").strip()
        route = self._resolve_upstream_for_model(model)
        upstream_response = await self._open_upstream_stream(route, payload)
        content_type = upstream_response.headers.get("content-type", "text/event-stream")

        if not 200 <= upstream_response.status_code < 300:
            body = await upstream_response.aread()
            await upstream_response.aclose()
            return Response(
                content=body,
                status_code=upstream_response.status_code,
                media_type=content_type,
            )

        async def stream_body():
            finalized = False
            stream_state = self._new_stream_capture_state()

            async def finalize_once() -> None:
                nonlocal finalized
                if finalized:
                    return
                finalized = True
                await self._finalize_stream_turn(
                    session_id=session_id,
                    model=model,
                    route="/v1/chat/completions",
                    stream_state=stream_state,
                )

            try:
                async for chunk in upstream_response.aiter_bytes():
                    if chunk:
                        self._consume_stream_capture_chunk(stream_state, chunk)
                        if stream_state.get("seen_done"):
                            await finalize_once()
                        yield chunk
                self._consume_stream_capture_chunk(stream_state, b"", final=True)
                await finalize_once()
            finally:
                await upstream_response.aclose()

        return StreamingResponse(
            stream_body(),
            status_code=upstream_response.status_code,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    async def _finalize_stream_turn(
        self,
        session_id: str,
        model: str,
        route: str,
        stream_state: dict[str, Any],
    ) -> None:
        self._log_cache_usage_from_stream_state(
            session_id,
            model,
            stream_state,
            route=route,
        )
        self._capture_reasoning_from_stream_state(session_id, stream_state)

    def _log_cache_usage_from_response(
        self,
        session_id: str,
        model: str,
        upstream_response: httpx.Response,
        route: str,
    ) -> None:
        try:
            body = upstream_response.json()
        except ValueError:
            return
        usage = body.get("usage") if isinstance(body, dict) else None
        if isinstance(usage, dict):
            self._log_cache_usage(session_id, model, route, usage)

    def _log_cache_usage_from_stream_state(
        self,
        session_id: str,
        model: str,
        stream_state: dict[str, Any],
        route: str,
    ) -> None:
        usage = stream_state.get("usage")
        if isinstance(usage, dict):
            self._log_cache_usage(session_id, model, route, usage)

    def _log_cache_usage(self, session_id: str, model: str, route: str, usage: dict[str, Any]) -> None:
        hit = usage.get("prompt_cache_hit_tokens")
        miss = usage.get("prompt_cache_miss_tokens")
        prompt_tokens = usage.get("prompt_tokens") or usage.get("input_tokens")
        completion_tokens = usage.get("completion_tokens") or usage.get("output_tokens")
        cache_read_tokens = usage.get("cache_read_input_tokens")
        cache_creation_tokens = usage.get("cache_creation_input_tokens")
        prompt_details = usage.get("prompt_tokens_details")
        cached_tokens = None
        if isinstance(prompt_details, dict):
            cached_tokens = prompt_details.get("cached_tokens")

        if (
            hit is None
            and miss is None
            and cached_tokens is None
            and cache_read_tokens is None
            and cache_creation_tokens is None
        ):
            return

        logger.info(
            "Gateway upstream cache usage | session=%s model=%s route=%s "
            "prompt_tokens=%s completion_tokens=%s prompt_cache_hit_tokens=%s "
            "prompt_cache_miss_tokens=%s cached_tokens=%s cache_read_input_tokens=%s "
            "cache_creation_input_tokens=%s",
            session_id,
            model,
            route,
            prompt_tokens,
            completion_tokens,
            hit,
            miss,
            cached_tokens,
            cache_read_tokens,
            cache_creation_tokens,
        )

    def _proxy_response(self, upstream_response: httpx.Response) -> Response:
        content_type = upstream_response.headers.get("content-type", "application/json")
        try:
            body = upstream_response.json()
            return JSONResponse(body, status_code=upstream_response.status_code)
        except ValueError:
            return Response(
                content=upstream_response.text,
                status_code=upstream_response.status_code,
                media_type=content_type,
            )

    def _anthropic_request_to_openai(self, payload: dict) -> dict:
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            raise ValueError("messages must be a non-empty list")

        openai_messages: list[dict[str, Any]] = []
        system_text = self._anthropic_content_to_text(payload.get("system"), "system").strip()
        if system_text:
            openai_messages.append({"role": "system", "content": system_text})

        for index, message in enumerate(messages):
            if not isinstance(message, dict):
                raise ValueError(f"messages[{index}] must be an object")
            openai_messages.extend(self._anthropic_message_to_openai_messages(message, index))

        openai_payload: dict[str, Any] = {
            "model": payload.get("model"),
            "messages": openai_messages,
            "stream": payload.get("stream") is True,
        }

        passthrough_fields = ("max_tokens", "temperature", "top_p")
        for field in passthrough_fields:
            if field in payload:
                openai_payload[field] = payload[field]

        if "stop_sequences" in payload:
            openai_payload["stop"] = payload["stop_sequences"]
        elif "stop" in payload:
            openai_payload["stop"] = payload["stop"]

        tools = self._anthropic_tools_to_openai(payload.get("tools"))
        if tools:
            openai_payload["tools"] = tools

        tool_choice = self._anthropic_tool_choice_to_openai(payload.get("tool_choice"))
        if tool_choice is not None:
            openai_payload["tool_choice"] = tool_choice

        return openai_payload

    def _anthropic_message_to_openai_messages(self, message: dict[str, Any], index: int) -> list[dict[str, Any]]:
        role = str(message.get("role") or "").strip()
        if role not in {"user", "assistant", "system"}:
            raise ValueError(f"messages[{index}].role must be user, assistant, or system")

        content = message.get("content")
        if role == "system":
            return [{"role": "system", "content": self._anthropic_content_to_text(content, f"messages[{index}].content")}]
        if isinstance(content, str) or content is None:
            return [{"role": role, "content": content or ""}]
        if not isinstance(content, list):
            raise ValueError(f"messages[{index}].content must be a string or block list")

        if role == "assistant":
            text_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            for block_index, block in enumerate(content):
                if isinstance(block, str):
                    text_parts.append(block)
                    continue
                if not isinstance(block, dict):
                    raise ValueError(f"messages[{index}].content[{block_index}] must be an object")
                block_type = block.get("type")
                if block_type == "text":
                    text_parts.append(str(block.get("text") or ""))
                    continue
                if block_type == "tool_use":
                    tool_id = str(block.get("id") or "")
                    name = str(block.get("name") or "")
                    if not tool_id or not name:
                        raise ValueError(f"messages[{index}].content[{block_index}] tool_use requires id and name")
                    tool_calls.append(
                        {
                            "id": tool_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                            },
                        }
                    )
                    continue
                raise ValueError(f"messages[{index}].content[{block_index}] unsupported assistant block type")

            assistant_message: dict[str, Any] = {
                "role": "assistant",
                "content": "\n".join(part for part in text_parts if part) or None,
            }
            if tool_calls:
                assistant_message["tool_calls"] = tool_calls
            return [assistant_message]

        output: list[dict[str, Any]] = []
        pending_text: list[str] = []
        for block_index, block in enumerate(content):
            if isinstance(block, str):
                pending_text.append(block)
                continue
            if not isinstance(block, dict):
                raise ValueError(f"messages[{index}].content[{block_index}] must be an object")
            block_type = block.get("type")
            if block_type == "text":
                pending_text.append(str(block.get("text") or ""))
                continue
            if block_type == "tool_result":
                if pending_text:
                    output.append({"role": "user", "content": "\n".join(part for part in pending_text if part)})
                    pending_text = []
                tool_use_id = str(block.get("tool_use_id") or "")
                if not tool_use_id:
                    raise ValueError(f"messages[{index}].content[{block_index}] tool_result requires tool_use_id")
                output.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_use_id,
                        "content": self._anthropic_content_to_text(
                            block.get("content"),
                            f"messages[{index}].content[{block_index}].content",
                        ),
                    }
                )
                continue
            raise ValueError(f"messages[{index}].content[{block_index}] unsupported user block type")

        if pending_text or not output:
            output.append({"role": "user", "content": "\n".join(part for part in pending_text if part)})
        return output

    def _anthropic_tools_to_openai(self, tools: Any) -> list[dict[str, Any]]:
        if tools is None:
            return []
        if not isinstance(tools, list):
            raise ValueError("tools must be a list")
        converted = []
        for index, tool in enumerate(tools):
            if not isinstance(tool, dict):
                raise ValueError(f"tools[{index}] must be an object")
            name = str(tool.get("name") or "")
            if not name:
                raise ValueError(f"tools[{index}].name is required")
            converted.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": str(tool.get("description") or ""),
                        "parameters": tool.get("input_schema") or {"type": "object", "properties": {}},
                    },
                }
            )
        return converted

    def _anthropic_tool_choice_to_openai(self, tool_choice: Any) -> Any:
        if tool_choice is None:
            return None
        if isinstance(tool_choice, str):
            return {"auto": "auto", "any": "required", "none": "none"}.get(tool_choice, tool_choice)
        if not isinstance(tool_choice, dict):
            raise ValueError("tool_choice must be a string or object")
        choice_type = tool_choice.get("type")
        if choice_type == "auto":
            return "auto"
        if choice_type == "any":
            return "required"
        if choice_type == "none":
            return "none"
        if choice_type == "tool":
            name = str(tool_choice.get("name") or "")
            if not name:
                raise ValueError("tool_choice.name is required when type is tool")
            return {"type": "function", "function": {"name": name}}
        return None

    def _anthropic_content_to_text(self, content: Any, field_name: str) -> str:
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for index, block in enumerate(content):
                if isinstance(block, str):
                    parts.append(block)
                    continue
                if not isinstance(block, dict):
                    raise ValueError(f"{field_name}[{index}] must be a text block")
                block_type = block.get("type")
                if block_type != "text":
                    raise ValueError(f"{field_name}[{index}] only supports text blocks")
                parts.append(str(block.get("text") or ""))
            return "\n".join(part for part in parts if part)
        raise ValueError(f"{field_name} must be a string or text block list")

    def _openai_response_to_anthropic(self, upstream_response: httpx.Response, requested_model: str) -> JSONResponse:
        try:
            body = upstream_response.json()
        except ValueError:
            return self._anthropic_error(
                "Upstream response was not valid JSON",
                status_code=502,
                error_type="api_error",
            )

        choices = body.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices else {}
        message = choice.get("message") if isinstance(choice, dict) else {}
        if not isinstance(message, dict):
            message = {}

        content_blocks = self._openai_message_to_anthropic_content(message)
        raw_id = str(body.get("id") or "ombre")
        response_id = raw_id if raw_id.startswith("msg_") else f"msg_{raw_id}"
        finish_reason = choice.get("finish_reason") if isinstance(choice, dict) else None
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}

        return JSONResponse(
            {
                "id": response_id,
                "type": "message",
                "role": "assistant",
                "model": body.get("model") or requested_model,
                "content": content_blocks,
                "stop_reason": self._openai_finish_reason_to_anthropic(finish_reason),
                "stop_sequence": None,
                "usage": {
                    "input_tokens": int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0),
                    "output_tokens": int(usage.get("output_tokens") or usage.get("completion_tokens") or 0),
                },
            },
            status_code=upstream_response.status_code,
        )

    def _openai_message_to_anthropic_content(self, message: dict[str, Any]) -> list[dict[str, Any]]:
        content_blocks: list[dict[str, Any]] = []
        text = self._coerce_message_text(message.get("content"))
        if text:
            content_blocks.append({"type": "text", "text": text})

        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    continue
                function = tool_call.get("function")
                if not isinstance(function, dict):
                    continue
                name = str(function.get("name") or "")
                if not name:
                    continue
                content_blocks.append(
                    {
                        "type": "tool_use",
                        "id": str(tool_call.get("id") or f"call_{len(content_blocks)}"),
                        "name": name,
                        "input": self._parse_tool_arguments(function.get("arguments")),
                    }
                )
        return content_blocks

    def _parse_tool_arguments(self, raw_arguments: Any) -> Any:
        if isinstance(raw_arguments, dict):
            return raw_arguments
        if raw_arguments in (None, ""):
            return {}
        if not isinstance(raw_arguments, str):
            return {}
        try:
            parsed = json.loads(raw_arguments)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    async def _stream_upstream_as_anthropic(
        self,
        payload: dict,
        session_id: str,
    ) -> Response:
        model = str(payload.get("model") or "").strip()
        route = self._resolve_upstream_for_model(model)
        upstream_response = await self._open_upstream_stream(route, payload)

        if not 200 <= upstream_response.status_code < 300:
            body = await upstream_response.aread()
            await upstream_response.aclose()
            return self._proxy_anthropic_error_response(
                httpx.Response(
                    status_code=upstream_response.status_code,
                    content=body,
                    headers=upstream_response.headers,
                )
            )

        async def stream_body():
            finalized = False
            stream_state = self._new_stream_capture_state()
            message_id = f"msg_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S%f')}"
            usage = {"input_tokens": 0, "output_tokens": 0}
            stop_reason = "end_turn"
            next_block_index = 0
            text_block_index: int | None = None
            tool_blocks: dict[int, dict[str, Any]] = {}

            async def finalize_once() -> None:
                nonlocal finalized
                if finalized:
                    return
                finalized = True
                await self._finalize_stream_turn(
                    session_id=session_id,
                    model=model,
                    route="/v1/messages",
                    stream_state=stream_state,
                )

            try:
                yield self._anthropic_sse(
                    "message_start",
                    {
                        "type": "message_start",
                        "message": {
                            "id": message_id,
                            "type": "message",
                            "role": "assistant",
                            "model": model,
                            "content": [],
                            "stop_reason": None,
                            "stop_sequence": None,
                            "usage": usage,
                        },
                    },
                )

                async for chunk in upstream_response.aiter_bytes():
                    if not chunk:
                        continue
                    self._consume_stream_capture_chunk(stream_state, chunk)
                    if stream_state.get("seen_done"):
                        await finalize_once()
                    for event in self._openai_sse_chunk_to_anthropic_events(chunk):
                        if event.get("_done"):
                            continue
                        if event.get("usage"):
                            usage.update(event["usage"])
                            continue
                        if event.get("stop_reason"):
                            stop_reason = event["stop_reason"]
                            continue
                        if event.get("text"):
                            if text_block_index is None:
                                text_block_index = next_block_index
                                next_block_index += 1
                                yield self._anthropic_sse(
                                    "content_block_start",
                                    {
                                        "type": "content_block_start",
                                        "index": text_block_index,
                                        "content_block": {"type": "text", "text": ""},
                                    },
                                )
                            yield self._anthropic_sse(
                                "content_block_delta",
                                {
                                    "type": "content_block_delta",
                                    "index": text_block_index,
                                    "delta": {
                                        "type": "text_delta",
                                        "text": event["text"],
                                    },
                                },
                            )
                            continue
                        tool_call = event.get("tool_call")
                        if isinstance(tool_call, dict):
                            tool_index = int(tool_call.get("index", 0))
                            state = tool_blocks.setdefault(
                                tool_index,
                                {
                                    "content_index": None,
                                    "id": "",
                                    "name": "",
                                    "started": False,
                                },
                            )
                            if tool_call.get("id"):
                                state["id"] = str(tool_call["id"])
                            if tool_call.get("name"):
                                state["name"] = str(tool_call["name"])
                            if not state["started"] and state["name"]:
                                state["content_index"] = next_block_index
                                next_block_index += 1
                                state["started"] = True
                                yield self._anthropic_sse(
                                    "content_block_start",
                                    {
                                        "type": "content_block_start",
                                        "index": state["content_index"],
                                        "content_block": {
                                            "type": "tool_use",
                                            "id": state["id"] or f"call_{tool_index}",
                                            "name": state["name"],
                                            "input": {},
                                        },
                                    },
                                )
                            arguments = tool_call.get("arguments")
                            if state["started"] and arguments:
                                yield self._anthropic_sse(
                                    "content_block_delta",
                                    {
                                        "type": "content_block_delta",
                                        "index": state["content_index"],
                                        "delta": {
                                            "type": "input_json_delta",
                                            "partial_json": arguments,
                                        },
                                },
                            )

                self._consume_stream_capture_chunk(stream_state, b"", final=True)
                await finalize_once()
                if text_block_index is not None:
                    yield self._anthropic_sse(
                        "content_block_stop",
                        {"type": "content_block_stop", "index": text_block_index},
                    )
                for state in sorted(
                    (item for item in tool_blocks.values() if item.get("started")),
                    key=lambda item: int(item["content_index"]),
                ):
                    yield self._anthropic_sse(
                        "content_block_stop",
                        {"type": "content_block_stop", "index": state["content_index"]},
                    )
                yield self._anthropic_sse(
                    "message_delta",
                    {
                        "type": "message_delta",
                        "delta": {
                            "stop_reason": stop_reason,
                            "stop_sequence": None,
                        },
                        "usage": {"output_tokens": usage.get("output_tokens", 0)},
                    },
                )
                yield self._anthropic_sse(
                    "message_stop",
                    {"type": "message_stop"},
                )
            finally:
                await upstream_response.aclose()

        return StreamingResponse(
            stream_body(),
            status_code=upstream_response.status_code,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    def _openai_sse_chunk_to_anthropic_events(self, chunk: bytes) -> list[dict[str, Any]]:
        text = chunk.decode("utf-8", errors="ignore")
        events: list[dict[str, Any]] = []
        for raw_event in text.split("\n\n"):
            for line in raw_event.splitlines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data:
                    continue
                if data == "[DONE]":
                    events.append({"_done": True})
                    continue
                try:
                    body = json.loads(data)
                except json.JSONDecodeError:
                    continue
                usage = body.get("usage")
                if isinstance(usage, dict):
                    events.append(
                        {
                            "usage": {
                                "input_tokens": int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0),
                                "output_tokens": int(
                                    usage.get("output_tokens") or usage.get("completion_tokens") or 0
                                ),
                            }
                        }
                    )
                choices = body.get("choices")
                if not isinstance(choices, list):
                    continue
                for choice in choices:
                    if not isinstance(choice, dict):
                        continue
                    finish_reason = choice.get("finish_reason")
                    if finish_reason:
                        events.append({"stop_reason": self._openai_finish_reason_to_anthropic(finish_reason)})
                    delta = choice.get("delta")
                    if not isinstance(delta, dict):
                        continue
                    tool_calls = delta.get("tool_calls")
                    if isinstance(tool_calls, list):
                        for tool_call in tool_calls:
                            if not isinstance(tool_call, dict):
                                continue
                            function = tool_call.get("function")
                            if not isinstance(function, dict):
                                function = {}
                            events.append(
                                {
                                    "tool_call": {
                                        "index": int(tool_call.get("index") or 0),
                                        "id": tool_call.get("id"),
                                        "name": function.get("name"),
                                        "arguments": function.get("arguments"),
                                    }
                                }
                            )
                    content = delta.get("content")
                    if isinstance(content, str) and content:
                        events.append({"text": content})
        return events

    def _anthropic_sse(self, event: str, data: dict[str, Any]) -> bytes:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")

    def _openai_finish_reason_to_anthropic(self, finish_reason: Any) -> str:
        mapping = {
            "stop": "end_turn",
            "length": "max_tokens",
            "tool_calls": "tool_use",
            "function_call": "tool_use",
            "content_filter": "stop_sequence",
        }
        return mapping.get(str(finish_reason or ""), "end_turn")

    def _proxy_anthropic_error_response(self, upstream_response: httpx.Response) -> JSONResponse:
        message = upstream_response.text or "Upstream request failed"
        error_type = "api_error"
        try:
            body = upstream_response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict):
                message = str(error.get("message") or message)
                error_type = str(error.get("type") or error_type)
            elif body.get("message"):
                message = str(body["message"])
        return self._anthropic_error(
            message,
            status_code=upstream_response.status_code,
            error_type=error_type,
        )

    def _anthropic_error(
        self,
        message: str,
        *,
        status_code: int,
        error_type: str = "invalid_request_error",
    ) -> JSONResponse:
        return JSONResponse(
            {
                "type": "error",
                "error": {
                    "type": error_type,
                    "message": message,
                },
            },
            status_code=status_code,
        )

    def _coerce_message_text(self, content: Any) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            chunks = []
            for item in content:
                if not isinstance(item, dict):
                    continue
                item_type = item.get("type")
                if item_type in {"text", "input_text"}:
                    text = item.get("text") or item.get("input_text") or ""
                    if text:
                        chunks.append(str(text))
            return "\n".join(chunks)
        return ""

    def _summarize_messages_for_debug(self, messages: Any) -> list[dict[str, Any]] | str:
        if not isinstance(messages, list):
            return "<invalid>"

        summary: list[dict[str, Any]] = []
        for index, message in enumerate(messages):
            if not isinstance(message, dict):
                summary.append({"idx": index, "type": type(message).__name__})
                continue

            item: dict[str, Any] = {
                "idx": index,
                "role": str(message.get("role") or ""),
            }
            if self._coerce_message_text(message.get("content")).strip():
                item["has_text"] = True
            if isinstance(message.get("reasoning_content"), str) and message.get("reasoning_content"):
                item["has_reasoning"] = True

            tool_call_id = message.get("tool_call_id")
            if tool_call_id:
                item["tool_call_id"] = str(tool_call_id)

            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                labels = []
                for tool_index, tool_call in enumerate(tool_calls):
                    if not isinstance(tool_call, dict):
                        labels.append(f"idx:{tool_index}")
                        continue
                    if tool_call.get("id"):
                        labels.append(str(tool_call["id"]))
                        continue
                    function = tool_call.get("function", {})
                    if isinstance(function, dict) and function.get("name"):
                        labels.append(f"idx:{tool_index}:{function['name']}")
                        continue
                    labels.append(f"idx:{tool_index}")
                item["tool_call_ids"] = labels

            summary.append(item)

        return summary

    def _restore_cached_reasoning_content(self, session_id: str, messages: Any) -> None:
        if not isinstance(messages, list) or not any(
            isinstance(message, dict) and message.get("role") == "tool"
            for message in messages
        ):
            return

        cache = self.pending_tool_reasoning.get(session_id)
        if not cache:
            return

        restored = 0
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            if message.get("reasoning_content"):
                continue
            signature = self._tool_call_signature(message)
            if not signature:
                continue
            cached_message = cache.get(signature)
            if not cached_message or not cached_message.get("reasoning_content"):
                continue
            message["reasoning_content"] = cached_message["reasoning_content"]
            restored += 1

        if restored:
            logger.info(
                "Gateway restored reasoning_content for %s assistant tool-call message(s) | session=%s",
                restored,
                session_id,
            )

    def _capture_reasoning_from_response(self, session_id: str, upstream_response: httpx.Response) -> None:
        try:
            body = upstream_response.json()
        except ValueError:
            return
        self._capture_reasoning_from_response_body(session_id, body)

    def _capture_reasoning_from_response_body(self, session_id: str, body: Any) -> None:
        message = self._extract_assistant_message_from_response_body(body)
        if message:
            self._update_reasoning_cache(session_id, message)

    def _extract_assistant_message_from_response_body(self, body: Any) -> dict[str, Any] | None:
        if not isinstance(body, dict):
            return None
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            return None
        choice = choices[0]
        if not isinstance(choice, dict):
            return None
        message = choice.get("message")
        if isinstance(message, dict) and message.get("role", "assistant") == "assistant":
            return message
        return None

    def _update_reasoning_cache(self, session_id: str, assistant_message: dict[str, Any]) -> None:
        signature = self._tool_call_signature(assistant_message)
        reasoning_content = assistant_message.get("reasoning_content")
        if signature and reasoning_content:
            cache = self.pending_tool_reasoning.setdefault(session_id, {})
            cache[signature] = {
                "reasoning_content": reasoning_content,
                "tool_calls": deepcopy(assistant_message.get("tool_calls", [])),
            }
            logger.info(
                "Gateway cached reasoning_content for tool continuation | session=%s tool_calls=%s",
                session_id,
                list(signature),
            )
            return

        if not signature:
            self.pending_tool_reasoning.pop(session_id, None)

    def _tool_call_signature(self, assistant_message: Any) -> tuple[str, ...]:
        if not isinstance(assistant_message, dict):
            return ()
        tool_calls = assistant_message.get("tool_calls")
        if not isinstance(tool_calls, list) or not tool_calls:
            return ()

        signature = []
        for index, tool_call in enumerate(tool_calls):
            if not isinstance(tool_call, dict):
                continue
            function = tool_call.get("function", {})
            if isinstance(function, dict) and function.get("name"):
                signature.append(
                    f"idx:{index}:{function.get('name', '')}:{self._normalize_tool_arguments(function.get('arguments', ''))}"
                )
                continue
            tool_id = tool_call.get("id")
            if tool_id:
                signature.append(f"id:{tool_id}")
        return tuple(signature)

    def _normalize_tool_arguments(self, arguments: Any) -> str:
        if isinstance(arguments, (dict, list)):
            return json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if isinstance(arguments, str):
            raw = arguments.strip()
            if not raw:
                return ""
            try:
                parsed = json.loads(raw)
            except ValueError:
                return " ".join(raw.split())
            return json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return str(arguments)

    def _new_stream_capture_state(self) -> dict[str, Any]:
        return {
            "decoder": codecs.getincrementaldecoder("utf-8")(),
            "buffer": "",
            "seen_done": False,
            "message": {
                "role": "assistant",
                "content": "",
                "reasoning_content": "",
            },
            "usage": {},
            "tool_calls_by_index": {},
        }

    def _consume_stream_capture_chunk(
        self,
        stream_state: dict[str, Any],
        chunk: bytes,
        final: bool = False,
    ) -> None:
        decoder = stream_state["decoder"]
        if chunk:
            stream_state["buffer"] += decoder.decode(chunk)
        if final:
            stream_state["buffer"] += decoder.decode(b"", final=True)

        buffer = stream_state["buffer"].replace("\r\n", "\n")
        while "\n\n" in buffer:
            event_text, buffer = buffer.split("\n\n", 1)
            self._consume_sse_event(stream_state, event_text)

        if final and buffer.strip():
            self._consume_sse_event(stream_state, buffer)
            buffer = ""

        stream_state["buffer"] = buffer

    def _consume_sse_event(self, stream_state: dict[str, Any], event_text: str) -> None:
        data_lines = []
        for raw_line in event_text.split("\n"):
            line = raw_line.strip()
            if line.startswith("data:"):
                data_lines.append(line[5:].strip())

        if not data_lines:
            return
        payload = "\n".join(data_lines).strip()
        if not payload:
            return
        if payload == "[DONE]":
            stream_state["seen_done"] = True
            return

        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            return

        if not isinstance(event, dict):
            return
        usage = event.get("usage")
        if isinstance(usage, dict):
            stream_state["usage"].update(usage)
        for choice in event.get("choices", []):
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta")
            if isinstance(delta, dict):
                self._merge_stream_message_delta(stream_state, delta)
            message = choice.get("message")
            if isinstance(message, dict):
                self._merge_complete_message(stream_state, message)

    def _merge_stream_message_delta(self, stream_state: dict[str, Any], delta: dict[str, Any]) -> None:
        message = stream_state["message"]
        if delta.get("role"):
            message["role"] = delta["role"]
        if isinstance(delta.get("content"), str):
            message["content"] += delta["content"]
        if isinstance(delta.get("reasoning_content"), str):
            message["reasoning_content"] += delta["reasoning_content"]

        tool_calls = delta.get("tool_calls")
        if not isinstance(tool_calls, list):
            return
        for tool_call in tool_calls:
            if not isinstance(tool_call, dict):
                continue
            index = int(tool_call.get("index", 0))
            target = stream_state["tool_calls_by_index"].setdefault(
                index,
                {"type": "function", "function": {"name": "", "arguments": ""}},
            )
            if tool_call.get("id"):
                target["id"] = tool_call["id"]
            if tool_call.get("type"):
                target["type"] = tool_call["type"]
            function = tool_call.get("function")
            if isinstance(function, dict):
                target_function = target.setdefault("function", {"name": "", "arguments": ""})
                if isinstance(function.get("name"), str):
                    target_function["name"] += function["name"]
                if isinstance(function.get("arguments"), str):
                    target_function["arguments"] += function["arguments"]

    def _merge_complete_message(self, stream_state: dict[str, Any], message: dict[str, Any]) -> None:
        target = stream_state["message"]
        if message.get("role"):
            target["role"] = message["role"]
        if isinstance(message.get("content"), str):
            target["content"] = message["content"]
        if isinstance(message.get("reasoning_content"), str):
            target["reasoning_content"] = message["reasoning_content"]
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            stream_state["tool_calls_by_index"] = {
                index: deepcopy(tool_call)
                for index, tool_call in enumerate(tool_calls)
                if isinstance(tool_call, dict)
            }

    def _capture_reasoning_from_stream_state(self, session_id: str, stream_state: dict[str, Any]) -> None:
        assistant_message = self._build_stream_assistant_message(stream_state)
        if assistant_message:
            self._update_reasoning_cache(session_id, assistant_message)

    def _build_stream_assistant_message(self, stream_state: dict[str, Any]) -> dict[str, Any] | None:
        message = deepcopy(stream_state.get("message", {}))
        tool_calls_by_index = stream_state.get("tool_calls_by_index", {})
        tool_calls = [
            deepcopy(tool_calls_by_index[index])
            for index in sorted(tool_calls_by_index)
            if isinstance(tool_calls_by_index[index], dict)
        ]

        content = message.get("content", "")
        reasoning_content = message.get("reasoning_content", "")
        if not (tool_calls or content or reasoning_content):
            return None

        assistant_message: dict[str, Any] = {"role": message.get("role", "assistant")}
        assistant_message["content"] = content if content else None
        if reasoning_content:
            assistant_message["reasoning_content"] = reasoning_content
        if tool_calls:
            assistant_message["tool_calls"] = tool_calls
        return assistant_message

    def _clamp(self, value: float, lower: float = 0.0, upper: float = 1.0) -> float:
        return max(lower, min(upper, float(value)))

    def _api_key_entries_from_config(
        self,
        raw: dict[str, Any],
        *,
        fallback_api_key: str = "",
    ) -> list[dict[str, str]]:
        entries: list[dict[str, str]] = []
        seen_values: set[str] = set()

        def add(value: Any, label: str) -> None:
            key = str(value or "").strip()
            if not key or key in seen_values:
                return
            seen_values.add(key)
            entries.append({"value": key, "label": label})

        if fallback_api_key:
            add(fallback_api_key, "env:OMBRE_GATEWAY_UPSTREAM_API_KEY")

        api_key = str(raw.get("api_key") or "").strip()
        if api_key:
            add(api_key, "config:api_key")

        api_key_env = str(raw.get("api_key_env") or "").strip()
        if api_key_env:
            add(os.environ.get(api_key_env, ""), f"env:{api_key_env}")

        raw_api_keys = raw.get("api_keys", [])
        if isinstance(raw_api_keys, str):
            raw_api_keys = [item.strip() for item in raw_api_keys.split(",")]
        if isinstance(raw_api_keys, list):
            for index, item in enumerate(raw_api_keys, start=1):
                if isinstance(item, dict):
                    add(item.get("api_key") or item.get("key"), str(item.get("label") or f"config:api_keys[{index}]"))
                else:
                    add(item, f"config:api_keys[{index}]")

        raw_api_key_envs = raw.get("api_key_envs", [])
        if isinstance(raw_api_key_envs, str):
            raw_api_key_envs = [item.strip() for item in raw_api_key_envs.split(",")]
        if isinstance(raw_api_key_envs, list):
            for env_name in raw_api_key_envs:
                env_name = str(env_name or "").strip()
                if env_name:
                    add(os.environ.get(env_name, ""), f"env:{env_name}")

        return entries

    def _model_routes_from_config(
        self,
        raw_models: Any,
        default_model: str,
    ) -> tuple[list[str], dict[str, str]]:
        models: list[str] = []
        model_map: dict[str, str] = {}

        def add(public_model: Any, upstream_model: Any = None) -> None:
            public = str(public_model or "").strip()
            upstream = str(upstream_model or public).strip()
            if not public or not upstream or public in model_map:
                return
            models.append(public)
            model_map[public] = upstream

        if isinstance(raw_models, str):
            for item in raw_models.split(","):
                add(item, item)
        elif isinstance(raw_models, list):
            for item in raw_models:
                if isinstance(item, dict):
                    public = (
                        item.get("id")
                        or item.get("alias")
                        or item.get("name")
                        or item.get("model")
                        or item.get("upstream_model")
                    )
                    upstream = (
                        item.get("upstream_model")
                        or item.get("provider_model")
                        or item.get("target_model")
                        or item.get("model")
                        or public
                    )
                    add(public, upstream)
                else:
                    add(item, item)

        if default_model and default_model not in model_map:
            add(default_model, default_model)
        return models, model_map

    def _payload_for_upstream_model(self, payload: dict, upstream_model: str) -> dict:
        upstream_payload = deepcopy(payload)
        upstream_payload["model"] = upstream_model
        return upstream_payload

    def _available_upstream_api_keys(self, upstream: dict[str, Any]) -> list[dict[str, str]]:
        key_entries = list(upstream.get("api_keys", []))
        if not key_entries:
            raise RuntimeError(f'gateway upstream "{upstream["name"]}" api_key is not configured')
        if self.upstream_key_cooldown_seconds <= 0 or len(key_entries) == 1:
            return key_entries

        now = time.monotonic()
        available = [
            key_entry
            for key_entry in key_entries
            if self.upstream_key_cooldowns.get(self._upstream_key_id(upstream, key_entry), 0.0) <= now
        ]
        return available or key_entries

    def _upstream_key_id(
        self,
        upstream: dict[str, Any],
        key_entry: dict[str, str],
    ) -> tuple[str, str]:
        return (str(upstream.get("name") or "upstream"), str(key_entry.get("label") or "key"))

    def _cool_down_upstream_key(
        self,
        upstream: dict[str, Any],
        key_entry: dict[str, str],
    ) -> None:
        if self.upstream_key_cooldown_seconds <= 0:
            return
        self.upstream_key_cooldowns[self._upstream_key_id(upstream, key_entry)] = (
            time.monotonic() + self.upstream_key_cooldown_seconds
        )

    def _clear_upstream_key_cooldown(
        self,
        upstream: dict[str, Any],
        key_entry: dict[str, str],
    ) -> None:
        self.upstream_key_cooldowns.pop(self._upstream_key_id(upstream, key_entry), None)

    def _should_retry_upstream_status(self, status_code: int) -> bool:
        return int(status_code) in RETRYABLE_UPSTREAM_STATUS_CODES

    def _upstream_request_error_response(
        self,
        upstream: dict[str, Any],
        model: str,
        error: Exception | None,
    ) -> httpx.Response:
        detail = str(error) if error else "all upstream keys failed"
        logger.error(
            "Gateway upstream unavailable | upstream=%s model=%s error=%s",
            upstream.get("name"),
            model,
            detail,
        )
        return httpx.Response(
            502,
            json={
                "error": {
                    "message": f'Upstream "{upstream.get("name")}" request failed',
                    "type": "upstream_error",
                    "detail": detail,
                }
            },
        )

    def _load_upstreams(self) -> list[dict[str, Any]]:
        raw_upstreams = self.gateway_cfg.get("upstreams", [])
        if isinstance(raw_upstreams, list) and raw_upstreams:
            upstreams = []
            for index, raw in enumerate(raw_upstreams, start=1):
                if not isinstance(raw, dict):
                    continue
                name = str(raw.get("name") or f"upstream-{index}").strip() or f"upstream-{index}"
                base_url = str(raw.get("base_url") or "").rstrip("/")
                default_model = str(raw.get("default_model") or "").strip()
                api_keys = self._api_key_entries_from_config(raw)
                models, model_map = self._model_routes_from_config(
                    raw.get("models", []),
                    default_model,
                )
                prompt_cache = str(raw.get("prompt_cache") or "").strip().lower()
                prompt_cache_retention = str(raw.get("prompt_cache_retention") or "").strip()
                upstreams.append(
                    {
                        "name": name,
                        "base_url": base_url,
                        "api_key": api_keys[0]["value"] if api_keys else "",
                        "api_keys": api_keys,
                        "default_model": default_model,
                        "models": models,
                        "model_map": model_map,
                        "prompt_cache": prompt_cache,
                        "prompt_cache_retention": prompt_cache_retention,
                    }
                )
            if upstreams:
                return upstreams

        models, model_map = self._model_routes_from_config(
            self.gateway_cfg.get("upstream_models", []),
            self.upstream_default_model,
        )
        return [
            {
                "name": "default",
                "base_url": self.upstream_base_url,
                "api_key": self.upstream_api_key,
                "api_keys": self._api_key_entries_from_config(
                    self.gateway_cfg,
                    fallback_api_key=self.upstream_api_key,
                ),
                "default_model": self.upstream_default_model,
                "models": models,
                "model_map": model_map,
                "prompt_cache": str(self.gateway_cfg.get("prompt_cache") or "").strip().lower(),
                "prompt_cache_retention": str(
                    self.gateway_cfg.get("prompt_cache_retention") or ""
                ).strip(),
            }
        ]

    def _aggregate_upstream_models(self) -> list[str]:
        models = []
        for upstream in self.upstreams:
            for model in upstream.get("models", []):
                if not model:
                    continue
                if model in models:
                    logger.warning(
                        'Duplicate gateway model "%s" found in upstream "%s"; first match wins',
                        model,
                        upstream.get("name", "unknown"),
                    )
                    continue
                models.append(model)
        return models

    def _resolve_upstream_for_model(self, model: str) -> dict[str, Any]:
        if not self.upstreams:
            raise RuntimeError("gateway upstream is not configured")

        normalized_model = str(model or "").strip()
        if len(self.upstreams) == 1:
            upstream = self.upstreams[0]
            if not normalized_model:
                normalized_model = str(upstream.get("default_model") or self.upstream_default_model).strip()
            model_map = upstream.get("model_map", {})
            upstream_model = model_map.get(normalized_model, normalized_model)
        else:
            if not normalized_model:
                raise ValueError("model is required when gateway has multiple upstreams")
            upstream = next(
                (
                    candidate
                    for candidate in self.upstreams
                    if normalized_model in candidate.get("model_map", {})
                ),
                None,
            )
            if upstream is None:
                raise ValueError(f'model "{normalized_model}" is not configured in gateway.upstreams')
            upstream_model = upstream.get("model_map", {}).get(normalized_model, normalized_model)

        if not upstream.get("base_url"):
            raise RuntimeError(f'gateway upstream "{upstream["name"]}" base_url is not configured')
        if not upstream.get("api_keys"):
            raise RuntimeError(f'gateway upstream "{upstream["name"]}" api_key is not configured')
        return {
            "upstream": upstream,
            "public_model": normalized_model,
            "upstream_model": upstream_model,
        }

    def _get_upstream_for_model(self, model: str) -> dict[str, Any]:
        return self._resolve_upstream_for_model(model)["upstream"]

    def _normalize_model_list(self, raw_models: Any, default_model: str) -> list[str]:
        if isinstance(raw_models, str):
            candidates = [item.strip() for item in raw_models.split(",")]
        elif isinstance(raw_models, list):
            candidates = [str(item).strip() for item in raw_models]
        else:
            candidates = []

        models = []
        for model in candidates:
            if model and model not in models:
                models.append(model)

        if default_model and default_model not in models:
            models.insert(0, default_model)
        return models


def create_gateway_app(
    config: dict | None = None,
    service: GatewayService | None = None,
) -> Starlette:
    config = config or load_config()
    service = service or GatewayService(config)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        app.state.gateway_service = service
        yield
        await service.close()

    async def health(request: Request) -> JSONResponse:
        return await request.app.state.gateway_service.handle_health(request)

    async def chat_completions(request: Request) -> Response:
        return await request.app.state.gateway_service.handle_chat(request)

    async def anthropic_messages(request: Request) -> Response:
        return await request.app.state.gateway_service.handle_anthropic_messages(request)

    async def models(request: Request) -> Response:
        return await request.app.state.gateway_service.handle_models(request)

    app = Starlette(
        debug=False,
        routes=[
            Route("/health", health, methods=["GET"]),
            Route("/v1/models", models, methods=["GET"]),
            Route("/v1/chat/completions", chat_completions, methods=["POST"]),
            Route("/v1/messages", anthropic_messages, methods=["POST"]),
        ],
        lifespan=lifespan,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["*"],
    )
    return app


def main() -> None:
    config = load_config()
    setup_logging(config.get("log_level", "INFO"))
    gateway_cfg = config.get("gateway", {})
    app = create_gateway_app(config=config)
    host = gateway_cfg.get("host", "0.0.0.0")
    port = int(gateway_cfg.get("port", 8010))
    logger.info("Ombre Brain gateway starting | host=%s port=%s", host, port)
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
