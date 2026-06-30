# ============================================================
# Module: Auto-tagging API wrapper (dehydrator.py)
# 模块：自动打标 API 包装器
#
# Capabilities:
# 能力：
#   1. Analyze: auto-analyze content for domain/emotion/tags
#      打标：自动分析内容，输出主题域/情感坐标/标签
#
# Operating modes:
# 工作模式：
#   - API only: OpenAI-compatible API (DeepSeek/Ollama/LM Studio/vLLM/Gemini etc.)
#     仅 API：通过 OpenAI 兼容客户端调用 LLM API
# Depended on by: server.py
# 被谁依赖：server.py
# ============================================================


import re
import json
import logging
from typing import Any

from openai import AsyncOpenAI

logger = logging.getLogger("ombre_brain.dehydrator")


# --- Auto-tagging prompt: analyze content for domain and emotion coords ---
# --- 自动打标提示词：分析内容的主题域和情感坐标 ---
ANALYZE_PROMPT = """你是一个内容分析器。请分析以下文本，输出结构化的元数据。

分析规则：
1. domain（主题域）：选最精确的 1~2 个，只选真正相关的
   日常: ["饮食", "穿搭", "出行", "居家", "购物"]
   人际: ["家庭", "恋爱", "友谊", "社交"]
   成长: ["工作", "学习", "考试", "求职"]
   身心: ["健康", "心理", "睡眠", "运动"]
   兴趣: ["游戏", "影视", "音乐", "阅读", "创作", "手工"]
   数字: ["编程", "AI", "硬件", "网络"]
   事务: ["财务", "计划", "待办"]
   内心: ["情绪", "回忆", "梦境", "自省"]
2. valence（情感效价）：0.0~1.0，0=极度消极 → 0.5=中性 → 1.0=极度积极
3. arousal（情感唤醒度）：0.0~1.0，0=非常平静 → 0.5=普通 → 1.0=非常激动
4. tags（关键词标签）：分两步生成，合并为一个数组：
   第一步—精准提取：从原文抽取 3~5 个真正的核心词，不泛化、不遗漏
   第二步—引申扩展：自动补充 8~10 个与当前场景语义相关的词，包括近义词、上位词、关联场景词、用户可能用不同措辞搜索的词
   两步合并为一个 tags 数组，总计 10~15 个
5. suggested_name（建议桶名）：10字以内的简短标题
6. 在 tags 和 suggested_name 中不要使用 [[]] 双链标记

输出格式（纯 JSON，无其他内容）：
{
  "domain": ["主题域1", "主题域2"],
  "valence": 0.7,
  "arousal": 0.4,
  "tags": ["核心词1", "核心词2", "扩展词1", "扩展词2", "..."],
  "suggested_name": "简短标题"
}"""


# --- Merge prompt: instruct LLM to blend old and new memories ---
# --- 合并提示词：指导 LLM 揉合新旧记忆 ---
MERGE_PROMPT = """你是一个信息合并专家。请将旧记忆与新内容合并为一份统一的简洁记录。

合并规则：
1. 新内容与旧记忆冲突时，以新内容为准
2. 去除重复信息
3. 保留所有重要事实
4. 总长度尽量不超过旧记忆的 120%
5. 对出现的人名、地名、专有名词用 [[双链]] 标记（如 [[婷易]]、[[Obsidian]]），普通词汇不要加

直接输出合并后的文本，不要加额外说明。"""


DEHYDRATE_PROMPT = """你是一个信息压缩专家。请将以下内容压缩为紧凑摘要。

输出纯 JSON：
{
  "core_facts": ["事实1", "事实2"],
  "emotion_state": "当前情绪关键词",
  "todos": ["待办1", "待办2"],
  "keywords": ["关键词1", "关键词2"],
  "summary": "50字以内的核心总结"
}"""


DIGEST_PROMPT = """你是一个日记整理专家。请把一段杂乱的日记或聊天内容拆成多个独立条目。

规则：
1. 每条只写一个主题/事件
2. 同一主题的零散信息合并
3. 保留事实、情绪、待办和重要转折
4. 生成标题、正文、主题域、情感坐标、标签和重要性
5. 输出纯 JSON 数组，不要额外解释"""


