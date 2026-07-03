# ============================================================
# Module: Embedding Engine (embedding_engine.py)
# 模块：向量化引擎
#
# Generates embeddings via any OpenAI-compatible endpoint,
# stores them in SQLite, and provides cosine similarity search.
# Serves ONLY the second-tier semantic fallback (see recall_engine.py);
# first-tier exact recall never touches this module.
# 通过任意 OpenAI 兼容端点生成 embedding，存 SQLite，提供余弦搜索。
# 只服务二梯队语义兜底（见 recall_engine.py）；一梯队精确召回不碰本模块。
#
# Key/base_url fallback: embedding: section -> tagging: section.
# key 回落链：embedding 段 → tagging 段（复用打标那把 key）。
#
# Depended on by: server.py, recall_engine.py, backfill_embeddings.py
# ============================================================

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3

from openai import AsyncOpenAI

logger = logging.getLogger("ombre_brain.embedding")

EMBEDDING_DEFAULTS = {
    "enabled": False,  # 出厂关闭；runtime config 手动开（人保主权）
    "api_key": "",
    "base_url": "",
    "model": "BAAI/bge-m3",
    "timeout": 30.0,
}


def embedding_settings(config: dict) -> dict:
    """Resolve embedding config with fallback to the tagging section.
    解析 embedding 配置，key/base_url 缺省回落 tagging 段。"""
    embed_cfg = config.get("embedding") if isinstance(config.get("embedding"), dict) else {}
    tagging_cfg = config.get("tagging") if isinstance(config.get("tagging"), dict) else {}
    out = dict(EMBEDDING_DEFAULTS)
    out["enabled"] = bool(embed_cfg.get("enabled", EMBEDDING_DEFAULTS["enabled"]))
    out["api_key"] = str(embed_cfg.get("api_key") or tagging_cfg.get("api_key") or "")
    out["base_url"] = str(embed_cfg.get("base_url") or tagging_cfg.get("base_url") or "")
    out["model"] = str(embed_cfg.get("model") or EMBEDDING_DEFAULTS["model"])
    try:
        out["timeout"] = float(embed_cfg.get("timeout", EMBEDDING_DEFAULTS["timeout"]))
    except (TypeError, ValueError):
        out["timeout"] = EMBEDDING_DEFAULTS["timeout"]
    return out


def content_hash(text: str) -> str:
    """SHA-256 of the embedding input text — the idempotency key for backfill.
    embedding 输入文本的 SHA-256，幂等增量的依据。"""
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


