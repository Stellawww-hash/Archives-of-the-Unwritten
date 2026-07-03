# ============================================================
# Module: MCP Server Entry Point (server.py)
# 模块：MCP 服务器主入口
#
# Starts the Ombre Brain MCP service and registers memory
# operation tools for Claude to call.
# 启动 Ombre Brain MCP 服务，注册记忆操作工具供 Claude 调用。
#
# Core responsibilities:
# 核心职责：
#   - Initialize config, bucket manager, tagger, decay engine
#     初始化配置、记忆桶管理器、打标器、衰减引擎
#   - Expose MCP tools:
#     暴露 MCP 工具：
#       enter    — Read the current handoff entry
#       inscribe — Create a new entry
#       seek     — Search entries by keyword
#       open     — Read entries by exact ID or title
#       gather   — Collect recent entries by creation time
#
# Startup:
# 启动方式：
#   Local:  python server.py
#   Remote: OMBRE_TRANSPORT=streamable-http python server.py
#   Docker: docker-compose up
# ============================================================

import os
import sys
import random
import logging
import asyncio
import hashlib
import hmac
import json as _json_lib
import re
import secrets
import time
from base64 import b64decode
from datetime import datetime, timezone, timedelta
from urllib.parse import parse_qs, urlencode, urlparse
import httpx


# --- Ensure same-directory modules can be imported ---
# --- 确保同目录下的模块能被正确导入 ---
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcp.server.fastmcp import FastMCP

from bucket_manager import BucketManager, is_settled
from dehydrator import Dehydrator, set_prompts
from import_memory import ImportEngine
from decay_engine import DecayEngine
from identity import identity_names
from memory_edges import MemoryEdgeStore, RELATION_TYPES
from reflection_engine import ReflectionEngine
from cooccurrence_graph import get_graph
from embedding_engine import (
    content_hash as embedding_content_hash,
    embedding_settings,
    get_engine as get_embedding_engine,
)
from recall_engine import (
    SEMANTIC_DEFAULTS,
    passes_evidence,
    recall_settings,
    recall_with_fallback,
    select_recall_candidates,
    semantic_settings,
)
from utils import (
    bucket_text_for_embedding,
    count_tokens_approx,
    load_config,
    now_iso,
    setup_logging,
    strip_wikilinks,
)

# --- Load config & init logging / 加载配置 & 初始化日志 ---
config = load_config()
setup_logging(config.get("log_level", "INFO"))
logger = logging.getLogger("ombre_brain")

MEMORY_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")

# --- Initialize core components / 初始化核心组件 ---
bucket_mgr = BucketManager(config)                  # Bucket manager / 记忆桶管理器
dehydrator = Dehydrator(config)                      # Tagging API wrapper / 打标 API 包装器
set_prompts(config.get("prompts", {}))
import_engine = ImportEngine(config, bucket_mgr, dehydrator, None)  # Conversation import worker / 对话导入工作器
decay_engine = DecayEngine(config, bucket_mgr)       # Decay engine / 衰减引擎
memory_edge_store = MemoryEdgeStore(config)            # Explicit memory relationship edges / 显式记忆关系边
reflection_engine = ReflectionEngine(config)           # Reflection worker / 关系天气与关系整理
cooccurrence_graph = get_graph(config)                  # Exact co-occurrence recall graph / 精确共现召回图


def _active_config() -> dict:
    mgr_config = getattr(bucket_mgr, "config", None)
    return mgr_config if isinstance(mgr_config, dict) else config


def _active_cooccurrence_graph():
    mgr_config = getattr(bucket_mgr, "config", None)
    if not isinstance(mgr_config, dict):
        return cooccurrence_graph
    try:
        return get_graph(mgr_config)
    except Exception as e:
        logger.warning("Falling back to existing cooccurrence graph / 共现图回退到现有实例: %s", e)
        return cooccurrence_graph


# --- Create MCP server instance / 创建 MCP 服务器实例 ---
# host="0.0.0.0" so Docker container's SSE is externally reachable
# stdio mode ignores host (no network)
mcp = FastMCP(
    "Archives of the Unwritten",
    host="0.0.0.0",
    port=8000,
)


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def _split_csv(value: str | None) -> list[str]:
    if value is None:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


DEFAULT_CHATGPT_OAUTH_REDIRECT_PREFIX = "https://chatgpt.com/connector/oauth/"
DEFAULT_CLAUDE_OAUTH_REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"


class ChatGptOAuthProvider:
    def __init__(
        self,
        client_id: str = "",
        client_secret: str = "",
        access_token: str = "",
        refresh_token: str = "",
        public_base_url: str = "",
        redirect_prefix: str = DEFAULT_CHATGPT_OAUTH_REDIRECT_PREFIX,
        redirect_uris: list[str] | None = None,
        token_ttl_seconds: int = 30 * 24 * 60 * 60,
    ) -> None:
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.access_token = access_token.strip()
        self.refresh_token = refresh_token.strip()
        self.public_base_url = public_base_url.strip().rstrip("/")
        self.redirect_prefix = redirect_prefix.strip()
        raw_redirect_uris = (
            [DEFAULT_CLAUDE_OAUTH_REDIRECT_URI]
            if redirect_uris is None
            else redirect_uris
        )
        self.redirect_uris = tuple(
            uri.strip()
            for uri in raw_redirect_uris
            if uri.strip()
        )
        self.token_ttl_seconds = token_ttl_seconds
        self._codes: dict[str, tuple[str, float]] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.client_id and self.access_token)

    @property
    def token_auth_methods(self) -> list[str]:
        if self.client_secret:
            return ["client_secret_post", "client_secret_basic"]
        return ["none"]

    def external_base(self, request=None) -> str:
        if self.public_base_url:
            return self.public_base_url
        if request is not None:
            return str(request.base_url).rstrip("/")
        return ""

    def valid_client_id(self, client_id: str | None) -> bool:
        return bool(client_id) and hmac.compare_digest(client_id, self.client_id)

    def valid_client_secret(self, client_secret: str | None) -> bool:
        if not self.client_secret:
            return True
        return bool(client_secret) and hmac.compare_digest(client_secret, self.client_secret)

    def valid_redirect_uri(self, redirect_uri: str | None) -> bool:
        return bool(redirect_uri) and (
            bool(self.redirect_prefix and redirect_uri.startswith(self.redirect_prefix))
            or redirect_uri in self.redirect_uris
        )

    def create_authorization_code(self, redirect_uri: str) -> str:
        code = secrets.token_urlsafe(32)
        self._codes[code] = (redirect_uri, time.time() + 300)
        return code

    def consume_authorization_code(self, code: str | None, redirect_uri: str | None) -> bool:
        if not code:
            return False
        entry = self._codes.pop(code, None)
        if not entry:
            return False
        stored_redirect_uri, expires_at = entry
        if time.time() > expires_at:
            return False
        if redirect_uri and redirect_uri != stored_redirect_uri:
            return False
        return True

    def valid_access_token(self, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(token, self.access_token)

    def valid_refresh_token(self, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(token, self.refresh_token)


OMBRE_CHATGPT_OAUTH = ChatGptOAuthProvider(
    client_id=os.environ.get("OMBRE_CHATGPT_OAUTH_CLIENT_ID", ""),
    client_secret=os.environ.get("OMBRE_CHATGPT_OAUTH_CLIENT_SECRET", ""),
    access_token=os.environ.get("OMBRE_CHATGPT_OAUTH_ACCESS_TOKEN", ""),
    refresh_token=os.environ.get("OMBRE_CHATGPT_OAUTH_REFRESH_TOKEN", ""),
    public_base_url=os.environ.get("OMBRE_CHATGPT_OAUTH_PUBLIC_BASE_URL", ""),
    redirect_prefix=os.environ.get(
        "OMBRE_CHATGPT_OAUTH_REDIRECT_PREFIX",
        DEFAULT_CHATGPT_OAUTH_REDIRECT_PREFIX,
    ),
    redirect_uris=_split_csv(
        os.environ.get(
            "OMBRE_CHATGPT_OAUTH_REDIRECT_URIS",
            DEFAULT_CLAUDE_OAUTH_REDIRECT_URI,
        )
    ),
    token_ttl_seconds=_int_env("OMBRE_CHATGPT_OAUTH_TOKEN_TTL_SECONDS", 30 * 24 * 60 * 60),
)


def _default_oauth_protected_hosts() -> set[str]:
    raw = os.environ.get("OMBRE_CHATGPT_OAUTH_PROTECTED_HOSTS")
    hosts = set(_split_csv(raw)) if raw is not None else set()
    if raw is None and OMBRE_CHATGPT_OAUTH.public_base_url:
        host = urlparse(OMBRE_CHATGPT_OAUTH.public_base_url).hostname
        if host:
            hosts.add(host)
    return {host.lower() for host in hosts}


OMBRE_CHATGPT_OAUTH_PROTECTED_HOSTS = _default_oauth_protected_hosts()


def _oauth_public_path(path: str) -> bool:
    normalized = path.rstrip("/") or "/"
    return normalized in {
        "/oauth/authorize",
        "/oauth/token",
        "/.well-known/oauth-authorization-server",
        "/.well-known/oauth-protected-resource",
        "/.well-known/openid-configuration",
        "/mcp/oauth/authorize",
        "/mcp/oauth/token",
        "/mcp/.well-known/oauth-authorization-server",
        "/mcp/.well-known/oauth-protected-resource",
        "/mcp/.well-known/openid-configuration",
    }


def _mcp_path(path: str) -> bool:
    return path == "/mcp" or path.startswith("/mcp/")


def _bearer_token(headers: dict[str, str]) -> str | None:
    auth = headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return None
    return auth.split(" ", 1)[1].strip()


def _basic_client_credentials(headers: dict[str, str]) -> tuple[str | None, str | None]:
    auth = headers.get("authorization", "")
    if not auth.lower().startswith("basic "):
        return None, None
    try:
        decoded = b64decode(auth.split(" ", 1)[1]).decode("utf-8")
        client_id, client_secret = decoded.split(":", 1)
        return client_id, client_secret
    except Exception:
        return None, None


async def _oauth_form(request) -> dict[str, str]:
    body = await request.body()
    parsed = parse_qs(body.decode("utf-8"), keep_blank_values=True)
    return {key: values[-1] if values else "" for key, values in parsed.items()}


def _oauth_error(message: str, status_code: int = 400):
    from starlette.responses import JSONResponse
    return JSONResponse({"error": message}, status_code=status_code)


def _oauth_success_payload() -> dict:
    return {
        "access_token": OMBRE_CHATGPT_OAUTH.access_token,
        "token_type": "Bearer",
        "expires_in": OMBRE_CHATGPT_OAUTH.token_ttl_seconds,
        "refresh_token": OMBRE_CHATGPT_OAUTH.refresh_token,
        "scope": "",
    }


class OmbreChatGptOAuthMiddleware:
    def __init__(self, app, provider: ChatGptOAuthProvider, protected_hosts: set[str]) -> None:
        self.app = app
        self.provider = provider
        self.protected_hosts = {host.lower() for host in protected_hosts}

    async def __call__(self, scope, receive, send):
        if (
            scope.get("type") != "http"
            or not self.provider.enabled
            or scope.get("method") == "OPTIONS"
        ):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if _oauth_public_path(path) or not _mcp_path(path) or not self._is_protected_host(scope):
            await self.app(scope, receive, send)
            return

        headers = {
            key.decode("latin1").lower(): value.decode("latin1")
            for key, value in scope.get("headers", [])
        }
        if self.provider.valid_access_token(_bearer_token(headers)):
            await self.app(scope, receive, send)
            return

        from starlette.responses import JSONResponse
        response = JSONResponse(
            {"error": "invalid_token"},
            status_code=401,
            headers={"WWW-Authenticate": 'Bearer realm="Ombre Brain"'},
        )
        await response(scope, receive, send)

    def _is_protected_host(self, scope) -> bool:
        if not self.protected_hosts:
            return False
        host = ""
        for key, value in scope.get("headers", []):
            if key.lower() == b"host":
                host = value.decode("latin1").split(":", 1)[0].lower()
                break
        return host in self.protected_hosts


def _current_time_iso() -> str:
    return now_iso()


_dashboard_sessions: dict[str, float] = {}


def _dashboard_auth_file() -> str:
    state_dir = config.get("state_dir") or os.path.join(
        os.path.dirname(os.path.abspath(config.get("buckets_dir", "buckets"))),
        "state",
    )
    return os.path.join(state_dir, ".dashboard_auth.json")


def _load_dashboard_password_hash() -> str | None:
    try:
        path = _dashboard_auth_file()
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = _json_lib.load(f)
            return data.get("password_hash")
    except Exception:
        logger.warning("Failed to load dashboard auth file", exc_info=True)
    return None


def _save_dashboard_password_hash(password: str) -> None:
    salt = secrets.token_hex(16)
    digest = hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()
    path = _dashboard_auth_file()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        _json_lib.dump({"password_hash": f"{salt}:{digest}"}, f)


def _verify_dashboard_hash(password: str, stored: str) -> bool:
    if ":" not in stored:
        return False
    salt, digest = stored.split(":", 1)
    current = hashlib.sha256(f"{salt}:{password}".encode("utf-8")).hexdigest()
    return hmac.compare_digest(digest, current)


def _dashboard_setup_needed() -> bool:
    if os.environ.get("OMBRE_DASHBOARD_PASSWORD", ""):
        return False
    return _load_dashboard_password_hash() is None


# 登录态持久化到 state 目录：服务重启不掉登录，手机上输一次密码就够了。
_SESSION_TTL_SECONDS = 86400 * 90


def _dashboard_sessions_file() -> str:
    return os.path.join(
        os.path.dirname(_dashboard_auth_file()), ".dashboard_sessions.json")


def _load_dashboard_sessions() -> dict[str, float]:
    try:
        path = _dashboard_sessions_file()
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = _json_lib.load(f)
            now = time.time()
            return {
                t: e for t, e in data.items()
                if isinstance(e, (int, float)) and e > now
            }
    except Exception:
        logger.warning("Failed to load dashboard sessions file", exc_info=True)
    return {}


def _save_dashboard_sessions() -> None:
    try:
        path = _dashboard_sessions_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        now = time.time()
        live = {t: e for t, e in _dashboard_sessions.items() if e > now}
        with open(path, "w", encoding="utf-8") as f:
            _json_lib.dump(live, f)
    except Exception:
        logger.warning("Failed to save dashboard sessions file", exc_info=True)


_dashboard_sessions.update(_load_dashboard_sessions())


@mcp.custom_route("/oauth/authorize", methods=["GET"])
@mcp.custom_route("/mcp/oauth/authorize", methods=["GET"])
async def chatgpt_oauth_authorize(request):
    from starlette.responses import RedirectResponse

    if not OMBRE_CHATGPT_OAUTH.enabled:
        return _oauth_error("oauth_not_configured", 404)

    params = request.query_params
    client_id = params.get("client_id")
    redirect_uri = params.get("redirect_uri")
    response_type = params.get("response_type")
    state = params.get("state")

    if response_type != "code":
        return _oauth_error("unsupported_response_type")
    if not OMBRE_CHATGPT_OAUTH.valid_client_id(client_id):
        return _oauth_error("invalid_client", 401)
    if not OMBRE_CHATGPT_OAUTH.valid_redirect_uri(redirect_uri):
        return _oauth_error("invalid_redirect_uri")

    code = OMBRE_CHATGPT_OAUTH.create_authorization_code(redirect_uri)
    query = {"code": code}
    if state:
        query["state"] = state
    separator = "&" if "?" in redirect_uri else "?"
    return RedirectResponse(url=f"{redirect_uri}{separator}{urlencode(query)}", status_code=302)


@mcp.custom_route("/oauth/token", methods=["POST"])
@mcp.custom_route("/mcp/oauth/token", methods=["POST"])
async def chatgpt_oauth_token(request):
    if not OMBRE_CHATGPT_OAUTH.enabled:
        return _oauth_error("oauth_not_configured", 404)

    form = await _oauth_form(request)
    basic_client_id, basic_client_secret = _basic_client_credentials(request.headers)
    client_id = basic_client_id or form.get("client_id")
    client_secret = basic_client_secret or form.get("client_secret")

    if not OMBRE_CHATGPT_OAUTH.valid_client_id(client_id):
        return _oauth_error("invalid_client", 401)
    if not OMBRE_CHATGPT_OAUTH.valid_client_secret(client_secret):
        return _oauth_error("invalid_client", 401)

    grant_type = form.get("grant_type")
    if grant_type == "authorization_code":
        if not OMBRE_CHATGPT_OAUTH.consume_authorization_code(form.get("code"), form.get("redirect_uri")):
            return _oauth_error("invalid_grant")
    elif grant_type == "refresh_token":
        if not OMBRE_CHATGPT_OAUTH.valid_refresh_token(form.get("refresh_token")):
            return _oauth_error("invalid_grant")
    else:
        return _oauth_error("unsupported_grant_type")

    from starlette.responses import JSONResponse
    return JSONResponse(_oauth_success_payload())


def _oauth_server_metadata(request) -> dict:
    base = OMBRE_CHATGPT_OAUTH.external_base(request)
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": OMBRE_CHATGPT_OAUTH.token_auth_methods,
    }


@mcp.custom_route("/.well-known/oauth-authorization-server", methods=["GET"])
@mcp.custom_route("/.well-known/openid-configuration", methods=["GET"])
@mcp.custom_route("/mcp/.well-known/oauth-authorization-server", methods=["GET"])
@mcp.custom_route("/mcp/.well-known/openid-configuration", methods=["GET"])
async def chatgpt_oauth_metadata(request):
    from starlette.responses import JSONResponse

    if not OMBRE_CHATGPT_OAUTH.enabled:
        return _oauth_error("oauth_not_configured", 404)
    return JSONResponse(_oauth_server_metadata(request))


@mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
@mcp.custom_route("/mcp/.well-known/oauth-protected-resource", methods=["GET"])
async def chatgpt_oauth_resource_metadata(request):
    from starlette.responses import JSONResponse

    if not OMBRE_CHATGPT_OAUTH.enabled:
        return _oauth_error("oauth_not_configured", 404)
    base = OMBRE_CHATGPT_OAUTH.external_base(request)
    return JSONResponse(
        {
            "resource": f"{base}/mcp",
            "authorization_servers": [base],
            "bearer_methods_supported": ["header"],
        }
    )


def _verify_dashboard_password(password: str) -> bool:
    env_password = os.environ.get("OMBRE_DASHBOARD_PASSWORD", "")
    if env_password:
        return hmac.compare_digest(password, env_password)
    stored = _load_dashboard_password_hash()
    return bool(stored and _verify_dashboard_hash(password, stored))


def _create_dashboard_session() -> str:
    token = secrets.token_urlsafe(32)
    _dashboard_sessions[token] = time.time() + _SESSION_TTL_SECONDS
    _save_dashboard_sessions()
    return token


def _dashboard_authenticated(request) -> bool:
    token = request.cookies.get("ombre_session")
    if not token:
        return False
    expiry = _dashboard_sessions.get(token)
    if expiry is None or time.time() > expiry:
        if _dashboard_sessions.pop(token, None) is not None:
            _save_dashboard_sessions()
        return False
    return True


def _require_dashboard_auth(request):
    from starlette.responses import JSONResponse
    if _dashboard_authenticated(request):
        return None
    return JSONResponse(
        {"error": "unauthorized", "setup_needed": _dashboard_setup_needed()},
        status_code=401,
    )


def _dashboard_login_response():
    from starlette.responses import JSONResponse
    token = _create_dashboard_session()
    response = JSONResponse({"ok": True})
    response.set_cookie(
        "ombre_session",
        token,
        httponly=True,
        samesite="lax",
        max_age=_SESSION_TTL_SECONDS,
    )
    return response


def _memory_write_token() -> str:
    return (
        os.environ.get("OMBRE_MEMORY_WRITE_TOKEN")
        or os.environ.get("OMBRE_GATEWAY_TOKEN")
        or str(config.get("gateway", {}).get("token") or "")
    )


def _authorized_memory_write(request) -> bool:
    token = _memory_write_token()
    if not token:
        return False

    candidates = []
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        candidates.append(auth.split(" ", 1)[1].strip())
    for header_name in ("x-ombre-token", "x-api-key"):
        value = request.headers.get(header_name)
        if value:
            candidates.append(value.strip())
    return any(hmac.compare_digest(candidate, token) for candidate in candidates)


def _string_list(value, default: list[str]) -> list[str]:
    if value is None:
        return default
    if isinstance(value, str):
        items = [item.strip() for item in value.split(",")]
    elif isinstance(value, list):
        items = [str(item).strip() for item in value]
    else:
        items = [str(value).strip()]
    return [item for item in items if item] or default


def _float_between(value, default: float, low: float = 0.0, high: float = 1.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _int_between(value, default: int, low: int = 1, high: int = 10) -> int:
    try:
        number = int(float(value))
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _bool_value(value, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _settled_from_body(body: dict, default: bool = False) -> bool:
    if not isinstance(body, dict):
        return default
    for key in ("settled", "resolved", "internalized", "digested"):
        if key in body:
            return _bool_value(body.get(key), default)
    return default


def _with_settled_alias(payload: dict, metadata: dict) -> dict:
    settled = is_settled(metadata)
    payload["settled"] = settled
    payload["resolved"] = settled
    return payload


def _identity() -> dict:
    return identity_names(config)


def _ai_author_name() -> str:
    return _identity()["ai_name"]


def _dashboard_author_name() -> str:
    return _identity()["user_name"]


def _anchor_config() -> tuple[int, float]:
    anchor_cfg = config.get("anchor", {}) if isinstance(config.get("anchor", {}), dict) else {}
    max_count = _int_between(anchor_cfg.get("max_count"), 12, 1, 200)
    try:
        min_age_hours = float(anchor_cfg.get("min_age_hours", 24))
    except (TypeError, ValueError):
        min_age_hours = 24.0
    return max_count, max(0.0, min_age_hours)


def _bucket_age_hours(bucket: dict) -> float | None:
    created = bucket.get("metadata", {}).get("created", "")
    if not created:
        return None
    try:
        parsed = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)).total_seconds() / 3600)