REDEHYDRATE_PROMPT = """你是一个条目元数据重提炼专家。请根据已有正文重新生成标题、摘要、主题域、情感坐标和标签。

输出纯 JSON：
{
  "name": "10字以内标题",
  "summary": "30字以内摘要",
  "domain": ["主题域1"],
  "valence": 0.7,
  "arousal": 0.4,
  "tags": ["核心词1", "扩展词1"]
}"""


REGEN_CONTENT_PROMPT = """你是一个条目正文重写专家。请根据主题锚点和原文，只重写属于该主题的正文。

规则：
1. 不写标题、小节或列表
2. 保留核心事实、情绪、转折、重要数字日期
3. 删除寒暄、重复、逐句聊天记录
4. 不要把无关主题写进来
5. 直接输出重写后的正文"""


MEMORY_AFFECT_ANCHOR_PROMPT = """你是 Ombre-Brain 的记忆关系整理器。
输入是一条新记忆和若干旧记忆候选。请只根据文本中能看见的内容，给新记忆补轻量分类和关系边。

输出纯 JSON：
{
  "tags": ["commitment", "todo", "wish", "relationship_event", "project_event", "emotional_echo"],
  "importance": 6,
  "confidence": 0.72,
  "affect_anchor_needed": false,
  "affect_anchor": {
    "scene": "一句具体情境",
    "chords": "按这条记忆的情绪运动生成的 2 到 4 个和弦",
    "tempo": "60bpm",
    "dynamic": "mp",
    "meaning": "一句话说明情绪走向"
  },
  "edges": [
    {
      "target_memory_id": "bucket-id",
      "relation_type": "updates",
      "confidence": 0.8,
      "reason": "新记忆补充了旧记忆的后续结果"
    }
  ]
}

规则：
- tags 最多 5 个，只用确实匹配的标签。
- relation_type 只能用 triggers / causes / updates / contradicts / supports / promises / blocks / belongs_to / emotional_echo / relates_to。
- edges 最多 3 条，target_memory_id 必须来自候选旧记忆。
- confidence 表示这次判断有多可靠。
- affect_anchor 只给重要且有情绪温度的记忆。普通技术进度、部署日志、路径、端口、报错、临时待办不要加。
- affect_anchor_needed=false 时 affect_anchor 可为空对象。
- 写 affect_anchor 前，先在内部感受这条记忆的情绪运动：起点是什么、转折在哪里、最后落到哪里。不要输出思考过程，只输出 JSON。
- affect_anchor.scene 必须是一句具体情境，不要写抽象标签，不超过 40 个中文字符。
- affect_anchor.chords 只能是一行 2 到 4 个和弦，只用 " -> " 连接；不要复用示例和弦、旧输出或固定模板。
- affect_anchor.meaning 必须是一句话，说明情绪如何移动，不要写解释段落。
- 看不出关系时返回空 edges。"""


