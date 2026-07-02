# ============================================================
# Module: Common Utilities (utils.py)
# 模块：通用工具函数
#
# Provides config loading, logging init, path safety, ID generation, etc.
# 提供配置加载、日志初始化、路径安全校验、ID 生成等基础能力
#
# Depended on by: server.py, bucket_manager.py, dehydrator.py, decay_engine.py
# 被谁依赖：server.py, bucket_manager.py, dehydrator.py, decay_engine.py
# ============================================================

import os
import re
import uuid
import yaml
import logging
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo


LOCAL_TZ = ZoneInfo("Asia/Shanghai")


def load_config(config_path: str = None) -> dict:
    """
    Load configuration file.
    加载配置文件。

    Priority: environment variables > config.yaml > built-in defaults.
    优先级：环境变量 > config.yaml > 内置默认值。
    """
    # --- Built-in defaults (fallback so it runs even without config.yaml) ---
    # --- 内置默认配置（兜底，保证即使没有 config.yaml 也能跑）---
    defaults = {
        "transport": "stdio",
        "log_level": "INFO",
        "buckets_dir": os.path.join(os.path.dirname(os.path.abspath(__file__)), "buckets"),
        "state_dir": "",
        "merge_threshold": 75,
        "identity": {
            "ai_name": "Claude",
            "user_name": "Stella",
            "user_display_name": "Stella",
            "user_aliases": ["宝宝", "老婆", "亲爱的", "她"],
        },
        "tagging": {
            "model": "deepseek-chat",
            "base_url": "https://api.deepseek.com/v1",
            "api_key": "",
            "thinking_mode": "",
            "max_tokens": 1024,
            "temperature": 0.1,
        },
        "decay": {
            "lambda": 0.05,
            "threshold": 0.3,
            "check_interval_hours": 24,
            "emotion_weights": {
                "base": 1.0,
                "arousal_boost": 0.8,
            },
        },
        "matching": {
            "fuzzy_threshold": 50,
            "max_results": 5,
        },
        "anchor": {
            "max_count": 24,
            "min_age_hours": 24,
        },
        "gateway": {
            "host": "0.0.0.0",
            "port": 8010,
            "default_session_id": "xiaoyu-main",
            "upstream_base_url": "",
            "upstream_default_model": "",
            "upstream_models": [],
            "upstreams": [],
        },
        "reflection": {
            "enabled": True,
            "auto_enabled": False,
            "enrich_on_write": True,
            "memory_affect_anchor_enabled": True,
            "relationship_weather_affect_anchor_enabled": True,
            "enrich_backfill_enabled": False,
            "enrich_backfill_limit": 5,
            "base_url": "",
            "model": "",
            "api_key": "",
            "thinking_mode": "",
            "temperature": 0.1,
            "max_tokens": 700,
            "timezone": "Asia/Shanghai",
            "daily_hour": 4,
            "weekly_day": 0,
            "weekly_hour": 4,
            "check_interval_minutes": 60,
            "candidate_limit": 18,
            "candidate_recent_limit": 8,
            "candidate_semantic_limit": 6,
            "edge_min_confidence": 0.55,
            "diary_mcp_url": "",
            "diary_mcp_token_env": "",
            "diary_memory_extract_enabled": True,
            "diary_memory_extract_max_per_day": 1,
            "diary_memory_extract_min_confidence": 0.68,
        },
    }

    # --- Load user config from YAML file ---
    # --- 从 YAML 文件加载用户自定义配置 ---
    if config_path is None:
        config_path = os.environ.get(
            "OMBRE_CONFIG_PATH",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml"),
        )

    config = defaults.copy()
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                file_config = yaml.safe_load(f) or {}
            if isinstance(file_config, dict):
                config = _deep_merge(defaults, file_config)
            else:
                logging.warning(
                    f"Config file is not a valid YAML dict, using defaults / "
                    f"配置文件不是有效的 YAML 字典，使用默认配置: {config_path}"
                )
        except yaml.YAMLError as e:
            logging.warning(
                f"Failed to parse config file, using defaults / "
                f"配置文件解析失败，使用默认配置: {e}"
            )

    env_buckets_dir_early = os.environ.get("OMBRE_BUCKETS_DIR", "")
    if env_buckets_dir_early:
        config["buckets_dir"] = env_buckets_dir_early
    env_state_dir_early = os.environ.get("OMBRE_STATE_DIR", "")
    if env_state_dir_early:
        config["state_dir"] = env_state_dir_early

    runtime_config_path = os.environ.get("OMBRE_RUNTIME_CONFIG_PATH", "")
    if not runtime_config_path:
        runtime_state_dir = config.get("state_dir") or os.path.join(
            os.path.dirname(os.path.abspath(config["buckets_dir"])),
            "state",
        )
        runtime_config_path = os.path.join(runtime_state_dir, "config.runtime.yaml")
    config["_runtime_config_path"] = runtime_config_path
    if os.path.exists(runtime_config_path):
        try:
            with open(runtime_config_path, "r", encoding="utf-8") as f:
                runtime_config = yaml.safe_load(f) or {}
            if isinstance(runtime_config, dict):
                config = _deep_merge(config, runtime_config)
                config["_runtime_config_path"] = runtime_config_path
        except yaml.YAMLError as e:
            logging.warning(
                f"Failed to parse runtime config, ignoring / "
                f"运行时配置解析失败，已忽略: {e}"
            )

    legacy_tagging_key = "de" + "hydration"
    legacy_tagging = config.get(legacy_tagging_key)
    if isinstance(legacy_tagging, dict):
        config["tagging"] = _deep_merge(config.get("tagging", {}), legacy_tagging)
        config.pop(legacy_tagging_key, None)

    # --- Environment variable overrides (highest priority) ---
    # --- 环境变量覆盖敏感/运行时配置（优先级最高）---
    env_api_key = os.environ.get("OMBRE_API_KEY", "")
    if env_api_key:
        config.setdefault("tagging", {})["api_key"] = env_api_key

    env_base_url = os.environ.get("OMBRE_BASE_URL", "")
    if env_base_url:
        config.setdefault("tagging", {})["base_url"] = env_base_url

    env_tagging_base_url = os.environ.get("OMBRE_TAGGING_BASE_URL", "") or os.environ.get("OMBRE_" + "DEHYDRATION" + "_BASE_URL", "")
    if env_tagging_base_url:
        config.setdefault("tagging", {})["base_url"] = env_tagging_base_url

    env_tagging_model = os.environ.get("OMBRE_TAGGING_MODEL", "") or os.environ.get("OMBRE_" + "DEHYDRATION" + "_MODEL", "") or os.environ.get("OMBRE_MODEL", "")
    if env_tagging_model:
        config.setdefault("tagging", {})["model"] = env_tagging_model

    env_transport = os.environ.get("OMBRE_TRANSPORT", "")
    if env_transport:
        config["transport"] = env_transport

    env_buckets_dir = os.environ.get("OMBRE_BUCKETS_DIR", "")
    if env_buckets_dir:
        config["buckets_dir"] = env_buckets_dir

    env_state_dir = os.environ.get("OMBRE_STATE_DIR", "")
    if env_state_dir:
        config["state_dir"] = env_state_dir

    env_gateway_host = os.environ.get("OMBRE_GATEWAY_HOST", "")
    if env_gateway_host:
        config.setdefault("gateway", {})["host"] = env_gateway_host

    env_gateway_port = os.environ.get("OMBRE_GATEWAY_PORT", "")
    if env_gateway_port:
        try:
            config.setdefault("gateway", {})["port"] = int(env_gateway_port)
        except ValueError:
            logging.warning(
                f"Invalid OMBRE_GATEWAY_PORT / 无效的 OMBRE_GATEWAY_PORT: {env_gateway_port}"
            )

    env_gateway_base_url = os.environ.get("OMBRE_GATEWAY_UPSTREAM_BASE_URL", "")
    if env_gateway_base_url:
        config.setdefault("gateway", {})["upstream_base_url"] = env_gateway_base_url

    env_gateway_model = os.environ.get("OMBRE_GATEWAY_UPSTREAM_MODEL", "")
    if env_gateway_model:
        config.setdefault("gateway", {})["upstream_default_model"] = env_gateway_model

    env_gateway_models = os.environ.get("OMBRE_GATEWAY_UPSTREAM_MODELS", "")
    if env_gateway_models:
        config.setdefault("gateway", {})["upstream_models"] = [
            item.strip()
            for item in env_gateway_models.split(",")
            if item.strip()
        ]

    env_reflection_api_key = os.environ.get("OMBRE_REFLECTION_API_KEY", "")
    if env_reflection_api_key:
        config.setdefault("reflection", {})["api_key"] = env_reflection_api_key

    env_reflection_base_url = os.environ.get("OMBRE_REFLECTION_BASE_URL", "")
    if env_reflection_base_url:
        config.setdefault("reflection", {})["base_url"] = env_reflection_base_url

    env_reflection_model = os.environ.get("OMBRE_REFLECTION_MODEL", "")
    if env_reflection_model:
        config.setdefault("reflection", {})["model"] = env_reflection_model

    env_diary_mcp_url = os.environ.get("OMBRE_DIARY_MCP_URL", "")
    if env_diary_mcp_url:
        config.setdefault("reflection", {})["diary_mcp_url"] = env_diary_mcp_url

    env_diary_mcp_token_env = os.environ.get("OMBRE_DIARY_MCP_TOKEN_ENV", "")
    if env_diary_mcp_token_env:
        config.setdefault("reflection", {})["diary_mcp_token_env"] = env_diary_mcp_token_env

    # --- Ensure bucket storage directories exist ---
    # --- 确保记忆桶存储目录存在 ---
    buckets_dir = config["buckets_dir"]
    if not config.get("state_dir"):
        config["state_dir"] = os.path.join(os.path.dirname(os.path.abspath(buckets_dir)), "state")
    os.makedirs(config["state_dir"], exist_ok=True)
    for subdir in ["permanent", "dynamic", "archive", "feel", "trash"]:
        os.makedirs(os.path.join(buckets_dir, subdir), exist_ok=True)

    return config