async def _can_mark_anchor(bucket_id: str, bucket: dict) -> tuple[bool, str]:
    max_count, min_age_hours = _anchor_config()
    age_hours = _bucket_age_hours(bucket)
    if age_hours is not None and age_hours < min_age_hours:
        return (
            False,
            f"这条记忆还太新，anchor 至少等待 {min_age_hours:g} 小时后再标记。",
        )
    all_buckets = await bucket_mgr.list_all(include_archive=True)
    anchor_count = sum(
        1
        for b in all_buckets
        if b["id"] != bucket_id and b.get("metadata", {}).get("anchor")
    )
    if anchor_count >= max_count:
        return False, f"anchor 名额已满（{max_count} 条）。请先取消一条旧 anchor。"
    return True, ""


def _select_anchor_buckets(all_buckets: list[dict], limit: int = 2) -> list[dict]:
    limit = _int_between(limit, 2, 0, 12)
    if limit <= 0:
        return []
    anchors = [
        b for b in all_buckets
        if b.get("metadata", {}).get("anchor")
        and not b.get("metadata", {}).get("pinned")
        and not b.get("metadata", {}).get("protected")
        and b.get("metadata", {}).get("type") not in {"permanent", "feel"}
    ]
    anchors.sort(
        key=lambda b: (
            int(b.get("metadata", {}).get("importance", 5)),
            decay_engine.calculate_score(b.get("metadata", {})),
            b.get("metadata", {}).get("updated_at") or b.get("metadata", {}).get("created", ""),
        ),
        reverse=True,
    )
    return anchors[:limit]


def _bucket_read_payload(bucket: dict) -> dict:
    meta = bucket.get("metadata", {})
    fields = [
        "id",
        "name",
        "type",
        "domain",
        "tags",
        "importance",
        "valence",
        "arousal",
        "model_valence",
        "pinned",
        "protected",
        "settled",
        "anchor",
        "highlight",
        "source",
        "summary",
        "raw_source",
        "source_excerpt",
        "event_time",
        "created_by",
        "kind",
        "original_type",
        "trashed_at",
        "confidence",
        "period",
        "date",
        "created",
        "updated_at",
        "last_active",
        "activation_count",
    ]
    return {
        "id": bucket["id"],
        "metadata": _with_settled_alias({key: meta.get(key) for key in fields if key in meta}, meta),
        "content": strip_wikilinks(bucket.get("content", "")),
        "score": decay_engine.calculate_score(meta),
    }


def _queue_memory_enrichment(bucket_id: str, *, force: bool = False) -> None:
    if not bucket_id:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(_enrich_memory_async(bucket_id, force=force))


async def _enrich_memory_async(bucket_id: str, *, force: bool = False) -> None:
    try:
        result = await reflection_engine.enrich_bucket(
            bucket_id,
            bucket_mgr,
            memory_edge_store,
            force=force,
        )
        logger.debug("Memory enrichment complete / 记忆关系补全完成: %s", result)
    except Exception as e:
        logger.warning("Memory enrichment failed / 记忆关系补全失败: %s: %s", bucket_id, e)


# =============================================================
# /health endpoint: lightweight keepalive
# 轻量保活接口
# For Cloudflare Tunnel or reverse proxy to ping, preventing idle timeout
# 供 Cloudflare Tunnel 或反代定期 ping，防止空闲超时断连
# =============================================================
@mcp.custom_route("/", methods=["GET"])
async def root_redirect(request):
    from starlette.responses import RedirectResponse
    return RedirectResponse(url="/dashboard")


@mcp.custom_route("/auth/status", methods=["GET"])
async def auth_status(request):
    from starlette.responses import JSONResponse
    return JSONResponse(
        {
            "authenticated": _dashboard_authenticated(request),
            "setup_needed": _dashboard_setup_needed(),
            "identity": {
                "ai_name": _ai_author_name(),
                "user_name": _dashboard_author_name(),
            },
        }
    )


@mcp.custom_route("/auth/setup", methods=["POST"])
async def auth_setup(request):
    from starlette.responses import JSONResponse
    if not _dashboard_setup_needed():
        return JSONResponse({"error": "already configured"}, status_code=400)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    password = str(body.get("password") or "").strip()
    if len(password) < 6:
        return JSONResponse({"error": "password must be at least 6 characters"}, status_code=400)
    _save_dashboard_password_hash(password)
    return _dashboard_login_response()


@mcp.custom_route("/auth/login", methods=["POST"])
async def auth_login(request):
    from starlette.responses import JSONResponse
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    password = str(body.get("password") or "")
    if _verify_dashboard_password(password):
        return _dashboard_login_response()
    return JSONResponse({"error": "password rejected"}, status_code=401)


@mcp.custom_route("/auth/logout", methods=["POST"])
async def auth_logout(request):
    from starlette.responses import JSONResponse
    token = request.cookies.get("ombre_session")
    if token:
        if _dashboard_sessions.pop(token, None) is not None:
            _save_dashboard_sessions()
    response = JSONResponse({"ok": True})
    response.delete_cookie("ombre_session")
    return response


@mcp.custom_route("/health", methods=["GET"])
async def health_check(request):
    from starlette.responses import JSONResponse
    try:
        stats = await bucket_mgr.get_stats()
        return JSONResponse({
            "status": "ok",
            "buckets": stats["permanent_count"] + stats["dynamic_count"],
            "decay_engine": "running" if decay_engine.is_running else "stopped",
            "memory_edges": len(memory_edge_store.list_edges()),
            "reflection": {
                "enabled": reflection_engine.enabled,
                "auto_enabled": reflection_engine.auto_enabled,
                "model": reflection_engine.model,
                "api_ready": bool(reflection_engine.api_key),
            },
        })
    except Exception as e:
        return JSONResponse({"status": "error", "detail": str(e)}, status_code=500)


# =============================================================
# /breath-hook endpoint: Dedicated hook for SessionStart
# 会话启动专用挂载点
# =============================================================
@mcp.custom_route("/breath-hook", methods=["GET"])
async def breath_hook(request):
    from starlette.responses import PlainTextResponse
    try:
        all_buckets = await bucket_mgr.list_all(include_archive=False)
        # pinned
        pinned = [b for b in all_buckets if b["metadata"].get("pinned") or b["metadata"].get("protected")]
        # top unsettled by score
        unsettled = [b for b in all_buckets
                      if not is_settled(b["metadata"])
                      and b["metadata"].get("type") not in ("permanent", "feel")
                      and not b["metadata"].get("anchor", False)
                      and not b["metadata"].get("pinned")
                      and not b["metadata"].get("protected")]
        scored = sorted(unsettled, key=lambda b: decay_engine.calculate_score(b["metadata"]), reverse=True)
        anchors = _select_anchor_buckets(all_buckets, limit=2)

        parts = []
        surfaced_for_stats = []
        token_budget = 10000
        for b in pinned:
            content = _memory_recall_content(b, max_chars=1800)
            entry = f"📌 [核心准则] [bucket_id:{b['id']}] {content}"
            parts.append(entry)
            surfaced_for_stats.append(b)
            token_budget -= count_tokens_approx(entry)

        for b in anchors:
            if token_budget <= 0:
                break
            content = _memory_recall_content(b, max_chars=1800)
            entry = f"⚓ [长期锚点] [bucket_id:{b['id']}] {content}"
            entry_tokens = count_tokens_approx(entry)
            if entry_tokens > token_budget:
                break
            parts.append(entry)
            surfaced_for_stats.append(b)
            token_budget -= entry_tokens

        # Diversity: top-1 fixed + shuffle rest from top-20
        candidates = list(scored)
        if len(candidates) > 1:
            top1 = [candidates[0]]
            pool = candidates[1:min(20, len(candidates))]
            random.shuffle(pool)
            candidates = top1 + pool + candidates[min(20, len(candidates)):]
        # Hard cap: max 20 surfacing buckets in hook
        candidates = candidates[:20]

        for b in candidates:
            if token_budget <= 0:
                break
            content = _memory_recall_content(b, max_chars=1800)
            entry = f"[bucket_id:{b['id']}] {content}"
            entry_tokens = count_tokens_approx(entry)
            if entry_tokens > token_budget:
                break
            parts.append(entry)
            surfaced_for_stats.append(b)
            token_budget -= entry_tokens

        if not parts:
            return PlainTextResponse("")
        bucket_mgr.record_surfacing(surfaced_for_stats)
        return PlainTextResponse("[Ombre Brain - 记忆浮现]\n" + "\n---\n".join(parts))
    except Exception as e:
        logger.warning(f"Breath hook failed: {e}")
        return PlainTextResponse("")


# =============================================================
# Internal helper: merge-or-create
# 内部辅助：检查是否可合并，可以则合并，否则新建
# Shared helper for legacy write paths.
# =============================================================
def _bucket_days_since_last_active(meta: dict) -> float:
    parsed = bucket_mgr._parse_iso_datetime(meta.get("last_active") or meta.get("created"))
    if parsed is None:
        return 9999.0
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return max(0.0, (now - parsed).total_seconds() / 86400)


def _format_readonly_related_memory(bucket: dict) -> str:
    meta = bucket.get("metadata", {})
    labels = []
    if meta.get("type") == "archived":
        labels.append("归档")
    if is_settled(meta):
        labels.append("Settled")
    state = f" ({', '.join(labels)})" if labels else ""
    preview = _memory_recall_content(bucket).replace("\n", " ").strip()
    if len(preview) > 220:
        preview = preview[:220].rstrip() + "..."
    return (
        "\n旧记忆(只读，不触碰): "
        f"[{meta.get('name', bucket['id'])}] [bucket_id:{bucket['id']}]{state}\n"
        f"{preview}"
    )


def _bucket_text_for_embedding(bucket: dict) -> str:
    return strip_wikilinks(bucket.get("content", "")).strip()


def _memory_content(bucket: dict, max_chars: int = 0) -> str:
    content = strip_wikilinks(str(bucket.get("content", "") or "")).strip()
    if max_chars and len(content) > max_chars:
        return content[:max_chars].rstrip() + "..."
    return content


def _memory_recall_content(bucket: dict, max_chars: int = 0) -> str:
    meta = bucket.get("metadata", {}) or {}
    content = str(meta.get("summary") or "").strip() or _memory_content(bucket)
    content = strip_wikilinks(content).strip()
    if max_chars and len(content) > max_chars:
        return content[:max_chars].rstrip() + "..."
    return content


def _memory_item(
    bucket: dict,
    *,
    max_chars: int = 0,
    score: float | None = None,
    recall: bool = False,
) -> dict:
    meta = bucket.get("metadata", {}) or {}
    content_getter = _memory_recall_content if recall else _memory_content
    item = {
        "id": bucket.get("id"),
        "title": meta.get("name", bucket.get("id")),
        "type": meta.get("type", "dynamic"),
        "kind": meta.get("kind"),
        "tags": meta.get("tags", []) or [],
        "importance": meta.get("importance", 5),
        "created": meta.get("created", ""),
        "updated_at": meta.get("updated_at", ""),
        "content": content_getter(bucket, max_chars=max_chars),
    }
    for key in ("domain", "valence", "arousal", "settled", "pinned", "protected", "anchor", "source", "period", "date"):
        if key in meta:
            item[key] = meta.get(key)
    item["settled"] = is_settled(meta)
    item["resolved"] = item["settled"]
    if score is not None:
        item["score"] = round(float(score), 4)
    return item


def _has_tag(bucket: dict, tag: str) -> bool:
    meta = bucket.get("metadata", {}) or {}
    return tag in {str(item).lower() for item in meta.get("tags", []) or []}


def _is_wake_context_bucket(bucket: dict) -> bool:
    meta = bucket.get("metadata", {}) or {}
    return (
        str(meta.get("kind") or "").lower() == "wake_context"
        or _has_tag(bucket, "wake_context")
        or _has_tag(bucket, "session_context")
    )


async def _active_wake_contexts() -> list[dict]:
    all_buckets = await bucket_mgr.list_all(include_archive=False)
    contexts = [
        bucket for bucket in all_buckets
        if _is_wake_context_bucket(bucket)
        and not is_settled(bucket.get("metadata", {}))
    ]
    contexts.sort(key=lambda item: item.get("metadata", {}).get("created", ""), reverse=True)
    return contexts


async def _retire_other_wake_contexts(keep_id: str = "") -> None:
    for bucket in await _active_wake_contexts():
        bucket_id = bucket.get("id")
        if not bucket_id or bucket_id == keep_id:
            continue
        try:
            await bucket_mgr.update(bucket_id, settled=True)
        except Exception as exc:
            logger.warning("Failed to retire wake context / 接续条沉底失败: %s: %s", bucket_id, exc)


def _normalize_memory_keys(keys) -> list[str]:
    if isinstance(keys, (list, tuple, set)):
        raw = [str(item or "").strip() for item in keys]
    else:
        raw = re.split(r"[\n,，;；]+", str(keys or ""))
    out = []
    seen = set()
    for item in raw:
        item = str(item or "").strip()
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


async def _find_exact_buckets(keys) -> tuple[list[dict], list[str]]:
    lookup = _normalize_memory_keys(keys)
    if not lookup:
        return [], []
    all_buckets = await bucket_mgr.list_all(include_archive=True)
    by_id = {str(bucket.get("id")): bucket for bucket in all_buckets if bucket.get("id")}
    by_title: dict[str, list[dict]] = {}
    for bucket in all_buckets:
        title = str(bucket.get("metadata", {}).get("name") or "").strip()
        if title:
            by_title.setdefault(title, []).append(bucket)

    found = []
    missing = []
    seen_ids = set()
    for key in lookup:
        matches = []
        if key in by_id:
            matches = [by_id[key]]
        else:
            matches = by_title.get(key, [])
        if not matches:
            missing.append(key)
            continue
        for bucket in matches:
            bucket_id = bucket.get("id")
            if bucket_id in seen_ids:
                continue
            seen_ids.add(bucket_id)
            found.append(bucket)
    return found, missing


async def _find_readonly_related_bucket(
    content: str,
    *,
    exclude_ids: set[str] | None = None,
) -> dict | None:
    exclude_ids = exclude_ids or set()

    try:
        active_config = _active_config()
        min_evidence = str(recall_settings(active_config).get("min_evidence", "medium"))
        all_buckets = await bucket_mgr.list_all(include_archive=False)
        scored, debug = await recall_with_fallback(
            query=content,
            buckets=all_buckets,
            bucket_mgr=bucket_mgr,
            graph=_active_cooccurrence_graph(),
            config=active_config,
            limit=8,
            exclude_ids=exclude_ids,
            include_archive=False,
            gate_min_evidence=min_evidence,
        )
    except Exception as e:
        logger.warning(f"Related old memory exact lookup failed / 相关旧记忆精确查找失败: {e}")
        return None

    ranked = []
    for item in scored:
        # 自动挂关联是系统主动注入，弱证据宁可不挂（宁缺毋滥）
        if not passes_evidence(item, min_evidence):
            continue
        bucket = {**item["bucket"], "_related_score": float(item.get("score", 0.0)) * 100.0}
        meta = bucket.get("metadata", {})
        if bucket.get("id") in exclude_ids:
            continue
        if meta.get("type") == "feel":
            continue
        ranked.append(bucket)

    if not ranked:
        logger.debug(
            "No readonly related memory found | reason=%s terms=%s matched_nodes=%s",
            debug.get("reason"),
            debug.get("terms"),
            debug.get("matched_nodes"),
        )

    ranked.sort(
        key=lambda item: (
            item.get("_related_score", 0.0),
            _bucket_days_since_last_active(item.get("metadata", {})),
        ),
        reverse=True,
    )
    return ranked[0] if ranked else None


