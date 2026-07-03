#!/usr/bin/env python3
"""
Backfill embeddings for existing buckets (idempotent incremental).
为存量桶批量生成 embedding（幂等增量：content_hash 比对，改过才重跑）。

Usage (inside container / 容器内跑):
    python backfill_embeddings.py [--dry-run] [--refresh-all] [--interval 0.3] [--include-archive]

Idempotent + resumable: reruns skip buckets whose stored content_hash matches,
so interruptions cost nothing. 限速逐条 sleep，撞 429 单条退避重试一次。
Reads runtime config (config.runtime.yaml) via load_config() — dashboard 里
开的 embedding 开关和填的 key 都能读到。
"""

import argparse
import asyncio
import sys

sys.path.insert(0, ".")
from utils import bucket_text_for_embedding, load_config
from bucket_manager import BucketManager
from embedding_engine import content_hash, get_engine


async def backfill(
    dry_run: bool = False,
    refresh_all: bool = False,
    interval: float = 0.3,
    include_archive: bool = False,
):
    config = load_config()
    bucket_mgr = BucketManager(config)
    engine = get_engine(config)

    if not engine.enabled:
        print("ERROR: embedding engine disabled — check runtime config "
              "(embedding.enabled / api_key / base_url)")
        return

    all_buckets = await bucket_mgr.list_all(include_archive=True)
    if not include_archive:
        all_buckets = [
            b for b in all_buckets
            if str((b.get("metadata") or {}).get("type") or "").lower() not in ("archive", "archived")
        ]
    print(f"Buckets in scope: {len(all_buckets)} (include_archive={include_archive})")

    todo = []
    covered = 0
    for b in all_buckets:
        text = bucket_text_for_embedding(b)
        if not text:
            continue
        h = content_hash(text)
        stored = engine.get_stored_hash(b["id"])
        if not refresh_all and stored == h:
            covered += 1
            continue
        todo.append((b, text, h))

    print(f"Already up to date: {covered}; to process: {len(todo)}")
    if dry_run:
        for b, _, _ in todo[:10]:
            print(f"  would embed: {b['id']} ({(b.get('metadata') or {}).get('name', '?')})")
        if len(todo) > 10:
            print(f"  ... and {len(todo) - 10} more")
        return

    success = 0
    failed = []
    for i, (b, text, h) in enumerate(todo, 1):
        name = str((b.get("metadata") or {}).get("name", b["id"]))
        ok = await engine.generate_and_store(b["id"], text, h)
        if not ok:
            # 单条退避重试一次（429/网络抖动）
            await asyncio.sleep(5)
            ok = await engine.generate_and_store(b["id"], text, h)
        if ok:
            success += 1
            print(f"  [{i}/{len(todo)}] OK   {b['id'][:12]} ({name[:30]})")
        else:
            failed.append(b["id"])
            print(f"  [{i}/{len(todo)}] FAIL {b['id'][:12]} ({name[:30]})")
        if i < len(todo) and interval > 0:
            await asyncio.sleep(interval)

    total_covered = covered + success
    print(f"\n=== Done: {success} embedded, {len(failed)} failed ===")
    print(f"Coverage: {total_covered}/{len(all_buckets)} non-archive buckets"
          if not include_archive else f"Coverage: {total_covered}/{len(all_buckets)} buckets")
    if failed:
        print("Failed ids (rerun to retry — idempotent): " + ", ".join(failed))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--refresh-all", action="store_true", help="ignore stored hashes, re-embed everything")
    parser.add_argument("--interval", type=float, default=0.3, help="seconds between API calls (rate limit)")
    parser.add_argument("--include-archive", action="store_true")
    args = parser.parse_args()
    asyncio.run(backfill(
        dry_run=args.dry_run,
        refresh_all=args.refresh_all,
        interval=args.interval,
        include_archive=args.include_archive,
    ))