class EmbeddingEngine:
    """
    Embedding generation + SQLite vector storage + cosine search.
    向量生成 + SQLite 向量存储 + 余弦搜索。

    All write paths swallow exceptions (co-occurrence graph discipline):
    a broken embedding call must never break inscribe.
    写路径异常全包死（共现图纪律）：embedding 挂了不许连累写入。
    """

    def __init__(self, config: dict):
        settings = embedding_settings(config)
        self.api_key = settings["api_key"]
        self.base_url = settings["base_url"]
        self.model = settings["model"]
        self.enabled = settings["enabled"] and bool(self.api_key) and bool(self.base_url)

        self.db_path = os.path.join(config["buckets_dir"], "embeddings.db")

        if self.enabled:
            self.client = AsyncOpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=settings["timeout"],
            )
        else:
            self.client = None

        self._init_db()

    # ---------- storage ----------

    def _init_db(self):
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS embeddings (
                    bucket_id TEXT PRIMARY KEY,
                    embedding TEXT NOT NULL,
                    content_hash TEXT,
                    updated_at TEXT NOT NULL
                )
            """)
            # 旧库（无 content_hash 列）迁移；已有列时报错忽略
            try:
                conn.execute("ALTER TABLE embeddings ADD COLUMN content_hash TEXT")
            except sqlite3.OperationalError:
                pass
            conn.commit()
        finally:
            conn.close()

    def _store_embedding(self, bucket_id: str, embedding: list[float], text_hash: str | None):
        from utils import now_iso
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO embeddings (bucket_id, embedding, content_hash, updated_at)"
                " VALUES (?, ?, ?, ?)",
                (bucket_id, json.dumps(embedding), text_hash, now_iso()),
            )
            conn.commit()
        finally:
            conn.close()

    def get_stored_hash(self, bucket_id: str) -> str | None:
        """Stored content_hash, or None when the bucket has no embedding yet.
        已存的 content_hash；无 embedding 时返回 None。"""
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT content_hash FROM embeddings WHERE bucket_id = ?", (bucket_id,)
            ).fetchone()
        finally:
            conn.close()
        return row[0] if row else None

    def delete_embedding(self, bucket_id: str):
        """Remove embedding when bucket is deleted. 删桶时清理向量。"""
        try:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute("DELETE FROM embeddings WHERE bucket_id = ?", (bucket_id,))
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            logger.warning(f"Embedding delete failed for {bucket_id}: {e}")

    async def get_embedding(self, bucket_id: str) -> list[float] | None:
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT embedding FROM embeddings WHERE bucket_id = ?", (bucket_id,)
            ).fetchone()
        finally:
            conn.close()
        if row:
            try:
                return json.loads(row[0])
            except json.JSONDecodeError:
                return None
        return None

    # ---------- generation ----------

    async def generate_and_store(
        self, bucket_id: str, content: str, text_hash: str | None = None
    ) -> bool:
        """
        Generate embedding for content and store in SQLite.
        为内容生成 embedding 并存入 SQLite。Returns True on success.
        """
        if not self.enabled or not content or not content.strip():
            return False
        try:
            embedding = await self._generate_embedding(content)
            if not embedding:
                return False
            self._store_embedding(
                bucket_id, embedding, text_hash if text_hash is not None else content_hash(content)
            )
            return True
        except Exception as e:
            logger.warning(f"Embedding generation failed for {bucket_id}: {e}")
            return False

    async def _generate_embedding(self, text: str) -> list[float]:
        # Truncate to avoid token limits / 截断防超限
        truncated = text[:2000]
        try:
            response = await self.client.embeddings.create(
                model=self.model,
                input=truncated,
            )
            if response.data and len(response.data) > 0:
                return response.data[0].embedding
            return []
        except Exception as e:
            logger.warning(f"Embedding API call failed: {e}")
            return []

    # ---------- search ----------

    async def search_similar(
        self,
        query: str,
        top_k: int = 10,
        eligible_ids: set[str] | None = None,
    ) -> list[tuple[str, float]]:
        """
        Cosine search over stored embeddings. `eligible_ids` narrows candidates
        at the engine layer so recall-side exclude/domain/archive filters apply
        BEFORE ranking (口径与一梯队对齐，先筛资格再排序).
        Returns [(bucket_id, similarity)] sorted desc.
        """
        if not self.enabled:
            return []
        if eligible_ids is not None and not eligible_ids:
            return []

        try:
            query_embedding = await self._generate_embedding(query)
            if not query_embedding:
                return []
        except Exception as e:
            logger.warning(f"Query embedding failed: {e}")
            return []

        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute("SELECT bucket_id, embedding FROM embeddings").fetchall()
        finally:
            conn.close()
        if not rows:
            return []

        results = []
        for bucket_id, emb_json in rows:
            if eligible_ids is not None and bucket_id not in eligible_ids:
                continue
            try:
                stored_embedding = json.loads(emb_json)
                sim = self._cosine_similarity(query_embedding, stored_embedding)
                results.append((bucket_id, sim))
            except Exception:
                continue

        results.sort(key=lambda x: x[1], reverse=True)
        return results[:top_k]

    @staticmethod
    def _cosine_similarity(a: list[float], b: list[float]) -> float:
        if len(a) != len(b) or not a:
            return 0.0
        dot = sum(x * y for x, y in zip(a, b))
        norm_a = math.sqrt(sum(x * x for x in a))
        norm_b = math.sqrt(sum(x * x for x in b))
        if norm_a == 0 or norm_b == 0:
            return 0.0
        return dot / (norm_a * norm_b)


# ---------- factory (get_graph 同款热加载模式) ----------

_engine_cache: tuple[tuple, EmbeddingEngine] | None = None


def get_engine(config: dict) -> EmbeddingEngine:
    """Return a cached engine, rebuilt when the effective settings change —
    dashboard 里改 runtime config 即生效，不用重启容器。"""
    global _engine_cache
    settings = embedding_settings(config)
    key = (
        settings["enabled"],
        settings["api_key"],
        settings["base_url"],
        settings["model"],
        str(config.get("buckets_dir") or ""),
    )
    if _engine_cache is not None and _engine_cache[0] == key:
        return _engine_cache[1]
    engine = EmbeddingEngine(config)
    _engine_cache = (key, engine)
    return engine


# ---------- write-path hooks (cooccurrence_graph 同款纪律) ----------


def queue_embedding_safely(config: dict, bucket: dict | None) -> None:
    """Fire-and-forget embedding upsert after create/update.
    Never blocks, never raises into the write path; skips when disabled,
    empty, or unchanged (content_hash match — 幂等，白改不白跑 API).
    """
    try:
        if not bucket:
            return
        engine = get_engine(config)
        if not engine.enabled:
            return
        from utils import bucket_text_for_embedding

        text = bucket_text_for_embedding(bucket)
        if not text:
            return
        text_hash = content_hash(text)
        bucket_id = str(bucket.get("id") or "")
        if not bucket_id or engine.get_stored_hash(bucket_id) == text_hash:
            return
        import asyncio

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # 无事件循环（同步脚本）时跳过——存量走 backfill 通道
        loop.create_task(engine.generate_and_store(bucket_id, text, text_hash))
    except Exception:
        logger.debug("Embedding hook skipped", exc_info=True)


def remove_embedding_safely(config: dict, bucket_id: str) -> None:
    """Drop the stored vector on physical delete. enabled 与否都执行——
    关着开关时也不给库里留孤儿。"""
    try:
        get_engine(config).delete_embedding(bucket_id)
    except Exception:
        logger.debug("Embedding remove skipped", exc_info=True)