def _bucket_needs_memory_enrichment(bucket: dict) -> bool:
    meta = bucket.get("metadata", {}) if isinstance(bucket, dict) else {}
    if meta.get("type") == "feel" or meta.get("protected"):
        return False
    try:
        confidence = float(meta.get("confidence", 0.0) or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    return confidence <= 0.0


async def _backfill_memory_enrichment(
    limit: int | None = None,
    *,
    bucket_mgr_arg=None,
    reflection_engine_arg=None,
    edge_store_arg=None,
) -> dict:
    mgr = bucket_mgr_arg or bucket_mgr
    engine = reflection_engine_arg or reflection_engine
    edge_store = edge_store_arg or memory_edge_store
    reflection_cfg = config.get("reflection", {}) if isinstance(config.get("reflection", {}), dict) else {}
    default_limit = _int_between(reflection_cfg.get("enrich_backfill_limit"), 5, 0, 50)
    limit = _int_between(limit, default_limit, 0, 50)
    if limit <= 0:
        return {"processed": 0, "ids": [], "errors": []}

    try:
        all_buckets = await mgr.list_all(include_archive=False)
    except Exception as e:
        logger.warning("Memory enrichment backfill list failed / enrich 补跑列桶失败: %s", e)
        return {"processed": 0, "ids": [], "errors": [str(e)]}

    candidates = [bucket for bucket in all_buckets if _bucket_needs_memory_enrichment(bucket)]
    candidates.sort(
        key=lambda item: item.get("metadata", {}).get("updated_at") or item.get("metadata", {}).get("created", ""),
        reverse=True,
    )

    processed: list[str] = []
    errors: list[str] = []
    for bucket in candidates[:limit]:
        bucket_id = bucket.get("id")
        if not bucket_id:
            continue
        try:
            await engine.enrich_bucket(
                bucket_id,
                mgr,
                edge_store,
                force=True,
            )
            processed.append(bucket_id)
        except Exception as e:
            logger.warning("Memory enrichment backfill failed / enrich 补跑失败: %s: %s", bucket_id, e)
            errors.append(f"{bucket_id}: {e}")
    return {"processed": len(processed), "ids": processed, "errors": errors}


async def enrich_backfill(limit: int = 10) -> dict:
    """后台补跑缺失的 tags/confidence/memory_edges；主要用于 enrich_on_write 曾经超时或关闭后的修复。"""
    return await _backfill_memory_enrichment(limit=limit)


async def _ensure_decay_engine_started_for_transport(transport_name: str) -> None:
    if transport_name not in ("sse", "streamable-http"):
        return
    try:
        await decay_engine.ensure_started()
    except Exception as e:
        logger.warning("Decay engine startup failed / 衰减引擎启动失败: %s", e)


async def _merge_or_create(
    content: str,
    tags: list,
    importance: int,
    domain: list,
    valence: float,
    arousal: float,
    name: str = "",
    *,
    allow_merge: bool = True,
) -> tuple[str, str, bool, dict | None]:
    """Check for a similar bucket, merge when allowed, otherwise create."""
    try:
        existing = await bucket_mgr.search(
            content,
            limit=1,
            domain_filter=domain or None,
            include_archive=False,
        )
    except Exception as e:
        logger.warning(f"Search for merge failed, creating new / 合并搜索失败，新建: {e}")
        existing = []

    related_bucket = await _find_readonly_related_bucket(content)

    if allow_merge and existing and existing[0].get("score", 0) > config.get("merge_threshold", 75):
        bucket = existing[0]
        if not (
            bucket["metadata"].get("pinned")
            or bucket["metadata"].get("protected")
            or bucket["metadata"].get("type") == "feel"
        ):
            try:
                merged = await dehydrator.merge(bucket["content"], content)
                old_v = bucket["metadata"].get("valence", 0.5)
                old_a = bucket["metadata"].get("arousal", 0.3)
                merged_valence = round((old_v + valence) / 2, 2)
                merged_arousal = round((old_a + arousal) / 2, 2)
                await bucket_mgr.update(
                    bucket["id"],
                    content=merged,
                    tags=list(set(bucket["metadata"].get("tags", []) + tags)),
                    importance=max(bucket["metadata"].get("importance", 5), importance),
                    domain=list(set(bucket["metadata"].get("domain", []) + domain)),
                    valence=merged_valence,
                    arousal=merged_arousal,
                )
                return bucket["id"], bucket["metadata"].get("name", bucket["id"]), True, related_bucket
            except Exception as e:
                logger.warning(f"Merge failed, creating new / 合并失败，新建: {e}")

    bucket_id = await bucket_mgr.create(
        content=content,
        tags=tags,
        importance=importance,
        domain=domain,
        valence=valence,
        arousal=arousal,
        name=name or None,
    )
    return bucket_id, name or bucket_id, False, related_bucket


async def _build_mcp_related_memory_block(
    seed_buckets: list[dict],
    all_buckets: list[dict] | None,
    token_budget: int,
    limit_per_source: int,
    min_confidence: float,
) -> str:
    if token_budget <= 0 or not seed_buckets:
        return ""

    limit_per_source = _int_between(limit_per_source, 1, 0, 5)
    min_confidence = _float_between(min_confidence, 0.55, 0.0, 1.0)
    if limit_per_source <= 0:
        return ""

    source_ids = [bucket["id"] for bucket in seed_buckets if bucket.get("id")]
    source_set = set(source_ids)
    if not source_ids:
        return ""

    if all_buckets is None:
        try:
            all_buckets = await bucket_mgr.list_all(include_archive=False)
        except Exception as e:
            logger.warning(f"Failed to list buckets for related memory / 关联记忆列桶失败: {e}")
            all_buckets = []

    bucket_map = {bucket["id"]: bucket for bucket in all_buckets if bucket.get("id")}
    edges = memory_edge_store.related_edges(
        source_ids,
        min_confidence=min_confidence,
        limit_per_source=limit_per_source,
    )

    parts = []
    seen_targets = set()
    remaining = token_budget
    for edge in edges:
        target_id = edge.get("target")
        if not target_id or target_id in source_set or target_id in seen_targets:
            continue

        target = bucket_map.get(target_id)
        if not target:
            continue
        meta = target.get("metadata", {})
        if meta.get("type") == "feel":
            continue

        try:
            content = _memory_recall_content(target, max_chars=1800)
            arrow = "<-" if edge.get("direction") == "incoming" else "->"
            confidence = edge.get("confidence", 0.0)
            relation_type = edge.get("relation_type", "relates_to")
            reason = edge.get("reason") or relation_type
            block = (
                f"[{edge.get('source')} {arrow} {target_id}] "
                f"[{relation_type}, confidence={confidence}] {reason}\n"
                f"[bucket_id:{target_id}] {content}"
            )
            block_tokens = count_tokens_approx(block)
            if block_tokens > remaining:
                break
            parts.append(block)
            seen_targets.add(target_id)
            remaining -= block_tokens
            if remaining <= 0:
                break
        except Exception as e:
            logger.warning(f"Failed to build related memory block / 关联记忆构建失败: {e}")
            continue

    return "\n---\n".join(parts)


@mcp.tool(name="enter")
async def enter() -> dict:
    """Use this to read the current handoff entry."""
    all_buckets = await bucket_mgr.list_all(include_archive=False)
    contexts = await _active_wake_contexts()
    current = contexts[0] if contexts else None
    current_id = current.get("id") if current else ""
    wake_ids = {bucket.get("id") for bucket in contexts if bucket.get("id")}

    core_candidates = [
        bucket for bucket in all_buckets
        if bucket.get("id") not in wake_ids
        and (
            bucket.get("metadata", {}).get("pinned")
            or bucket.get("metadata", {}).get("protected")
        )
    ]
    protected = [
        bucket for bucket in core_candidates
        if bucket.get("metadata", {}).get("protected")
    ]
    pinned = [
        bucket for bucket in core_candidates
        if bucket.get("metadata", {}).get("pinned")
        and not bucket.get("metadata", {}).get("protected")
    ]
    protected.sort(
        key=lambda bucket: decay_engine.calculate_score(bucket.get("metadata", {})),
        reverse=True,
    )
    pinned.sort(
        key=lambda bucket: (
            int(bucket.get("metadata", {}).get("importance", 5)),
            decay_engine.calculate_score(bucket.get("metadata", {})),
            bucket.get("metadata", {}).get("updated_at") or bucket.get("metadata", {}).get("created", ""),
        ),
        reverse=True,
    )
    core = (protected + pinned)[:3]

    anchor_pool = [
        bucket for bucket in all_buckets
        if bucket.get("id") not in wake_ids
    ]
    anchors = _select_anchor_buckets(anchor_pool, limit=2)

    if current_id:
        await _retire_other_wake_contexts(keep_id=current_id)
        try:
            await bucket_mgr.update(current_id, settled=True)
        except Exception as exc:
            logger.warning("Failed to retire current wake context / 当前接续条沉底失败: %s: %s", current_id, exc)

    handoff = _memory_item(current, recall=True) if current else None
    payload = {"status": "ok" if (handoff or core or anchors) else "empty"}
    if handoff:
        payload["handoff"] = handoff
    if core:
        payload["core"] = [_memory_item(bucket, recall=True) for bucket in core]
    if anchors:
        payload["anchors"] = [_memory_item(bucket, recall=True) for bucket in anchors]
    bucket_mgr.record_surfacing([bucket for bucket in ([current] if current else []) + core + anchors if bucket])
    return payload


@mcp.tool(name="inscribe")
async def inscribe(
    content: str,
    importance: int = 5,
    tags: str = "",
    permanent: bool = False,
    followup: bool = False,
    feeling: bool = False,
    sourced_feeling: bool = False,
    wake_context: bool = False,
) -> dict:
    """Create a new entry. Provide the body text; optionally set importance, up to three tags, and applicable structural flags."""
    await decay_engine.ensure_started()
    content = str(content or "").strip()
    if not content:
        return {"status": "error", "error": "empty content"}

    importance = _int_between(importance, 5, 1, 10)
    user_tags = [tag.strip() for tag in re.split(r"[，,、;；\s]+", str(tags or "")) if tag.strip()][:3]
    permanent = _bool_value(permanent, False)
    followup = _bool_value(followup, False)
    feeling = _bool_value(feeling, False) or _bool_value(sourced_feeling, False)
    sourced_feeling = _bool_value(sourced_feeling, False)
    wake_context = _bool_value(wake_context, False)

    # If the three core switches all fire, fall back to a normal dynamic memory.
    if permanent and followup and feeling:
        permanent = False
        followup = False
        feeling = False
        sourced_feeling = False

    try:
        analysis = await dehydrator.analyze(content)
    except Exception as exc:
        logger.warning("Auto-tagging failed, using defaults / 自动打标失败: %s", exc)
        analysis = {
            "domain": ["未分类"],
            "valence": 0.5,
            "arousal": 0.3,
            "tags": [],
            "suggested_name": "",
        }

    domain = analysis.get("domain") or ["未分类"]
    valence = _float_between(analysis.get("valence"), 0.5)
    arousal = _float_between(analysis.get("arousal"), 0.3)
    suggested_name = str(analysis.get("suggested_name") or "").strip()
    auto_tags = [str(tag).strip() for tag in (analysis.get("tags") or []) if str(tag).strip()]
    final_tags = list(dict.fromkeys(user_tags + auto_tags))

    bucket_type = "dynamic"
    pinned = False
    extra_metadata = {}
    if wake_context:
        final_tags = list(dict.fromkeys(["wake_context"] + final_tags))
        extra_metadata["kind"] = "wake_context"
        domain = ["接续"]
    elif feeling:
        bucket_type = "feel"
        final_tags = list(dict.fromkeys(["feeling", "sourced_feeling" if sourced_feeling else "whisper"] + final_tags))
        extra_metadata["kind"] = "sourced_feeling" if sourced_feeling else "floating_feeling"
        domain = ["感受"]
    elif permanent:
        bucket_type = "permanent"
        pinned = True
        importance = 10
        final_tags = list(dict.fromkeys(["core"] + final_tags))
        extra_metadata["kind"] = "core"
    elif followup:
        final_tags = list(dict.fromkeys(["followup", "todo"] + final_tags))
        extra_metadata["kind"] = "followup"
    else:
        extra_metadata["kind"] = "memory"

    if wake_context:
        await _retire_other_wake_contexts()

    bucket_id = await bucket_mgr.create(
        content=content,
        tags=final_tags,
        importance=importance,
        domain=domain,
        valence=valence,
        arousal=arousal,
        bucket_type=bucket_type,
        name=suggested_name or None,
        pinned=pinned,
        extra_metadata=extra_metadata,
    )
    if wake_context:
        await _retire_other_wake_contexts(keep_id=bucket_id)
    elif bucket_type != "feel":
        _queue_memory_enrichment(bucket_id)

    return {
        "status": "remembered",
        "id": bucket_id,
        "type": bucket_type,
        "kind": extra_metadata.get("kind"),
        "tags": final_tags,
    }


@mcp.tool(name="seek")
async def seek(query: str, max_results: int = 5, max_chars_per_item: int = 2000) -> dict:
    """Search entries by keyword. Use when the exact ID or title is unknown. Returns matched body text and basic information."""
    query = str(query or "").strip()
    if not query:
        return {"query": query, "items": []}
    max_results = _int_between(max_results, 5, 1, 20)
    max_chars_per_item = _int_between(max_chars_per_item, 2000, 200, 10000)
    all_buckets = await bucket_mgr.list_all(include_archive=True)
    settings = recall_settings(_active_config())
    scored, debug = await recall_with_fallback(
        query=query,
        buckets=all_buckets,
        bucket_mgr=bucket_mgr,
        graph=_active_cooccurrence_graph(),
        config=_active_config(),
        limit=max(max_results * 3, 10),
        include_archive=False,
    )
    min_score = float(settings.get("min_score", 0.5))
    items = []
    for item in scored:
        if len(items) >= max_results:
            break
        if float(item.get("score", 0.0)) < min_score:
            break
        items.append(_memory_item(item["bucket"], max_chars=max_chars_per_item, score=float(item.get("score", 0.0)), recall=True))
    bucket_mgr.record_search_hits(query, [item["bucket"] for item in scored[:len(items)]], limit=max_results)
    return {"query": query, "items": items, "debug": debug if not items else {}}


@mcp.tool(name="open")
async def open_entries(keys: str, max_chars_per_item: int = 10000) -> dict:
    """Read entries by exact ID or exact title. Can read one or more entries at once; separate multiple IDs or titles with commas or newlines."""
    max_chars_per_item = _int_between(max_chars_per_item, 10000, 200, 50000)
    buckets, missing = await _find_exact_buckets(keys)
    return {
        "items": [_memory_item(bucket, max_chars=max_chars_per_item) for bucket in buckets],
        "missing": missing,
    }


@mcp.tool()
async def gather(hours: int = 24, max_results: int = 100, max_chars_per_item: int = 5000) -> dict:
    """Collect recent entries by creation time. By default, returns content from the last 24 hours; optionally set how many entries to return. Use for review, diary material, or checking recent writes."""
    hours = _int_between(hours, 24, 1, 24 * 14)
    max_results = _int_between(max_results, 100, 1, 500)
    max_chars_per_item = _int_between(max_chars_per_item, 5000, 200, 50000)
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours)
    all_buckets = await bucket_mgr.list_all(include_archive=False)
    selected = []
    for bucket in all_buckets:
        meta = bucket.get("metadata", {}) or {}
        created = bucket_mgr._parse_iso_datetime(meta.get("created", ""))
        if created is None or created < cutoff:
            continue
        selected.append(bucket)
    selected.sort(key=lambda item: item.get("metadata", {}).get("created", ""))
    return {
        "hours": hours,
        "items": [_memory_item(bucket, max_chars=max_chars_per_item) for bucket in selected[:max_results]],
    }


# =============================================================
# Tool 1: breath — Breathe
# 工具 1：breath — 呼吸
#
# No args: surface highest-weight unsettled memories (active push)
# With args: search by keyword + emotion coordinates
# 有参数：按关键词+情感坐标检索记忆
# =============================================================
async def breath(
    query: str = "",
    max_tokens: int = 10000,
    domain: str = "",
    valence: float = -1,
    arousal: float = -1,
    max_results: int = 20,
    include_related: bool = True,
    related_per_memory: int = 1,
    edge_min_confidence: float = 0.55,
    include_core: bool = True,
    core_limit: int = 3,
    is_session_start: bool = False,
) -> str:
    """读取记忆,不写入。
    调用方式: 新对话用 breath(is_session_start=True); 查过去用 breath(query="主题词"); 只读模型感受用 breath(domain="feel"); 只读悄悄话用 breath(domain="whisper")。
    默认只从本次实际返回的普通记忆沿持久化 memory_edges 带一跳关联记忆。
    include_core/core_limit 控制 pinned/protected 核心准则数量; include_related=False 可关闭关联记忆块。
    """
    await decay_engine.ensure_started()
    max_results = _int_between(max_results, 20, 1, 50)
    max_tokens = _int_between(max_tokens, 10000, 0, 20000)
    include_related = _bool_value(include_related, True)
    related_per_memory = _int_between(related_per_memory, 1, 0, 5)
    edge_min_confidence = _float_between(edge_min_confidence, 0.55, 0.0, 1.0)
    include_core = _bool_value(include_core, True)
    core_limit = _int_between(core_limit, 3, 0, 20)
    is_session_start = _bool_value(is_session_start, False)
    domain_key = domain.strip().lower()

    # --- Feel/whisper retrieval: independent read-only channels ---
    # --- Feel/whisper 检索：独立只读入口 ---
    if domain_key in {"feel", "whisper"}:
        try:
            all_buckets = await bucket_mgr.list_all(include_archive=False)
            feels = [b for b in all_buckets if b["metadata"].get("type") == "feel"]
            if domain_key == "whisper":
                feels = [
                    b for b in feels
                    if "whisper" in {str(tag).lower() for tag in b["metadata"].get("tags", []) or []}
                ]
            feels.sort(key=lambda b: b["metadata"].get("created", ""), reverse=True)
            if not feels:
                return "没有留下过 whisper。" if domain_key == "whisper" else "没有留下过 feel。"
            results = []
            for f in feels:
                created = f["metadata"].get("created", "")
                entry = f"[{created}] [bucket_id:{f['id']}]\n{_memory_recall_content(f)}"
                results.append(entry)
                if count_tokens_approx("\n---\n".join(results)) > max_tokens:
                    break
            title = "whisper" if domain_key == "whisper" else "feel"
            return f"=== 你留下的 {title} ===\n" + "\n---\n".join(results)
        except Exception as e:
            logger.error(f"Feel retrieval failed: {e}")
            return "读取 whisper 失败。" if domain_key == "whisper" else "读取 feel 失败。"

    # --- No args or empty query: surfacing mode (weight pool active push) ---
    # --- 无参数或空query：浮现模式（权重池主动推送）---
    if not query or not query.strip():
        try:
            all_buckets = await bucket_mgr.list_all(include_archive=False)
        except Exception as e:
            logger.error(f"Failed to list buckets for surfacing / 浮现列桶失败: {e}")
            return "记忆系统暂时无法访问。"

        # --- Core buckets: protected first, pinned limited by core_limit ---
        # --- 核心桶：protected 优先，pinned 按 core_limit 限流 ---
        core_candidates = [
            b for b in all_buckets
            if b["metadata"].get("pinned") or b["metadata"].get("protected")
        ]
        protected = [
            b for b in core_candidates
            if b["metadata"].get("protected")
        ]
        pinned = [
            b for b in core_candidates
            if b["metadata"].get("pinned") and not b["metadata"].get("protected")
        ]
        protected.sort(
            key=lambda b: decay_engine.calculate_score(b["metadata"]),
            reverse=True,
        )
        pinned.sort(
            key=lambda b: (
                int(b["metadata"].get("importance", 5)),
                decay_engine.calculate_score(b["metadata"]),
                b["metadata"].get("updated_at") or b["metadata"].get("created", ""),
            ),
            reverse=True,
        )
        selected_core = (protected + pinned)[:core_limit] if include_core else []
        selected_anchors = _select_anchor_buckets(all_buckets, limit=min(2, max_results))

        # --- Unsettled buckets: surface top N by weight ---
        unsettled = [
            b for b in all_buckets
            if not is_settled(b["metadata"])
            and b["metadata"].get("type") not in ("permanent", "feel")
            and not b["metadata"].get("anchor", False)
            and not b["metadata"].get("pinned", False)
            and not b["metadata"].get("protected", False)
        ]

        logger.info(
            f"Breath surfacing: {len(all_buckets)} total, "
            f"{len(core_candidates)} core, {len(selected_anchors)} anchors, {len(unsettled)} unsettled"
        )

        scored = sorted(
            unsettled,
            key=lambda b: decay_engine.calculate_score(b["metadata"]),
            reverse=True,
        )

        if scored:
            top_scores = [(b["metadata"].get("name", b["id"]), decay_engine.calculate_score(b["metadata"])) for b in scored[:5]]
            logger.info(f"Top unsettled scores: {top_scores}")

        # --- Token-budgeted surfacing with diversity + hard cap ---
        # --- 按 token 预算浮现，带多样性 + 硬上限 ---
        # Top-1 always surfaces; rest sampled from top-20 for diversity
        token_budget = max_tokens
        core_results = []
        core_buckets = []
        core_token_budget = min(token_budget, max(0, int(max_tokens * 0.25)))
        for b in selected_core:
            if core_token_budget <= 0 or token_budget <= 0:
                break
            try:
                content = _memory_recall_content(b, max_chars=1800)
                entry = f"📌 [核心准则] [bucket_id:{b['id']}] {content}"
                entry_tokens = count_tokens_approx(entry)
                if entry_tokens > core_token_budget or entry_tokens > token_budget:
                    break
                core_results.append(entry)
                core_buckets.append(b)
                core_token_budget -= entry_tokens
                token_budget -= entry_tokens
            except Exception as e:
                logger.warning(f"Failed to build core bucket block / 核心桶块构建失败: {e}")
                continue

        anchor_results = []
        anchor_buckets = []
        anchor_token_budget = min(token_budget, max(0, int(max_tokens * 0.18)))
        for b in selected_anchors:
            if anchor_token_budget <= 0 or token_budget <= 0:
                break
            try:
                content = _memory_recall_content(b, max_chars=1800)
                entry = f"⚓ [长期锚点] [bucket_id:{b['id']}] {content}"
                entry_tokens = count_tokens_approx(entry)
                if entry_tokens > anchor_token_budget or entry_tokens > token_budget:
                    break
                anchor_results.append(entry)
                anchor_buckets.append(b)
                anchor_token_budget -= entry_tokens
                token_budget -= entry_tokens
            except Exception as e:
                logger.warning(f"Failed to build anchor bucket block / anchor 桶块构建失败: {e}")
                continue

        candidates = list(scored)
        if len(candidates) > 1:
            # Ensure highest-score bucket is first, shuffle rest from top-20
            top1 = [candidates[0]]
            pool = candidates[1:min(20, len(candidates))]
            random.shuffle(pool)
            candidates = top1 + pool + candidates[min(20, len(candidates)):]
        # Hard cap: never surface more than max_results buckets
        candidates = candidates[:max_results]

        dynamic_results = []
        surfaced_buckets = []
        for b in candidates:
            if token_budget <= 0:
                break
            try:
                content = _memory_recall_content(b, max_chars=1800)
                score = decay_engine.calculate_score(b["metadata"])
                entry = f"[权重:{score:.2f}] [bucket_id:{b['id']}] {content}"
                entry_tokens = count_tokens_approx(entry)
                if entry_tokens > token_budget:
                    break
                # NOTE: no touch() here — surfacing should NOT reset decay timer
                dynamic_results.append(entry)
                surfaced_buckets.append(b)
                token_budget -= entry_tokens
            except Exception as e:
                logger.warning(f"Failed to build surfaced bucket block / 浮现块构建失败: {e}")
                continue

        related_block = ""
        related_sources = anchor_buckets + surfaced_buckets
        if include_related and related_sources:
            related_header_tokens = count_tokens_approx("=== 关联记忆 ===\n")
            related_block = await _build_mcp_related_memory_block(
                related_sources,
                all_buckets,
                max(0, token_budget - related_header_tokens),
                related_per_memory,
                edge_min_confidence,
            )

        parts = []
        if core_results:
            parts.append("=== 核心准则 ===\n" + "\n---\n".join(core_results))
        if anchor_results:
            parts.append("=== 长期锚点 ===\n" + "\n---\n".join(anchor_results))
        if dynamic_results:
            parts.append("=== 浮现记忆 ===\n" + "\n---\n".join(dynamic_results))
        if related_block:
            parts.append("=== 关联记忆 ===\n" + related_block)

        if not parts:
            return "权重池平静，没有需要处理的记忆。"
        bucket_mgr.record_surfacing(core_buckets + anchor_buckets + surfaced_buckets)
        return "\n\n".join(parts)

    # --- With args: exact search mode (keyword + co-occurrence graph) ---
    # --- 有参数：精确检索模式（关键词 + 共现图）---
    domain_filter = [d.strip() for d in domain.split(",") if d.strip()] or None
    q_valence = valence if 0 <= valence <= 1 else None
    q_arousal = arousal if 0 <= arousal <= 1 else None

    try:
        all_buckets = await bucket_mgr.list_all(include_archive=True)
        active_config = _active_config()
        scored_matches, debug = await recall_with_fallback(
            query=query,
            buckets=all_buckets,
            bucket_mgr=bucket_mgr,
            graph=_active_cooccurrence_graph(),
            config=active_config,
            limit=max(max_results, 20),
            domain_filter=domain_filter,
            include_archive=False,
        )
    except Exception as e:
        logger.error(f"Search failed / 检索失败: {e}")
        return "检索过程出错，请稍后重试。"

    matches = []
    for item in scored_matches:
        bucket = dict(item["bucket"])
        bucket["score"] = round(float(item["score"]) * 100, 2)
        bucket["graph_score"] = item.get("graph_score", 0.0)
        bucket["keyword_score"] = item.get("keyword_score", 0.0)
        matches.append(bucket)
    if not matches:
        logger.info(
            "Breath exact search found no memory | reason=%s terms=%s matched_nodes=%s",
            debug.get("reason"),
            debug.get("terms"),
            debug.get("matched_nodes"),
        )

    results = []
    token_used = 0
    returned_buckets = []
    for bucket in matches:
        if token_used >= max_tokens:
            break
        try:
            if bucket.get("metadata", {}).get("type") == "feel":
                continue
            clean_meta = {k: v for k, v in bucket["metadata"].items() if k != "tags"}
            # --- Memory reconstruction: shift displayed valence by current mood ---
            # --- 记忆重构：根据当前情绪微调展示层 valence（±0.1）---
            if q_valence is not None and "valence" in clean_meta:
                original_v = float(clean_meta.get("valence", 0.5))
                shift = (q_valence - 0.5) * 0.2  # ±0.1 max shift
                clean_meta["valence"] = max(0.0, min(1.0, original_v + shift))
            content = _memory_recall_content(bucket, max_chars=2500)
            entry = f"[bucket_id:{bucket['id']}] {content}"
            entry_tokens = count_tokens_approx(entry)
            if token_used + entry_tokens > max_tokens:
                break
            await bucket_mgr.touch(bucket["id"])
            results.append(entry)
            returned_buckets.append(bucket)
            token_used += entry_tokens
        except Exception as e:
            logger.warning(f"Failed to build search result / 检索结果构建失败: {e}")
            continue

    if include_related and returned_buckets:
        related_header = "=== 关联记忆 ===\n"
        related_budget = max_tokens - token_used - count_tokens_approx(related_header)
        related_block = await _build_mcp_related_memory_block(
            returned_buckets,
            None,
            max(0, related_budget),
            related_per_memory,
            edge_min_confidence,
        )
        if related_block:
            related_entry = related_header + related_block
            results.append(related_entry)
            token_used += count_tokens_approx(related_entry)

    if not results:
        return "未找到相关记忆。"

    bucket_mgr.record_search_hits(query, returned_buckets, limit=len(returned_buckets) or max_results)
    return "\n---\n".join(results)