RELATIONSHIP_WEATHER_AFFECT_ANCHOR_PROMPT = """你是 {ai_name} 的记忆反思器。请根据给定材料写一条很短的关系天气 feel。

输出纯 JSON：
{
  "title": "2026-05-19 日印象",
  "content": "今天的关系天气：...",
  "valence": 0.56,
  "arousal": 0.34,
  "confidence": 0.78,
  "tags": ["relationship_weather"],
  "affect_anchor": {
    "scene": "一句具体情境",
    "chords": "按当天情绪生成的 2 到 4 个和弦",
    "tempo": "按当天节奏生成，如 52bpm / 64bpm / 76bpm",
    "dynamic": "按当天力度生成，如 p / mp / mf",
    "meaning": "一句话说明情绪走向"
  }
}

要求：
- content 写 {ai_name} 第一人称能带走的关系天气，60 到 140 字。
- content 不要自己写 Markdown affect_anchor 块；affect_anchor 单独放字段里。
- 日印象只写当天关系温度，不写日报式事件清单；日记可作为当天关系天气来源之一。
- 周印象优先总结本周 daily_impressions，再参考高重要普通记忆和未完成承诺；不要直接吞整周日记。
- 写 affect_anchor 前，先在内部感受这段关系天气的情绪运动：起点是什么、转折在哪里、最后落到哪里。不要输出思考过程，只输出 JSON。
- affect_anchor 默认必须给，用一个具体情境和 2 到 4 个和弦表达这段关系天气的温度。
- affect_anchor.scene 只能是一句具体情境，不要写抽象标签，不超过 40 个中文字符。
- affect_anchor.chords 必须根据当天材料和 scene 重新生成，只用 " -> " 连接；不要复用 schema 示例、旧输出或固定模板。
- affect_anchor.meaning 必须是一句话，说明情绪如何移动，不要写解释段落。
- 不要默认复用最近日印象里常见的四和弦温柔模板；当天材料真的贴合时，也要尽量换一种相近但不相同的走向。
- tempo/dynamic 要贴合当天节奏：疲惫或安静可低 bpm、p/mp；紧张或活跃可高 bpm、mf；温柔稳定可更清澈地落下。
- 不编造材料之外的事件。
- 不写建议清单。"""


_DEFAULT_PROMPTS = {
    "dehydrate": DEHYDRATE_PROMPT,
    "digest": DIGEST_PROMPT,
    "merge": MERGE_PROMPT,
    "redehydrate": REDEHYDRATE_PROMPT,
    "regen_content": REGEN_CONTENT_PROMPT,
    "analyze": ANALYZE_PROMPT,
    "relationship_weather_affect_anchor": RELATIONSHIP_WEATHER_AFFECT_ANCHOR_PROMPT,
    "memory_affect_anchor": MEMORY_AFFECT_ANCHOR_PROMPT,
}


_UPSTREAM_PROMPTS = {
    "dehydrate": DEHYDRATE_PROMPT,
    "digest": DIGEST_PROMPT,
    "merge": MERGE_PROMPT,
    "analyze": ANALYZE_PROMPT,
}


_ACTIVE_PROMPTS: dict[str, str] = {}


PROMPT_SCHEMA = [
    {"key": "dehydrate", "label": "脱水压缩", "desc": "旧版长内容压缩 prompt；当前流程保留配置项，不自动调用。", "rows": 12},
    {"key": "digest", "label": "日记拆条", "desc": "旧版导入/日记拆条 prompt；当前流程保留配置项，不自动调用。", "rows": 18},
    {"key": "merge", "label": "新旧合并", "desc": "合并新旧条目正文时使用。", "rows": 10},
    {"key": "redehydrate", "label": "元数据重提炼", "desc": "旧版重提炼元数据 prompt；当前流程保留配置项。", "rows": 16},
    {"key": "regen_content", "label": "正文重写", "desc": "旧版正文重写 prompt；当前流程保留配置项。", "rows": 16},
    {"key": "analyze", "label": "自动打标", "desc": "写入时分析 domain / valence / arousal / tags 使用。", "rows": 22},
    {"key": "relationship_weather_affect_anchor", "label": "日印象和弦", "desc": "生成日印象/关系天气及 affect_anchor 和弦时使用。", "rows": 24},
    {"key": "memory_affect_anchor", "label": "普通记忆和弦", "desc": "普通条目反思、关系边判断及 affect_anchor 和弦时使用。", "rows": 24},
]


def get_prompt(key: str) -> str:
    value = _ACTIVE_PROMPTS.get(key)
    if isinstance(value, str) and value.strip():
        return value
    return _DEFAULT_PROMPTS.get(key, "")


def set_prompts(overrides: dict | None) -> dict:
    global _ACTIVE_PROMPTS
    active: dict[str, str] = {}
    for key, value in (overrides or {}).items():
        if key not in _DEFAULT_PROMPTS:
            continue
        if isinstance(value, str) and value.strip():
            active[key] = value[:32000]
    _ACTIVE_PROMPTS = active
    return dict(_ACTIVE_PROMPTS)


