from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
import threading
from itertools import combinations
from typing import Any, Iterable

import jieba

from utils import now_iso, strip_affect_anchor, strip_wikilinks

logger = logging.getLogger("ombre_brain.cooccurrence_graph")

_MIN_LEN = 2
_CONTENT_TOPK = 14
_MAX_NODES_PER_BUCKET = 20
_RARE_NAME_MAX_GF = 500
_SPLIT_RE = re.compile(r"[、，,；;/／|｜&＆+＋\s]+")
_ASCII_WORD_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{1,}$")

_STOPWORDS = {
    "the", "and", "for", "are", "but", "not", "you", "all", "can", "had",
    "her", "was", "one", "our", "out", "has", "have", "with", "this",
    "that", "from", "they", "been", "said", "will", "each", "your", "yours",
    "there", "their", "what", "when", "where", "why", "how", "yes", "no",
    "的", "了", "在", "是", "我", "有", "和", "就", "不", "人", "都",
    "一个", "上", "也", "很", "到", "说", "要", "去", "你", "会", "着",
    "没有", "看", "好", "自己", "这", "他", "她", "它", "我们", "你们",
    "他们", "她们", "它们", "然后", "今天", "昨天", "明天", "现在", "时候",
    "一下", "一直", "已经", "可能", "应该", "知道", "觉得", "东西", "事情",
    "其实", "这种", "一种", "不是", "就是", "一样", "还有", "比如", "这么",
    "那么", "之类", "等等", "什么", "怎么", "为什么", "怎样", "哪", "哪个",
    "哪些", "多少", "干嘛", "怎么样", "可以", "因为", "所以", "但是", "如果",
    "虽然", "或者", "而且", "哈哈", "呵呵", "嗯嗯",
}

_gen_tokenizer = None


def _norm(term: Any) -> str:
    return str(term or "").strip().lower()


def _split(raw: Any) -> list[str]:
    return [part for part in _SPLIT_RE.split(str(raw or "")) if part]


def _is_noise(term: Any) -> bool:
    term = _norm(term)
    if len(term) < _MIN_LEN or term in _STOPWORDS or term.isdigit():
        return True
    return not any(ch.isalnum() or "\u4e00" <= ch <= "\u9fff" for ch in term)


def _fresh_tokenizer():
    global _gen_tokenizer
    if _gen_tokenizer is None:
        tokenizer = jieba.Tokenizer()
        tokenizer.initialize()
        _gen_tokenizer = tokenizer
    return _gen_tokenizer


def general_word_freq(word: str) -> int:
    return int(_fresh_tokenizer().FREQ.get(_norm(word), 0) or 0)


def _is_specific_word(word: str, known: set[str] | None = None) -> bool:
    word = _norm(word)
    if _is_noise(word):
        return False
    if known and word in known:
        return True
    if word.isascii():
        return bool(_ASCII_WORD_RE.match(word))
    return general_word_freq(word) < 3000


def seed_vocab(words: Iterable[Any]) -> None:
    for word in words:
        word = _norm(word)
        if _is_noise(word):
            continue
        try:
            jieba.add_word(word)
        except Exception:
            continue


def extract_query_terms(query: str, vocabulary: Iterable[str] | None = None) -> list[str]:
    query = str(query or "").strip()
    if not query:
        return []
    known = {_norm(word) for word in (vocabulary or []) if not _is_noise(word)}
    if vocabulary:
        seed_vocab(known)
    terms: list[str] = []
    seen: set[str] = set()

    def add(word: Any) -> None:
        word = _norm(word)
        if word not in seen and _is_specific_word(word, known):
            seen.add(word)
            terms.append(word)

    try:
        import jieba.posseg as pseg
        for word, flag in pseg.cut(query):
            word = _norm(word)
            if flag[0] == "n" or flag in {"vn", "an", "eng", "j"} or _ASCII_WORD_RE.match(word):
                add(word)
    except Exception:
        pass
    for word in jieba.lcut(query):
        add(word)
    return terms