async def _select_resurface_buckets(
    max_results: int = 1,
    *,
    exclude_ids: set[str] | None = None,
    include_archive: bool = True,
) -> list[dict]:
    exclude_ids = exclude_ids or set()
    max_results = max(1, min(5, int(max_results or 1)))
    all_buckets = await bucket_mgr.list_all(include_archive=include_archive)
    candidates = []
    for bucket in all_buckets:
        meta = bucket.get("metadata", {})
        if bucket.get("id") in exclude_ids:
            continue
        if meta.get("type") in {"feel", "permanent"}:
            continue
        if meta.get("pinned") or meta.get("protected"):
            continue
        if meta.get("anchor"):
            continue
        dormant_days = _bucket_days_since_last_active(meta)
        importance = max(1, min(10, int(meta.get("importance", 5))))
        archived_bonus = 1.15 if meta.get("type") == "archived" else 1.0
        resurface_score = (dormant_days + 1.0) * (0.6 + importance / 10.0) * archived_bonus
        candidates.append((resurface_score, bucket))

    candidates.sort(key=lambda item: item[0], reverse=True)
    return [bucket for _, bucket in candidates[:max_results]]


# =============================================================
# Tool 1.4: resurface — dormant memory resurfacing
# 工具 1.4：resurface — 久未触碰记忆浮现
# =============================================================
async def resurface(max_results: int = 1, include_archive: bool = True, max_tokens: int = 800) -> str:
    """只读浮现久未触碰的旧记忆。越久没碰过越靠前；默认包含归档桶；不 touch,不刷新 last_active,不增加 activation_count。"""
    try:
        buckets = await _select_resurface_buckets(
            max_results=max_results,
            include_archive=include_archive,
        )
    except Exception as e:
        logger.error(f"Resurface listing failed / 久未触碰浮现列桶失败: {e}")
        return "旧记忆暂时无法浮现。"

    if not buckets:
        return "没有可浮现的旧记忆。"

    parts = []
    remaining = max(100, max_tokens)
    for bucket in buckets:
        meta = bucket.get("metadata", {})
        dormant_days = _bucket_days_since_last_active(meta)
        state = []
        if meta.get("type") == "archived":
            state.append("归档")
        if is_settled(meta):
            state.append("Settled")
        state_text = f" ({', '.join(state)})" if state else ""
        entry = (
            f"[bucket_id:{bucket['id']}] {meta.get('name', bucket['id'])}{state_text} "
            f"久未触碰 {dormant_days:.0f} 天\n"
            f"{_bucket_text_for_embedding(bucket).strip()[:420]}"
        )
        tokens = count_tokens_approx(entry)
        if tokens > remaining and parts:
            break
        parts.append(entry)
        remaining -= tokens
        if remaining <= 0:
            break

    return "=== 久未触碰的旧记忆 ===\n" + "\n---\n".join(parts)


# =============================================================
# Tool 1.5: read_bucket — exact archive-cabinet read
# 工具 1.5：read_bucket — 按 ID 精确读桶
# =============================================================
async def read_bucket(bucket_id: str) -> dict:
    """按 bucket_id 精确读取完整记忆桶,返回正文和元数据。
    用于更新、合并、补喜欢原因、补 affect_anchor 或 trace 前确认目标。
    不触碰 last_active,不增加 activation_count,也不影响自然浮现权重。
    """
    bucket_id = (bucket_id or "").strip()
    if not bucket_id or not MEMORY_ID_RE.fullmatch(bucket_id):
        return {"error": "invalid bucket_id"}
    bucket = await bucket_mgr.get(bucket_id)
    if not bucket:
        return {"error": "not found", "id": bucket_id}
    return _bucket_read_payload(bucket)


# =============================================================
# Tool 2: hold — Hold on to this
# 工具 2：hold — 握住，留下来
# =============================================================
async def hold(
    content: str,
    tags: str = "",
    importance: int = 5,
    pinned: bool = False,
    feel: bool = False,
    whisper: bool = False,
    valence: float = -1,
    arousal: float = -1,
) -> str:
    """写入一条长期记忆卡,不是聊天流水、运维记录或整篇日记。写前应先用 breath/read_bucket 查重。
    普通事实: hold(content="YYYY-MM-DD, 当前用户...", tags="relationship_event 或 project_event", importance=5-7)。
    承诺/待办: tags 传 "commitment,todo" 或 "commitment,wish"; content 写清谁答应了什么、何时/什么条件下要继续。
    碎碎念/悄悄话: 用 hold(content="...", whisper=True, valence=0.x, arousal=0.x),会存为独立 feel 并打 whisper 标签。
    普通写入会新建 bucket,后台触发 ReflectionEngine 补 tags/confidence/memory_edges,并返回一条只读相关旧记忆。
    pinned=True 只给极少数核心准则,技术进度和运维细节不要钉选。
    """
    await decay_engine.ensure_started()

    # --- Input validation / 输入校验 ---
    if not content or not content.strip():
        return "内容为空，无法存储。"

    importance = max(1, min(10, importance))
    extra_tags = [t.strip() for t in tags.split(",") if t.strip()]

    async def create_whisper_bucket() -> str:
        whisper_valence = valence if 0 <= valence <= 1 else 0.5
        whisper_arousal = arousal if 0 <= arousal <= 1 else 0.3
        whisper_tags = list(dict.fromkeys(extra_tags + ["whisper"]))
        bucket_id = await bucket_mgr.create(
            content=content,
            tags=whisper_tags,
            importance=5,
            domain=[],
            valence=whisper_valence,
            arousal=whisper_arousal,
            name=None,
            bucket_type="feel",
        )
        return f"🫧whisper→{bucket_id}"

    if whisper:
        return await create_whisper_bucket()

    # --- Feel mode keeps a standalone feeling entry. ---
    if feel:
        return await create_whisper_bucket()

    # --- Step 1: auto-tagging / 自动打标 ---
    try:
        analysis = await dehydrator.analyze(content)
    except Exception as e:
        logger.warning(f"Auto-tagging failed, using defaults / 自动打标失败: {e}")
        analysis = {
            "domain": ["未分类"], "valence": 0.5, "arousal": 0.3,
            "tags": [], "suggested_name": "",
        }

    domain = analysis["domain"]
    valence = analysis["valence"]
    arousal = analysis["arousal"]
    auto_tags = analysis["tags"]
    suggested_name = analysis.get("suggested_name", "")

    all_tags = list(dict.fromkeys(auto_tags + extra_tags))
    # --- Pinned buckets bypass merge and are created directly in permanent dir ---
    # --- 钉选桶跳过合并，直接新建到 permanent 目录 ---
    if pinned:
        related_bucket = await _find_readonly_related_bucket(content)
        bucket_id = await bucket_mgr.create(
            content=content,
            tags=all_tags,
            importance=10,
            domain=domain,
            valence=valence,
            arousal=arousal,
            name=suggested_name or None,
            bucket_type="permanent",
            pinned=True,
        )
        _queue_memory_enrichment(bucket_id)
        related_note = _format_readonly_related_memory(related_bucket) if related_bucket else ""
        return f"📌钉选→{bucket_id} {','.join(domain)}{related_note}"

    # --- Step 2: merge or create / 合并或新建 ---
    bucket_id, result_name, is_merged, related_bucket = await _merge_or_create(
        content=content,
        tags=all_tags,
        importance=importance,
        domain=domain,
        valence=valence,
        arousal=arousal,
        name=suggested_name,
        allow_merge=False,
    )
    _queue_memory_enrichment(bucket_id)

    action = "合并→" if is_merged else "新建→"
    related_note = _format_readonly_related_memory(related_bucket) if related_bucket else ""
    return f"{action}{result_name} {','.join(domain)}{related_note}"


# =============================================================
# Tool 4: trace — Trace, redraw the outline of a memory
# 工具 4：trace — 描摹，重新勾勒记忆的轮廓
# Also handles deletion (delete=True)
# 同时承接删除功能
# =============================================================
async def trace(
    bucket_id: str,
    name: str = "",
    domain: str = "",
    valence: float = -1,
    arousal: float = -1,
    importance: int = -1,
    tags: str = "",
    settled: int = -1,
    resolved: int = -1,
    pinned: int = -1,
    anchor: int = -1,
    content: str = "",
    delete: bool = False,
) -> str:
    """修改已有记忆,不创建新桶。
    settled=1 让旧事/已完成事项沉底; pinned=1 只给核心准则; anchor=1 只给经过时间验证且未来长期需要的锚点(受数量和年龄限制)。
    tags/domain/content 是替换不是追加: 改 tags 或正文前先 read_bucket,保留旧值后再传完整新值。
    给旧记忆补 affect_anchor: 先 read_bucket,再 trace(content="旧正文 + 新段落")。
    delete=True 删除。只传需要改的字段,-1或空=不改。
    """

    if not bucket_id or not bucket_id.strip():
        return "请提供有效的 bucket_id。"

    # --- Delete mode / 删除模式 ---
    if delete:
        success = await bucket_mgr.delete(bucket_id)
        return f"已遗忘记忆桶: {bucket_id}" if success else f"未找到记忆桶: {bucket_id}"

    bucket = await bucket_mgr.get(bucket_id)
    if not bucket:
        return f"未找到记忆桶: {bucket_id}"

    # --- Collect only fields actually passed / 只收集用户实际传入的字段 ---
    updates = {}
    if name:
        updates["name"] = name
    if domain:
        updates["domain"] = [d.strip() for d in domain.split(",") if d.strip()]
    if 0 <= valence <= 1:
        updates["valence"] = valence
    if 0 <= arousal <= 1:
        updates["arousal"] = arousal
    if 1 <= importance <= 10:
        updates["importance"] = importance
    if tags:
        updates["tags"] = [t.strip() for t in tags.split(",") if t.strip()]
    if settled in (0, 1):
        updates["settled"] = bool(settled)
    elif resolved in (0, 1):
        updates["settled"] = bool(resolved)
    if pinned in (0, 1):
        updates["pinned"] = bool(pinned)
        if pinned == 1:
            updates["importance"] = 10  # pinned → lock importance
    if anchor in (0, 1):
        if anchor == 1:
            ok, message = await _can_mark_anchor(bucket_id, bucket)
            if not ok:
                return message
        updates["anchor"] = bool(anchor)
    if content:
        updates["content"] = content

    if not updates:
        return "没有任何字段需要修改。"

    success = await bucket_mgr.update(bucket_id, **updates)
    if not success:
        return f"修改失败: {bucket_id}"

    changed = ", ".join(f"{k}={v}" for k, v in updates.items() if k != "content")
    if "content" in updates:
        changed += (", content=已替换" if changed else "content=已替换")
    if "settled" in updates:
        if updates["settled"]:
            changed += " → 已沉底，只在关键词触发时重新浮现"
        else:
            changed += " → 已重新激活，将参与浮现排序"
    if "anchor" in updates:
        changed += " → 已标为 anchor" if updates["anchor"] else " → 已取消 anchor"
    return f"已修改记忆桶 {bucket_id}: {changed}"


# =============================================================
# Tool 5: pulse — Heartbeat, system status + memory listing
# 工具 5：pulse — 脉搏，系统状态 + 记忆列表
# =============================================================
async def pulse(include_archive: bool = False) -> str:
    """只读查看系统状态和记忆桶摘要。用于人工盘点、查重复、找需要 read_bucket/trace 的候选; include_archive=True 才显示归档桶。不要把 pulse 输出当作新记忆内容再写回。"""
    try:
        stats = await bucket_mgr.get_stats()
    except Exception as e:
        return f"获取系统状态失败: {e}"

    status = (
        f"=== Ombre Brain 记忆系统 ===\n"
        f"固化记忆桶: {stats['permanent_count']} 个\n"
        f"动态记忆桶: {stats['dynamic_count']} 个\n"
        f"归档记忆桶: {stats['archive_count']} 个\n"
        f"总存储大小: {stats['total_size_kb']:.1f} KB\n"
        f"衰减引擎: {'运行中' if decay_engine.is_running else '已停止'}\n"
    )

    # --- List all bucket summaries / 列出所有桶摘要 ---
    try:
        buckets = await bucket_mgr.list_all(include_archive=include_archive)
    except Exception as e:
        return status + f"\n列出记忆桶失败: {e}"

    if not buckets:
        return status + "\n记忆库为空。"

    lines = []
    for b in buckets:
        meta = b.get("metadata", {})
        if meta.get("pinned") or meta.get("protected"):
            icon = "📌"
        elif meta.get("anchor"):
            icon = "⚓"
        elif meta.get("type") == "permanent":
            icon = "📦"
        elif meta.get("type") == "feel":
            icon = "🫧"
        elif meta.get("type") == "archived":
            icon = "🗄️"
        elif is_settled(meta):
            icon = "✅"
        else:
            icon = "💭"
        try:
            score = decay_engine.calculate_score(meta)
        except Exception:
            score = 0.0
        domains = ",".join(meta.get("domain", []))
        val = meta.get("valence", 0.5)
        aro = meta.get("arousal", 0.3)
        settled_tag = " [Settled]" if is_settled(meta) else ""
        lines.append(
            f"{icon} [{meta.get('name', b['id'])}]{settled_tag} "
            f"bucket_id:{b['id']} "
            f"主题:{domains} "
            f"情感:V{val:.1f}/A{aro:.1f} "
            f"重要:{meta.get('importance', '?')} "
            f"权重:{score:.2f} "
            f"标签:{','.join(meta.get('tags', []))}"
        )

    return status + "\n=== 记忆列表 ===\n" + "\n".join(lines)


# =============================================================
# Tool 6: reflect — daily relationship weather
# 工具 6：reflect — 生成日印象
# =============================================================
async def reflect(period: str = "daily", force: bool = False) -> dict:
    """生成 daily relationship_weather 类型的 feel,记录当天关系天气,正文会带 affect_anchor 和弦。weekly 默认关闭,需 reflection.weekly_enabled=true 才会生成; force=True 会重写同周期结果。"""
    await decay_engine.ensure_started()
    return await reflection_engine.reflect(
        period=period,
        bucket_mgr=bucket_mgr,
        force=force,
    )


# =============================================================
# Dashboard API endpoints (for lightweight Web UI)
# 仪表板 API（轻量 Web UI 用）
# =============================================================
@mcp.custom_route("/api/memories", methods=["POST"])
async def api_create_memory(request):
    """Create or update one memory bucket from a trusted C-side client."""
    from starlette.responses import JSONResponse

    # 双认证：写入 token（C 端脚本）或 dashboard 登录态（页面手动新建/导入脚本）
    if not _authorized_memory_write(request):
        err = _require_dashboard_auth(request)
        if err:
            return err

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "json body must be an object"}, status_code=400)

    title = str(body.get("title") or body.get("name") or "").strip()
    content = str(body.get("content") or "").strip()
    if not title:
        return JSONResponse({"error": "missing title"}, status_code=400)
    if not content:
        return JSONResponse({"error": "missing content"}, status_code=400)

    requested_id = body.get("id")
    bucket_id = str(requested_id).strip() if requested_id else None
    if bucket_id and not MEMORY_ID_RE.fullmatch(bucket_id):
        return JSONResponse({"error": "invalid id"}, status_code=400)

    bucket_type = str(body.get("type") or "dynamic").strip()
    if bucket_type not in {"dynamic", "permanent", "feel"}:
        return JSONResponse({"error": "invalid type"}, status_code=400)
    source = str(body.get("source") or "chatgpt").strip() or "chatgpt"

    now = _current_time_iso()
    domain = _string_list(body.get("domain"), ["未分类"])
    tags = _string_list(body.get("tags"), [])
    importance = _int_between(body.get("importance"), 5)
    valence = _float_between(body.get("valence"), 0.5)
    arousal = _float_between(body.get("arousal"), 0.5)
    confidence = _float_between(body.get("confidence"), 0.5)
    pinned = _bool_value(body.get("pinned"), False)
    protected = _bool_value(body.get("protected"), False)
    anchor = _bool_value(body.get("anchor"), False)
    settled = _settled_from_body(body, False)

    existing = await bucket_mgr.get(bucket_id) if bucket_id else None
    if existing:
        ok = await bucket_mgr.update(
            bucket_id,
            content=content,
            tags=tags,
            importance=importance,
            domain=domain,
            valence=valence,
            arousal=arousal,
            name=title,
            settled=settled,
            pinned=pinned,
            anchor=anchor,
            confidence=confidence,
            source=source,
            last_active=str(body.get("last_active") or now),
            updated_at=str(body.get("updated_at") or now),
        )
        if not ok:
            return JSONResponse({"error": "update failed"}, status_code=500)
        status = "updated"
    else:
        bucket_id = await bucket_mgr.create(
            content=content,
            tags=tags,
            importance=importance,
            domain=domain,
            valence=valence,
            arousal=arousal,
            bucket_type=bucket_type,
            name=title,
            pinned=pinned,
            protected=protected,
            anchor=anchor,
            settled=settled,
            confidence=confidence,
            bucket_id=bucket_id,
            source=source,
            created=str(body.get("created") or now),
            last_active=str(body.get("last_active") or now),
            updated_at=str(body.get("updated_at") or now),
        )
        status = "created"

    if bucket_type != "feel":
        _queue_memory_enrichment(bucket_id)

    return JSONResponse({
        "status": status,
        "id": bucket_id,
        "source": source,
    })


@mcp.custom_route("/api/buckets", methods=["GET"])
async def api_buckets(request):
    """List all buckets with metadata (no content for efficiency)."""
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        all_buckets = await bucket_mgr.list_all(include_archive=True)
        result = []
        for b in all_buckets:
            meta = b.get("metadata", {})
            settled = is_settled(meta)
            result.append({
                "id": b["id"],
                "name": meta.get("name", b["id"]),
                "type": meta.get("type", "dynamic"),
                "domain": meta.get("domain", []),
                "tags": meta.get("tags", []),
                "valence": meta.get("valence", 0.5),
                "arousal": meta.get("arousal", 0.3),
                "model_valence": meta.get("model_valence"),
                "importance": meta.get("importance", 5),
                "confidence": meta.get("confidence", 0.5),
                "settled": settled,
                "resolved": settled,
                "internalized": settled,
                "pinned": meta.get("pinned", False),
                "protected": meta.get("protected", False),
                "anchor": meta.get("anchor", False),
                "highlight": meta.get("highlight", False),
                "summary": meta.get("summary", ""),
                "event_time": meta.get("event_time", ""),
                "created_by": meta.get("created_by", "ai"),
                "source": meta.get("source", ""),
                "period": meta.get("period"),
                "date": meta.get("date"),
                "created": meta.get("created", ""),
                "last_active": meta.get("last_active", ""),
                "activation_count": meta.get("activation_count", 0),
                "score": decay_engine.calculate_score(meta),
                "content_preview": strip_wikilinks(b.get("content", ""))[:200],
            })
        result.sort(key=lambda x: x["score"], reverse=True)
        return JSONResponse(result)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@mcp.custom_route("/api/bucket/{bucket_id}", methods=["GET"])
async def api_bucket_detail(request):
    """Get full bucket content by ID."""
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    bucket_id = request.path_params["bucket_id"]
    bucket = await bucket_mgr.get(bucket_id)
    if not bucket:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse(_bucket_read_payload(bucket))


@mcp.custom_route("/api/bucket/{bucket_id}/summary", methods=["POST"])
async def api_bucket_summary(request):
    """Generate a summary preview for one bucket. The caller saves it explicitly."""
    from starlette.responses import JSONResponse
    from utils import estimate_llm_cost

    err = _require_dashboard_auth(request)
    if err:
        return err
    bucket_id = request.path_params["bucket_id"]
    bucket = await bucket_mgr.get(bucket_id)
    if not bucket:
        return JSONResponse({"error": "not found"}, status_code=404)

    body = {}
    try:
        parsed = await request.json()
        if isinstance(parsed, dict):
            body = parsed
    except Exception:
        body = {}

    content = str(body.get("content") or bucket.get("content") or "").strip()
    if not content:
        return JSONResponse({"error": "正文为空，无法生成摘要"}, status_code=400)

    try:
        result = await dehydrator.summarize(content)
    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=500)

    prompt_tokens = int(result.get("_prompt_tokens", 0) or 0)
    completion_tokens = int(result.get("_completion_tokens", 0) or 0)
    model_used = result.get("_model_used", dehydrator.model)
    return JSONResponse({
        "ok": True,
        "id": bucket_id,
        "summary": result.get("summary", ""),
        "parse_ok": bool(result.get("_parse_ok", False)),
        "raw_output": str(result.get("_raw_output", ""))[:500],
        "cost": estimate_llm_cost(model_used, prompt_tokens, completion_tokens),
    })


