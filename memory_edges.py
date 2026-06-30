import json
import os
from datetime import datetime, timezone
from typing import Any


RELATION_TYPES = {
    "triggers",
    "causes",
    "updates",
    "contradicts",
    "supports",
    "promises",
    "blocks",
    "belongs_to",
    "emotional_echo",
    "relates_to",
}

EDGE_ORIGINS = {"auto", "confirmed", "manual", "rejected"}
RECALLABLE_ORIGINS = {"confirmed", "manual"}


class MemoryEdgeStore:
    """Small JSONL-backed store for explicit memory relationships."""

    def __init__(self, config: dict):
        state_dir = config.get("state_dir") or os.path.join(
            os.path.dirname(os.path.abspath(config.get("buckets_dir", "buckets"))),
            "state",
        )
        self.path = os.path.join(state_dir, "memory_edges.jsonl")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)

    def add_edge(
        self,
        source: str,
        target: str,
        relation_type: str,
        confidence: float = 0.5,
        reason: str = "",
        created_at: str | None = None,
        origin: str = "manual",
    ) -> dict | None:
        source = str(source or "").strip()
        target = str(target or "").strip()
        relation_type = str(relation_type or "relates_to").strip()
        if not source or not target or source == target:
            return None
        if relation_type not in RELATION_TYPES:
            relation_type = "relates_to"
        origin = self._normalize_origin(origin, "manual")

        edge = {
            "source": source,
            "target": target,
            "relation_type": relation_type,
            "confidence": self._clamp(confidence),
            "reason": str(reason or "").strip()[:240],
            "created_at": created_at or datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "origin": origin,
        }
        edges = self.list_edges()
        if origin == "auto" and self._has_rejected_pair(edges, source, target):
            return None
        replaced = False
        for index, existing in enumerate(edges):
            if self._same_edge(existing, edge):
                if existing.get("origin") == "rejected" and origin == "auto":
                    return None
                if (
                    float(existing.get("confidence", 0.0)) <= edge["confidence"]
                    or existing.get("origin") == "auto"
                    or origin in {"confirmed", "manual", "rejected"}
                ):
                    edges[index] = edge
                replaced = True
                break
        if not replaced:
            edges.append(edge)
        self._write_all(edges)
        return edge

    def add_edges(self, edges: list[dict[str, Any]]) -> list[dict]:
        saved = []
        for edge in edges or []:
            if not isinstance(edge, dict):
                continue
            saved_edge = self.add_edge(
                edge.get("source") or edge.get("source_memory_id"),
                edge.get("target") or edge.get("target_memory_id"),
                edge.get("relation_type") or edge.get("type"),
                edge.get("confidence", 0.5),
                edge.get("reason", ""),
                edge.get("created_at"),
                edge.get("origin", "auto"),
            )
            if saved_edge:
                saved.append(saved_edge)
        return saved

    def remove_edge(self, source: str, target: str, relation_type: str = "") -> int:
        source = str(source or "").strip()
        target = str(target or "").strip()
        relation_type = str(relation_type or "").strip()
        if not source or not target:
            return 0
        kept = []
        removed = 0
        for edge in self.list_edges():
            same_pair = (
                (edge["source"] == source and edge["target"] == target)
                or (edge["source"] == target and edge["target"] == source)
            )
            if same_pair and (not relation_type or edge["relation_type"] == relation_type):
                removed += 1
                continue
            kept.append(edge)
        if removed:
            self._write_all(kept)
        return removed

    def confirm_edge(
        self,
        source: str,
        target: str,
        relation_type: str = "",
        confidence: float = 0.85,
    ) -> dict | None:
        return self._set_edge_origin(source, target, relation_type, "confirmed", confidence)

    def reject_edge(self, source: str, target: str, relation_type: str = "") -> dict | None:
        return self._set_edge_origin(source, target, relation_type, "rejected", 0.0)

    def list_edges(self) -> list[dict]:
        if not os.path.exists(self.path):
            return []
        edges = []
        with open(self.path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    edge = json.loads(line)
                except json.JSONDecodeError:
                    continue
                normalized = self._normalize(edge)
                if normalized:
                    edges.append(normalized)
        return edges

    def related_edges(
        self,
        bucket_ids: list[str] | set[str],
        min_confidence: float = 0.55,
        limit_per_source: int = 1,
    ) -> list[dict]:
        ids = {str(bucket_id) for bucket_id in bucket_ids if bucket_id}
        if not ids:
            return []
        grouped: dict[str, list[dict]] = {}
        for edge in self.list_edges():
            if edge.get("origin") not in RECALLABLE_ORIGINS:
                continue
            if edge["confidence"] < min_confidence:
                continue
            if edge["source"] in ids:
                grouped.setdefault(edge["source"], []).append(edge)
            elif edge["target"] in ids:
                flipped = dict(edge)
                flipped["source"], flipped["target"] = edge["target"], edge["source"]
                flipped["direction"] = "incoming"
                grouped.setdefault(flipped["source"], []).append(flipped)

        selected = []
        for source, edges in grouped.items():
            edges.sort(key=lambda item: item.get("confidence", 0), reverse=True)
            selected.extend(edges[: max(1, limit_per_source)])
        selected.sort(key=lambda item: item.get("confidence", 0), reverse=True)
        return selected

    def _write_all(self, edges: list[dict]) -> None:
        tmp_path = f"{self.path}.tmp"
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
            for edge in edges:
                f.write(json.dumps(edge, ensure_ascii=False, sort_keys=True) + "\n")
        os.replace(tmp_path, self.path)

    def _set_edge_origin(
        self,
        source: str,
        target: str,
        relation_type: str,
        origin: str,
        confidence: float,
    ) -> dict | None:
        source = str(source or "").strip()
        target = str(target or "").strip()
        relation_type = str(relation_type or "").strip()
        if not source or not target:
            return None
        edges = self.list_edges()
        changed = None
        for index, edge in enumerate(edges):
            same_pair = (
                (edge["source"] == source and edge["target"] == target)
                or (edge["source"] == target and edge["target"] == source)
            )
            if not same_pair or (relation_type and edge["relation_type"] != relation_type):
                continue
            updated = dict(edge)
            updated["origin"] = self._normalize_origin(origin, "auto")
            updated["confidence"] = self._clamp(max(confidence, edge.get("confidence", 0.0)))
            if updated["origin"] == "rejected":
                updated["confidence"] = 0.0
            edges[index] = updated
            changed = updated
            break
        if changed:
            self._write_all(edges)
        return changed

    def _normalize(self, edge: dict) -> dict | None:
        source = str(edge.get("source") or edge.get("source_memory_id") or "").strip()
        target = str(edge.get("target") or edge.get("target_memory_id") or "").strip()
        if not source or not target or source == target:
            return None
        relation_type = str(edge.get("relation_type") or edge.get("type") or "relates_to").strip()
        if relation_type not in RELATION_TYPES:
            relation_type = "relates_to"
        return {
            "source": source,
            "target": target,
            "relation_type": relation_type,
            "confidence": self._clamp(edge.get("confidence", 0.5)),
            "reason": str(edge.get("reason") or "").strip()[:240],
            "created_at": str(edge.get("created_at") or ""),
            "origin": self._normalize_origin(edge.get("origin"), "manual"),
        }

    @staticmethod
    def _normalize_origin(value: Any, default: str) -> str:
        origin = str(value or default).strip().lower()
        return origin if origin in EDGE_ORIGINS else default

    @staticmethod
    def _same_pair(left: dict, source: str, target: str) -> bool:
        return (
            (left.get("source") == source and left.get("target") == target)
            or (left.get("source") == target and left.get("target") == source)
        )

    def _has_rejected_pair(self, edges: list[dict], source: str, target: str) -> bool:
        return any(
            edge.get("origin") == "rejected" and self._same_pair(edge, source, target)
            for edge in edges
        )

    @staticmethod
    def _same_edge(left: dict, right: dict) -> bool:
        return (
            left.get("source") == right.get("source")
            and left.get("target") == right.get("target")
            and left.get("relation_type") == right.get("relation_type")
        )

    @staticmethod
    def _clamp(value: Any) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = 0.5
        return max(0.0, min(1.0, round(number, 3)))
