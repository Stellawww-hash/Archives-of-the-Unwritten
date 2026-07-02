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