@mcp.custom_route("/api/bucket/{bucket_id}", methods=["PATCH"])
async def api_bucket_update(request):
    """Update dashboard-editable bucket body fields."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err

    bucket_id = request.path_params["bucket_id"]
    if not bucket_id or not MEMORY_ID_RE.fullmatch(bucket_id):
        return JSONResponse({"error": "invalid bucket_id"}, status_code=400)

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "json body must be an object"}, status_code=400)
    has_content = "content" in body
    has_tags = "tags" in body
    flag_keys = ("settled", "resolved", "internalized", "digested", "pinned", "anchor")
    flag_updates = {key: _bool_value(body.get(key), False) for key in flag_keys if key in body}
    if not has_content and not has_tags and not flag_updates:
        return JSONResponse({"error": "missing editable bucket fields"}, status_code=400)

    bucket = await bucket_mgr.get(bucket_id)
    if not bucket:
        return JSONResponse({"error": "not found"}, status_code=404)

    meta = bucket.get("metadata", {})
    update_kwargs = {"last_active": meta.get("last_active") or meta.get("created")}

    content = str(body.get("content") or "").strip() if has_content else str(bucket.get("content") or "")
    if has_content:
        if not content:
            return JSONResponse({"error": "empty content"}, status_code=400)
        update_kwargs["content"] = content

    tags = _string_list(body.get("tags"), []) if has_tags else list(meta.get("tags") or [])
    if has_tags:
        update_kwargs["tags"] = tags

    if "anchor" in flag_updates and flag_updates["anchor"]:
        ok, message = await _can_mark_anchor(bucket_id, bucket)
        if not ok:
            return JSONResponse({"error": message}, status_code=400)

    if any(key in flag_updates for key in ("settled", "resolved", "internalized", "digested")):
        update_kwargs["settled"] = _settled_from_body(body)
    for key, value in flag_updates.items():
        if key not in {"settled", "resolved", "internalized", "digested"}:
            update_kwargs[key] = value
    if flag_updates.get("pinned"):
        update_kwargs["importance"] = 10

    ok = await bucket_mgr.update(bucket_id, **update_kwargs)
    if not ok:
        return JSONResponse({"error": "update failed"}, status_code=500)

    bucket = await bucket_mgr.get(bucket_id)
    return JSONResponse({
        "status": "updated",
        "id": bucket_id,
        **_bucket_read_payload(bucket),
    })


def _bucket_dashboard_payload(bucket: dict, *, content_chars: int = 0) -> dict:
    meta = bucket.get("metadata", {}) or {}
    content = strip_wikilinks(bucket.get("content", "") or "")
    settled = is_settled(meta)
    protected = bool(meta.get("protected") or meta.get("pinned"))
    highlight = bool(meta.get("highlight") or meta.get("anchor"))
    payload = {
        "id": bucket["id"],
        "name": meta.get("name", bucket["id"]),
        "type": meta.get("type", "dynamic"),
        "domain": meta.get("domain", []),
        "tags": meta.get("tags", []),
        "valence": meta.get("valence", 0.5),
        "arousal": meta.get("arousal", 0.3),
        "model_valence": meta.get("model_valence"),
        "importance": meta.get("importance", 5),
        "confidence": meta.get("confidence", 0.5),
        "settled": settled,
        "resolved": settled,
        "internalized": settled,
        "protected": protected,
        "pinned": protected,
        "highlight": highlight,
        "anchor": bool(meta.get("anchor")),
        "summary": meta.get("summary", ""),
        "source": meta.get("source", ""),
        "raw_source": meta.get("raw_source", ""),
        "source_excerpt": meta.get("source_excerpt", ""),
        "event_time": meta.get("event_time", ""),
        "created_by": meta.get("created_by", "ai"),
        "original_type": meta.get("original_type", ""),
        "trashed_at": meta.get("trashed_at", ""),
        "created": meta.get("created", ""),
        "updated_at": meta.get("updated_at", ""),
        "last_active": meta.get("last_active", ""),
        "activation_count": meta.get("activation_count", 0),
        "score": decay_engine.calculate_score(meta),
        "content_preview": content[:200],
    }
    if content_chars:
        payload["content"] = content[:content_chars]
    return payload


@mcp.custom_route("/api/bucket/create", methods=["POST"])
async def api_bucket_create(request):
    """Create one bucket from the console/workbench bridge."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be JSON object"}, status_code=400)

    content = str(body.get("content") or "").strip()
    if not content:
        return JSONResponse({"error": "content is required"}, status_code=400)
    bucket_type = str(body.get("type") or "dynamic").strip()
    if bucket_type not in {"dynamic", "feel", "permanent"}:
        bucket_type = "dynamic"

    extra = {}
    for key in ("summary", "event_time", "created_by", "raw_source", "source_excerpt", "kind"):
        if key in body and body.get(key) not in (None, ""):
            extra[key] = body.get(key)

    bucket_id = await bucket_mgr.create(
        content=content,
        tags=_string_list(body.get("tags"), []),
        importance=_int_between(body.get("importance"), 5),
        domain=_string_list(body.get("domain"), ["未分类"]),
        valence=_float_between(body.get("valence"), 0.5),
        arousal=_float_between(body.get("arousal"), 0.3),
        bucket_type=bucket_type,
        name=str(body.get("name") or body.get("title") or "").strip() or None,
        protected=_bool_value(body.get("protected"), False),
        pinned=_bool_value(body.get("pinned"), False),
        anchor=_bool_value(body.get("anchor"), False),
        settled=_settled_from_body(body, False),
        highlight=_bool_value(body.get("highlight"), False),
        created_by=str(body.get("created_by") or "user"),
        event_time=body.get("event_time"),
        summary=body.get("summary"),
        raw_source=body.get("raw_source"),
        source_excerpt=body.get("source_excerpt"),
        extra_metadata={k: v for k, v in extra.items() if k not in {"summary", "event_time", "created_by", "raw_source", "source_excerpt"}},
    )
    if bucket_type != "feel":
        _queue_memory_enrichment(bucket_id)
    bucket = await bucket_mgr.get(bucket_id)
    return JSONResponse({"ok": True, "id": bucket_id, **_bucket_read_payload(bucket)})


@mcp.custom_route("/api/bucket/{bucket_id}/update", methods=["POST"])
async def api_bucket_update_post(request):
    """Update bucket fields used by the copied console/workbench UI."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    bucket_id = request.path_params["bucket_id"]
    if not bucket_id or not MEMORY_ID_RE.fullmatch(bucket_id):
        return JSONResponse({"error": "invalid bucket_id"}, status_code=400)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be JSON object"}, status_code=400)

    bucket = await bucket_mgr.get(bucket_id)
    if not bucket:
        return JSONResponse({"error": "not found"}, status_code=404)

    if "title" in body and "name" not in body:
        body["name"] = body["title"]
    if "anchor" in body and _bool_value(body.get("anchor"), False):
        ok, message = await _can_mark_anchor(bucket_id, bucket)
        if not ok:
            return JSONResponse({"error": message}, status_code=400)

    list_fields = {"tags", "domain"}
    bool_fields = {"settled", "resolved", "internalized", "digested", "pinned", "protected", "anchor", "highlight"}
    scalar_fields = {
        "content", "importance", "valence", "arousal", "name", "model_valence",
        "source", "confidence", "period", "date", "summary", "raw_source",
        "source_excerpt", "event_time", "created_by", "kind", "type",
    }
    updates = {}
    for key in list_fields:
        if key in body:
            updates[key] = _string_list(body.get(key), [])
    for key in bool_fields:
        if key in body:
            updates[key] = _bool_value(body.get(key), False)
    for key in scalar_fields:
        if key in body:
            updates[key] = body.get(key)
    if any(key in body for key in ("settled", "resolved", "internalized", "digested")):
        updates["settled"] = _settled_from_body(body)
    if updates.get("pinned") or updates.get("protected"):
        updates["importance"] = 10
    if not updates:
        return JSONResponse({"error": "no valid fields"}, status_code=400)

    ok = await bucket_mgr.update(bucket_id, **updates)
    if not ok:
        return JSONResponse({"error": "update failed"}, status_code=500)
    if "content" in updates:
        _queue_memory_enrichment(bucket_id, force=True)
    fresh = await bucket_mgr.get(bucket_id)
    return JSONResponse({
        "ok": True,
        "id": bucket_id,
        "applied": sorted(updates.keys()),
        "metadata": fresh.get("metadata", {}) if fresh else {},
        "content": strip_wikilinks(fresh.get("content", "")) if fresh else "",
    })


@mcp.custom_route("/api/bucket/{bucket_id}/delete", methods=["POST"])
async def api_bucket_delete(request):
    """Soft-delete one bucket into trash."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    bucket_id = request.path_params["bucket_id"]
    if not await bucket_mgr.get(bucket_id):
        return JSONResponse({"error": "not found"}, status_code=404)
    ok = await bucket_mgr.delete(bucket_id)
    if not ok:
        return JSONResponse({"error": "delete failed"}, status_code=500)
    return JSONResponse({"ok": True, "id": bucket_id, "soft_deleted": True})


@mcp.custom_route("/api/bucket/{bucket_id}/restore", methods=["POST"])
async def api_bucket_restore(request):
    """Restore one bucket from trash."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    bucket_id = request.path_params["bucket_id"]
    if not await bucket_mgr.get(bucket_id):
        return JSONResponse({"error": "not found"}, status_code=404)
    ok = await bucket_mgr.restore(bucket_id)
    if not ok:
        return JSONResponse({"error": "restore failed"}, status_code=400)
    return JSONResponse({"ok": True, "id": bucket_id, "restored": True})


@mcp.custom_route("/api/bucket/{bucket_id}/purge", methods=["POST"])
async def api_bucket_purge(request):
    """Permanently delete one bucket file."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    bucket_id = request.path_params["bucket_id"]
    if not await bucket_mgr.get(bucket_id):
        return JSONResponse({"error": "not found"}, status_code=404)
    ok = await bucket_mgr.purge(bucket_id)
    if not ok:
        return JSONResponse({"error": "purge failed"}, status_code=500)
    return JSONResponse({"ok": True, "id": bucket_id, "purged": True})


@mcp.custom_route("/api/trash", methods=["GET"])
async def api_trash_list(request):
    """List soft-deleted buckets."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    trashed = await bucket_mgr.list_trash()
    return JSONResponse({
        "trash": [_bucket_dashboard_payload(bucket, content_chars=0) for bucket in trashed],
        "count": len(trashed),
    })


@mcp.custom_route("/api/trash/empty", methods=["POST"])
async def api_trash_empty(request):
    """Permanently delete all buckets in trash."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    count = await bucket_mgr.empty_trash()
    return JSONResponse({"ok": True, "purged": count})


@mcp.custom_route("/api/bucket/{bucket_id}/similar", methods=["GET"])
async def api_bucket_similar(request):
    """Return real similarity candidates using the existing keyword scorer."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    bucket_id = request.path_params["bucket_id"]
    bucket = await bucket_mgr.get(bucket_id)
    if not bucket:
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        n = _int_between(request.query_params.get("n"), 5, 1, 30)
    except Exception:
        n = 5
    meta = bucket.get("metadata", {}) or {}
    query_parts = [
        str(meta.get("name") or ""),
        str(meta.get("summary") or ""),
        " ".join(str(tag) for tag in meta.get("tags", []) or []),
        strip_wikilinks(bucket.get("content", "") or "")[:500],
    ]
    query = " ".join(part for part in query_parts if part.strip()).strip()
    if not query:
        return JSONResponse({"similar": []})
    matches = await bucket_mgr.search(query, limit=max(n + 5, 10), include_archive=False)
    similar = []
    for item in matches:
        if item["id"] == bucket_id:
            continue
        item_meta = item.get("metadata", {}) or {}
        similar.append({
            "id": item["id"],
            "name": item_meta.get("name", item["id"]),
            "score": round(float(item.get("score", 0)) / 100.0, 3),
            "date": (item_meta.get("event_time") or item_meta.get("created") or "")[:10],
            "summary": item_meta.get("summary", ""),
            "type": item_meta.get("type", "dynamic"),
            "tags": item_meta.get("tags", []) or [],
        })
        if len(similar) >= n:
            break
    return JSONResponse({"similar": similar})


@mcp.custom_route("/api/bucket/{bucket_id}/redehydrate", methods=["POST"])
async def api_bucket_redehydrate(request):
    """Preview metadata/body re-extraction for one bucket."""
    from starlette.responses import JSONResponse
    from utils import estimate_llm_cost

    err = _require_dashboard_auth(request)
    if err:
        return err
    bucket_id = request.path_params["bucket_id"]
    bucket = await bucket_mgr.get(bucket_id)
    if not bucket:
        return JSONResponse({"error": "not found"}, status_code=404)

    regenerate_content = False
    try:
        body = await request.json()
        if isinstance(body, dict):
            regenerate_content = _bool_value(body.get("regenerate_content"), False)
    except Exception:
        pass

    meta = bucket.get("metadata", {}) or {}
    old_content = bucket.get("content", "") or ""
    raw_source = meta.get("raw_source", "") or ""
    source_excerpt = meta.get("source_excerpt", "") or ""
    old_snapshot = {
        "content": old_content,
        "name": meta.get("name", ""),
        "summary": meta.get("summary", ""),
        "domain": meta.get("domain", []),
        "valence": meta.get("valence"),
        "arousal": meta.get("arousal"),
        "tags": [tag for tag in (meta.get("tags") or []) if not str(tag).startswith("__")],
    }

    total_in = 0
    total_out = 0
    model_used = dehydrator.model
    new_content = None
    content_for_meta = old_content
    if regenerate_content:
        if not raw_source.strip():
            return JSONResponse({"error": "此条无原文(metadata.raw_source 为空)，无法重新提炼正文"}, status_code=422)
        try:
            regen = await dehydrator.regenerate_content_from_source(
                raw_source,
                current_content=old_content,
                source_excerpt=source_excerpt,
                theme_name=old_snapshot["name"],
                theme_summary=old_snapshot["summary"],
                theme_tags=old_snapshot["tags"],
            )
        except RuntimeError as e:
            return JSONResponse({"error": str(e)}, status_code=500)
        new_content = regen.get("content", "")
        total_in += regen.get("_prompt_tokens", 0)
        total_out += regen.get("_completion_tokens", 0)
        model_used = regen.get("_model_used", model_used)
        content_for_meta = new_content

    if not content_for_meta.strip():
        return JSONResponse({"error": "正文为空，无可提炼内容"}, status_code=400)

    try:
        new_meta = await dehydrator.redehydrate(content_for_meta)
    except RuntimeError as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    raw_output = new_meta.pop("_raw_output", "")
    parse_ok = new_meta.pop("_parse_ok", True)
    total_in += new_meta.pop("_prompt_tokens", 0)
    total_out += new_meta.pop("_completion_tokens", 0)
    model_used = new_meta.pop("_model_used", model_used)
    if not parse_ok or not (new_meta.get("name") or new_meta.get("summary") or new_meta.get("tags")):
        return JSONResponse({
            "error": "LLM 输出无法解析或为空",
            "raw_output": raw_output[:1500],
            "parse_ok": parse_ok,
            "new_meta": new_meta,
        }, status_code=422)

    return JSONResponse({
        "ok": True,
        "id": bucket_id,
        "regenerated_content": new_content is not None,
        "old": old_snapshot,
        "new": {
            "content": new_content if new_content is not None else old_content,
            "name": new_meta.get("name", ""),
            "summary": new_meta.get("summary", ""),
            "domain": new_meta.get("domain", []),
            "valence": new_meta.get("valence"),
            "arousal": new_meta.get("arousal"),
            "tags": new_meta.get("tags", []),
        },
        "raw_output": raw_output[:500],
        "cost": estimate_llm_cost(model_used, total_in, total_out),
    })


@mcp.custom_route("/api/bucket/{bucket_id}/redehydrate-commit", methods=["POST"])
async def api_bucket_redehydrate_commit(request):
    """Commit edited re-extraction result."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    bucket_id = request.path_params["bucket_id"]
    bucket = await bucket_mgr.get(bucket_id)
    if not bucket:
        return JSONResponse({"error": "not found"}, status_code=404)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be JSON object"}, status_code=400)

    allowed = {"content", "name", "summary", "domain", "tags", "valence", "arousal"}
    updates = {key: body[key] for key in allowed if key in body and body[key] is not None}
    if "tags" in updates:
        existing_tags = bucket.get("metadata", {}).get("tags", []) or []
        hidden = [tag for tag in existing_tags if str(tag).startswith("__")]
        clean = [tag for tag in updates["tags"] if not str(tag).startswith("__")]
        updates["tags"] = clean + hidden
    if not updates:
        return JSONResponse({"error": "no fields to update"}, status_code=400)
    ok = await bucket_mgr.update(bucket_id, **updates)
    if not ok:
        return JSONResponse({"error": "update failed"}, status_code=500)
    fresh = await bucket_mgr.get(bucket_id)
    return JSONResponse({
        "ok": True,
        "id": bucket_id,
        "applied": sorted(updates.keys()),
        "metadata": fresh.get("metadata", {}) if fresh else {},
        "content": strip_wikilinks(fresh.get("content", "")) if fresh else "",
    })


def _merge_meta(a_meta: dict, b_meta: dict) -> dict:
    return {
        "tags": list(dict.fromkeys((b_meta.get("tags") or []) + (a_meta.get("tags") or []))),
        "domain": list(dict.fromkeys((b_meta.get("domain") or []) + (a_meta.get("domain") or []))),
        "importance": max(int(a_meta.get("importance", 5) or 5), int(b_meta.get("importance", 5) or 5)),
        "valence": round((float(a_meta.get("valence", 0.5) or 0.5) + float(b_meta.get("valence", 0.5) or 0.5)) / 2, 2),
        "arousal": round((float(a_meta.get("arousal", 0.3) or 0.3) + float(b_meta.get("arousal", 0.3) or 0.3)) / 2, 2),
    }


def _merge_preconditions(a: dict | None, b: dict | None):
    from starlette.responses import JSONResponse
    if not a or not b:
        return False, JSONResponse({"error": "bucket not found"}, status_code=404)
    if a["id"] == b["id"]:
        return False, JSONResponse({"error": "不能合并到自己"}, status_code=400)
    b_meta = b.get("metadata", {}) or {}
    if b_meta.get("protected") or b_meta.get("pinned"):
        return False, JSONResponse({"error": "目标条目为 protected/pinned，拒绝合并"}, status_code=409)
    return True, None


@mcp.custom_route("/api/bucket/{bucket_id}/merge-preview", methods=["POST"])
async def api_bucket_merge_preview(request):
    """Preview merging bucket A into target bucket B."""
    from starlette.responses import JSONResponse
    from utils import estimate_llm_cost

    err = _require_dashboard_auth(request)
    if err:
        return err
    a_id = request.path_params["bucket_id"]
    b_id = request.query_params.get("into", "")
    if not b_id:
        return JSONResponse({"error": "missing ?into=<target_id>"}, status_code=400)
    a = await bucket_mgr.get(a_id)
    b = await bucket_mgr.get(b_id)
    ok, err_response = _merge_preconditions(a, b)
    if not ok:
        return err_response
    a_content = a.get("content", "") or ""
    b_content = b.get("content", "") or ""
    if not a_content.strip() and not b_content.strip():
        return JSONResponse({"error": "两条正文都为空，无法合并"}, status_code=400)
    try:
        merged_content = await dehydrator.merge(b_content, a_content)
    except Exception as e:
        return JSONResponse({"error": f"LLM 合并失败: {e}"}, status_code=500)
    meta = _merge_meta(a.get("metadata", {}) or {}, b.get("metadata", {}) or {})
    return JSONResponse({
        "ok": True,
        "preview": True,
        "a": {"id": a_id, "name": a.get("metadata", {}).get("name", a_id)},
        "b": {"id": b_id, "name": b.get("metadata", {}).get("name", b_id)},
        "merged_content": merged_content,
        "a_content": a_content,
        "b_content": b_content,
        **meta,
        "b_summary": b.get("metadata", {}).get("summary", ""),
        "b_event_time": b.get("metadata", {}).get("event_time", ""),
        "b_created": b.get("metadata", {}).get("created", ""),
        "cost": estimate_llm_cost(dehydrator.model, 0, 0),
    })


@mcp.custom_route("/api/bucket/{bucket_id}/merge-commit", methods=["POST"])
async def api_bucket_merge_commit(request):
    """Commit A into B, then soft-delete A."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    a_id = request.path_params["bucket_id"]
    b_id = request.query_params.get("into", "")
    if not b_id:
        return JSONResponse({"error": "missing ?into=<target_id>"}, status_code=400)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    merged_content = str(body.get("merged_content") or "")
    if not merged_content.strip():
        return JSONResponse({"error": "merged_content is required"}, status_code=400)
    a = await bucket_mgr.get(a_id)
    b = await bucket_mgr.get(b_id)
    ok, err_response = _merge_preconditions(a, b)
    if not ok:
        return err_response
    meta = _merge_meta(a.get("metadata", {}) or {}, b.get("metadata", {}) or {})
    updated = await bucket_mgr.update(
        b_id,
        content=merged_content,
        tags=meta["tags"],
        domain=meta["domain"],
        importance=meta["importance"],
        valence=meta["valence"],
        arousal=meta["arousal"],
    )
    if not updated:
        return JSONResponse({"error": "target update failed"}, status_code=500)
    deleted = await bucket_mgr.delete(a_id)
    if not deleted:
        return JSONResponse({"error": "target updated, but source delete failed", "merged_into": b_id}, status_code=500)
    fresh = await bucket_mgr.get(b_id)
    return JSONResponse({
        "ok": True,
        "merged_into": b_id,
        "deleted": a_id,
        "metadata": fresh.get("metadata", {}) if fresh else {},
    })


@mcp.custom_route("/api/search", methods=["GET"])
async def api_search(request):
    """Search buckets by query."""
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    query = request.query_params.get("q", "")
    if not query:
        return JSONResponse({"error": "missing q parameter"}, status_code=400)
    simulate = _bool_value(request.query_params.get("simulate"), False)
    limit = _int_between(request.query_params.get("limit"), 10, 1, 100)
    try:
        matches = await bucket_mgr.search(query, limit=limit)
        if not simulate:
            bucket_mgr.record_search_hits(query, matches, limit=limit)
        result = []
        for b in matches:
            meta = b.get("metadata", {})
            settled = is_settled(meta)
            result.append({
                "id": b["id"],
                "name": meta.get("name", b["id"]),
                "type": meta.get("type", "dynamic"),
                "score": b.get("score", 0),
                "domain": meta.get("domain", []),
                "tags": meta.get("tags", []),
                "valence": meta.get("valence", 0.5),
                "arousal": meta.get("arousal", 0.3),
                "settled": settled,
                "resolved": settled,
                "pinned": meta.get("pinned", False),
                "anchor": meta.get("anchor", False),
                "period": meta.get("period"),
                "date": meta.get("date"),
                "last_active": meta.get("last_active", ""),
                "created": meta.get("created", ""),
                "content_preview": strip_wikilinks(b.get("content", ""))[:200],
            })
        return JSONResponse(result)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@mcp.custom_route("/api/hit-stats", methods=["GET"])
async def api_hit_stats(request):
    """Return persisted recall/surfacing statistics for the Breath observatory."""
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    qp = request.query_params
    try:
        data = await bucket_mgr.get_hit_stats(
            limit=_int_between(qp.get("limit"), 50, 1, 2000),
            include_zero=_bool_value(qp.get("include_zero"), False),
            order=qp.get("order", "desc"),
            exclude_gated=_bool_value(qp.get("exclude_gated"), False),
        )
        return JSONResponse(data)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@mcp.custom_route("/api/hit-stats/reset", methods=["POST"])
async def api_hit_stats_reset(request):
    """Reset persisted recall/surfacing statistics."""
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    bucket_mgr.reset_hit_stats()
    return JSONResponse({"ok": True})


@mcp.custom_route("/api/recent-searches", methods=["GET"])
async def api_recent_searches(request):
    """Return recent real recall/surfacing traces, excluding simulator requests."""
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        limit = _int_between(request.query_params.get("limit"), 10, 1, 20)
        return JSONResponse({"items": bucket_mgr.get_recent_searches(limit=limit)})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@mcp.custom_route("/api/import/upload", methods=["POST"])
async def api_import_upload(request):
    """Upload or paste conversation text, then start the import worker."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    if import_engine.is_running:
        return JSONResponse({"error": "Import already running"}, status_code=409)

    content_type = request.headers.get("content-type", "")
    filename = ""
    try:
        if "multipart/form-data" in content_type:
            form = await request.form()
            file_field = form.get("file")
            if not file_field:
                return JSONResponse({"error": "No file field"}, status_code=400)
            raw_bytes = await file_field.read()
            filename = getattr(file_field, "filename", "upload")
            raw_content = raw_bytes.decode("utf-8", errors="replace")
        else:
            body = await request.body()
            raw_content = body.decode("utf-8", errors="replace")
            filename = request.query_params.get("filename", "upload")
        if not raw_content.strip():
            return JSONResponse({"error": "Empty file"}, status_code=400)

        preserve_raw = str(request.query_params.get("preserve_raw", "")).lower() in {"1", "true", "yes", "on"}
        resume = str(request.query_params.get("resume", "")).lower() in {"1", "true", "yes", "on"}
        mode = str(request.query_params.get("mode", "large")).lower()
        if mode not in {"small", "large"}:
            mode = "large"
        max_chunks = _int_between(request.query_params.get("max_chunks"), 0, 0, 100000)
    except Exception as e:
        return JSONResponse({"error": f"Failed to read upload: {e}"}, status_code=400)

    async def _run_import():
        try:
            await import_engine.start(
                raw_content,
                filename,
                preserve_raw=preserve_raw,
                resume=resume,
                max_chunks=max_chunks,
                mode=mode,
            )
        except Exception as e:
            logger.error(f"Import failed: {e}", exc_info=True)

    asyncio.create_task(_run_import())
    return JSONResponse({
        "status": "started",
        "filename": filename,
        "size_bytes": len(raw_content.encode("utf-8")),
        "mode": mode,
        "preserve_raw": preserve_raw,
    })