def extract_bucket_nodes(bucket: dict[str, Any]) -> list[str]:
    meta = bucket.get("metadata", {}) or {}
    nodes: list[str] = []
    seen: set[str] = set()

    def add(term: Any) -> None:
        term = _norm(term)
        if _is_noise(term) or term in seen:
            return
        seen.add(term)
        nodes.append(term)

    for piece in _split(meta.get("name") or bucket.get("id") or ""):
        add(piece)
    for tag in meta.get("tags", []) or []:
        for piece in _split(tag):
            add(piece)

    seed_vocab(nodes)
    content = strip_affect_anchor(strip_wikilinks(str(bucket.get("content", ""))))
    if content:
        try:
            import jieba.analyse
            for term in jieba.analyse.extract_tags(content, topK=_CONTENT_TOPK * 2):
                add(term)
        except Exception:
            pass
        try:
            import jieba.posseg as pseg
            for word, flag in pseg.cut(content):
                if flag[0] == "n" or flag in {"vn", "an", "eng", "j"} or _ASCII_WORD_RE.match(_norm(word)):
                    add(word)
                if len(nodes) >= _MAX_NODES_PER_BUCKET:
                    break
        except Exception:
            pass
        for word in jieba.lcut(content):
            if _is_specific_word(word):
                add(word)
            if len(nodes) >= _MAX_NODES_PER_BUCKET:
                break

    return nodes[:_MAX_NODES_PER_BUCKET]


def _should_index(bucket: dict[str, Any]) -> bool:
    meta = bucket.get("metadata", {}) or {}
    return str(meta.get("type") or "").lower() not in {"feel", "archive", "archived"}


