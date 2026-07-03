# ============================================================
# Module: Memory Bucket Manager (bucket_manager.py)
# 模块：记忆桶管理器
#
# CRUD operations, multi-dimensional index search, activation updates
# for memory buckets.
# 记忆桶的增删改查、多维索引搜索、激活更新。
#
# Core design:
# 核心逻辑：
#   - Each bucket = one Markdown file (YAML frontmatter + body)
#     每个记忆桶 = 一个 Markdown 文件
#   - Storage by type: permanent / dynamic / archive
#     存储按类型分目录
#   - Multi-dimensional soft index: domain + valence/arousal + fuzzy text
#     多维软索引：主题域 + 情感坐标 + 文本模糊匹配
#   - Search strategy: domain pre-filter → weighted multi-dim ranking
#     搜索策略：主题域预筛 → 多维加权精排
#   - Emotion coordinates based on Russell circumplex model:
#     情感坐标基于环形情感模型（Russell circumplex）：
#       valence (0~1): 0=negative → 1=positive
#       arousal (0~1): 0=calm → 1=excited
#
# Depended on by: server.py, decay_engine.py
# 被谁依赖：server.py, decay_engine.py
# ============================================================

import os
import math
import logging
import re
import shutil
import json
import atexit
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import frontmatter
import jieba
from rapidfuzz import fuzz

from utils import generate_bucket_id, sanitize_name, safe_path, now_iso, strip_affect_anchor, strip_wikilinks

logger = logging.getLogger("ombre_brain.bucket")


SETTLED_KEYS = ("settled", "resolved", "internalized", "digested")


def is_settled(metadata: dict | None) -> bool:
    if not isinstance(metadata, dict):
        return False
    return any(bool(metadata.get(key)) for key in SETTLED_KEYS)