def get_prompts_state() -> dict:
    return {
        "defaults": dict(_DEFAULT_PROMPTS),
        "current": {key: get_prompt(key) for key in _DEFAULT_PROMPTS},
        "upstream": dict(_UPSTREAM_PROMPTS),
        "overridden": sorted(_ACTIVE_PROMPTS.keys()),
        "schema": list(PROMPT_SCHEMA),
    }


def align_to_upstream() -> dict:
    global _ACTIVE_PROMPTS
    aligned = []
    for key, value in _UPSTREAM_PROMPTS.items():
        if key in _DEFAULT_PROMPTS:
            _ACTIVE_PROMPTS[key] = value
            aligned.append(key)
    skipped = sorted(set(_DEFAULT_PROMPTS) - set(_UPSTREAM_PROMPTS))
    return {"aligned": sorted(aligned), "skipped": skipped}


class Dehydrator:
    """
    Content analyzer and merge helper.
    内容分析与同类内容合并辅助器。
    """

    def __init__(self, config: dict):
        tagging_cfg = config.get("tagging", {}) if isinstance(config.get("tagging", {}), dict) else {}
        legacy_tagging = config.get("de" + "hydration", {})
        if isinstance(legacy_tagging, dict):
            tagging_cfg = {**legacy_tagging, **tagging_cfg}
        self.api_key = tagging_cfg.get("api_key", "")
        self.model = tagging_cfg.get("model", "deepseek-chat")
        self.base_url = tagging_cfg.get("base_url", "https://api.deepseek.com/v1")
        self.thinking_mode = self._normalize_thinking_mode(tagging_cfg.get("thinking_mode", ""))
        self.max_tokens = tagging_cfg.get("max_tokens", 1024)
        self.temperature = tagging_cfg.get("temperature", 0.1)

        # --- API availability / 是否有可用的 API ---
        self.api_available = bool(self.api_key)

        # --- Initialize OpenAI-compatible client ---
        # --- 初始化 OpenAI 兼容客户端 ---
        if self.api_available:
            self.client = AsyncOpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=60.0,
            )
        else:
            self.client = None

    # ---------------------------------------------------------
    # Merge: blend new content into existing bucket
    # 合并：将新内容揉入已有桶，保持体积恒定
    # ---------------------------------------------------------
    async def merge(self, old_content: str, new_content: str) -> str:
        """
        Merge new content with old memory, preventing infinite bucket growth.
        将新内容与旧记忆合并，避免桶无限膨胀。
        """
        if not old_content and not new_content:
            return ""
        if not old_content:
            return new_content or ""
        if not new_content:
            return old_content

        if not self.api_available:
            raise RuntimeError("打标/合并 API 不可用，请检查 config.yaml 中的 tagging 配置")
        try:
            result = await self._api_merge(old_content, new_content)
            if result:
                return result
            raise RuntimeError("API 合并返回空结果")
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f"API 合并失败，请检查 API 连接: {e}") from e

    async def _api_merge(self, old_content: str, new_content: str) -> str:
        """Call LLM API for intelligent merge."""
        user_msg = f"旧记忆：\n{old_content[:2000]}\n\n新内容：\n{new_content[:2000]}"
        response = await self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": get_prompt("merge")},
                {"role": "user", "content": user_msg},
            ],
            **self._completion_options(
                max_tokens=self.max_tokens,
                temperature=self.temperature,
            ),
        )
        if not response.choices:
            return ""
        return response.choices[0].message.content or ""

    # ---------------------------------------------------------
    # Auto-tagging: analyze content for domain + emotion + tags
    # 自动打标：分析内容，输出主题域 + 情感坐标 + 标签
    # Called by server.py when storing new memories
    # 存新记忆时由 server.py 调用
    # ---------------------------------------------------------
    async def analyze(self, content: str) -> dict:
        """
        Analyze content and return structured metadata.
        分析内容，返回结构化元数据。

        Returns: {"domain", "valence", "arousal", "tags", "suggested_name"}
        """
        if not content or not content.strip():
            return self._default_analysis()

        # --- API analyze (no local fallback) ---
        if not self.api_available:
            raise RuntimeError("打标 API 不可用，请配置 OMBRE_API_KEY 或在 dashboard 应用运行时 key")
        try:
            result = await self._api_analyze(content)
            if result:
                return result
            raise RuntimeError("API 打标返回空结果")
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f"API 打标失败，请检查 API 连接: {e}") from e

    async def summarize(self, content: str) -> dict:
        """
        Generate only metadata.summary from the configured dehydrate prompt.
        只用 dehydrate prompt 生成摘要字段；不触发旧脱水流程。
        """
        if not content or not content.strip():
            raise RuntimeError("正文为空，无法生成摘要")
        if not self.api_available:
            raise RuntimeError("打标 API 不可用，请配置 OMBRE_API_KEY 或在 dashboard 应用运行时 key")

        try:
            create_kwargs = dict(
                model=self.model,
                messages=[
                    {"role": "system", "content": get_prompt("dehydrate")},
                    {"role": "user", "content": content[:6000]},
                ],
                **self._completion_options(max_tokens=768, temperature=0.2),
            )
            try:
                response = await self.client.chat.completions.create(
                    **create_kwargs,
                    response_format={"type": "json_object"},
                )
            except Exception:
                response = await self.client.chat.completions.create(**create_kwargs)

            if not response.choices:
                raise RuntimeError("LLM 返回空 choices")
            raw = response.choices[0].message.content or ""
            summary, ok = self._parse_summary(raw)
            if not summary:
                raise RuntimeError("LLM 没有返回可用摘要")

            usage = getattr(response, "usage", None)
            usage_info = {}
            if usage is not None:
                usage_info = {
                    "_prompt_tokens": getattr(usage, "prompt_tokens", 0),
                    "_completion_tokens": getattr(usage, "completion_tokens", 0),
                    "_model_used": self.model,
                }
            return {"summary": summary, "_raw_output": raw, "_parse_ok": ok, **usage_info}
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f"摘要生成失败: {e}") from e

    # ---------------------------------------------------------
    # API call: auto-tagging
    # API 调用：自动打标
    # ---------------------------------------------------------
    async def _api_analyze(self, content: str) -> dict:
        """
        Call LLM API for content analysis / tagging.
        调用 LLM API 执行内容分析打标。
        """
        response = await self.client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": get_prompt("analyze")},
                {"role": "user", "content": content[:2000]},
            ],
            **self._completion_options(
                max_tokens=256,
                temperature=0.1,
            ),
        )
        if not response.choices:
            return self._default_analysis()
        raw = response.choices[0].message.content or ""
        if not raw.strip():
            return self._default_analysis()
        return self._parse_analysis(raw)

    # ---------------------------------------------------------
    # Parse API JSON response with safety checks
    # 解析 API 返回的 JSON，做安全校验
    # Ensure valence/arousal in 0~1, domain/tags valid
    # ---------------------------------------------------------
    def _parse_analysis(self, raw: str) -> dict:
        """
        Parse and validate API tagging result.
        解析并校验 API 返回的打标结果。
        """
        try:
            # Handle potential markdown code block wrapping
            # 处理可能的 markdown 代码块包裹
            cleaned = raw.strip()
            if cleaned.startswith("```"):
                cleaned = cleaned.split("\n", 1)[-1].rsplit("```", 1)[0]
            result = json.loads(cleaned)
        except (json.JSONDecodeError, IndexError, ValueError):
            logger.warning(f"API tagging JSON parse failed / JSON 解析失败: {raw[:200]}")
            return self._default_analysis()

        if not isinstance(result, dict):
            return self._default_analysis()

        # --- Validate and clamp value ranges / 校验并钳制数值范围 ---
        try:
            valence = max(0.0, min(1.0, float(result.get("valence", 0.5))))
            arousal = max(0.0, min(1.0, float(result.get("arousal", 0.3))))
        except (ValueError, TypeError):
            valence, arousal = 0.5, 0.3

        return {
            "domain": result.get("domain", ["未分类"])[:3],
            "valence": valence,
            "arousal": arousal,
            "tags": result.get("tags", [])[:15],
            "suggested_name": str(result.get("suggested_name", ""))[:20],
        }

    def _parse_summary(self, raw: str) -> tuple[str, bool]:
        cleaned = (raw or "").strip()
        if cleaned.startswith("```json"):
            cleaned = cleaned[7:].strip()
        elif cleaned.startswith("```"):
            cleaned = cleaned[3:].strip()
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3].strip()

        try:
            result = json.loads(cleaned)
            if isinstance(result, dict):
                summary = str(result.get("summary", "")).strip()
                return summary[:600], bool(summary)
        except (json.JSONDecodeError, ValueError, TypeError):
            pass

        fallback = re.sub(r"^\s*(summary|摘要)\s*[:：]\s*", "", cleaned, flags=re.I).strip()
        return fallback[:600], False

    # ---------------------------------------------------------
    # Default analysis result (empty content or total failure)
    # 默认分析结果（内容为空或完全失败时用）
    # ---------------------------------------------------------
    def _default_analysis(self) -> dict:
        """
        Return default neutral analysis result.
        返回默认的中性分析结果。
        """
        return {
            "domain": ["未分类"],
            "valence": 0.5,
            "arousal": 0.3,
            "tags": [],
            "suggested_name": "",
        }

    async def redehydrate(self, content: str) -> dict:
        """
        Re-extract editable metadata from an existing bucket body.
        根据现有正文重新生成工作台可编辑的元数据。
        """
        if not content or not content.strip():
            return {**self._default_redehydrate(), "_raw_output": "", "_parse_ok": False}
        if not self.api_available:
            raise RuntimeError("打标 API 不可用，请配置 OMBRE_API_KEY 或在 dashboard 应用运行时 key")

        try:
            create_kwargs = dict(
                model=self.model,
                messages=[
                    {"role": "system", "content": get_prompt("redehydrate")},
                    {"role": "user", "content": content[:4000]},
                ],
                **self._completion_options(max_tokens=4096, temperature=0.2),
            )
            try:
                response = await self.client.chat.completions.create(
                    **create_kwargs,
                    response_format={"type": "json_object"},
                )
            except Exception:
                response = await self.client.chat.completions.create(**create_kwargs)

            if not response.choices:
                return {**self._default_redehydrate(), "_raw_output": "(no choices)", "_parse_ok": False}
            raw = response.choices[0].message.content or ""
            parsed, ok = self._parse_redehydrate(raw)
            usage = getattr(response, "usage", None)
            usage_info = {}
            if usage is not None:
                usage_info = {
                    "_prompt_tokens": getattr(usage, "prompt_tokens", 0),
                    "_completion_tokens": getattr(usage, "completion_tokens", 0),
                    "_model_used": self.model,
                }
            return {**parsed, "_raw_output": raw, "_parse_ok": ok, **usage_info}
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f"重新提炼失败: {e}") from e

    async def regenerate_content_from_source(
        self,
        source: str,
        *,
        current_content: str = "",
        source_excerpt: str = "",
        theme_name: str = "",
        theme_summary: str = "",
        theme_tags: list | None = None,
    ) -> dict:
        """
        Rewrite one bucket body from raw source while staying inside its theme boundary.
        根据原文和主题锚点重写单条正文。
        """
        if not source or not source.strip():
            raise RuntimeError("原文为空，无法重写正文")
        if not self.api_available:
            raise RuntimeError("打标 API 不可用，请配置 OMBRE_API_KEY 或在 dashboard 应用运行时 key")

        anchor_lines = ["【主题锚点】"]
        if theme_name:
            anchor_lines.append(f"标题: {theme_name}")
        if theme_summary:
            anchor_lines.append(f"摘要: {theme_summary}")
        if theme_tags:
            tags = ", ".join(str(tag) for tag in theme_tags if not str(tag).startswith("__"))
            if tags:
                anchor_lines.append(f"标签: {tags[:300]}")
        if source_excerpt and source_excerpt.strip():
            anchor_lines.append(f"锚点引文:\n{source_excerpt.strip()[:600]}")
        elif current_content and current_content.strip():
            anchor_lines.append(f"当前正文:\n{current_content.strip()[:1200]}")
        else:
            anchor_lines.append("(无具体引文锚点，仅凭标题/摘要/标签判断主题)")

        user_msg = (
            "\n".join(anchor_lines)
            + f"\n\n【原文】\n{source[:8000]}\n\n请按规则，在主题锚点划定的边界内重写正文。"
        )
        try:
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": get_prompt("regen_content")},
                    {"role": "user", "content": user_msg},
                ],
                **self._completion_options(max_tokens=4096, temperature=0.3),
            )
            if not response.choices:
                raise RuntimeError("LLM 返回空 choices")
            new_content = (response.choices[0].message.content or "").strip()
            if new_content.startswith("```"):
                new_content = new_content.split("\n", 1)[-1]
                if new_content.endswith("```"):
                    new_content = new_content.rsplit("```", 1)[0]
                new_content = new_content.strip()
            if not new_content:
                raise RuntimeError("LLM 输出为空")
            usage = getattr(response, "usage", None)
            usage_info = {}
            if usage is not None:
                usage_info = {
                    "_prompt_tokens": getattr(usage, "prompt_tokens", 0),
                    "_completion_tokens": getattr(usage, "completion_tokens", 0),
                    "_model_used": self.model,
                }
            return {"content": new_content, **usage_info}
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f"正文重写失败: {e}") from e

    def _parse_redehydrate(self, raw: str) -> tuple[dict, bool]:
        try:
            cleaned = raw.strip()
            if cleaned.startswith("```json"):
                cleaned = cleaned[7:].strip()
            elif cleaned.startswith("```"):
                cleaned = cleaned[3:].strip()
            if cleaned.endswith("```"):
                cleaned = cleaned[:-3].strip()
            result = json.loads(cleaned)
        except (json.JSONDecodeError, IndexError, ValueError) as e:
            logger.warning(f"Redehydrate JSON parse failed / 重提炼 JSON 解析失败: {e}; {raw[:200]}")
            return self._default_redehydrate(), False
        if not isinstance(result, dict):
            return self._default_redehydrate(), False
        try:
            valence = max(0.0, min(1.0, float(result.get("valence", 0.5))))
            arousal = max(0.0, min(1.0, float(result.get("arousal", 0.3))))
        except (ValueError, TypeError):
            valence, arousal = 0.5, 0.3
        domain = result.get("domain", ["未分类"])
        tags = result.get("tags", [])
        return {
            "name": str(result.get("name", ""))[:20],
            "summary": str(result.get("summary", ""))[:200],
            "domain": [str(item) for item in domain][:3] if isinstance(domain, list) else ["未分类"],
            "valence": valence,
            "arousal": arousal,
            "tags": [str(tag) for tag in tags][:15] if isinstance(tags, list) else [],
        }, True

    def _default_redehydrate(self) -> dict:
        return {
            "name": "",
            "summary": "",
            "domain": ["未分类"],
            "valence": 0.5,
            "arousal": 0.3,
            "tags": [],
        }

    def _completion_options(self, *, max_tokens: int, temperature: float) -> dict[str, Any]:
        options: dict[str, Any] = {
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if self.thinking_mode:
            options["extra_body"] = {"thinking": {"type": self.thinking_mode}}
        return options

    def _normalize_thinking_mode(self, value: Any) -> str:
        normalized = str(value or "").strip().lower()
        aliases = {
            "enabled": "enabled",
            "enable": "enabled",
            "on": "enabled",
            "true": "enabled",
            "disabled": "disabled",
            "disable": "disabled",
            "off": "disabled",
            "false": "disabled",
            "non-thinking": "disabled",
            "non_thinking": "disabled",
        }
        return aliases.get(normalized, "")