@mcp.custom_route("/api/import/status", methods=["GET"])
async def api_import_status(request):
    """Return current import progress."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    return JSONResponse(import_engine.get_status())


@mcp.custom_route("/api/import/pause", methods=["POST"])
async def api_import_pause(request):
    """Pause the running import after the current chunk."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    if not import_engine.is_running:
        return JSONResponse({"error": "No import running"}, status_code=400)
    import_engine.pause()
    return JSONResponse({"status": "pause_requested"})


@mcp.custom_route("/api/import/patterns", methods=["GET"])
async def api_import_patterns(request):
    """Return post-import pattern candidates when that backend is available."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        return JSONResponse({"patterns": await import_engine.detect_patterns()})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@mcp.custom_route("/api/import/results", methods=["GET"])
async def api_import_results(request):
    """List recently created buckets for the import workbench queue."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        limit = _int_between(request.query_params.get("limit"), 50, 1, 1000)
        source_filter = str(request.query_params.get("source", "all") or "all")
        buckets = await bucket_mgr.list_all(include_archive=False)
        buckets.sort(key=lambda item: item.get("metadata", {}).get("created", ""), reverse=True)
        if source_filter != "all":
            buckets = [
                bucket for bucket in buckets
                if (bucket.get("metadata", {}).get("created_by", "ai") == source_filter)
            ]
        return JSONResponse({
            "buckets": [_bucket_dashboard_payload(bucket, content_chars=300) for bucket in buckets[:limit]],
            "total": len(buckets),
        })
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@mcp.custom_route("/api/import/review", methods=["POST"])
async def api_import_review(request):
    """Apply simple review actions to imported buckets."""
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)
    decisions = body.get("decisions", []) if isinstance(body, dict) else []
    if not decisions:
        return JSONResponse({"error": "No decisions provided"}, status_code=400)
    applied = 0
    errors = 0
    for decision in decisions:
        bucket_id = str(decision.get("bucket_id") or "")
        action = str(decision.get("action") or "")
        if not bucket_id or not action:
            continue
        try:
            if action == "important":
                await bucket_mgr.update(bucket_id, importance=9)
            elif action == "pin":
                await bucket_mgr.update(bucket_id, pinned=True)
            elif action == "noise":
                await bucket_mgr.update(bucket_id, settled=True, importance=1)
            elif action == "delete":
                await bucket_mgr.delete(bucket_id)
            applied += 1
        except Exception as e:
            logger.warning(f"Review action failed for {bucket_id}: {e}")
            errors += 1
    return JSONResponse({"applied": applied, "errors": errors})


RECALL_DEFAULTS = {
    "graph_weight": 0.50,
    "keyword_weight": 0.30,
    "importance_weight": 0.15,
    "freshness_weight": 0.05,
    "min_score": 0.5,
    "limit": 5,
    "keyword_min_score": 0.05,
    "min_partner_pmi": 0.5,
    "strong_node_weight": 3.0,
    "corroborate_keyword_score": 0.45,
    "min_evidence": "medium",
}


def _recall_settings() -> dict:
    return recall_settings(_active_config())


async def _recall_candidates(
    query: str, exclude_ids: set, top_k: int, min_evidence: str | None = None
) -> list[dict]:
    """Exact recall candidates plus gated semantic fallback (recall_engine 二梯队)."""
    all_buckets = await bucket_mgr.list_all(include_archive=True)
    active_config = _active_config()
    scored, debug = await recall_with_fallback(
        query=query,
        buckets=all_buckets,
        bucket_mgr=bucket_mgr,
        graph=_active_cooccurrence_graph(),
        config=active_config,
        limit=top_k,
        exclude_ids=exclude_ids,
        include_archive=False,
        gate_min_evidence=min_evidence,
    )
    if not scored:
        logger.info(
            "API recall found no memory | reason=%s terms=%s matched_nodes=%s",
            debug.get("reason"),
            debug.get("terms"),
            debug.get("matched_nodes"),
        )
    return scored


@mcp.custom_route("/api/recall", methods=["GET"])
async def api_recall(request):
    """Exact recall for chat injection: keyword + co-occurrence graph,
    plus one-hop memory_edges, summary-first content."""
    from starlette.responses import JSONResponse

    # 双认证：写入 token（聊天后端）或 dashboard 登录态
    if not _authorized_memory_write(request):
        err = _require_dashboard_auth(request)
        if err:
            return err

    params = request.query_params
    query = str(params.get("q") or "").strip()
    if not query:
        return JSONResponse({"error": "missing q parameter"}, status_code=400)
    settings = _recall_settings()
    limit = _int_between(params.get("limit"), settings["limit"], 1, 20)
    related_per = _int_between(params.get("related_per"), 1, 0, 5)
    min_confidence = _float_between(params.get("min_confidence"), 0.55, 0.0, 1.0)
    min_score = _float_between(params.get("min_score"), settings["min_score"], 0.0, 1.0)
    raw_min_evidence = str(params.get("min_evidence") or "").strip().lower()
    min_evidence = raw_min_evidence if raw_min_evidence in {"weak", "medium", "strong"} else str(settings.get("min_evidence", "medium"))
    max_chars = _int_between(params.get("max_chars"), 6000, 200, 50000)
    do_touch = str(params.get("touch", "1")) not in {"0", "false"}
    # record=0 → 真 dry-run：不写命中统计（配合 touch=0 给模拟面板用）
    do_record = str(params.get("record", "1")) not in {"0", "false"}
    exclude_ids = {
        s.strip() for s in str(params.get("exclude_ids") or "").split(",") if s.strip()
    }

    try:
        scored = await _recall_candidates(
            query, exclude_ids, top_k=max(limit * 3, 10), min_evidence=min_evidence)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)

    used = 0
    matches = []
    hit_ids = []
    hit_buckets = []
    for item in scored:
        if len(matches) >= limit:
            break
        if item["score"] < min_score:
            break
        # 证据门槛与分数排序无关，弱证据跳过而不是截断
        if not passes_evidence(item, min_evidence):
            continue
        bucket = item["bucket"]
        meta = bucket.get("metadata", {})
        content = _memory_recall_content(bucket)
        if used + len(content) > max_chars and matches:
            break
        used += len(content)
        hit_ids.append(bucket["id"])
        hit_buckets.append(bucket)
        matches.append({
            "id": bucket["id"],
            "name": meta.get("name", bucket["id"]),
            "tags": meta.get("tags", []),
            "domain": meta.get("domain", []),
            "importance": meta.get("importance", 5),
            "score": item["score"],
            "graph_score": item["graph_score"],
            "keyword_score": item["keyword_score"],
            "importance_score": item["importance_score"],
            "freshness_score": item["freshness_score"],
            "evidence": item.get("evidence", ""),
            # 二梯队身份要透明：批改台/hook 得知道这条是语义兜底捞的
            "source": item.get("source", "exact"),
            "semantic_score": item.get("semantic_score"),
            "corroborate_ratio": item.get("corroborate_ratio"),
            "created": meta.get("created", ""),
            "content": content,
        })
        if do_touch:
            try:
                await bucket_mgr.touch(bucket["id"])
            except Exception:
                pass

    related = []
    related_buckets = []
    if hit_ids and related_per > 0 and used < max_chars:
        seen = set(hit_ids)
        edges = memory_edge_store.related_edges(
            hit_ids, min_confidence=min_confidence, limit_per_source=related_per,
        )
        for edge in edges:
            target_id = edge.get("target")
            if not target_id or target_id in seen or target_id in exclude_ids:
                continue
            target = await bucket_mgr.get(target_id)
            if not target:
                continue
            meta = target.get("metadata", {})
            if meta.get("type") == "feel":
                continue
            content = _memory_recall_content(target)
            if used + len(content) > max_chars:
                break
            used += len(content)
            seen.add(target_id)
            related_buckets.append(target)
            related.append({
                "source": edge.get("source"),
                "relation_type": edge.get("relation_type", "relates_to"),
                "confidence": edge.get("confidence", 0.0),
                "reason": edge.get("reason", ""),
                "direction": edge.get("direction", "outgoing"),
                "origin": edge.get("origin", "manual"),
                "bucket": {
                    "id": target_id,
                    "name": meta.get("name", target_id),
                    "tags": meta.get("tags", []),
                    "content": content,
                },
            })

    if do_record:
        bucket_mgr.record_search_hits(query, hit_buckets + related_buckets, limit=len(hit_buckets) + len(related_buckets) or limit)
    return JSONResponse({"query": query, "matches": matches, "related": related})


@mcp.custom_route("/api/network", methods=["GET"])
async def api_network(request):
    """Get memory edge network for visualization."""
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        all_buckets = await bucket_mgr.list_all(include_archive=False)
        nodes = []
        edges = []

        for b in all_buckets:
            meta = b.get("metadata", {})
            bid = b["id"]
            settled = is_settled(meta)
            nodes.append({
                "id": bid,
                "name": meta.get("name", bid),
                "type": meta.get("type", "dynamic"),
                "domain": meta.get("domain", []),
                "valence": meta.get("valence", 0.5),
                "arousal": meta.get("arousal", 0.3),
                "score": decay_engine.calculate_score(meta),
                "importance": meta.get("importance", 5),
                "confidence": meta.get("confidence", 0.5),
                "settled": settled,
                "resolved": settled,
                "pinned": meta.get("pinned", False),
                "anchor": meta.get("anchor", False),
            })
        node_ids = {node["id"] for node in nodes}
        for edge in memory_edge_store.list_edges():
            if edge.get("origin") == "rejected":
                continue
            if edge["source"] in node_ids and edge["target"] in node_ids:
                edges.append({
                    "source": edge["source"],
                    "target": edge["target"],
                    "similarity": edge["confidence"],
                    "kind": "memory_edge",
                    "relation_type": edge["relation_type"],
                    "confidence": edge["confidence"],
                    "reason": edge["reason"],
                    "origin": edge.get("origin", "manual"),
                })

        return JSONResponse({"nodes": nodes, "edges": edges})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@mcp.custom_route("/api/edges", methods=["GET"])
async def api_edges(request):
    """List explicit memory edges."""
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    return JSONResponse({"edges": memory_edge_store.list_edges()})


@mcp.custom_route("/api/edges", methods=["POST"])
async def api_edges_create(request):
    """Manually create an explicit memory edge (dashboard curation)."""
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "json body must be an object"}, status_code=400)

    source = str(body.get("source") or "").strip()
    target = str(body.get("target") or "").strip()
    if not source or not target or source == target:
        return JSONResponse({"error": "invalid source/target"}, status_code=400)
    if not MEMORY_ID_RE.fullmatch(source) or not MEMORY_ID_RE.fullmatch(target):
        return JSONResponse({"error": "invalid bucket id"}, status_code=400)
    for end_id in (source, target):
        if not await bucket_mgr.get(end_id):
            return JSONResponse({"error": "bucket not found: " + end_id}, status_code=404)

    relation_type = str(body.get("relation_type") or "relates_to").strip()
    if relation_type not in RELATION_TYPES:
        return JSONResponse({"error": "invalid relation_type"}, status_code=400)

    # 手动连的边默认高置信度，确保过 breath 的 min_confidence 门槛
    edge = memory_edge_store.add_edge(
        source,
        target,
        relation_type,
        confidence=_float_between(body.get("confidence"), 0.9),
        reason=str(body.get("reason") or "").strip() or "dashboard manual link",
        origin="manual",
    )
    if not edge:
        return JSONResponse({"error": "edge rejected"}, status_code=400)
    return JSONResponse({"status": "created", "edge": edge})


@mcp.custom_route("/api/edges/review", methods=["POST"])
async def api_edges_review(request):
    """Confirm or reject a memory edge from dashboard curation."""
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "json body must be an object"}, status_code=400)

    source = str(body.get("source") or "").strip()
    target = str(body.get("target") or "").strip()
    relation_type = str(body.get("relation_type") or "").strip()
    action = str(body.get("action") or "").strip().lower()
    if not source or not target or source == target:
        return JSONResponse({"error": "invalid source/target"}, status_code=400)
    if action not in {"confirm", "reject"}:
        return JSONResponse({"error": "invalid action"}, status_code=400)

    if action == "confirm":
        edge = memory_edge_store.confirm_edge(
            source,
            target,
            relation_type,
            confidence=_float_between(body.get("confidence"), 0.85, 0.0, 1.0),
        )
        status = "confirmed"
    else:
        edge = memory_edge_store.reject_edge(source, target, relation_type)
        status = "rejected"
    if not edge:
        return JSONResponse({"error": "edge not found"}, status_code=404)
    return JSONResponse({"status": status, "edge": edge})


@mcp.custom_route("/api/edges", methods=["DELETE"])
async def api_edges_delete(request):
    """Remove explicit memory edges between two buckets."""
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    params = request.query_params
    source = str(body.get("source") or params.get("source") or "").strip()
    target = str(body.get("target") or params.get("target") or "").strip()
    relation_type = str(body.get("relation_type") or params.get("relation_type") or "").strip()
    if not source or not target:
        return JSONResponse({"error": "missing source/target"}, status_code=400)
    removed = memory_edge_store.remove_edge(source, target, relation_type)
    if not removed:
        return JSONResponse({"error": "edge not found"}, status_code=404)
    return JSONResponse({"status": "deleted", "removed": removed})


@mcp.custom_route("/api/export", methods=["GET"])
async def api_export(request):
    """Export buckets + edges as a portable JSON pack for manual sync."""
    from starlette.responses import Response as StarletteResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    include_archive = request.query_params.get("archive", "1") not in {"0", "false"}
    all_buckets = await bucket_mgr.list_all(include_archive=include_archive)
    items = []
    for b in all_buckets:
        items.append({
            "id": b["id"],
            "content": b.get("content", ""),
            "metadata": dict(b.get("metadata", {})),
        })
    pack = {
        "format": "ombre-export/1",
        "exported_at": _current_time_iso(),
        "buckets": items,
        "edges": memory_edge_store.list_edges(),
    }
    payload = _json_lib.dumps(pack, ensure_ascii=False, indent=1, default=str)
    stamp = _current_time_iso()[:10]
    return StarletteResponse(
        payload,
        media_type="application/json; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="ombre-export-%s.json"' % stamp,
        },
    )


@mcp.custom_route("/api/breath-debug", methods=["GET"])
async def api_breath_debug(request):
    """Debug endpoint: simulate breath scoring and return per-bucket breakdown."""
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    query = request.query_params.get("q", "")
    q_valence = request.query_params.get("valence")
    q_arousal = request.query_params.get("arousal")
    q_valence = float(q_valence) if q_valence else None
    q_arousal = float(q_arousal) if q_arousal else None

    try:
        all_buckets = await bucket_mgr.list_all(include_archive=False)
        results = []
        w = {
            "topic": bucket_mgr.w_topic,
            "emotion": bucket_mgr.w_emotion,
            "time": bucket_mgr.w_time,
            "importance": bucket_mgr.w_importance,
        }
        w_sum = sum(w.values())

        for bucket in all_buckets:
            meta = bucket.get("metadata", {})
            bid = bucket["id"]
            try:
                topic = bucket_mgr._calc_topic_score(query, bucket) if query else 0.0
                emotion = bucket_mgr._calc_emotion_score(q_valence, q_arousal, meta)
                time_s = bucket_mgr._calc_time_score(meta)
                imp = max(1, min(10, int(meta.get("importance", 5)))) / 10.0

                raw_total = (
                    topic * w["topic"]
                    + emotion * w["emotion"]
                    + time_s * w["time"]
                    + imp * w["importance"]
                )
                normalized = (raw_total / w_sum) * 100 if w_sum > 0 else 0
                settled = is_settled(meta)
                if settled:
                    normalized *= 0.3

                results.append({
                    "id": bid,
                    "name": meta.get("name", bid),
                    "domain": meta.get("domain", []),
                    "type": meta.get("type", "dynamic"),
                    "settled": settled,
                    "resolved": settled,
                    "pinned": meta.get("pinned", False),
                    "anchor": meta.get("anchor", False),
                    "scores": {
                        "topic": round(topic, 4),
                        "emotion": round(emotion, 4),
                        "time": round(time_s, 4),
                        "importance": round(imp, 4),
                    },
                    "weights": w,
                    "raw_total": round(raw_total, 4),
                    "normalized": round(normalized, 2),
                    "passed_threshold": normalized >= bucket_mgr.fuzzy_threshold,
                })
            except Exception:
                continue

        results.sort(key=lambda x: x["normalized"], reverse=True)
        passed = [r for r in results if r["passed_threshold"]]
        return JSONResponse({
            "query": query,
            "valence": q_valence,
            "arousal": q_arousal,
            "weights": w,
            "threshold": bucket_mgr.fuzzy_threshold,
            "total_candidates": len(results),
            "passed_count": len(passed),
            "results": results[:50],  # top 50 for debug
        })
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@mcp.custom_route("/api/reflection/run", methods=["POST"])
async def api_reflection_run(request):
    """Run daily reflection from dashboard or trusted local callers; weekly obeys reflection.weekly_enabled."""
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    try:
        result = await reflection_engine.reflect(
            period=str(body.get("period") or "daily"),
            bucket_mgr=bucket_mgr,
            force=_bool_value(body.get("force"), False),
        )
        return JSONResponse(result)
    except Exception as e:
        logger.warning("Reflection API failed: %s", e)
        return JSONResponse({"error": str(e)}, status_code=500)


@mcp.custom_route("/dashboard", methods=["GET"])
async def dashboard(request):
    """Serve the dashboard HTML page."""
    from starlette.responses import HTMLResponse
    import os
    dashboard_path = os.path.join(os.path.dirname(__file__), "dashboard.html")
    try:
        with open(dashboard_path, "r", encoding="utf-8") as f:
            return HTMLResponse(f.read())
    except FileNotFoundError:
        return HTMLResponse("<h1>dashboard.html not found</h1>", status_code=404)


_V2_ROOT_ASSETS = {
    "auth-token.js",
    "ombre-bridge.js",
    "theme-system.js",
    "redehy-modal.css",
    "redehy-modal.js",
    "manifest.json",
    "favicon.ico",
    "favicon.svg",
    "favicon-16.png",
    "favicon-32.png",
    "favicon-48.png",
    "favicon-64.png",
    "favicon-180.png",
    "favicon-192.png",
    "favicon-192-maskable.png",
    "favicon-256.png",
    "favicon-512.png",
    "favicon-512-maskable.png",
}
_V2_SECTIONS = {"assets", "cells", "console", "mobile", "network"}
_V2_CONSOLE_SUBPAGES = {"breath", "config", "import", "trash"}


def _v2_static_root() -> str:
    import os
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "v2")


def _v2_safe_candidate(rel_path: str) -> str | None:
    import os

    rel = str(rel_path or "index.html").replace("\\", "/").lstrip("/")
    full = os.path.abspath(os.path.join(_v2_static_root(), rel))
    root = os.path.abspath(_v2_static_root())
    if full == root or not full.startswith(root + os.sep):
        return None
    return full if os.path.isfile(full) else None


async def _serve_v2_static(rel_path: str):
    """Serve copied v2 dashboard resources without redirecting /dashboard."""
    from starlette.responses import FileResponse, HTMLResponse
    import os

    raw = str(rel_path or "index.html").replace("\\", "/").lstrip("/")
    raw = raw.split("?", 1)[0].split("#", 1)[0]
    if not raw:
        raw = "index.html"

    candidates = [raw]
    raw_no_slash = raw.rstrip("/")
    parts = [p for p in raw_no_slash.split("/") if p]
    basename = parts[-1] if parts else ""
    looks_like_page = raw.endswith("/") or (basename and "." not in basename)

    if parts and parts[0] in {"cells", "console", "network", "mobile"} and looks_like_page:
        candidates.append(parts[0] + "/index.html")

    if parts and parts[0] == "console":
        if len(parts) >= 2 and parts[1] in _V2_ROOT_ASSETS:
            candidates.append(parts[1])
        if len(parts) >= 3 and parts[1] in _V2_CONSOLE_SUBPAGES:
            candidates.append("console/" + "/".join(parts[2:]))
            if parts[2] in _V2_ROOT_ASSETS:
                candidates.append(parts[2])

    for candidate in candidates:
        full = _v2_safe_candidate(candidate)
        if full:
            return FileResponse(full)

    return HTMLResponse("not found", status_code=404)


