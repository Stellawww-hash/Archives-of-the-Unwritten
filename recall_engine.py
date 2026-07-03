from __future__ import annotations

import re
from typing import Any, Callable

from cooccurrence_graph import CooccurrenceGraph


RECALL_DEFAULTS = {
    "graph_weight": 0.50,
    "keyword_weight": 0.30,
    "importance_weight": 0.15,
    "freshness_weight": 0.05,
    "min_score": 0.5,
    "limit": 5,
    "keyword_min_score": 0.05,
    "min_partner_pmi": 0.5,
    # Evidence gate: absolute confidence, independent of per-query normalized scores
    # 证据门槛：绝对置信度，不受"按本次最高分归一化"影响
    "strong_node_weight": 3.0,
    "corroborate_keyword_score": 0.45,
    "min_evidence": "medium",
}

EVIDENCE_RANK = {"weak": 0, "medium": 1, "strong": 2}

_ARCHIVE_TYPES = {"archive", "archived"}
_TAG_SPLIT_RE = re.compile(r"[、，,；;/／|｜\s]+")
_ASCII_BOUNDARY_RE = r"a-z0-9_.-"


def recall_settings(config: dict[str, Any]) -> dict[str, float | int | str]:
    cfg = config.get("recall", {}) if isinstance(config.get("recall"), dict) else {}
    out: dict[str, float | int | str] = {}
    for key, default in RECALL_DEFAULTS.items():
        raw = cfg.get(key, default)
        if isinstance(default, str):
            out[key] = raw if isinstance(raw, str) and raw in EVIDENCE_RANK else default
            continue
        try:
            out[key] = int(raw) if isinstance(default, int) else float(raw)
        except (TypeError, ValueError):
            out[key] = default
    return out


def evidence_level(
    direct_count: int,
    max_direct_weight: float,
    keyword_score: float,
    settings: dict[str, Any],
) -> str:
    """Absolute match confidence, judged on raw evidence rather than normalized scores.
    绝对命中置信度：看原始证据，不看归一化分数。"""
    if direct_count >= 2:
        return "strong"
    if direct_count == 1:
        if max_direct_weight >= float(settings["strong_node_weight"]):
            return "medium"
        if keyword_score >= float(settings["corroborate_keyword_score"]):
            return "medium"
    return "weak"


def passes_evidence(item: dict[str, Any], min_evidence: str) -> bool:
    floor = EVIDENCE_RANK.get(str(min_evidence), EVIDENCE_RANK["medium"])
    return EVIDENCE_RANK.get(str(item.get("evidence")), 0) >= floor


def _clamp01(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, number))


def _eligible_bucket(bucket: dict[str, Any], include_archive: bool) -> bool:
    meta = bucket.get("metadata", {}) or {}
    bucket_type = str(meta.get("type") or "").lower()
    if bucket_type == "feel":
        return False
    if bucket_type in _ARCHIVE_TYPES and not include_archive:
        return False
    return True


def _is_archive_bucket(bucket: dict[str, Any]) -> bool:
    meta = bucket.get("metadata", {}) or {}
    return str(meta.get("type") or "").lower() in _ARCHIVE_TYPES


def _archive_tag_terms(bucket: dict[str, Any]) -> list[str]:
    meta = bucket.get("metadata", {}) or {}
    terms: list[str] = []
    seen: set[str] = set()
    for tag in meta.get("tags", []) or []:
        for piece in _TAG_SPLIT_RE.split(str(tag or "")):
            term = piece.strip().lower()
            if len(term) < 2 or term in seen:
                continue
            seen.add(term)
            terms.append(term)
    return terms


def _query_has_exact_tag(query: str, tag: str) -> bool:
    query = str(query or "").lower()
    tag = str(tag or "").strip().lower()
    if len(tag) < 2:
        return False
    if tag.isascii() and any(ch.isalnum() for ch in tag):
        pattern = rf"(?<![{_ASCII_BOUNDARY_RE}]){re.escape(tag)}(?![{_ASCII_BOUNDARY_RE}])"
        return re.search(pattern, query) is not None
    return tag in query


def _archive_tag_matches(query: str, bucket: dict[str, Any]) -> list[str]:
    return [tag for tag in _archive_tag_terms(bucket) if _query_has_exact_tag(query, tag)]