class BucketManager:
    """
    Memory bucket manager — entry point for all bucket CRUD operations.
    Buckets are stored as Markdown files with YAML frontmatter for metadata
    and body for content. Natively compatible with Obsidian browsing/editing.
    记忆桶管理器 —— 所有桶的 CRUD 操作入口。
    桶以 Markdown 文件存储，YAML frontmatter 存元数据，正文存内容。
    天然兼容 Obsidian 直接浏览和编辑。
    """

    def __init__(self, config: dict):
        # --- Read storage paths from config / 从配置中读取存储路径 ---
        self.config = config
        self.base_dir = config["buckets_dir"]
        self.permanent_dir = os.path.join(self.base_dir, "permanent")
        self.dynamic_dir = os.path.join(self.base_dir, "dynamic")
        self.archive_dir = os.path.join(self.base_dir, "archive")
        self.feel_dir = os.path.join(self.base_dir, "feel")
        self.trash_dir = os.path.join(self.base_dir, "trash")
        self.tombstone_dir = os.path.join(self.base_dir, ".tombstones")
        self.fuzzy_threshold = config.get("matching", {}).get("fuzzy_threshold", 50)
        self.max_results = config.get("matching", {}).get("max_results", 5)

        # --- Wikilink config / 双链配置 ---
        wikilink_cfg = config.get("wikilink", {})
        self.wikilink_enabled = wikilink_cfg.get("enabled", True)
        self.wikilink_use_tags = wikilink_cfg.get("use_tags", False)
        self.wikilink_use_domain = wikilink_cfg.get("use_domain", True)
        self.wikilink_use_auto_keywords = wikilink_cfg.get("use_auto_keywords", True)
        self.wikilink_auto_top_k = wikilink_cfg.get("auto_top_k", 8)
        self.wikilink_min_len = wikilink_cfg.get("min_keyword_len", 2)
        self.wikilink_exclude_keywords = set(wikilink_cfg.get("exclude_keywords", []))
        self.wikilink_stopwords = {
            "的", "了", "在", "是", "我", "有", "和", "就", "不", "人",
            "都", "一个", "上", "也", "很", "到", "说", "要", "去",
            "你", "会", "着", "没有", "看", "好", "自己", "这", "他", "她",
            "我们", "你们", "他们", "然后", "今天", "昨天", "明天", "一下",
            "the", "and", "for", "are", "but", "not", "you", "all", "can",
            "had", "her", "was", "one", "our", "out", "has", "have", "with",
            "this", "that", "from", "they", "been", "said", "will", "each",
        }
        self.wikilink_stopwords |= {w.lower() for w in self.wikilink_exclude_keywords}

        # --- Search scoring weights / 检索权重配置 ---
        scoring = config.get("scoring_weights", {})
        self.w_topic = scoring.get("topic_relevance", 4.0)
        self.w_emotion = scoring.get("emotion_resonance", 2.0)
        self.w_time = scoring.get("time_proximity", 1.5)
        self.w_importance = scoring.get("importance", 1.0)
        self.content_weight = scoring.get("content_weight", 1.0)  # Added to allow better content-based matching during merge
        self._hit_stats_path = os.path.join(self.base_dir, "hit_stats.json")
        self._hit_stats: dict = {}
        self._total_searches = 0
        self._hit_dirty = 0
        self._hit_last_flush = datetime.utcnow()
        self._recent_searches = deque(maxlen=20)
        self._load_hit_stats()
        atexit.register(self._flush_hit_stats, True)

    SCORING_OVERRIDE_DEFAULTS = {
        "topic_weight": 4.0,
        "emotion_weight": 2.0,
        "time_weight": 1.5,
        "importance_weight": 1.0,
        "content_weight": 1.0,
        "fuzzy_threshold": 50.0,
    }

    def apply_runtime_scoring_overrides(self, overrides: dict) -> None:
        if not isinstance(overrides, dict):
            return
        mapping = {
            "topic_weight": "w_topic",
            "emotion_weight": "w_emotion",
            "time_weight": "w_time",
            "importance_weight": "w_importance",
            "content_weight": "content_weight",
            "fuzzy_threshold": "fuzzy_threshold",
        }
        for key, attr in mapping.items():
            if key not in overrides:
                continue
            try:
                value = float(overrides[key])
            except (TypeError, ValueError):
                continue
            setattr(self, attr, max(0.0, value))

    def current_scoring_overrides(self) -> dict:
        return {
            "topic_weight": self.w_topic,
            "emotion_weight": self.w_emotion,
            "time_weight": self.w_time,
            "importance_weight": self.w_importance,
            "content_weight": self.content_weight,
            "fuzzy_threshold": float(self.fuzzy_threshold),
        }

    _HITSTATS_FLUSH_EVERY = 20
    _HITSTATS_FLUSH_SECS = 60

    def _load_hit_stats(self) -> None:
        try:
            with open(self._hit_stats_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return
            self._total_searches = int(data.get("total_searches", 0) or 0)
            buckets = data.get("buckets", {})
            if isinstance(buckets, dict):
                for bid, rec in buckets.items():
                    if not isinstance(rec, dict):
                        continue
                    self._hit_stats[str(bid)] = {
                        "count": int(rec.get("count", 0) or 0),
                        "surface_count": int(rec.get("surface_count", 0) or 0),
                        "last_hit_iso": str(rec.get("last_hit_iso", "") or ""),
                        "last_surface_iso": str(rec.get("last_surface_iso", "") or ""),
                        "last_query": str(rec.get("last_query", "") or ""),
                    }
            logger.info(
                "[hit-stats] loaded %s buckets / %s triggers from %s",
                len(self._hit_stats),
                self._total_searches,
                self._hit_stats_path,
            )
        except FileNotFoundError:
            pass
        except Exception as e:
            logger.warning("[hit-stats] load failed, starting empty: %s", e)
        self._hit_last_flush = datetime.utcnow()

    def _flush_hit_stats(self, force: bool = False) -> None:
        if not force:
            secs = (datetime.utcnow() - self._hit_last_flush).total_seconds()
            if self._hit_dirty < self._HITSTATS_FLUSH_EVERY and secs < self._HITSTATS_FLUSH_SECS:
                return
        try:
            os.makedirs(self.base_dir, exist_ok=True)
            payload = {
                "total_searches": self._total_searches,
                "buckets": self._hit_stats,
                "updated_iso": datetime.utcnow().isoformat(),
            }
            tmp = self._hit_stats_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp, self._hit_stats_path)
            self._hit_dirty = 0
            self._hit_last_flush = datetime.utcnow()
        except Exception as e:
            logger.warning("[hit-stats] flush failed: %s", e)

    @staticmethod
    def _hit_is_gated(meta: dict) -> bool:
        if not isinstance(meta, dict):
            return False
        return bool(
            meta.get("protected")
            or meta.get("pinned")
            or meta.get("anchor")
            or meta.get("type") in {"permanent", "feel"}
            or is_settled(meta)
        )

    async def get_hit_stats(
        self,
        limit: int = 50,
        include_zero: bool = False,
        order: str = "desc",
        exclude_gated: bool = False,
    ) -> dict:
        limit = max(1, min(2000, int(limit)))
        order = "asc" if str(order).lower() == "asc" else "desc"
        meta_by_id = {}
        if include_zero or exclude_gated:
            try:
                for bucket in await self.list_all(include_archive=False):
                    meta_by_id[bucket["id"]] = bucket.get("metadata", {}) or {}
            except Exception as e:
                logger.warning("[hit-stats] list_all for cold view failed: %s", e)

        ids = set(self._hit_stats.keys())
        if include_zero:
            ids |= set(meta_by_id.keys())

        rows = []
        zero_count = 0
        hit_count = 0
        for bid in ids:
            rec = self._hit_stats.get(bid, {})
            count = int(rec.get("count", 0) or 0)
            surface_count = int(rec.get("surface_count", 0) or 0)
            total_count = count + surface_count
            meta = meta_by_id.get(bid)
            if meta is not None:
                name = meta.get("name") or bid
                bucket_type = meta.get("type", "dynamic")
                gated = self._hit_is_gated(meta)
                missing = False
            else:
                name, bucket_type, gated, missing = bid, "dynamic", False, False
                try:
                    bucket = await self.get(bid)
                    if bucket:
                        meta = bucket.get("metadata") or {}
                        name = meta.get("name") or bid
                        bucket_type = meta.get("type", "dynamic")
                        gated = self._hit_is_gated(meta)
                    else:
                        name, missing = f"[missing] {bid}", True
                except Exception:
                    pass
            if exclude_gated and gated:
                continue
            if total_count == 0:
                zero_count += 1
            else:
                hit_count += 1
            last_hit = rec.get("last_hit_iso", "") or rec.get("last_surface_iso", "")
            rows.append({
                "id": bid,
                "name": name,
                "type": bucket_type,
                "count": count,
                "surface_count": surface_count,
                "last_hit": last_hit,
                "last_surface": rec.get("last_surface_iso", ""),
                "last_query": rec.get("last_query", ""),
                "gated": gated,
                "missing": missing,
            })

        rows.sort(
            key=lambda row: (
                int(row.get("count", 0) or 0) + int(row.get("surface_count", 0) or 0),
                row.get("last_hit") or row.get("last_surface") or "",
            ),
            reverse=(order == "desc"),
        )
        return {
            "total_searches": self._total_searches,
            "total_buckets": len(meta_by_id) if (include_zero or exclude_gated) else None,
            "hit_buckets": hit_count,
            "zero_buckets": zero_count,
            "order": order,
            "items": rows[:limit],
        }

    def record_search_hits(self, query: str, buckets, *, limit: int = 10) -> None:
        if not buckets:
            return
        try:
            now = datetime.utcnow().isoformat()
            query = str(query or "")[:120]
            seen = set()
            rows = []
            for bucket in buckets:
                if not isinstance(bucket, dict):
                    continue
                bid = bucket.get("id")
                if not bid or bid in seen:
                    continue
                meta = bucket.get("metadata") or {}
                if meta.get("type") == "feel":
                    continue
                seen.add(bid)
                rows.append(bucket)
                rec = self._hit_stats.setdefault(bid, {"count": 0, "surface_count": 0})
                rec["count"] = int(rec.get("count", 0) or 0) + 1
                rec["last_hit_iso"] = now
                rec["last_query"] = query
                if len(rows) >= limit:
                    break
            if not rows:
                return
            self._total_searches += 1
            self._hit_dirty += 1
            self._recent_searches.append({
                "ts": now,
                "query": query,
                "kind": "search",
                "result_count": len(rows),
                "top": [self._hit_trace_item(bucket) for bucket in rows[:10]],
            })
            self._flush_hit_stats()
        except Exception as e:
            logger.debug("[hit-stats] record search failed: %s", e)

    def record_surfacing(self, buckets) -> None:
        if not buckets:
            return
        try:
            now = datetime.utcnow().isoformat()
            seen = set()
            rows = []
            for bucket in buckets:
                if not isinstance(bucket, dict):
                    continue
                bid = bucket.get("id")
                if not bid or bid in seen:
                    continue
                meta = bucket.get("metadata") or {}
                if meta.get("type") == "feel":
                    continue
                seen.add(bid)
                rows.append(bucket)
                rec = self._hit_stats.setdefault(bid, {"count": 0, "surface_count": 0})
                rec["surface_count"] = int(rec.get("surface_count", 0) or 0) + 1
                rec["last_surface_iso"] = now
            if not rows:
                return
            self._total_searches += 1
            self._hit_dirty += 1
            self._recent_searches.append({
                "ts": now,
                "query": None,
                "kind": "surface",
                "result_count": len(rows),
                "top": [self._hit_trace_item(bucket) for bucket in rows[:10]],
            })
            self._flush_hit_stats()
        except Exception as e:
            logger.debug("[hit-stats] record surfacing failed: %s", e)

    def _hit_trace_item(self, bucket: dict) -> dict:
        meta = bucket.get("metadata") or {}
        matched_in = bucket.get("matched_in", []) or []
        return {
            "id": bucket.get("id", "?"),
            "name": meta.get("name") or bucket.get("id", "?"),
            "type": meta.get("type", "dynamic"),
            "score": bucket.get("score"),
            "matched_in": matched_in,
            "title_hit": "title" in matched_in,
            "field_scores": bucket.get("field_scores", {}),
            "highlight": bool(meta.get("highlight") or meta.get("anchor")),
            "protected": bool(meta.get("protected") or meta.get("pinned")),
        }

    def reset_hit_stats(self) -> None:
        self._hit_stats.clear()
        self._total_searches = 0
        self._hit_dirty = 0
        self._recent_searches.clear()
        try:
            if os.path.exists(self._hit_stats_path):
                os.remove(self._hit_stats_path)
        except Exception as e:
            logger.warning("[hit-stats] reset remove file failed: %s", e)
        self._hit_last_flush = datetime.utcnow()

    def get_recent_searches(self, limit: int = 10) -> list:
        limit = max(1, min(20, int(limit)))
        items = list(self._recent_searches)
        items.reverse()
        return items[:limit]

    # ---------------------------------------------------------
    # Create a new bucket
    # 创建新桶
    # Write content and metadata into a .md file
    # 将内容和元数据写入一个 .md 文件
    # ---------------------------------------------------------
    async def create(
        self,
        content: str,
        tags: list[str] = None,
        importance: int = 5,
        domain: list[str] = None,
        valence: float = 0.5,
        arousal: float = 0.3,
        bucket_type: str = "dynamic",
        name: str = None,
        pinned: bool = False,
        protected: bool = False,
        bucket_id: str = None,
        source: str = None,
        created: str = None,
        last_active: str = None,
        updated_at: str = None,
        anchor: bool = False,
        settled: bool = False,
        resolved: bool = False,
        highlight: bool = False,
        event_time: str | None = None,
        created_by: str | None = None,
        summary: str | None = None,
        raw_source: str | None = None,
        source_excerpt: str | None = None,
        confidence: float | None = None,
        period: str | None = None,
        date: str | None = None,
        extra_metadata: dict | None = None,
    ) -> str:
        """
        Create a new memory bucket, return bucket ID.
        创建一个新的记忆桶，返回桶 ID。

        pinned/protected=True: bucket won't be merged, decayed, or have importance changed.
        Importance is locked to 10 for pinned/protected buckets.
        pinned/protected 桶不参与合并与衰减，importance 强制锁定为 10。
        """
        bucket_id = bucket_id or generate_bucket_id()
        bucket_name = sanitize_name(name) if name else bucket_id
        domain = domain or ["未分类"]
        tags = tags or []
        linked_content = content  # wikilink injection disabled; LLM adds [[]] via prompt
        created_at = created or now_iso()
        last_active_at = last_active or created_at
        updated_at_value = updated_at or created_at

        # --- Pinned/protected buckets: lock importance to 10 ---
        # --- 钉选/保护桶：importance 强制锁定为 10 ---
        if pinned or protected:
            importance = 10

        # --- Build YAML frontmatter metadata / 构建元数据 ---
        metadata = {
            "id": bucket_id,
            "name": bucket_name,
            "tags": tags,
            "domain": domain,
            "valence": max(0.0, min(1.0, valence)),
            "arousal": max(0.0, min(1.0, arousal)),
            "importance": max(1, min(10, importance)),
            "type": bucket_type,
            "created": created_at,
            "last_active": last_active_at,
            "updated_at": updated_at_value,
            "activation_count": 0,
        }
        if confidence is not None:
            metadata["confidence"] = max(0.0, min(1.0, float(confidence)))
        if period:
            metadata["period"] = str(period)
        if date:
            metadata["date"] = str(date)
        if pinned:
            metadata["pinned"] = True
        if protected:
            metadata["protected"] = True
        if anchor:
            metadata["anchor"] = True
        if settled or resolved:
            metadata["settled"] = True
        if highlight:
            metadata["highlight"] = True
        if source:
            metadata["source"] = source
        if event_time:
            metadata["event_time"] = str(event_time)
        if created_by:
            metadata["created_by"] = str(created_by)
        if summary:
            metadata["summary"] = str(summary)[:600]
        if raw_source:
            metadata["raw_source"] = str(raw_source)[:8000]
        if source_excerpt:
            metadata["source_excerpt"] = str(source_excerpt)[:2500]
        if extra_metadata:
            reserved = set(metadata.keys()) | {"content"}
            for key, value in extra_metadata.items():
                if key in reserved or value is None:
                    continue
                metadata[str(key)] = value

        # --- Assemble Markdown file (frontmatter + body) ---
        # --- 组装 Markdown 文件 ---
        post = frontmatter.Post(linked_content, **metadata)

        # --- Choose directory by type + primary domain ---
        # --- 按类型 + 主题域选择存储目录 ---
        if bucket_type == "permanent" or pinned:
            type_dir = self.permanent_dir
            if pinned and bucket_type != "permanent":
                metadata["type"] = "permanent"
        elif bucket_type == "feel":
            type_dir = self.feel_dir
        else:
            type_dir = self.dynamic_dir
        if bucket_type == "feel":
            primary_domain = "沉淀物"  # feel subfolder name
        else:
            primary_domain = sanitize_name(domain[0]) if domain else "未分类"
        target_dir = os.path.join(type_dir, primary_domain)
        os.makedirs(target_dir, exist_ok=True)

        # --- Filename: readable_name_bucketID.md (Obsidian friendly) ---
        # --- 文件名：可读名称_桶ID.md ---
        if bucket_name and bucket_name != bucket_id:
            filename = f"{bucket_name}_{bucket_id}.md"
        else:
            filename = f"{bucket_id}.md"
        file_path = safe_path(target_dir, filename)

        try:
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(frontmatter.dumps(post))
        except OSError as e:
            logger.error(f"Failed to write bucket file / 写入桶文件失败: {file_path}: {e}")
            raise

        logger.info(
            f"Created bucket / 创建记忆桶: {bucket_id} ({bucket_name}) → {primary_domain}/"
            + (" [PINNED]" if pinned else "") + (" [PROTECTED]" if protected else "")
        )
        try:
            from cooccurrence_graph import record_bucket_safely
            record_bucket_safely(self.config, self._load_bucket(file_path))
        except Exception:
            logger.debug("Cooccurrence graph hook skipped after create", exc_info=True)
        try:
            from embedding_engine import queue_embedding_safely
            queue_embedding_safely(self.config, self._load_bucket(file_path))
        except Exception:
            logger.debug("Embedding hook skipped after create", exc_info=True)
        return bucket_id

    # ---------------------------------------------------------
    # Read bucket content
    # 读取桶内容
    # Returns {"id", "metadata", "content", "path"} or None
    # ---------------------------------------------------------
    async def get(self, bucket_id: str) -> Optional[dict]:
        """
        Read a single bucket by ID.
        根据 ID 读取单个桶。
        """
        if not bucket_id or not isinstance(bucket_id, str):
            return None
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return None
        return self._load_bucket(file_path)

    # ---------------------------------------------------------
    # Move bucket between directories
    # 在目录间移动桶文件
    # ---------------------------------------------------------
    def _move_bucket(self, file_path: str, target_type_dir: str, domain: list[str] = None) -> str:
        """
        Move a bucket file to a new type directory, preserving domain subfolder.
        Returns new file path.
        """
        primary_domain = "沉淀物" if target_type_dir == self.feel_dir else sanitize_name(domain[0]) if domain else "未分类"
        target_dir = os.path.join(target_type_dir, primary_domain)
        os.makedirs(target_dir, exist_ok=True)
        filename = os.path.basename(file_path)
        new_path = safe_path(target_dir, filename)
        if os.path.normpath(file_path) != os.path.normpath(new_path):
            os.rename(file_path, new_path)
            logger.info(f"Moved bucket / 移动记忆桶: {filename} → {target_dir}/")
        return new_path

    # ---------------------------------------------------------
    # Update bucket
    # 更新桶
    # Supports: content, tags, importance, valence, arousal, name, settled
    # ---------------------------------------------------------
    async def update(self, bucket_id: str, **kwargs) -> bool:
        """
        Update bucket content or metadata fields.
        更新桶的内容或元数据字段。
        """
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return False

        try:
            post = frontmatter.load(file_path)
        except Exception as e:
            logger.warning(f"Failed to load bucket for update / 加载桶失败: {file_path}: {e}")
            return False
        was_pinned = bool(post.get("pinned", False))

        def is_daily_impression() -> bool:
            tags = {str(tag) for tag in post.get("tags", []) or []}
            return "daily_impression" in tags or str(post.get("id", "")).startswith("reflection_daily_")

        def drop_meta(key: str) -> None:
            if key in post:
                del post[key]

        # --- Pinned/protected buckets: lock importance to 10, ignore importance changes ---
        # --- 钉选/保护桶：importance 不可修改，强制保持 10 ---
        is_pinned = post.get("pinned", False) or post.get("protected", False)
        if is_pinned:
            kwargs.pop("importance", None)  # silently ignore importance update

        # --- Update only fields that were passed in / 只改传入的字段 ---
        if "content" in kwargs:
            post.content = kwargs["content"]  # wikilink injection disabled; LLM adds [[]] via prompt
        if "tags" in kwargs:
            post["tags"] = kwargs["tags"]
        if "importance" in kwargs:
            post["importance"] = max(1, min(10, int(kwargs["importance"])))
        if "domain" in kwargs:
            post["domain"] = kwargs["domain"]
        if "valence" in kwargs:
            post["valence"] = max(0.0, min(1.0, float(kwargs["valence"])))
        if "arousal" in kwargs:
            post["arousal"] = max(0.0, min(1.0, float(kwargs["arousal"])))
        if "name" in kwargs:
            post["name"] = sanitize_name(kwargs["name"])
        settled_keys = [key for key in SETTLED_KEYS if key in kwargs]
        if settled_keys:
            preferred_key = "settled" if "settled" in kwargs else settled_keys[0]
            post["settled"] = bool(kwargs[preferred_key])
            for legacy_key in ("resolved", "internalized", "digested"):
                if legacy_key in post:
                    del post[legacy_key]
        if "pinned" in kwargs:
            next_pinned = bool(kwargs["pinned"])
            post["pinned"] = next_pinned
            if next_pinned:
                if not was_pinned:
                    post["pre_pin_type"] = post.get("type", "dynamic")
                    post["pre_pin_importance"] = post.get("importance", 5)
                post["importance"] = 10  # pinned → lock importance to 10
            elif not post.get("protected", False):
                restore_type = post.get("pre_pin_type")
                restore_importance = post.get("pre_pin_importance")
                if "pre_pin_type" in post:
                    del post["pre_pin_type"]
                if "pre_pin_importance" in post:
                    del post["pre_pin_importance"]
                if restore_type in {"dynamic", "feel"}:
                    post["type"] = restore_type
                elif is_daily_impression():
                    post["type"] = "feel"
                if restore_importance is not None:
                    post["importance"] = max(1, min(10, int(restore_importance)))
                elif is_daily_impression():
                    post["importance"] = min(6, max(1, int(post.get("importance", 6))))
        if "anchor" in kwargs:
            post["anchor"] = bool(kwargs["anchor"])
        if "model_valence" in kwargs:
            post["model_valence"] = max(0.0, min(1.0, float(kwargs["model_valence"])))
        if "source" in kwargs:
            post["source"] = str(kwargs["source"])
        if "confidence" in kwargs:
            post["confidence"] = max(0.0, min(1.0, float(kwargs["confidence"])))
        if "period" in kwargs:
            post["period"] = str(kwargs["period"])
        if "date" in kwargs:
            post["date"] = str(kwargs["date"])
        if "protected" in kwargs:
            next_protected = bool(kwargs["protected"])
            post["protected"] = next_protected
            if next_protected:
                post["importance"] = 10
        if "highlight" in kwargs:
            post["highlight"] = bool(kwargs["highlight"])
        if "type" in kwargs:
            next_type = str(kwargs["type"])
            if next_type in {"dynamic", "feel", "permanent", "archived"}:
                post["type"] = next_type
        if "summary" in kwargs:
            value = kwargs["summary"]
            if value is None or str(value).strip() == "":
                drop_meta("summary")
            else:
                post["summary"] = str(value)[:600]
        if "raw_source" in kwargs:
            value = kwargs["raw_source"]
            if value is None or str(value).strip() == "":
                drop_meta("raw_source")
            else:
                post["raw_source"] = str(value)[:8000]
        if "source_excerpt" in kwargs:
            value = kwargs["source_excerpt"]
            if value is None or str(value).strip() == "":
                drop_meta("source_excerpt")
            else:
                post["source_excerpt"] = str(value)[:2500]
        if "event_time" in kwargs:
            value = kwargs["event_time"]
            if value is None or str(value).strip() == "":
                drop_meta("event_time")
            else:
                post["event_time"] = str(value)
        if "created_by" in kwargs:
            value = str(kwargs["created_by"] or "").strip()
            if value:
                post["created_by"] = value
            else:
                drop_meta("created_by")
        if "kind" in kwargs:
            value = str(kwargs["kind"] or "").strip()
            if value:
                post["kind"] = value
            else:
                drop_meta("kind")
        # --- Auto-refresh content update time and activation time ---
        # --- 自动刷新内容更新时间与激活时间 ---
        post["updated_at"] = kwargs.get("updated_at") or now_iso()
        post["last_active"] = kwargs.get("last_active") or now_iso()

        try:
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(frontmatter.dumps(post))
        except OSError as e:
            logger.error(f"Failed to write bucket update / 写入桶更新失败: {file_path}: {e}")
            return False

        # --- Auto-move when pinning/unpinning changes storage type ---
        # --- 钉选/取消钉选时按类型移动目录 ---
        domain = post.get("domain", ["未分类"])
        if kwargs.get("pinned") and post.get("type") != "permanent":
            post["type"] = "permanent"
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(frontmatter.dumps(post))
            self._move_bucket(file_path, self.permanent_dir, domain)
        elif "pinned" in kwargs and not kwargs.get("pinned") and post.get("type") in {"dynamic", "feel"}:
            target_dir = self.feel_dir if post.get("type") == "feel" else self.dynamic_dir
            self._move_bucket(file_path, target_dir, domain)
        elif "type" in kwargs and post.get("type") in {"dynamic", "feel", "permanent", "archived"}:
            target_dir = {
                "dynamic": self.dynamic_dir,
                "feel": self.feel_dir,
                "permanent": self.permanent_dir,
                "archived": self.archive_dir,
            }.get(post.get("type"))
            if target_dir:
                self._move_bucket(file_path, target_dir, domain)

        logger.info(f"Updated bucket / 更新记忆桶: {bucket_id}")
        try:
            from cooccurrence_graph import record_bucket_safely
            record_bucket_safely(self.config, await self.get(bucket_id))
        except Exception:
            logger.debug("Cooccurrence graph hook skipped after update", exc_info=True)
        try:
            from embedding_engine import queue_embedding_safely
            queue_embedding_safely(self.config, await self.get(bucket_id))
        except Exception:
            logger.debug("Embedding hook skipped after update", exc_info=True)
        return True

    # ---------------------------------------------------------
    # Wikilink injection — DISABLED
    # 自动添加 Obsidian 双链 — 已禁用
    # Now handled by LLM prompts (Gemini adds [[]] for proper nouns)
    # 现在由 LLM prompt 处理（Gemini 对人名/地名/专有名词加 [[]]）
    # ---------------------------------------------------------
    # def _apply_wikilinks(self, content, tags, domain, name): ...
    # def _collect_wikilink_keywords(self, content, tags, domain, name): ...
    # def _normalize_keywords(self, keywords): ...
    # def _extract_auto_keywords(self, content): ...

    # ---------------------------------------------------------
    # Delete bucket
    # 删除桶
    # ---------------------------------------------------------
    async def delete(self, bucket_id: str) -> bool:
        """
        Soft-delete a bucket by moving it into trash/.
        软删除桶：移入 trash/，保留原类型，之后可恢复。
        """
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return False

        try:
            post = frontmatter.load(file_path)
            domain = post.get("domain") or ["未分类"]
            primary_domain = sanitize_name(domain[0]) if domain else "未分类"
            trash_subdir = os.path.join(self.trash_dir, primary_domain)
            os.makedirs(trash_subdir, exist_ok=True)
            dest = safe_path(trash_subdir, os.path.basename(file_path))

            original_type = post.get("type", "dynamic")
            if original_type != "trashed":
                post["original_type"] = original_type
            post["type"] = "trashed"
            post["trashed_at"] = now_iso()
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(frontmatter.dumps(post))
            shutil.move(file_path, str(dest))
        except Exception as e:
            logger.error(f"Failed to soft-delete bucket / 软删除桶失败: {bucket_id}: {e}")
            return False

        logger.info(f"Soft-deleted bucket / 移入回收站: {bucket_id}")
        try:
            from cooccurrence_graph import remove_bucket_safely
            remove_bucket_safely(self.config, bucket_id)
        except Exception:
            logger.debug("Cooccurrence graph hook skipped after delete", exc_info=True)
        return True

    async def restore(self, bucket_id: str) -> bool:
        """
        Restore a trashed bucket to its original storage type.
        从 trash/ 恢复桶到原类型目录。
        """
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return False
        if not os.path.normpath(file_path).startswith(os.path.normpath(self.trash_dir)):
            logger.warning(f"restore skipped, bucket not in trash / 不在回收站: {bucket_id}")
            return False

        try:
            post = frontmatter.load(file_path)
            original_type = post.get("original_type", "dynamic")
            domain = post.get("domain") or ["未分类"]
            primary_domain = "沉淀物" if original_type == "feel" else sanitize_name(domain[0]) if domain else "未分类"
            target_dir = {
                "permanent": self.permanent_dir,
                "feel": self.feel_dir,
                "archived": self.archive_dir,
                "dynamic": self.dynamic_dir,
            }.get(original_type, self.dynamic_dir)
            if original_type not in {"permanent", "feel", "archived"}:
                original_type = "dynamic"

            dest_subdir = os.path.join(target_dir, primary_domain)
            os.makedirs(dest_subdir, exist_ok=True)
            dest = safe_path(dest_subdir, os.path.basename(file_path))

            post["type"] = original_type
            for key in ("original_type", "trashed_at"):
                if key in post:
                    del post[key]
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(frontmatter.dumps(post))
            shutil.move(file_path, str(dest))
        except Exception as e:
            logger.error(f"Failed to restore bucket / 恢复桶失败: {bucket_id}: {e}")
            return False

        logger.info(f"Restored bucket / 从回收站恢复: {bucket_id}")
        try:
            from cooccurrence_graph import record_bucket_safely
            record_bucket_safely(self.config, await self.get(bucket_id))
        except Exception:
            logger.debug("Cooccurrence graph hook skipped after restore", exc_info=True)
        return True

    async def purge(self, bucket_id: str) -> bool:
        """
        Permanently remove a bucket file, leaving a tombstone for sync.
        永久物理删除桶文件，并留下墓碑供同步端识别删除。
        """
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return False
        # 立碑要读原文件的 name/type/created，必须在删除前构建
        tombstone = self._build_tombstone(bucket_id, file_path)
        try:
            os.remove(file_path)
        except OSError as e:
            logger.error(f"Failed to purge bucket file / 物理删除桶失败: {file_path}: {e}")
            return False
        try:
            self._write_tombstone(tombstone)
        except Exception as e:
            # 文件已删成功，立碑失败只警告，不改变 purge 结果
            logger.warning(f"Tombstone write failed after purge / 立碑失败: {bucket_id}: {e}")
        logger.info(f"Purged bucket / 永久删除桶: {bucket_id}")
        try:
            from cooccurrence_graph import remove_bucket_safely
            remove_bucket_safely(self.config, bucket_id)
        except Exception:
            logger.debug("Cooccurrence graph hook skipped after purge", exc_info=True)
        try:
            from embedding_engine import remove_embedding_safely
            remove_embedding_safely(self.config, bucket_id)
        except Exception:
            logger.debug("Embedding remove skipped after purge", exc_info=True)
        return True

    async def empty_trash(self) -> int:
        """
        Permanently remove every bucket in trash/, leaving tombstones.
        清空回收站（逐个立碑），返回删除数量。
        """
        if not os.path.exists(self.trash_dir):
            return 0
        count = 0
        for root, _, files in os.walk(self.trash_dir):
            for filename in files:
                if not filename.endswith(".md"):
                    continue
                path = os.path.join(root, filename)
                bucket = self._load_bucket(path)
                tombstone = self._build_tombstone(bucket["id"], path) if bucket else None
                try:
                    os.remove(path)
                    count += 1
                except OSError as e:
                    logger.error(f"Failed to purge trash file / 清空回收站失败: {filename}: {e}")
                    continue
                if tombstone:
                    try:
                        self._write_tombstone(tombstone)
                    except Exception as e:
                        logger.warning(f"Tombstone write failed / 立碑失败: {tombstone['id']}: {e}")
                if bucket:
                    try:
                        from embedding_engine import remove_embedding_safely
                        remove_embedding_safely(self.config, bucket["id"])
                    except Exception:
                        logger.debug("Embedding remove skipped in empty_trash", exc_info=True)
        return count

    async def list_trash(self) -> list[dict]:
        """
        List buckets currently in trash/.
        列出回收站里的桶。
        """
        buckets = []
        if not os.path.exists(self.trash_dir):
            return buckets
        for root, _, files in os.walk(self.trash_dir):
            for filename in files:
                if not filename.endswith(".md"):
                    continue
                bucket = self._load_bucket(os.path.join(root, filename))
                if bucket:
                    buckets.append(bucket)
        buckets.sort(key=lambda b: b.get("metadata", {}).get("trashed_at", ""), reverse=True)
        return buckets

    def _build_tombstone(self, bucket_id: str, file_path: str) -> dict:
        deleted_at = now_iso()
        tombstone = {
            "id": bucket_id,
            "title": bucket_id,
            "type": "archived",
            "domain": ["deleted"],
            "tags": ["deleted"],
            "content": "",
            "valence": 0.5,
            "arousal": 0.5,
            "importance": 1,
            "pinned": False,
            "settled": True,
            "activation_count": 0,
            "created": deleted_at,
            "last_active": deleted_at,
            "updated_at": deleted_at,
            "source": "deleted",
            "deleted_at": deleted_at,
        }
        try:
            post = frontmatter.load(file_path)
            tombstone.update(
                {
                    "title": post.get("name", bucket_id),
                    "type": post.get("type", "archived"),
                    "domain": post.get("domain", ["deleted"]) or ["deleted"],
                    "created": post.get("created", deleted_at),
                }
            )
        except Exception:
            pass
        return tombstone

    def _write_tombstone(self, tombstone: dict) -> None:
        os.makedirs(self.tombstone_dir, exist_ok=True)
        path = safe_path(self.tombstone_dir, f"{tombstone['id']}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(tombstone, f, ensure_ascii=False, indent=2)

    # ---------------------------------------------------------
    # Touch bucket (refresh activation time + increment count)
    # 触碰桶（刷新激活时间 + 累加激活次数）
    # Called on every recall hit; affects decay score.
    # 每次检索命中时调用，影响衰减得分。
    # ---------------------------------------------------------
    async def touch(self, bucket_id: str) -> None:
        """
        Update a bucket's last activation time and count.
        Also triggers time ripple: nearby memories get a slight activation boost.
        更新桶的最后激活时间和激活次数。
        同时触发时间涟漪：时间上相邻的记忆轻微唤醒。
        """
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return

        try:
            post = frontmatter.load(file_path)
            post["last_active"] = now_iso()
            post["activation_count"] = post.get("activation_count", 0) + 1

            with open(file_path, "w", encoding="utf-8") as f:
                f.write(frontmatter.dumps(post))

            # --- Time ripple: boost nearby memories within ±48h ---
            # --- 时间涟漪：±48小时内的记忆轻微唤醒 ---
            current_time = self._parse_iso_datetime(post.get("created", post.get("last_active", "")))
            if current_time is None:
                current_time = datetime.now(timezone.utc).replace(tzinfo=None)
            await self._time_ripple(bucket_id, current_time)
        except Exception as e:
            logger.warning(f"Failed to touch bucket / 触碰桶失败: {bucket_id}: {e}")

    async def _time_ripple(self, source_id: str, reference_time: datetime, hours: float = 48.0) -> None:
        """
        Slightly boost activation_count of buckets created/activated near the reference time.
        轻微提升时间相邻桶的激活次数（+0.3），不改 last_active 避免递归唤醒。
        Max 5 buckets rippled per touch to bound I/O.
        """
        try:
            all_buckets = await self.list_all(include_archive=False)
        except Exception:
            return

        rippled = 0
        max_ripple = 5
        for bucket in all_buckets:
            if rippled >= max_ripple:
                break
            if bucket["id"] == source_id:
                continue
            meta = bucket.get("metadata", {})
            # Skip pinned/permanent/feel
            if meta.get("pinned") or meta.get("protected") or meta.get("type") in ("permanent", "feel"):
                continue

            created_str = meta.get("created", meta.get("last_active", ""))
            created = self._parse_iso_datetime(created_str)
            if created is None:
                continue
            delta_hours = abs((reference_time - created).total_seconds()) / 3600

            if delta_hours <= hours:
                # Boost activation_count by 0.3 (fractional), don't change last_active
                file_path = self._find_bucket_file(bucket["id"])
                if not file_path:
                    continue
                try:
                    post = frontmatter.load(file_path)
                    current_count = post.get("activation_count", 1)
                    # Store as float for fractional increments; calculate_score handles it
                    post["activation_count"] = round(current_count + 0.3, 1)
                    with open(file_path, "w", encoding="utf-8") as f:
                        f.write(frontmatter.dumps(post))
                    rippled += 1
                except Exception:
                    continue

    # ---------------------------------------------------------
    # Multi-dimensional search (core feature)
    # 多维搜索（核心功能）
    #
    # Strategy: domain pre-filter → weighted multi-dim ranking
    # 策略：主题域预筛 → 多维加权精排
    #
    # Ranking formula:
    #   total = topic(×w_topic) + emotion(×w_emotion)
    #           + time(×w_time) + importance(×w_importance)
    #
    # Per-dimension scores (normalized to 0~1):
    #   topic     = rapidfuzz weighted match (name/tags/domain/body)
    #   emotion   = 1 - Euclidean distance (query v/a vs bucket v/a)
    #   time      = e^(-0.02 × days) (recent memories first)
    #   importance = importance / 10
    # ---------------------------------------------------------
    async def search(
        self,
        query: str,
        limit: int = None,
        domain_filter: list[str] = None,
        query_valence: float = None,
        query_arousal: float = None,
        include_archive: bool = True,
    ) -> list[dict]:
        """
        Multi-dimensional indexed search for memory buckets.
        多维索引搜索记忆桶。

        domain_filter: pre-filter by domain (None = search all)
        query_valence/arousal: emotion coordinates for resonance scoring
        """
        if not query or not query.strip():
            return []

        limit = limit or self.max_results
        all_buckets = await self.list_all(include_archive=include_archive)

        if not all_buckets:
            return []

        # --- Layer 1: domain pre-filter (fast scope reduction) ---
        # --- 第一层：主题域预筛（快速缩小范围）---
        if domain_filter:
            filter_set = {d.lower() for d in domain_filter}
            candidates = [
                b for b in all_buckets
                if {d.lower() for d in b["metadata"].get("domain", [])} & filter_set
            ]
            # Fall back to full search if pre-filter yields nothing
            # 预筛为空则回退全量搜索
            if not candidates:
                candidates = all_buckets
        else:
            candidates = all_buckets

        # --- Layer 2: weighted multi-dim ranking ---
        # --- 第二层：多维加权精排 ---
        scored = []
        for bucket in candidates:
            meta = bucket.get("metadata", {})

            try:
                # Dim 1: topic relevance (fuzzy text, 0~1)
                topic_score = self._calc_topic_score(query, bucket)

                # Dim 2: emotion resonance (coordinate distance, 0~1)
                emotion_score = self._calc_emotion_score(
                    query_valence, query_arousal, meta
                )

                # Dim 3: time proximity (exponential decay, 0~1)
                time_score = self._calc_time_score(meta)

                # Dim 4: importance (direct normalization)
                importance_score = max(1, min(10, int(meta.get("importance", 5)))) / 10.0

                # --- Weighted sum / 加权求和 ---
                total = (
                    topic_score * self.w_topic
                    + emotion_score * self.w_emotion
                    + time_score * self.w_time
                    + importance_score * self.w_importance
                )
                # Normalize to 0~100 for readability
                weight_sum = self.w_topic + self.w_emotion + self.w_time + self.w_importance
                normalized = (total / weight_sum) * 100 if weight_sum > 0 else 0

                if normalized >= self.fuzzy_threshold:
                    # Settled buckets get ranking penalty after thresholding.
                    if is_settled(meta):
                        normalized *= 0.3
                    bucket["score"] = round(normalized, 2)
                    scored.append(bucket)
            except Exception as e:
                logger.warning(
                    f"Scoring failed for bucket {bucket.get('id', '?')} / "
                    f"桶评分失败: {e}"
                )
                continue

        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[:limit]

    # ---------------------------------------------------------
    # Topic relevance sub-score:
    # name(×3) + domain(×2.5) + tags(×2) + body(×1)
    # 文本相关性子分：桶名(×3) + 主题域(×2.5) + 标签(×2) + 正文(×1)
    # ---------------------------------------------------------
    def _calc_topic_score(self, query: str, bucket: dict) -> float:
        """
        Calculate text dimension relevance score (0~1).
        计算文本维度的相关性得分。
        """
        meta = bucket.get("metadata", {})

        name_score = fuzz.partial_ratio(query, meta.get("name", "")) * 3
        domain_score = (
            max(
                (fuzz.partial_ratio(query, d) for d in meta.get("domain", [])),
                default=0,
            )
            * 2.5
        )
        tag_score = (
            max(
                (fuzz.partial_ratio(query, tag) for tag in meta.get("tags", [])),
                default=0,
            )
            * 2
        )
        searchable_content = strip_affect_anchor(strip_wikilinks(str(bucket.get("content", ""))))[:1000]
        content_score = fuzz.partial_ratio(query, searchable_content) * self.content_weight

        return (name_score + domain_score + tag_score + content_score) / (100 * (3 + 2.5 + 2 + self.content_weight))

    # ---------------------------------------------------------
    # Emotion resonance sub-score:
    # Based on Russell circumplex Euclidean distance
    # 情感共鸣子分：基于环形情感模型的欧氏距离
    # No emotion in query → neutral 0.5 (doesn't affect ranking)
    # ---------------------------------------------------------
    def _calc_emotion_score(
        self, q_valence: float, q_arousal: float, meta: dict
    ) -> float:
        """
        Calculate emotion resonance score (0~1, closer = higher).
        计算情感共鸣度（0~1，越近越高）。
        """
        if q_valence is None or q_arousal is None:
            return 0.5  # No emotion coordinates → neutral / 无情感坐标时给中性分

        try:
            b_valence = float(meta.get("valence", 0.5))
            b_arousal = float(meta.get("arousal", 0.3))
        except (ValueError, TypeError):
            return 0.5

        # Euclidean distance, max sqrt(2) ≈ 1.414
        dist = math.sqrt((q_valence - b_valence) ** 2 + (q_arousal - b_arousal) ** 2)
        return max(0.0, 1.0 - dist / 1.414)

    # ---------------------------------------------------------
    # Time proximity sub-score:
    # More recent activation → higher score
    # 时间亲近子分：距上次激活越近分越高
    # ---------------------------------------------------------
    def _calc_time_score(self, meta: dict) -> float:
        """
        Calculate time proximity score (0~1, more recent = higher).
        计算时间亲近度。
        """
        last_active_str = meta.get("last_active", meta.get("created", ""))
        last_active = self._parse_iso_datetime(last_active_str)
        if last_active is None:
            days = 30
        else:
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            days = max(0.0, (now - last_active).total_seconds() / 86400)
        return math.exp(-0.02 * days)

    def _parse_iso_datetime(self, value) -> Optional[datetime]:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed

    # ---------------------------------------------------------
    # List all buckets
    # 列出所有桶
    # ---------------------------------------------------------
    async def list_all(self, include_archive: bool = False) -> list[dict]:
        """
        Recursively walk directories (including domain subdirs), list all buckets.
        递归遍历目录（含域子目录），列出所有记忆桶。
        """
        buckets = []

        dirs = [self.permanent_dir, self.dynamic_dir, self.feel_dir]
        if include_archive:
            dirs.append(self.archive_dir)

        for dir_path in dirs:
            if not os.path.exists(dir_path):
                continue
            for root, _, files in os.walk(dir_path):
                for filename in files:
                    if not filename.endswith(".md"):
                        continue
                    file_path = os.path.join(root, filename)
                    bucket = self._load_bucket(file_path)
                    if bucket:
                        buckets.append(bucket)

        return buckets

    # ---------------------------------------------------------
    # Statistics (counts per category + total size)
    # 统计信息（各分类桶数量 + 总体积）
    # ---------------------------------------------------------
    async def get_stats(self) -> dict:
        """
        Return memory bucket statistics (including domain subdirs).
        返回记忆桶的统计数据。
        """
        stats = {
            "permanent_count": 0,
            "dynamic_count": 0,
            "archive_count": 0,
            "feel_count": 0,
            "total_size_kb": 0.0,
            "domains": {},
        }

        for subdir, key in [
            (self.permanent_dir, "permanent_count"),
            (self.dynamic_dir, "dynamic_count"),
            (self.archive_dir, "archive_count"),
            (self.feel_dir, "feel_count"),
        ]:
            if not os.path.exists(subdir):
                continue
            for root, _, files in os.walk(subdir):
                for f in files:
                    if f.endswith(".md"):
                        stats[key] += 1
                        fpath = os.path.join(root, f)
                        try:
                            stats["total_size_kb"] += os.path.getsize(fpath) / 1024
                        except OSError:
                            pass
                        # Per-domain counts / 每个域的桶数量
                        domain_name = os.path.basename(root)
                        if domain_name != os.path.basename(subdir):
                            stats["domains"][domain_name] = stats["domains"].get(domain_name, 0) + 1

        return stats

    # ---------------------------------------------------------
    # Archive bucket (move from permanent/dynamic into archive)
    # 归档桶（从 permanent/dynamic 移入 archive）
    # Called by decay engine to simulate "forgetting"
    # 由衰减引擎调用，模拟"遗忘"
    # ---------------------------------------------------------
    async def archive(self, bucket_id: str) -> bool:
        """
        Move a bucket into the archive directory (preserving domain subdirs).
        将指定桶移入归档目录（保留域子目录结构）。
        """
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return False

        try:
            # Read once, get domain info and update type / 一次性读取
            post = frontmatter.load(file_path)
            domain = post.get("domain", ["未分类"])
            primary_domain = sanitize_name(domain[0]) if domain else "未分类"
            archive_subdir = os.path.join(self.archive_dir, primary_domain)
            os.makedirs(archive_subdir, exist_ok=True)

            dest = safe_path(archive_subdir, os.path.basename(file_path))

            # Update type marker then move file / 更新类型标记后移动文件
            post["type"] = "archived"
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(frontmatter.dumps(post))

            # Use shutil.move for cross-filesystem safety
            # 使用 shutil.move 保证跨文件系统安全
            shutil.move(file_path, str(dest))
        except Exception as e:
            logger.error(
                f"Failed to archive bucket / 归档桶失败: {bucket_id}: {e}"
            )
            return False

        logger.info(f"Archived bucket / 归档记忆桶: {bucket_id} → archive/{primary_domain}/")
        try:
            from cooccurrence_graph import remove_bucket_safely
            remove_bucket_safely(self.config, bucket_id)
        except Exception:
            logger.debug("Cooccurrence graph hook skipped after archive", exc_info=True)
        return True

    # ---------------------------------------------------------
    # Internal: find bucket file across all three directories
    # 内部：在三个目录中查找桶文件
    # ---------------------------------------------------------
    def _find_bucket_file(self, bucket_id: str) -> Optional[str]:
        """
        Recursively search permanent/dynamic/archive for a bucket file
        matching the given ID.
        在 permanent/dynamic/archive 中递归查找指定 ID 的桶文件。
        """
        if not bucket_id:
            return None
        for dir_path in [self.permanent_dir, self.dynamic_dir, self.archive_dir, self.feel_dir, self.trash_dir]:
            if not os.path.exists(dir_path):
                continue
            for root, _, files in os.walk(dir_path):
                for fname in files:
                    if not fname.endswith(".md"):
                        continue
                    # Match by exact ID segment in filename
                    # 通过文件名中的 ID 片段精确匹配
                    name_part = fname[:-3]  # remove .md
                    if name_part == bucket_id or name_part.endswith(f"_{bucket_id}"):
                        return os.path.join(root, fname)
        return None

    # ---------------------------------------------------------
    # Internal: load bucket data from .md file
    # 内部：从 .md 文件加载桶数据
    # ---------------------------------------------------------
    def _load_bucket(self, file_path: str) -> Optional[dict]:
        """
        Parse a Markdown file and return structured bucket data.
        解析 Markdown 文件，返回桶的结构化数据。
        """
        try:
            post = frontmatter.load(file_path)
            metadata = dict(post.metadata)
            metadata["settled"] = is_settled(metadata)
            metadata["resolved"] = metadata["settled"]
            return {
                "id": post.get("id", Path(file_path).stem),
                "metadata": metadata,
                "content": post.content,
                "path": file_path,
            }
        except Exception as e:
            logger.warning(
                f"Failed to load bucket file / 加载桶文件失败: {file_path}: {e}"
            )
            return None