@mcp.custom_route("/v2", methods=["GET"])
async def v2_static_root(request):
    from starlette.responses import RedirectResponse
    return RedirectResponse(url="/dashboard", status_code=302)


@mcp.custom_route("/v2/{path:path}", methods=["GET"])
async def v2_static_path(request):
    path = request.path_params.get("path") or ""
    if not path.strip("/"):
        from starlette.responses import RedirectResponse
        return RedirectResponse(url="/dashboard", status_code=302)
    return await _serve_v2_static(path)


@mcp.custom_route("/assets/{path:path}", methods=["GET"])
async def v2_assets_static(request):
    return await _serve_v2_static("assets/" + (request.path_params.get("path") or ""))


@mcp.custom_route("/cells", methods=["GET"])
async def v2_cells_root(request):
    return await _serve_v2_static("cells/index.html")


@mcp.custom_route("/cells/{path:path}", methods=["GET"])
async def v2_cells_static(request):
    return await _serve_v2_static("cells/" + (request.path_params.get("path") or "index.html"))


@mcp.custom_route("/console", methods=["GET"])
async def v2_console_root(request):
    return await _serve_v2_static("console/index.html")


@mcp.custom_route("/console/{path:path}", methods=["GET"])
async def v2_console_static(request):
    return await _serve_v2_static("console/" + (request.path_params.get("path") or "index.html"))


@mcp.custom_route("/mobile", methods=["GET"])
async def v2_mobile_root(request):
    return await _serve_v2_static("mobile/index.html")


@mcp.custom_route("/mobile/{path:path}", methods=["GET"])
async def v2_mobile_static(request):
    return await _serve_v2_static("mobile/" + (request.path_params.get("path") or "index.html"))


@mcp.custom_route("/network", methods=["GET"])
async def v2_network_root(request):
    return await _serve_v2_static("network/index.html")


@mcp.custom_route("/network/{path:path}", methods=["GET"])
async def v2_network_static(request):
    return await _serve_v2_static("network/" + (request.path_params.get("path") or "index.html"))


@mcp.custom_route("/{asset_name}", methods=["GET"])
async def v2_root_static_asset(request):
    asset_name = request.path_params.get("asset_name") or ""
    if asset_name not in _V2_ROOT_ASSETS:
        from starlette.responses import HTMLResponse
        return HTMLResponse("not found", status_code=404)
    return await _serve_v2_static(asset_name)


def _runtime_config_path() -> str:
    return (
        config.get("_runtime_config_path")
        or os.environ.get("OMBRE_RUNTIME_CONFIG_PATH", "")
        or os.path.join(config.get("state_dir") or os.path.dirname(os.path.abspath(__file__)), "config.runtime.yaml")
    )


def _read_runtime_config_yaml() -> dict:
    import yaml

    path = _runtime_config_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        logger.warning("Failed to read runtime config yaml", exc_info=True)
        return {}


def _write_runtime_config_yaml(data: dict) -> None:
    import yaml

    path = _runtime_config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(data or {}, f, default_flow_style=False, allow_unicode=True)


def _persist_runtime_overlay(patch: dict) -> None:
    runtime = _read_runtime_config_yaml()
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(runtime.get(key), dict):
            runtime[key].update(value)
        else:
            runtime[key] = value
    _write_runtime_config_yaml(runtime)


def _mask_api_key(api_key: str) -> str:
    api_key = str(api_key or "")
    if not api_key:
        return ""
    if len(api_key) < 12:
        return "***"
    return f"{api_key[:6]}...{api_key[-4:]}"


def _api_profiles_state(runtime: dict | None = None) -> dict:
    runtime = runtime if isinstance(runtime, dict) else _read_runtime_config_yaml()
    raw = runtime.get("api_profiles")
    if not isinstance(raw, dict):
        raw = {}
    if not raw and isinstance(runtime.get("profiles"), dict):
        raw = {"active": runtime.get("active"), "profiles": runtime.get("profiles")}

    profiles = {}
    raw_profiles = raw.get("profiles") if isinstance(raw.get("profiles"), dict) else {}
    for pid, profile in raw_profiles.items():
        if not isinstance(profile, dict):
            continue
        pid = str(pid)
        profiles[pid] = {
            "name": str(profile.get("name") or pid),
            "model": str(profile.get("model") or ""),
            "base_url": str(profile.get("base_url") or ""),
            "api_key": str(profile.get("api_key") or ""),
        }
    active = raw.get("active")
    active = str(active) if active else None
    if active and active not in profiles:
        active = None
    return {"active": active, "profiles": profiles}


def _write_api_profiles_state(state: dict) -> None:
    runtime = _read_runtime_config_yaml()
    runtime["api_profiles"] = {
        "active": state.get("active") or None,
        "profiles": state.get("profiles") or {},
    }
    _write_runtime_config_yaml(runtime)


def _generate_api_profile_id(profiles: dict) -> str:
    index = 1
    while f"p{index:03d}" in profiles:
        index += 1
    return f"p{index:03d}"


def _current_api_effective() -> dict:
    return {
        "model": getattr(dehydrator, "model", ""),
        "base_url": getattr(dehydrator, "base_url", ""),
        "api_key_mask": _mask_api_key(getattr(dehydrator, "api_key", "")),
        "api_available": bool(getattr(dehydrator, "api_available", False)),
    }


def _reload_dehydrator_from_tagging(tagging_cfg: dict) -> None:
    tagging_cfg = tagging_cfg if isinstance(tagging_cfg, dict) else {}
    dehydrator.model = tagging_cfg.get("model", "deepseek-chat")
    dehydrator.base_url = tagging_cfg.get("base_url", "")
    dehydrator.api_key = tagging_cfg.get("api_key", "")
    if hasattr(dehydrator, "_normalize_thinking_mode"):
        dehydrator.thinking_mode = dehydrator._normalize_thinking_mode(tagging_cfg.get("thinking_mode", ""))
    dehydrator.max_tokens = tagging_cfg.get("max_tokens", 1024)
    dehydrator.temperature = tagging_cfg.get("temperature", 0.1)
    dehydrator.api_available = bool(dehydrator.api_key)
    if hasattr(dehydrator, "client"):
        if dehydrator.api_key:
            from openai import AsyncOpenAI
            dehydrator.client = AsyncOpenAI(
                api_key=dehydrator.api_key,
                base_url=dehydrator.base_url,
                timeout=60.0,
            )
        else:
            dehydrator.client = None


def _static_tagging_fallback_config() -> dict:
    import yaml

    tagging = {
        "model": "deepseek-chat",
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "thinking_mode": "",
        "max_tokens": 1024,
        "temperature": 0.1,
    }
    config_path = os.environ.get(
        "OMBRE_CONFIG_PATH",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml"),
    )
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                raw_config = yaml.safe_load(f) or {}
            if isinstance(raw_config, dict):
                legacy_key = "de" + "hydration"
                legacy_tagging = raw_config.get(legacy_key)
                if isinstance(legacy_tagging, dict):
                    tagging.update(legacy_tagging)
                file_tagging = raw_config.get("tagging")
                if isinstance(file_tagging, dict):
                    tagging.update(file_tagging)
        except Exception:
            logger.warning("Failed to read static tagging fallback", exc_info=True)

    env_api_key = os.environ.get("OMBRE_API_KEY", "")
    if env_api_key:
        tagging["api_key"] = env_api_key
    env_base_url = os.environ.get("OMBRE_BASE_URL", "")
    if env_base_url:
        tagging["base_url"] = env_base_url
    env_tagging_base_url = os.environ.get("OMBRE_TAGGING_BASE_URL", "") or os.environ.get("OMBRE_" + "DEHYDRATION" + "_BASE_URL", "")
    if env_tagging_base_url:
        tagging["base_url"] = env_tagging_base_url
    env_tagging_model = os.environ.get("OMBRE_TAGGING_MODEL", "") or os.environ.get("OMBRE_" + "DEHYDRATION" + "_MODEL", "") or os.environ.get("OMBRE_MODEL", "")
    if env_tagging_model:
        tagging["model"] = env_tagging_model
    return tagging


def _apply_api_profile(profile: dict | None) -> dict:
    runtime = _read_runtime_config_yaml()
    if profile:
        tagging_cfg = dict(config.get("tagging", {}) if isinstance(config.get("tagging", {}), dict) else {})
        for key in ("model", "base_url", "api_key"):
            tagging_cfg[key] = profile.get(key, "")
        runtime["tagging"] = tagging_cfg
    else:
        tagging_cfg = _static_tagging_fallback_config()
        runtime.pop("tagging", None)

    config["tagging"] = tagging_cfg
    _reload_dehydrator_from_tagging(tagging_cfg)
    _write_runtime_config_yaml(runtime)
    return _current_api_effective()


def _api_profile_public(pid: str, profile: dict) -> dict:
    return {
        "id": pid,
        "name": profile.get("name") or pid,
        "model": profile.get("model") or "",
        "base_url": profile.get("base_url") or "",
        "api_key_mask": _mask_api_key(profile.get("api_key", "")),
        "has_key": bool(profile.get("api_key")),
    }


_DECAY_SCHEMA = [
    {"key": "feel_score", "label": "feel 基础权重", "min": 0, "max": 100, "step": 1, "hint": "feel / 日印象等固定条目的显示权重。0 = 跟普通条目一起计算。"},
    {"key": "protected_score", "label": "常驻权重", "min": 50, "max": 1000, "step": 10, "hint": "pinned / protected / permanent 条目的固定高权重。"},
    {"key": "highlight_boost_pct", "label": "重要加成 %", "min": 0, "max": 50, "step": 1, "hint": "highlight 条目在自然权重上额外上浮的比例。"},
    {"key": "surface_threshold", "label": "浮现阈值", "min": 1, "max": 80, "step": 1, "hint": "UI 判断条目是否活跃的参考线。"},
    {"key": "archive_threshold", "label": "低活跃阈值", "min": 0.01, "max": 2.0, "step": 0.01, "hint": "自然衰减低于此值时可进入低活跃处理。"},
    {"key": "decay_lambda", "label": "衰减速率 λ", "min": 0.01, "max": 0.30, "step": 0.01, "hint": "时间衰减斜率。越大，旧条目降得越快。"},
    {"key": "arousal_boost", "label": "arousal 加成", "min": 0.0, "max": 2.0, "step": 0.1, "hint": "高唤醒度对自然权重的放大系数。"},
    {"key": "emotion_base", "label": "情感基线", "min": 0.5, "max": 2.0, "step": 0.1, "hint": "情感权重的最低基线。"},
    {"key": "settled_factor", "label": "Settled 系数", "min": 0.01, "max": 0.50, "step": 0.01, "hint": "Settled 条目的自然权重乘数。越低，越不容易浮上来。"},
    {"key": "urgency_boost", "label": "高唤醒加成", "min": 1.0, "max": 3.0, "step": 0.1, "hint": "未 settled 且 arousal 较高时的额外放大。"},
]


def _decay_runtime_payload(values: dict) -> dict:
    payload = dict(values)
    if "decay_lambda" in values:
        payload["lambda"] = values["decay_lambda"]
    if "archive_threshold" in values:
        payload["threshold"] = values["archive_threshold"]
    emotion = dict(config.get("decay", {}).get("emotion_weights", {}) or {})
    if "emotion_base" in values:
        emotion["base"] = values["emotion_base"]
    if "arousal_boost" in values:
        emotion["arousal_boost"] = values["arousal_boost"]
    if emotion:
        payload["emotion_weights"] = emotion
    return payload


def _apply_decay_config(values: dict) -> dict:
    clean = {}
    aliases = {
        "resolved_factor": "settled_factor",
        "internalized_resolved_factor": "settled_factor",
    }
    for key, value in (values or {}).items():
        key = aliases.get(key, key)
        if key not in DecayEngine.DEFAULTS:
            continue
        try:
            clean[key] = float(value)
        except (TypeError, ValueError):
            continue
    if not clean:
        return decay_engine.current_overrides()
    decay_cfg = config.setdefault("decay", {})
    decay_cfg.update(_decay_runtime_payload(clean))
    decay_engine.apply_runtime_overrides(clean)
    _persist_runtime_overlay({"decay": decay_cfg})
    return decay_engine.current_overrides()


_SCORING_SCHEMA = [
    {"key": "topic_weight", "label": "topic 权重", "type": "float", "min": 0, "max": 10, "step": 0.5, "hint": "标题、标签、主题域和正文命中对搜索排序的权重。"},
    {"key": "emotion_weight", "label": "emotion 权重", "type": "float", "min": 0, "max": 10, "step": 0.5, "hint": "情感坐标相近度对搜索排序的权重。"},
    {"key": "time_weight", "label": "time 权重", "type": "float", "min": 0, "max": 10, "step": 0.5, "hint": "最近活跃程度对搜索排序的权重。"},
    {"key": "importance_weight", "label": "importance 权重", "type": "float", "min": 0, "max": 10, "step": 0.5, "hint": "重要性对搜索排序的权重。"},
    {"key": "content_weight", "label": "正文检索权重", "type": "float", "min": 0, "max": 5, "step": 0.25, "hint": "正文内容命中在 topic 分里的占比。"},
    {"key": "fuzzy_threshold", "label": "搜索通过阈值", "type": "float", "min": 0, "max": 100, "step": 1, "hint": "普通搜索结果进入列表的最低分。"},
]


def _apply_scoring_config(values: dict) -> dict:
    clean = {}
    for key, default in BucketManager.SCORING_OVERRIDE_DEFAULTS.items():
        if key not in (values or {}):
            continue
        try:
            clean[key] = float(values[key])
        except (TypeError, ValueError):
            continue
    if not clean:
        return bucket_mgr.current_scoring_overrides()

    scoring_cfg = config.setdefault("scoring_weights", {})
    if "topic_weight" in clean:
        scoring_cfg["topic_relevance"] = clean["topic_weight"]
    if "emotion_weight" in clean:
        scoring_cfg["emotion_resonance"] = clean["emotion_weight"]
    if "time_weight" in clean:
        scoring_cfg["time_proximity"] = clean["time_weight"]
    if "importance_weight" in clean:
        scoring_cfg["importance"] = clean["importance_weight"]
    if "content_weight" in clean:
        scoring_cfg["content_weight"] = clean["content_weight"]
    if "fuzzy_threshold" in clean:
        config.setdefault("matching", {})["fuzzy_threshold"] = clean["fuzzy_threshold"]

    bucket_mgr.apply_runtime_scoring_overrides(clean)
    _persist_runtime_overlay({
        "scoring_weights": scoring_cfg,
        "matching": config.get("matching", {}),
    })
    return bucket_mgr.current_scoring_overrides()


@mcp.custom_route("/api/config/strategy", methods=["GET"])
async def api_config_strategy_get(request):
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    return JSONResponse({
        "merge_threshold": config.get("merge_threshold", 75),
        "max_recall": _recall_settings().get("limit", 5),
    })


@mcp.custom_route("/api/config/strategy", methods=["POST"])
async def api_config_strategy_post(request):
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be object"}, status_code=400)

    if "merge_threshold" in body:
        config["merge_threshold"] = _int_between(body.get("merge_threshold"), 75, 0, 100)
    if "max_recall" in body:
        config.setdefault("recall", {})["limit"] = _int_between(body.get("max_recall"), 5, 1, 50)
    _persist_runtime_overlay({
        "merge_threshold": config.get("merge_threshold", 75),
        "recall": config.get("recall", {}),
    })
    return JSONResponse({
        "merge_threshold": config.get("merge_threshold", 75),
        "max_recall": _recall_settings().get("limit", 5),
    })


# ── Vector fallback config / 向量兜底配置（embedding 引擎 + recall.semantic）──
# Dashboard-facing switchboard for the second-tier semantic fallback:
# before this, flipping the switch meant editing config.runtime.yaml inside
# the container by hand (2026-07-03 launch night did exactly that).
# 二梯队语义兜底的仪表盘开关面板：在此之前开关只能进容器手改 runtime config。

_vector_backfill_state: dict = {
    "running": False, "done": 0, "failed": 0, "total": 0, "finished_at": "",
}


def _vector_scope_buckets(buckets: list[dict]) -> list[tuple[str, str, str]]:
    """Non-archive buckets with embeddable text → (id, text, hash).
    口径与 backfill_embeddings.py 一致：归档桶不算，空文本不算。"""
    out: list[tuple[str, str, str]] = []
    for b in buckets:
        if str((b.get("metadata") or {}).get("type") or "").lower() in ("archive", "archived"):
            continue
        text = bucket_text_for_embedding(b)
        if not text:
            continue
        out.append((b["id"], text, embedding_content_hash(text)))
    return out


async def _vector_config_state() -> dict:
    embed_cfg = config.get("embedding") if isinstance(config.get("embedding"), dict) else {}
    tagging_cfg = config.get("tagging") if isinstance(config.get("tagging"), dict) else {}
    if str(embed_cfg.get("api_key") or ""):
        key_source = "embedding"
    elif str(tagging_cfg.get("api_key") or ""):
        key_source = "tagging"
    else:
        key_source = "none"
    engine = get_embedding_engine(config)
    scope = _vector_scope_buckets(await bucket_mgr.list_all(include_archive=True))
    covered = sum(1 for bucket_id, _, h in scope if engine.get_stored_hash(bucket_id) == h)
    return {
        "embedding": {
            "enabled": bool(embed_cfg.get("enabled", False)),
            # effective = 开关开着且 key/base_url 都在，引擎真能跑
            "effective": bool(engine.enabled),
            "model": embedding_settings(config)["model"],
            "key_source": key_source,
        },
        "semantic": semantic_settings(config),
        "defaults": dict(SEMANTIC_DEFAULTS),
        # 严格口径：content_hash 一致才算覆盖——改过没重嵌的桶不算
        "coverage": {"embedded": covered, "total": len(scope)},
        "backfill": dict(_vector_backfill_state),
    }


async def _run_vector_backfill(interval: float = 0.3) -> None:
    """In-server incremental backfill, same discipline as backfill_embeddings.py:
    hash-idempotent, rate-limited, one 5s-backoff retry per item.
    后台任务；挂了只记日志，绝不连累主链路。"""
    state = _vector_backfill_state
    state.update({"running": True, "done": 0, "failed": 0, "total": 0})
    try:
        engine = get_embedding_engine(config)
        scope = _vector_scope_buckets(await bucket_mgr.list_all(include_archive=True))
        todo = [
            (bucket_id, text, h)
            for bucket_id, text, h in scope
            if engine.get_stored_hash(bucket_id) != h
        ]
        state["total"] = len(todo)
        for i, (bucket_id, text, h) in enumerate(todo):
            ok = await engine.generate_and_store(bucket_id, text, h)
            if not ok:
                await asyncio.sleep(5)
                ok = await engine.generate_and_store(bucket_id, text, h)
            if ok:
                state["done"] += 1
            else:
                state["failed"] += 1
            if i < len(todo) - 1 and interval > 0:
                await asyncio.sleep(interval)
    except Exception as e:
        logger.warning(f"Vector backfill crashed: {e}")
    finally:
        state["running"] = False
        state["finished_at"] = now_iso()


@mcp.custom_route("/api/config/vector", methods=["GET"])
async def api_config_vector_get(request):
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    return JSONResponse(await _vector_config_state())


@mcp.custom_route("/api/config/vector", methods=["POST"])
async def api_config_vector_post(request):
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be object"}, status_code=400)

    embed_body = body.get("embedding") if isinstance(body.get("embedding"), dict) else {}
    if "enabled" in embed_body:
        config.setdefault("embedding", {})["enabled"] = bool(embed_body["enabled"])

    sem_body = body.get("semantic") if isinstance(body.get("semantic"), dict) else {}
    if sem_body:
        recall_cfg = config.setdefault("recall", {})
        sem_cfg = recall_cfg.setdefault("semantic", {})
        if "enabled" in sem_body:
            sem_cfg["enabled"] = bool(sem_body["enabled"])
        if "min_cosine" in sem_body:
            sem_cfg["min_cosine"] = _float_between(
                sem_body.get("min_cosine"), SEMANTIC_DEFAULTS["min_cosine"], 0.0, 1.0
            )
        if "top_k" in sem_body:
            sem_cfg["top_k"] = _int_between(sem_body.get("top_k"), SEMANTIC_DEFAULTS["top_k"], 1, 10)
        if "corroborate_ratio" in sem_body:
            sem_cfg["corroborate_ratio"] = _int_between(
                sem_body.get("corroborate_ratio"), SEMANTIC_DEFAULTS["corroborate_ratio"], 0, 100
            )

    _persist_runtime_overlay({
        "embedding": config.get("embedding", {}),
        "recall": config.get("recall", {}),
    })
    return JSONResponse(await _vector_config_state())


@mcp.custom_route("/api/config/vector/backfill", methods=["POST"])
async def api_config_vector_backfill(request):
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    engine = get_embedding_engine(config)
    if not engine.enabled:
        return JSONResponse(
            {"error": "向量引擎未生效——先打开开关并确认有可用的 key/base_url"},
            status_code=400,
        )
    if _vector_backfill_state["running"]:
        return JSONResponse({"ok": True, "already_running": True, "backfill": dict(_vector_backfill_state)})
    asyncio.create_task(_run_vector_backfill())
    return JSONResponse({"ok": True, "started": True})


@mcp.custom_route("/api/decay-config", methods=["GET"])
async def api_decay_config_get(request):
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    return JSONResponse({
        "current": decay_engine.current_overrides(),
        "defaults": dict(DecayEngine.DEFAULTS),
        "schema": _DECAY_SCHEMA,
    })


@mcp.custom_route("/api/decay-config", methods=["POST"])
async def api_decay_config_post(request):
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be object"}, status_code=400)
    return JSONResponse({"ok": True, "current": _apply_decay_config(body)})