def _deep_merge(base: dict, override: dict) -> dict:
    """
    Deep-merge two dicts; override values take precedence.
    深度合并两个字典，override 的值覆盖 base。
    """
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def setup_logging(level: str = "INFO") -> None:
    """
    Initialize logging system.
    初始化日志系统。

    Note: In MCP stdio mode, stdout is occupied by the protocol;
    logs must go to stderr.
    注意：MCP stdio 模式下 stdout 被协议占用，日志只能走 stderr。
    """
    log_level = getattr(logging, level.upper(), None)
    if not isinstance(log_level, int):
        log_level = logging.INFO

    logging.basicConfig(
        level=log_level,
        format="[%(asctime)s] %(name)s %(levelname)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler()],  # StreamHandler defaults to stderr
    )


LLM_PRICING = {
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-sonnet-4": (3.00, 15.00),
    "claude-sonnet": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
    "claude-haiku": (1.00, 5.00),
    "claude-opus": (15.00, 75.00),
    "gemini-2.5-flash": (0.075, 0.30),
    "gemini-2.0-flash": (0.075, 0.30),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-1.5-flash": (0.075, 0.30),
    "gemini-1.5-pro": (1.25, 10.00),
    "deepseek-chat": (0.14, 0.28),
    "deepseek-reasoner": (0.55, 2.19),
    "qwen-max": (0.40, 1.60),
    "qwen-plus": (0.10, 0.30),
    "gpt-4.1": (2.00, 8.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
}


def estimate_llm_cost(model: str, prompt_tokens: int, completion_tokens: int) -> dict:
    """Estimate LLM call cost for dashboard display only."""
    in_tokens = max(0, int(prompt_tokens or 0))
    out_tokens = max(0, int(completion_tokens or 0))
    if not model:
        return {
            "usd": 0.0,
            "cny": 0.0,
            "in_tokens": in_tokens,
            "out_tokens": out_tokens,
            "model_matched": "",
            "known": False,
        }

    model_key = model.lower()
    matched_key = None
    if model_key in LLM_PRICING:
        matched_key = model_key
    else:
        for key in sorted(LLM_PRICING.keys(), key=len, reverse=True):
            if model_key.startswith(key) or key in model_key:
                matched_key = key
                break
    if not matched_key:
        return {
            "usd": 0.0,
            "cny": 0.0,
            "in_tokens": in_tokens,
            "out_tokens": out_tokens,
            "model_matched": "",
            "known": False,
        }

    price_in, price_out = LLM_PRICING[matched_key]
    usd = (in_tokens / 1_000_000) * price_in + (out_tokens / 1_000_000) * price_out
    return {
        "usd": round(usd, 6),
        "cny": round(usd * 7.2, 4),
        "in_tokens": in_tokens,
        "out_tokens": out_tokens,
        "model_matched": matched_key,
        "known": True,
    }


def generate_bucket_id() -> str:
    """
    Generate a unique bucket ID (12-char short UUID for readability).
    生成唯一的记忆桶 ID（12 位短 UUID，方便人类阅读）。
    """
    return uuid.uuid4().hex[:12]


def strip_wikilinks(text: str) -> str:
    """
    Remove Obsidian wikilink brackets: [[word]] → word
    去除 Obsidian 双链括号
    """
    return re.sub(r"\[\[([^\]]+)\]\]", r"\1", text) if text else text


_AFFECT_ANCHOR_RE = re.compile(r"(?ims)^###\s*affect_anchor\s*$.*?(?=^###\s+|\Z)")


def strip_affect_anchor(text: str) -> str:
    """Remove the display-only affect anchor block from searchable text."""
    if not text:
        return text
    return _AFFECT_ANCHOR_RE.sub("", str(text)).strip()


def bucket_text_for_embedding(bucket: dict) -> str:
    """
    Build the text sent to the embedding model for a bucket.
    Include the human title because short title recalls are common.
    """
    if not isinstance(bucket, dict):
        return ""

    meta = bucket.get("metadata", {})
    if not isinstance(meta, dict):
        meta = {}

    title = strip_wikilinks(str(meta.get("name") or "")).strip()
    body = strip_affect_anchor(strip_wikilinks(str(bucket.get("content") or ""))).strip()

    parts = []
    if title:
        parts.append(f"Title: {title}")
        if body:
            parts.append(f"Content: {body}")
    elif body:
        parts.append(body)

    return "\n".join(parts).strip()


def sanitize_name(name: str) -> str:
    """
    Sanitize bucket name, keeping only safe characters.
    Prevents path traversal attacks (e.g. ../../etc/passwd).
    清洗桶名称，只保留安全字符。防止路径遍历攻击。
    """
    if not isinstance(name, str):
        return "unnamed"
    cleaned = re.sub(r"[^\w\s\u4e00-\u9fff-]", "", name, flags=re.UNICODE)
    cleaned = cleaned.strip()[:80]
    return cleaned if cleaned else "unnamed"


def safe_path(base_dir: str, filename: str) -> Path:
    """
    Construct a safe file path, ensuring it stays within base_dir.
    Prevents directory traversal.
    构造安全的文件路径，确保最终路径始终在 base_dir 内部。
    """
    base = Path(base_dir).resolve()
    target = (base / filename).resolve()
    if not str(target).startswith(str(base)):
        raise ValueError(
            f"Path safety check failed / 路径安全检查失败: "
            f"{target} is not inside / 不在 {base} 内"
        )
    return target


def count_tokens_approx(text: str) -> int:
    """
    Rough token count estimate.
    粗略估算 token 数。

    Chinese ≈ 1 char = 1.5 tokens, English ≈ 1 word = 1.3 tokens.
    Used for rough prompt budgeting; precision not required.
    中文 ≈ 1字=1.5token，英文 ≈ 1词=1.3token。
    用于粗略估算上下文体积，不追求精确。
    """
    if not text:
        return 0
    chinese_chars = len(re.findall(r"[\u4e00-\u9fff]", text))
    english_words = len(re.findall(r"[a-zA-Z]+", text))
    return int(chinese_chars * 1.5 + english_words * 1.3 + len(text) * 0.05)


def now_iso() -> str:
    """
    Return current time as ISO format string.
    返回当前时间的 ISO 格式字符串。
    """
    return datetime.now(LOCAL_TZ).isoformat(timespec="seconds")