def select_recall_candidates(
    *,
    query: str,
    buckets: list[dict[str, Any]],
    bucket_mgr,
    graph: CooccurrenceGraph,
    config: dict[str, Any],
    limit: int = 20,
    exclude_ids: set[str] | None = None,
    include_archive: bool = False,
    domain_filter: list[str] | None = None,
    eligible: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    query = str(query or "").strip()
    if not query:
        return [], {"terms": [], "matched_nodes": [], "associated_nodes": [], "reason": "empty_query"}

    exclude_ids = exclude_ids or set()
    if graph.stats().get("bucketed", 0) == 0 and buckets:
        graph.rebuild(buckets)

    domain_set = {d.strip().lower() for d in domain_filter or [] if d and d.strip()}
    filtered: list[dict[str, Any]] = []
    archived_tag_hits: list[tuple[dict[str, Any], list[str]]] = []
    for bucket in buckets:
        if bucket.get("id") in exclude_ids:
            continue
        if eligible and not eligible(bucket):
            continue
        meta = bucket.get("metadata", {}) or {}
        bucket_type = str(meta.get("type") or "").lower()
        if bucket_type == "feel":
            continue
        if domain_set:
            domains = {str(d).lower() for d in meta.get("domain", []) or []}
            if not (domains & domain_set):
                continue
        if _is_archive_bucket(bucket):
            hits = _archive_tag_matches(query, bucket)
            if hits:
                archived_tag_hits.append((bucket, hits))
            continue
        if not _eligible_bucket(bucket, include_archive):
            continue
        filtered.append(bucket)

    if not filtered and not archived_tag_hits:
        return [], {"terms": [], "matched_nodes": [], "associated_nodes": [], "reason": "no_eligible_buckets"}

    settings = recall_settings(config)
    bucket_map = {bucket["id"]: bucket for bucket in filtered if bucket.get("id")}
    graph_scores: dict[str, float] = {}
    debug: dict[str, Any] = {"terms": [], "matched_nodes": [], "associated_nodes": []}
    if bucket_map:
        graph_scores, debug = graph.recall_scores(
            query,
            eligible_ids=set(bucket_map),
            min_partner_pmi=float(settings["min_partner_pmi"]),
        )
    if not debug.get("matched_nodes") and not archived_tag_hits:
        debug["reason"] = "no_exact_node"
        return [], debug

    keyword_scores: dict[str, float] = {}
    if debug.get("matched_nodes"):
        for bucket in filtered:
            bucket_id = bucket.get("id")
            if not bucket_id:
                continue
            score = _clamp01(bucket_mgr._calc_topic_score(query, bucket))
            if score >= float(settings["keyword_min_score"]):
                keyword_scores[bucket_id] = score

    keyword_top = dict(
        sorted(keyword_scores.items(), key=lambda item: item[1], reverse=True)[: max(1, int(limit))]
    )
    candidate_ids = set(graph_scores) | set(keyword_top)
    bucket_evidence = debug.get("bucket_evidence") if isinstance(debug.get("bucket_evidence"), dict) else {}
    scored: list[dict[str, Any]] = []
    for bucket_id in candidate_ids:
        bucket = bucket_map.get(bucket_id)
        if not bucket:
            continue
        meta = bucket.get("metadata", {}) or {}
        graph_score = _clamp01(graph_scores.get(bucket_id, 0.0))
        keyword_score = _clamp01(keyword_scores.get(bucket_id, 0.0))
        importance_score = _clamp01(float(meta.get("importance", 5)) / 10.0)
        freshness_score = _clamp01(bucket_mgr._calc_time_score(meta))
        score = (
            graph_score * float(settings["graph_weight"])
            + keyword_score * float(settings["keyword_weight"])
            + importance_score * float(settings["importance_weight"])
            + freshness_score * float(settings["freshness_weight"])
        )
        ev = bucket_evidence.get(bucket_id) or {}
        direct_nodes = list(ev.get("direct_nodes") or [])
        scored.append(
            {
                "bucket": bucket,
                "score": round(score, 4),
                "graph_score": round(graph_score, 4),
                "keyword_score": round(keyword_score, 4),
                "importance_score": round(importance_score, 4),
                "freshness_score": round(freshness_score, 4),
                "evidence": evidence_level(
                    len(direct_nodes),
                    float(ev.get("max_direct_weight") or 0.0),
                    keyword_score,
                    settings,
                ),
                "direct_nodes": direct_nodes,
            }
        )

    for bucket, hits in archived_tag_hits:
        meta = bucket.get("metadata", {}) or {}
        scored.append(
            {
                "bucket": bucket,
                "score": 1.0,
                "graph_score": 0.0,
                "keyword_score": 1.0,
                "importance_score": round(_clamp01(float(meta.get("importance", 5)) / 10.0), 4),
                "freshness_score": round(_clamp01(bucket_mgr._calc_time_score(meta)), 4),
                "evidence": "strong",
                "direct_nodes": [],
                "match_reason": "archive_tag",
                "matched_tags": hits,
            }
        )

    scored.sort(key=lambda item: item["score"], reverse=True)
    debug["reason"] = "ok" if scored else "no_candidates"
    if archived_tag_hits:
        debug["archived_tag_matches"] = [
            {"id": bucket.get("id"), "tags": hits}
            for bucket, hits in archived_tag_hits
        ]
    return scored, debug


# ============================================================
# Second-tier semantic fallback / 二梯队语义兜底
#
# Gated fallback: runs ONLY when the first tier comes back empty.
# Never blends scores with the first tier (物理隔离，不混排).
# feel buckets are recallable ONLY through this path — the
# co-occurrence graph keeps excluding them by design.
# 门控兜底：仅在一梯队交白卷时出场；分数与一梯队互不掺和。
# feel 桶只能从这条路浮上来——共现图维持排除是设计。
# ============================================================

SEMANTIC_DEFAULTS = {
    "enabled": False,       # 出厂关闭（人保主权）
    "min_cosine": 0.55,     # bge-m3 短 query 分布偏低：实测正例 0.57 / 负例上缘 0.52
    #                         （2026-07-03，16 桶馆藏校准；馆变大后用负例复核）
    "top_k": 3,
    "corroborate_ratio": 40,  # 字面佐证的 rapidfuzz partial_ratio 下限
}


def semantic_settings(config: dict[str, Any]) -> dict[str, Any]:
    recall_cfg = config.get("recall", {}) if isinstance(config.get("recall"), dict) else {}
    cfg = recall_cfg.get("semantic", {}) if isinstance(recall_cfg.get("semantic"), dict) else {}
    out: dict[str, Any] = {}
    out["enabled"] = bool(cfg.get("enabled", SEMANTIC_DEFAULTS["enabled"]))
    for key in ("min_cosine", "top_k", "corroborate_ratio"):
        default = SEMANTIC_DEFAULTS[key]
        try:
            out[key] = int(cfg.get(key, default)) if isinstance(default, int) else float(cfg.get(key, default))
        except (TypeError, ValueError):
            out[key] = default
    return out


def _is_settled_meta(meta: dict[str, Any]) -> bool:
    return any(bool(meta.get(k)) for k in ("settled", "resolved", "internalized", "digested"))


def _semantic_eligible(bucket: dict[str, Any], include_archive: bool) -> bool:
    """Fallback eligibility: feel IS allowed here (unlike first tier);
    noise buckets (settled + importance==1) stay buried — 用户亲手标的垃圾不捞。"""
    meta = bucket.get("metadata", {}) or {}
    bucket_type = str(meta.get("type") or "").lower()
    if bucket_type in _ARCHIVE_TYPES and not include_archive:
        return False
    try:
        importance = int(meta.get("importance", 5))
    except (TypeError, ValueError):
        importance = 5
    if _is_settled_meta(meta) and importance <= 1:
        return False
    return True


def _corroborate_score(query: str, bucket: dict[str, Any]) -> float:
    """Literal weak-overlap check between query and bucket surface text.
    query 与桶表面文本（标题/标签/正文头部）的字面弱重叠度。"""
    from rapidfuzz import fuzz

    meta = bucket.get("metadata", {}) or {}
    parts = [
        str(meta.get("name") or ""),
        " ".join(str(t) for t in meta.get("tags", []) or []),
        str(bucket.get("content") or "")[:500],
    ]
    text = " ".join(p for p in parts if p.strip()).lower()
    if not text:
        return 0.0
    return float(fuzz.partial_ratio(str(query or "").lower(), text))


async def semantic_fallback(
    *,
    query: str,
    buckets: list[dict[str, Any]],
    bucket_mgr,
    config: dict[str, Any],
    engine,
    exclude_ids: set[str] | None = None,
    include_archive: bool = False,
    domain_filter: list[str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Second-tier semantic recall. Returns ONLY medium-evidence items
    (cosine over threshold AND literal corroboration); weak ones live in
    debug only — 宁缺毋滥，弱证据永不注入，无论调用方门槛调多低。"""
    settings = semantic_settings(config)
    debug: dict[str, Any] = {
        "enabled": settings["enabled"],
        "triggered": True,
        "min_cosine": settings["min_cosine"],
        "injected": 0,
        "rejected_weak": [],
        "top": [],
    }
    exclude_ids = exclude_ids or set()
    domain_set = {d.strip().lower() for d in domain_filter or [] if d and d.strip()}

    eligible_map: dict[str, dict[str, Any]] = {}
    for bucket in buckets:
        bucket_id = bucket.get("id")
        if not bucket_id or bucket_id in exclude_ids:
            continue
        if not _semantic_eligible(bucket, include_archive):
            continue
        if domain_set:
            meta = bucket.get("metadata", {}) or {}
            domains = {str(d).lower() for d in meta.get("domain", []) or []}
            if not (domains & domain_set):
                continue
        eligible_map[bucket_id] = bucket
    if not eligible_map:
        debug["reason"] = "no_eligible_buckets"
        return [], debug

    hits = await engine.search_similar(
        query, top_k=int(settings["top_k"]), eligible_ids=set(eligible_map)
    )
    debug["top"] = [(bucket_id, round(sim, 4)) for bucket_id, sim in hits]

    scored: list[dict[str, Any]] = []
    for bucket_id, sim in hits:
        if sim < float(settings["min_cosine"]):
            continue
        bucket = eligible_map.get(bucket_id)
        if not bucket:
            continue
        corroborate = _corroborate_score(query, bucket)
        if corroborate < float(settings["corroborate_ratio"]):
            # 分高但字面零交集 = 纯语义漂移，只进 debug 不注入
            debug["rejected_weak"].append(
                {"id": bucket_id, "cosine": round(sim, 4), "corroborate": round(corroborate, 1)}
            )
            continue
        meta = bucket.get("metadata", {}) or {}
        scored.append(
            {
                "bucket": bucket,
                # score 直接用 cosine：天然过一梯队 min_score 的消费端门槛，
                # 且两梯队从不同场竞技，不存在量纲互串
                "score": round(float(sim), 4),
                "graph_score": 0.0,
                "keyword_score": 0.0,
                "importance_score": round(_clamp01(float(meta.get("importance", 5)) / 10.0), 4),
                "freshness_score": round(_clamp01(bucket_mgr._calc_time_score(meta)), 4),
                "evidence": "medium",
                "direct_nodes": [],
                "source": "semantic",
                "semantic_score": round(float(sim), 4),
                "corroborate_ratio": round(corroborate, 1),
            }
        )
    debug["injected"] = len(scored)
    debug["reason"] = "ok" if scored else "below_threshold"
    return scored, debug


async def recall_with_fallback(
    *,
    query: str,
    buckets: list[dict[str, Any]],
    bucket_mgr,
    graph: CooccurrenceGraph,
    config: dict[str, Any],
    limit: int = 20,
    exclude_ids: set[str] | None = None,
    include_archive: bool = False,
    domain_filter: list[str] | None = None,
    eligible: Callable[[dict[str, Any]], bool] | None = None,
    engine=None,
    gate_min_evidence: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Drop-in wrapper around select_recall_candidates(): first tier untouched;
    semantic fallback fires only on an empty first tier (or, when the caller
    filters by evidence downstream, when no item would survive that filter).
    一梯队原样直通；仅白卷（或下游证据过滤后必然全灭）时二梯队出场。
    """
    scored, debug = select_recall_candidates(
        query=query,
        buckets=buckets,
        bucket_mgr=bucket_mgr,
        graph=graph,
        config=config,
        limit=limit,
        exclude_ids=exclude_ids,
        include_archive=include_archive,
        domain_filter=domain_filter,
        eligible=eligible,
    )
    debug["first_tier_reason"] = debug.get("reason")

    survivors = scored
    if scored and gate_min_evidence:
        survivors = [item for item in scored if passes_evidence(item, gate_min_evidence)]
    if survivors:
        return scored, debug  # 一梯队有货（下游过滤后也有活口）→ 向量不出场

    settings = semantic_settings(config)
    if not settings["enabled"]:
        return scored, debug
    if engine is None:
        from embedding_engine import get_engine

        engine = get_engine(config)
    if engine is None or not getattr(engine, "enabled", False):
        debug["semantic_debug"] = {"enabled": False, "triggered": False, "reason": "engine_disabled"}
        return scored, debug

    try:
        sem_scored, sem_debug = await semantic_fallback(
            query=query,
            buckets=buckets,
            bucket_mgr=bucket_mgr,
            config=config,
            engine=engine,
            exclude_ids=exclude_ids,
            include_archive=include_archive,
            domain_filter=domain_filter,
        )
    except Exception as e:  # fallback 挂了不许连累主链路
        debug["semantic_debug"] = {"enabled": True, "triggered": True, "reason": f"error: {e}"}
        return scored, debug
    debug["semantic_debug"] = sem_debug
    if sem_scored:
        debug["reason"] = "semantic_fallback"
        return sem_scored, debug
    return scored, debug