@mcp.custom_route("/api/decay-config/reset", methods=["POST"])
async def api_decay_config_reset(request):
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    defaults = dict(DecayEngine.DEFAULTS)
    config["decay"] = _decay_runtime_payload(defaults)
    decay_engine.apply_runtime_overrides(defaults)
    _persist_runtime_overlay({"decay": config["decay"]})
    return JSONResponse({"ok": True, "current": decay_engine.current_overrides()})


@mcp.custom_route("/api/scoring-config", methods=["GET"])
async def api_scoring_config_get(request):
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    return JSONResponse({
        "current": bucket_mgr.current_scoring_overrides(),
        "defaults": dict(BucketManager.SCORING_OVERRIDE_DEFAULTS),
        "schema": _SCORING_SCHEMA,
    })


@mcp.custom_route("/api/scoring-config", methods=["POST"])
async def api_scoring_config_post(request):
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be object"}, status_code=400)
    return JSONResponse({"ok": True, "current": _apply_scoring_config(body)})


@mcp.custom_route("/api/scoring-config/reset", methods=["POST"])
async def api_scoring_config_reset(request):
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    defaults = dict(BucketManager.SCORING_OVERRIDE_DEFAULTS)
    config["scoring_weights"] = {
        "topic_relevance": defaults["topic_weight"],
        "emotion_resonance": defaults["emotion_weight"],
        "time_proximity": defaults["time_weight"],
        "importance": defaults["importance_weight"],
        "content_weight": defaults["content_weight"],
    }
    config.setdefault("matching", {})["fuzzy_threshold"] = defaults["fuzzy_threshold"]
    bucket_mgr.apply_runtime_scoring_overrides(defaults)
    _persist_runtime_overlay({
        "scoring_weights": config["scoring_weights"],
        "matching": config.get("matching", {}),
    })
    return JSONResponse({"ok": True, "current": bucket_mgr.current_scoring_overrides()})


def _reload_prompts_from_runtime() -> None:
    import dehydrator as _dh

    runtime = _read_runtime_config_yaml()
    prompts = runtime.get("prompts") or config.get("prompts", {})
    _dh.set_prompts(prompts if isinstance(prompts, dict) else {})
    config["prompts"] = dict(_dh._ACTIVE_PROMPTS)


@mcp.custom_route("/api/prompts-config", methods=["GET"])
async def api_prompts_config_get(request):
    from starlette.responses import JSONResponse
    import dehydrator as _dh

    err = _require_dashboard_auth(request)
    if err:
        return err
    return JSONResponse(_dh.get_prompts_state())


@mcp.custom_route("/api/prompts-config", methods=["POST"])
async def api_prompts_config_post(request):
    from starlette.responses import JSONResponse
    import dehydrator as _dh

    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be object"}, status_code=400)

    runtime = _read_runtime_config_yaml()
    prompts = runtime.get("prompts") or {}
    if not isinstance(prompts, dict):
        prompts = {}
    for key, value in body.items():
        if key not in _dh._DEFAULT_PROMPTS:
            continue
        if value is None or (isinstance(value, str) and not value.strip()):
            prompts.pop(key, None)
        elif isinstance(value, str):
            prompts[key] = value[:32000]
    runtime["prompts"] = prompts
    _write_runtime_config_yaml(runtime)
    _reload_prompts_from_runtime()
    return JSONResponse(_dh.get_prompts_state())


@mcp.custom_route("/api/prompts-config/reset", methods=["POST"])
async def api_prompts_config_reset(request):
    from starlette.responses import JSONResponse
    import dehydrator as _dh

    err = _require_dashboard_auth(request)
    if err:
        return err
    target_key = None
    try:
        body = await request.json()
        if isinstance(body, dict):
            target_key = body.get("key")
    except Exception:
        pass

    runtime = _read_runtime_config_yaml()
    prompts = runtime.get("prompts") or {}
    if not isinstance(prompts, dict):
        prompts = {}
    if target_key:
        prompts.pop(str(target_key), None)
    else:
        prompts = {}
    runtime["prompts"] = prompts
    _write_runtime_config_yaml(runtime)
    _reload_prompts_from_runtime()
    return JSONResponse(_dh.get_prompts_state())


@mcp.custom_route("/api/prompts-config/align-upstream", methods=["POST"])
async def api_prompts_config_align_upstream(request):
    from starlette.responses import JSONResponse
    import dehydrator as _dh

    err = _require_dashboard_auth(request)
    if err:
        return err
    result = _dh.align_to_upstream()
    runtime = _read_runtime_config_yaml()
    runtime["prompts"] = dict(_dh._ACTIVE_PROMPTS)
    _write_runtime_config_yaml(runtime)
    config["prompts"] = dict(_dh._ACTIVE_PROMPTS)
    return JSONResponse({
        "ok": True,
        "aligned": result["aligned"],
        "skipped": result["skipped"],
        "state": _dh.get_prompts_state(),
    })


@mcp.custom_route("/api/config/api", methods=["GET"])
async def api_config_api_get(request):
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err

    state = _api_profiles_state()
    profiles = [
        _api_profile_public(pid, profile)
        for pid, profile in state["profiles"].items()
    ]
    return JSONResponse({
        "active": state.get("active"),
        "profiles": profiles,
        "current_effective": _current_api_effective(),
    })


@mcp.custom_route("/api/config/api/profile", methods=["POST"])
async def api_config_api_profile_upsert(request):
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be object"}, status_code=400)

    name = str(body.get("name") or "").strip()
    model = str(body.get("model") or "").strip()
    base_url = str(body.get("base_url") or "").strip()
    api_key = str(body.get("api_key") or "")
    if not name or not model or not base_url:
        return JSONResponse({"error": "name / model / base_url 必填"}, status_code=400)

    state = _api_profiles_state()
    profiles = state["profiles"]
    pid = str(body.get("id") or "").strip()
    if not pid:
        pid = _generate_api_profile_id(profiles)

    existing = profiles.get(pid, {})
    stored_api_key = api_key if api_key else existing.get("api_key", "")
    profiles[pid] = {
        "name": name,
        "model": model,
        "base_url": base_url,
        "api_key": stored_api_key,
    }
    _write_api_profiles_state(state)

    current_effective = _current_api_effective()
    if state.get("active") == pid:
        current_effective = _apply_api_profile(profiles[pid])
    return JSONResponse({
        "ok": True,
        "id": pid,
        "profile": _api_profile_public(pid, profiles[pid]),
        "active": state.get("active"),
        "current_effective": current_effective,
    })


@mcp.custom_route("/api/config/api/profile/{pid}/delete", methods=["POST"])
async def api_config_api_profile_delete(request):
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    pid = str(request.path_params.get("pid") or "")
    state = _api_profiles_state()
    profiles = state["profiles"]
    if pid not in profiles:
        return JSONResponse({"error": "profile 不存在"}, status_code=404)

    del profiles[pid]
    was_active = state.get("active") == pid
    if was_active:
        state["active"] = None
    _write_api_profiles_state(state)
    current_effective = _apply_api_profile(None) if was_active else _current_api_effective()
    return JSONResponse({
        "ok": True,
        "deleted": True,
        "active": state.get("active"),
        "current_effective": current_effective,
    })


@mcp.custom_route("/api/config/api/active", methods=["POST"])
async def api_config_api_set_active(request):
    from starlette.responses import JSONResponse

    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be object"}, status_code=400)

    pid = body.get("id")
    pid = str(pid).strip() if pid else None
    state = _api_profiles_state()
    profiles = state["profiles"]
    if pid:
        profile = profiles.get(pid)
        if not profile:
            return JSONResponse({"error": "profile 不存在"}, status_code=404)
        if not profile.get("api_key"):
            return JSONResponse({"error": "该 profile 没有 API key"}, status_code=400)
        state["active"] = pid
        _write_api_profiles_state(state)
        current_effective = _apply_api_profile(profile)
    else:
        state["active"] = None
        _write_api_profiles_state(state)
        current_effective = _apply_api_profile(None)

    return JSONResponse({
        "ok": True,
        "active": state.get("active"),
        "current_effective": current_effective,
    })


@mcp.custom_route("/api/config/api/test", methods=["POST"])
async def api_config_api_test(request):
    from starlette.responses import JSONResponse
    from openai import AsyncOpenAI

    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be object"}, status_code=400)

    pid = body.get("id")
    if pid:
        state = _api_profiles_state()
        profile = state["profiles"].get(str(pid))
        if not profile:
            return JSONResponse({"error": "profile 不存在"}, status_code=404)
        model = profile.get("model", "")
        base_url = profile.get("base_url", "")
        api_key = profile.get("api_key", "")
    else:
        model = str(body.get("model") or "").strip()
        base_url = str(body.get("base_url") or "").strip()
        api_key = str(body.get("api_key") or "")

    if not model or not base_url or not api_key:
        return JSONResponse({"error": "model / base_url / api_key 都需要"}, status_code=400)

    try:
        client = AsyncOpenAI(api_key=api_key, base_url=base_url, timeout=20.0)
        started = time.time()
        response = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "ping"}],
            max_tokens=8,
            temperature=0.0,
        )
        latency_ms = int((time.time() - started) * 1000)
        sample = ""
        if response.choices:
            sample = (response.choices[0].message.content or "")[:80]
        return JSONResponse({"ok": True, "latency_ms": latency_ms, "sample": sample})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:300]}, status_code=200)


@mcp.custom_route("/api/config", methods=["GET"])
async def api_config_get(request):
    """Get current runtime config (safe fields only, API key masked)."""
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err

    def _mask_key(api_key: str) -> str:
        return f"{api_key[:4]}...{api_key[-4:]}" if len(api_key) > 8 else ("***" if api_key else "")

    tagging_cfg = config.get("tagging", {}) if isinstance(config.get("tagging", {}), dict) else {}
    reflection_cfg = config.get("reflection", {}) if isinstance(config.get("reflection", {}), dict) else {}
    return JSONResponse({
        "tagging": {
            "model": tagging_cfg.get("model", ""),
            "base_url": tagging_cfg.get("base_url", ""),
            "api_key_masked": _mask_key(tagging_cfg.get("api_key", "")),
            "max_tokens": tagging_cfg.get("max_tokens", 1024),
            "temperature": tagging_cfg.get("temperature", 0.1),
        },
        "reflection": {
            "memory_affect_anchor_enabled": bool(
                reflection_cfg.get(
                    "memory_affect_anchor_enabled",
                    getattr(reflection_engine, "memory_affect_anchor_enabled", True),
                )
            ),
            "relationship_weather_affect_anchor_enabled": bool(
                reflection_cfg.get(
                    "relationship_weather_affect_anchor_enabled",
                    getattr(reflection_engine, "relationship_weather_affect_anchor_enabled", True),
                )
            ),
        },
        "recall": _recall_settings(),
        "merge_threshold": config.get("merge_threshold", 75),
        "transport": config.get("transport", "stdio"),
        "buckets_dir": config.get("buckets_dir", ""),
    })


@mcp.custom_route("/api/config", methods=["POST"])
async def api_config_update(request):
    """Hot-update runtime config. Optionally persist to config.yaml."""
    from starlette.responses import JSONResponse
    import yaml
    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)

    updated = []

    # --- Tagging / merge API config ---
    legacy_tagging_key = "de" + "hydration"
    tagging_body = body.get("tagging")
    if not isinstance(tagging_body, dict):
        tagging_body = body.get(legacy_tagging_key)
    if isinstance(tagging_body, dict):
        tagging_cfg = config.setdefault("tagging", {})
        for key in ("model", "base_url", "max_tokens", "temperature"):
            if key in tagging_body:
                tagging_cfg[key] = tagging_body[key]
                updated.append(f"tagging.{key}")
        if "api_key" in tagging_body and tagging_body["api_key"]:
            tagging_cfg["api_key"] = tagging_body["api_key"]
            updated.append("tagging.api_key")
        # Hot-reload dehydrator
        dehydrator.model = tagging_cfg.get("model", "deepseek-chat")
        dehydrator.base_url = tagging_cfg.get("base_url", "")
        dehydrator.api_key = tagging_cfg.get("api_key", "")
        dehydrator.max_tokens = tagging_cfg.get("max_tokens", 1024)
        dehydrator.temperature = tagging_cfg.get("temperature", 0.1)
        dehydrator.api_available = bool(dehydrator.api_key)
        if hasattr(dehydrator, "client") and dehydrator.api_key:
            from openai import AsyncOpenAI
            dehydrator.client = AsyncOpenAI(
                api_key=dehydrator.api_key,
                base_url=dehydrator.base_url,
            )
        elif hasattr(dehydrator, "client"):
            dehydrator.client = None

    # --- Merge threshold ---
    if "merge_threshold" in body:
        config["merge_threshold"] = int(body["merge_threshold"])
        updated.append("merge_threshold")

    # --- Recall fusion config ---
    if "recall" in body:
        r = body["recall"]
        recall_cfg = config.setdefault("recall", {})
        for key, default in RECALL_DEFAULTS.items():
            if key in r:
                try:
                    value = type(default)(r[key])
                except (TypeError, ValueError):
                    continue
                if key == "limit":
                    value = max(1, min(20, value))
                else:
                    value = max(0.0, min(1.0, value))
                recall_cfg[key] = value
                updated.append(f"recall.{key}")

    # --- Reflection config ---
    if "reflection" in body:
        r = body["reflection"]
        reflection_cfg = config.setdefault("reflection", {})
        for key in ("memory_affect_anchor_enabled", "relationship_weather_affect_anchor_enabled"):
            if key in r:
                reflection_cfg[key] = bool(r[key])
                setattr(reflection_engine, key, reflection_cfg[key])
                updated.append(f"reflection.{key}")

    # --- Persist to config.yaml if requested ---
    if body.get("persist", False):
        config_path = os.environ.get(
            "OMBRE_CONFIG_PATH",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml"),
        )
        runtime_config_path = config.get("_runtime_config_path") or os.environ.get("OMBRE_RUNTIME_CONFIG_PATH", "")
        if not runtime_config_path:
            runtime_config_path = os.path.join(config.get("state_dir") or os.path.dirname(config_path), "config.runtime.yaml")

        def _apply_dashboard_config(save_config: dict) -> dict:
            save_config = save_config or {}
            if isinstance(tagging_body, dict):
                save_config.pop(legacy_tagging_key, None)
                sc_tagging = save_config.setdefault("tagging", {})
                for key in ("model", "base_url", "max_tokens", "temperature"):
                    if key in tagging_body:
                        sc_tagging[key] = tagging_body[key]
                # Never persist api_key to yaml (use env var)

            if "merge_threshold" in body:
                save_config["merge_threshold"] = int(body["merge_threshold"])

            if "reflection" in body:
                sc_reflection = save_config.setdefault("reflection", {})
                for key in ("memory_affect_anchor_enabled", "relationship_weather_affect_anchor_enabled"):
                    if key in body["reflection"]:
                        sc_reflection[key] = bool(body["reflection"][key])

            if "recall" in body:
                sc_recall = save_config.setdefault("recall", {})
                sc_recall.update(config.get("recall", {}))

            return save_config

        try:
            save_config = {}
            if os.path.exists(config_path):
                with open(config_path, "r", encoding="utf-8") as f:
                    save_config = yaml.safe_load(f) or {}
            save_config = _apply_dashboard_config(save_config)

            with open(config_path, "w", encoding="utf-8") as f:
                yaml.dump(save_config, f, default_flow_style=False, allow_unicode=True)
            updated.append("persisted_to_yaml")
            if os.path.exists(runtime_config_path):
                runtime_config = {}
                with open(runtime_config_path, "r", encoding="utf-8") as f:
                    runtime_config = yaml.safe_load(f) or {}
                runtime_config = _apply_dashboard_config(runtime_config)
                os.makedirs(os.path.dirname(runtime_config_path), exist_ok=True)
                with open(runtime_config_path, "w", encoding="utf-8") as f:
                    yaml.dump(runtime_config, f, default_flow_style=False, allow_unicode=True)
                updated.append("runtime_yaml_synced")
        except Exception as e:
            try:
                runtime_config = {}
                if os.path.exists(runtime_config_path):
                    with open(runtime_config_path, "r", encoding="utf-8") as f:
                        runtime_config = yaml.safe_load(f) or {}
                runtime_config = _apply_dashboard_config(runtime_config)
                os.makedirs(os.path.dirname(runtime_config_path), exist_ok=True)
                with open(runtime_config_path, "w", encoding="utf-8") as f:
                    yaml.dump(runtime_config, f, default_flow_style=False, allow_unicode=True)
                updated.append("persisted_to_runtime_yaml")
                updated.append(f"config_yaml_unwritable:{type(e).__name__}")
            except Exception as fallback_e:
                return JSONResponse(
                    {"error": f"persist failed: {e}; runtime persist failed: {fallback_e}", "updated": updated},
                    status_code=500,
                )

    return JSONResponse({"updated": updated, "ok": True})


@mcp.custom_route("/api/status", methods=["GET"])
async def api_status(request):
    """Return dashboard-visible system status."""
    from starlette.responses import JSONResponse
    err = _require_dashboard_auth(request)
    if err:
        return err
    try:
        stats = await bucket_mgr.get_stats()
        return JSONResponse(
            {
                "decay_engine": "running" if decay_engine.is_running else "stopped",
                "buckets": {
                    "permanent": stats.get("permanent_count", 0),
                    "dynamic": stats.get("dynamic_count", 0),
                    "archive": stats.get("archive_count", 0),
                    "feel": stats.get("feel_count", 0),
                    "total": stats.get("permanent_count", 0)
                    + stats.get("dynamic_count", 0)
                    + stats.get("archive_count", 0)
                    + stats.get("feel_count", 0),
                },
                "using_env_password": bool(os.environ.get("OMBRE_DASHBOARD_PASSWORD", "")),
            }
        )
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# --- Entry point / 启动入口 ---
if __name__ == "__main__":
    transport = config.get("transport", "stdio")
    logger.info(f"Ombre Brain starting | transport: {transport}")

    if transport in ("sse", "streamable-http"):
        import threading
        import uvicorn
        from starlette.middleware.cors import CORSMiddleware

        # --- Application-level keepalive: ping /health every 60s ---
        # --- 应用层保活：每 60 秒 ping 一次 /health，防止 Cloudflare Tunnel 空闲断连 ---
        async def _keepalive_loop():
            await _ensure_decay_engine_started_for_transport(transport)
            await asyncio.sleep(10)  # Wait for server to fully start
            async with httpx.AsyncClient() as client:
                while True:
                    try:
                        await client.get("http://localhost:8000/health", timeout=5)
                        logger.debug("Keepalive ping OK / 保活 ping 成功")
                    except Exception as e:
                        logger.warning(f"Keepalive ping failed / 保活 ping 失败: {e}")
                    await asyncio.sleep(60)

        def _start_keepalive():
            loop = asyncio.new_event_loop()
            loop.run_until_complete(_keepalive_loop())

        t = threading.Thread(target=_start_keepalive, daemon=True)
        t.start()

        async def _reflection_loop():
            await asyncio.sleep(20)
            local_bucket_mgr = BucketManager(config)
            local_reflection_engine = ReflectionEngine(config)
            local_memory_edge_store = MemoryEdgeStore(config)
            while True:
                try:
                    reflection_cfg = config.get("reflection", {}) if isinstance(config.get("reflection", {}), dict) else {}
                    local_reflection_engine.memory_affect_anchor_enabled = bool(
                        reflection_cfg.get("memory_affect_anchor_enabled", True)
                    )
                    local_reflection_engine.relationship_weather_affect_anchor_enabled = bool(
                        reflection_cfg.get("relationship_weather_affect_anchor_enabled", True)
                    )
                    results = await local_reflection_engine.run_due(
                        local_bucket_mgr,
                    )
                    if results:
                        logger.info("Reflection run-due results / 反思定时结果: %s", results)
                    if reflection_cfg.get("enrich_backfill_enabled", True):
                        backfill_result = await _backfill_memory_enrichment(
                            limit=reflection_cfg.get("enrich_backfill_limit", 5),
                            bucket_mgr_arg=local_bucket_mgr,
                            reflection_engine_arg=local_reflection_engine,
                            edge_store_arg=local_memory_edge_store,
                        )
                        if backfill_result.get("processed"):
                            logger.info(
                                "Memory enrichment backfill / 记忆 enrich 补跑: %s",
                                backfill_result,
                            )
                except Exception as e:
                    logger.warning("Reflection scheduler failed / 反思定时器失败: %s", e)
                await asyncio.sleep(local_reflection_engine.check_interval_minutes * 60)

        def _start_reflection_scheduler():
            loop = asyncio.new_event_loop()
            loop.run_until_complete(_reflection_loop())

        if reflection_engine.enabled and reflection_engine.auto_enabled:
            rt = threading.Thread(target=_start_reflection_scheduler, daemon=True)
            rt.start()
            logger.info("Reflection scheduler enabled / 反思定时器已启用")

        # --- Add CORS middleware so remote clients (Cloudflare Tunnel / ngrok) can connect ---
        # --- 添加 CORS 中间件，让远程客户端（Cloudflare Tunnel / ngrok）能正常连接 ---
        if transport == "streamable-http":
            _app = mcp.streamable_http_app()
        else:
            _app = mcp.sse_app()
        if hasattr(_app, "add_event_handler"):
            async def _start_decay_engine_on_app_startup():
                await _ensure_decay_engine_started_for_transport(transport)

            _app.add_event_handler("startup", _start_decay_engine_on_app_startup)
        _app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["*"],
        )
        _app.add_middleware(
            OmbreChatGptOAuthMiddleware,
            provider=OMBRE_CHATGPT_OAUTH,
            protected_hosts=OMBRE_CHATGPT_OAUTH_PROTECTED_HOSTS,
        )
        logger.info("CORS middleware enabled for remote transport / 已启用 CORS 中间件")
        if OMBRE_CHATGPT_OAUTH.enabled:
            logger.info(
                "ChatGPT OAuth enabled for Ombre MCP / 已启用 ChatGPT OAuth: protected_hosts=%s",
                sorted(OMBRE_CHATGPT_OAUTH_PROTECTED_HOSTS),
            )
        uvicorn.run(_app, host="0.0.0.0", port=8000)
    else:
        mcp.run(transport=transport)
