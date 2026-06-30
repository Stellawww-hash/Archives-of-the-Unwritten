import json
from copy import deepcopy

import httpx
from starlette.testclient import TestClient

from gateway import GatewayService, create_gateway_app


def _gateway_config(test_config: dict, **overrides) -> dict:
    cfg = deepcopy(test_config)
    cfg["gateway"] = {**cfg.get("gateway", {}), **overrides}
    return cfg


def _build_service(monkeypatch, config: dict, bucket_mgr, handler=None):
    monkeypatch.setenv("OMBRE_GATEWAY_TOKEN", "gateway-secret")
    monkeypatch.setenv("OMBRE_GATEWAY_UPSTREAM_API_KEY", "upstream-secret")

    captured = []

    def default_handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "url": str(request.url),
                "json": json.loads(request.content.decode("utf-8")),
                "auth": request.headers.get("Authorization"),
            }
        )
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler or default_handler),
        timeout=10.0,
    )
    service = GatewayService(config=config, bucket_mgr=bucket_mgr, http_client=http_client)
    app = create_gateway_app(config=config, service=service)
    return app, service, captured


def _auth_headers(session_id: str = "sess-main") -> dict[str, str]:
    return {
        "Authorization": "Bearer gateway-secret",
        "X-Ombre-Session-Id": session_id,
    }


def test_gateway_requires_session_id(monkeypatch, test_config, bucket_mgr):
    app, _, _ = _build_service(monkeypatch, _gateway_config(test_config), bucket_mgr)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": "Bearer gateway-secret"},
            json={"model": "gateway-default-model", "messages": [{"role": "user", "content": "hi"}]},
        )

    assert response.status_code == 400
    assert "X-Ombre-Session-Id is required" in response.text


def test_gateway_forwards_without_memory_injection(monkeypatch, test_config, bucket_mgr):
    app, _, captured = _build_service(monkeypatch, _gateway_config(test_config), bucket_mgr)
    messages = [
        {"role": "system", "content": "stay concise"},
        {"role": "user", "content": "还记得樱桃键盘吗"},
    ]

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_auth_headers("sess-no-inject"),
            json={"model": "gateway-default-model", "messages": deepcopy(messages)},
        )

    assert response.status_code == 200
    forwarded = captured[0]["json"]
    assert forwarded["messages"] == messages
    joined = "\n".join(str(message.get("content", "")) for message in forwarded["messages"])
    assert "Recalled Memory" not in joined
    assert "Recent Context" not in joined
    assert "<ombre_live_context>" not in joined


def test_gateway_lists_configured_models(monkeypatch, test_config, bucket_mgr):
    cfg = _gateway_config(
        test_config,
        upstream_models=["model-a", "model-b"],
        upstream_default_model="model-a",
    )
    app, _, _ = _build_service(monkeypatch, cfg, bucket_mgr)

    with TestClient(app) as client:
        response = client.get("/v1/models", headers={"Authorization": "Bearer gateway-secret"})

    assert response.status_code == 200
    assert [item["id"] for item in response.json()["data"]] == ["model-a", "model-b"]


def test_gateway_routes_model_alias_to_upstream_model(monkeypatch, test_config, bucket_mgr):
    cfg = _gateway_config(
        test_config,
        upstream_base_url="https://upstream.example/v1",
        upstream_default_model="public-model",
        upstream_models=[{"id": "public-model", "upstream_model": "real-model"}],
    )
    app, _, captured = _build_service(monkeypatch, cfg, bucket_mgr)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_auth_headers(),
            json={"model": "public-model", "messages": [{"role": "user", "content": "hi"}]},
        )

    assert response.status_code == 200
    assert captured[0]["json"]["model"] == "real-model"


def test_gateway_retries_next_api_key_for_retryable_error(monkeypatch, test_config, bucket_mgr):
    monkeypatch.setenv("OMBRE_GATEWAY_TOKEN", "gateway-secret")
    cfg = _gateway_config(
        test_config,
        upstreams=[
            {
                "name": "main",
                "base_url": "https://upstream.example/v1",
                "default_model": "gateway-default-model",
                "api_keys": [
                    {"api_key": "bad-key", "label": "bad"},
                    {"api_key": "good-key", "label": "good"},
                ],
                "models": ["gateway-default-model"],
            }
        ],
    )
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.headers.get("Authorization"))
        if len(attempts) == 1:
            return httpx.Response(500, json={"error": {"message": "try again"}})
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
            },
        )

    app, _, _ = _build_service(monkeypatch, cfg, bucket_mgr, handler=handler)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_auth_headers(),
            json={"model": "gateway-default-model", "messages": [{"role": "user", "content": "hi"}]},
        )

    assert response.status_code == 200
    assert attempts == ["Bearer bad-key", "Bearer good-key"]


def test_gateway_adds_openai_prompt_cache_hints(monkeypatch, test_config, bucket_mgr):
    cfg = _gateway_config(
        test_config,
        prompt_cache="openai",
        prompt_cache_retention="24h",
    )
    app, _, captured = _build_service(monkeypatch, cfg, bucket_mgr)

    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_auth_headers("sess-cache"),
            json={"model": "gateway-default-model", "messages": [{"role": "user", "content": "hi"}]},
        )

    assert response.status_code == 200
    assert captured[0]["json"]["prompt_cache_key"] == "sess-cache"
    assert captured[0]["json"]["prompt_cache_retention"] == "24h"