def _edge_pair(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


class CooccurrenceGraph:
    def __init__(self, config: dict[str, Any]):
        self.config = config
        cfg = config.get("cooccurrence", {}) if isinstance(config.get("cooccurrence"), dict) else {}
        self.db_path = cfg.get("db_path") or os.path.join(config["buckets_dir"], "graph.db")
        self._lock = threading.Lock()
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._init_db()

    def _init_db(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS nodes (
                name TEXT PRIMARY KEY,
                df INTEGER NOT NULL DEFAULT 0,
                last_seen TEXT
            )
            """
        )
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS edges (
                a TEXT NOT NULL,
                b TEXT NOT NULL,
                weight INTEGER NOT NULL DEFAULT 0,
                last_seen TEXT,
                PRIMARY KEY (a, b)
            )
            """
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_edges_a ON edges(a)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_edges_b ON edges(b)")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bucket_nodes (
                bucket_id TEXT NOT NULL,
                node TEXT NOT NULL,
                PRIMARY KEY (bucket_id, node)
            )
            """
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_bucket_nodes_node ON bucket_nodes(node)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_bucket_nodes_bucket ON bucket_nodes(bucket_id)")
        self._conn.commit()

    def record_bucket(self, bucket: dict[str, Any]) -> list[str]:
        bucket_id = str(bucket.get("id") or bucket.get("metadata", {}).get("id") or "").strip()
        if not bucket_id:
            return []
        nodes = extract_bucket_nodes(bucket) if _should_index(bucket) else []
        with self._lock:
            self._replace_bucket_nodes(bucket_id, nodes, now_iso())
            self._conn.commit()
        return nodes

    def remove_bucket(self, bucket_id: str) -> None:
        bucket_id = str(bucket_id or "").strip()
        if not bucket_id:
            return
        with self._lock:
            self._replace_bucket_nodes(bucket_id, [], now_iso())
            self._conn.commit()

    def rebuild(self, buckets: Iterable[dict[str, Any]]) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM bucket_nodes")
            self._conn.execute("DELETE FROM edges")
            self._conn.execute("DELETE FROM nodes")
            for bucket in buckets:
                bucket_id = str(bucket.get("id") or "").strip()
                if bucket_id and _should_index(bucket):
                    self._add_nodes(bucket_id, extract_bucket_nodes(bucket), now_iso())
            self._conn.commit()

    def _replace_bucket_nodes(self, bucket_id: str, new_nodes: list[str], when: str) -> None:
        old_nodes = [
            row[0]
            for row in self._conn.execute(
                "SELECT node FROM bucket_nodes WHERE bucket_id = ?",
                (bucket_id,),
            ).fetchall()
        ]
        self._remove_nodes(bucket_id, old_nodes)
        self._add_nodes(bucket_id, new_nodes, when)

    def _remove_nodes(self, bucket_id: str, nodes: list[str]) -> None:
        uniq = sorted({node for node in nodes if node})
        for node in uniq:
            self._conn.execute("UPDATE nodes SET df = df - 1 WHERE name = ? AND df > 0", (node,))
        for left, right in combinations(uniq, 2):
            a, b = _edge_pair(left, right)
            self._conn.execute(
                "UPDATE edges SET weight = weight - 1 WHERE a = ? AND b = ? AND weight > 0",
                (a, b),
            )
        self._conn.execute("DELETE FROM bucket_nodes WHERE bucket_id = ?", (bucket_id,))
        self._conn.execute("DELETE FROM edges WHERE weight <= 0")
        self._conn.execute("DELETE FROM nodes WHERE df <= 0")

    def _add_nodes(self, bucket_id: str, nodes: list[str], when: str) -> None:
        uniq = sorted({node for node in nodes if node})
        for node in uniq:
            self._conn.execute(
                "INSERT INTO nodes(name, df, last_seen) VALUES(?, 1, ?) "
                "ON CONFLICT(name) DO UPDATE SET df = df + 1, last_seen = excluded.last_seen",
                (node, when),
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO bucket_nodes(bucket_id, node) VALUES(?, ?)",
                (bucket_id, node),
            )
        for left, right in combinations(uniq, 2):
            a, b = _edge_pair(left, right)
            self._conn.execute(
                "INSERT INTO edges(a, b, weight, last_seen) VALUES(?, ?, 1, ?) "
                "ON CONFLICT(a, b) DO UPDATE SET weight = weight + 1, last_seen = excluded.last_seen",
                (a, b, when),
            )

    def all_nodes(self, limit: int = 5000) -> list[str]:
        rows = self._conn.execute(
            "SELECT name FROM nodes ORDER BY df DESC, name LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        return [row[0] for row in rows]

    def node_dfs(self, names: Iterable[str]) -> dict[str, int]:
        names = [_norm(name) for name in names if not _is_noise(name)]
        if not names:
            return {}
        qmarks = ",".join("?" * len(names))
        rows = self._conn.execute(
            f"SELECT name, df FROM nodes WHERE name IN ({qmarks})",
            tuple(names),
        ).fetchall()
        return {name: int(df) for name, df in rows}

    def neighbors(self, node: str, limit: int = 15) -> list[tuple[str, int]]:
        node = _norm(node)
        if _is_noise(node):
            return []
        rows = self._conn.execute(
            "SELECT other, weight FROM ("
            "  SELECT b AS other, weight FROM edges WHERE a = ? "
            "  UNION ALL "
            "  SELECT a AS other, weight FROM edges WHERE b = ?"
            ") ORDER BY weight DESC, other LIMIT ?",
            (node, node, max(1, int(limit))),
        ).fetchall()
        return [(str(other), int(weight)) for other, weight in rows]

    def strong_partners(
        self,
        node: str,
        *,
        top_k: int = 5,
        min_pmi: float = 0.5,
        max_df_ratio: float = 0.5,
        scan: int = 30,
    ) -> list[tuple[str, float]]:
        node = _norm(node)
        total = max(1, self.stats().get("bucketed", 1))
        df_a = self.node_dfs([node]).get(node, 0)
        if df_a <= 0:
            return []
        dfs_b = self.node_dfs([name for name, _weight in self.neighbors(node, scan)])
        df_cap = max_df_ratio * total
        out: list[tuple[str, float]] = []
        for partner, weight in self.neighbors(node, scan):
            df_b = dfs_b.get(partner, 0)
            if df_b <= 0 or weight <= 0 or df_b > df_cap:
                continue
            pmi = math.log((weight * total) / (df_a * df_b))
            if pmi >= min_pmi:
                out.append((partner, round(pmi, 4)))
        out.sort(key=lambda item: item[1], reverse=True)
        return out[: max(0, int(top_k))]

    def buckets_for_nodes(
        self,
        node_weights: dict[str, float],
        *,
        eligible_ids: set[str] | None = None,
    ) -> dict[str, float]:
        return self._bucket_hits(node_weights, eligible_ids=eligible_ids)[0]

    def _bucket_hits(
        self,
        node_weights: dict[str, float],
        *,
        eligible_ids: set[str] | None = None,
    ) -> tuple[dict[str, float], dict[str, list[str]]]:
        weights = {_norm(node): float(weight) for node, weight in node_weights.items() if not _is_noise(node)}
        if not weights:
            return {}, {}
        qmarks = ",".join("?" * len(weights))
        rows = self._conn.execute(
            f"SELECT bucket_id, node FROM bucket_nodes WHERE node IN ({qmarks})",
            tuple(weights.keys()),
        ).fetchall()
        scores: dict[str, float] = {}
        hits: dict[str, list[str]] = {}
        for bucket_id, node in rows:
            if eligible_ids is not None and bucket_id not in eligible_ids:
                continue
            scores[bucket_id] = scores.get(bucket_id, 0.0) + weights.get(node, 0.0)
            hits.setdefault(bucket_id, []).append(node)
        return scores, hits

    def query_nodes(self, query: str) -> tuple[list[str], list[str], set[str]]:
        known = self.all_nodes()
        terms = extract_query_terms(query, known)
        dfs = self.node_dfs(terms)
        matched: list[str] = []
        seen: set[str] = set()
        discounted: set[str] = set()

        def mark(node: str, discount: bool = False) -> None:
            node = _norm(node)
            if node and node not in seen:
                seen.add(node)
                matched.append(node)
                if discount:
                    discounted.add(node)

        for term in terms:
            if term in dfs:
                mark(term)

        lowered = str(query or "").lower()
        term_set = set(terms)
        specific_terms = [
            term for term in terms
            if len(term) >= _MIN_LEN and _is_specific_word(term) and general_word_freq(term) < _RARE_NAME_MAX_GF
        ]
        # 中频子词（_RARE_NAME_MAX_GF <= freq < 3000）：也允许打开长节点，
        # 但命中的节点权重打对折（见 recall_scores）——"利息"(freq≈1400) 能打开
        # "利息面议"，又不至于让中频词全价乱开门。
        midfreq_terms = [
            term for term in terms
            if len(term) >= _MIN_LEN and _is_specific_word(term)
            and general_word_freq(term) >= _RARE_NAME_MAX_GF
        ]
        for node in known:
            if node in seen or len(node) < _MIN_LEN:
                continue
            if general_word_freq(node) >= _RARE_NAME_MAX_GF:
                continue
            if node.isascii():
                if node in term_set:
                    mark(node)
            elif node in lowered:
                mark(node)
            elif any(term in node for term in specific_terms):
                mark(node)
            elif any(term in node for term in midfreq_terms):
                mark(node, discount=True)

        return terms, matched, discounted

    def recall_scores(
        self,
        query: str,
        *,
        eligible_ids: set[str] | None = None,
        partner_top_k: int = 5,
        min_partner_pmi: float = 0.5,
    ) -> tuple[dict[str, float], dict[str, Any]]:
        terms, matched, discounted = self.query_nodes(query)
        if not terms or not matched:
            return {}, {"terms": terms, "matched_nodes": matched, "associated_nodes": []}

        total = max(1, self.stats().get("bucketed", 1))
        dfs = self.node_dfs(matched)
        direct_weights: dict[str, float] = {}
        partner_weights: dict[str, float] = {}
        associated: list[str] = []
        for node in matched:
            df = max(1, dfs.get(node, 1))
            weight = 1.0 + math.log((total + 1) / df)
            if node in discounted:
                weight *= 0.5  # 中频子词开的门，半价（拍板决策项 #2）
            direct_weights[node] = max(direct_weights.get(node, 0.0), weight)
            for partner, pmi in self.strong_partners(
                node,
                top_k=partner_top_k,
                min_pmi=min_partner_pmi,
            ):
                if partner not in direct_weights and partner not in partner_weights:
                    associated.append(partner)
                    partner_weights[partner] = 0.35 + min(0.45, pmi / 4.0)

        node_weights = {**partner_weights, **direct_weights}
        scores, hits = self._bucket_hits(node_weights, eligible_ids=eligible_ids)
        evidence: dict[str, dict[str, Any]] = {}
        for bucket_id, nodes in hits.items():
            direct_nodes = [node for node in nodes if node in direct_weights]
            evidence[bucket_id] = {
                "direct_nodes": direct_nodes,
                "max_direct_weight": round(max((direct_weights[n] for n in direct_nodes), default=0.0), 4),
                "associated_nodes": [node for node in nodes if node not in direct_weights],
            }
        if scores:
            max_score = max(scores.values()) or 1.0
            scores = {bucket_id: min(1.0, score / max_score) for bucket_id, score in scores.items()}
        return scores, {
            "terms": terms,
            "matched_nodes": matched,
            "associated_nodes": associated,
            "bucket_evidence": evidence,
        }

    def stats(self) -> dict[str, int]:
        nodes = self._conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        edges = self._conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
        postings = self._conn.execute("SELECT COUNT(*) FROM bucket_nodes").fetchone()[0]
        bucketed = self._conn.execute("SELECT COUNT(DISTINCT bucket_id) FROM bucket_nodes").fetchone()[0]
        return {
            "nodes": int(nodes),
            "edges": int(edges),
            "postings": int(postings),
            "bucketed": int(bucketed),
        }


_graphs: dict[str, CooccurrenceGraph] = {}
_graphs_lock = threading.Lock()


def _graph_key(config: dict[str, Any]) -> str:
    cfg = config.get("cooccurrence", {}) if isinstance(config.get("cooccurrence"), dict) else {}
    return os.path.abspath(cfg.get("db_path") or os.path.join(config["buckets_dir"], "graph.db"))


def get_graph(config: dict[str, Any]) -> CooccurrenceGraph:
    key = _graph_key(config)
    with _graphs_lock:
        graph = _graphs.get(key)
        if graph is None:
            graph = CooccurrenceGraph(config)
            _graphs[key] = graph
        return graph


def record_bucket_safely(config: dict[str, Any], bucket: dict[str, Any] | None) -> None:
    if not bucket:
        return
    try:
        graph = get_graph(config)
        nodes = graph.record_bucket(bucket)
        _queue_auto_edges(config, graph, bucket, nodes)
    except Exception as exc:
        logger.warning("Cooccurrence graph write skipped for %s: %s", bucket.get("id"), exc)


def remove_bucket_safely(config: dict[str, Any], bucket_id: str) -> None:
    try:
        get_graph(config).remove_bucket(bucket_id)
    except Exception as exc:
        logger.warning("Cooccurrence graph remove skipped for %s: %s", bucket_id, exc)


def _queue_auto_edges(
    config: dict[str, Any],
    graph: CooccurrenceGraph,
    bucket: dict[str, Any],
    nodes: list[str],
) -> None:
    cfg = config.get("cooccurrence", {}) if isinstance(config.get("cooccurrence"), dict) else {}
    if not cfg.get("auto_edges_enabled", True):
        return
    source_id = str(bucket.get("id") or "").strip()
    if not source_id or len(nodes) < 2:
        return
    scores = graph.buckets_for_nodes({node: 1.0 for node in nodes})
    scores.pop(source_id, None)
    if not scores:
        return
    try:
        from memory_edges import MemoryEdgeStore
        store = MemoryEdgeStore(config)
        for target_id, score in sorted(scores.items(), key=lambda item: item[1], reverse=True)[:3]:
            if score < 2:
                continue
            store.add_edge(
                source_id,
                target_id,
                "relates_to",
                confidence=0.35,
                reason="cooccurrence graph pending review",
                origin="auto",
            )
    except Exception as exc:
        logger.debug("Auto edge queue skipped for %s: %s", source_id, exc)
