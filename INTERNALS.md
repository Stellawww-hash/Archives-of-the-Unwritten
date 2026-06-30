# Archives of the Unwritten Internals

This document describes the current shape of the service after the tool surface was trimmed down.

## Runtime Shape

- `server.py` owns MCP tool registration, dashboard routes, config hot reload, and recall/debug APIs.
- `bucket_manager.py` owns Markdown bucket CRUD, search, state flags, and merge file writes.
- `dehydrator.py` is currently the tagging and merge API wrapper. The file name is historical; the active behavior is tagging plus optional merge.
- `recall_engine.py`, `memory_edges.py`, and `cooccurrence_graph.py` provide recall scoring and explicit relationship edges.
- `reflection_engine.py` writes relationship/weather enrichment, daily impressions, and affect anchors when enabled.
- `decay_engine.py` archives inactive dynamic entries and lowers surfaced weight for settled items.

## MCP Tools

Only five MCP tools are exposed:

| Tool | Use |
| --- | --- |
| `enter` | Read the current handoff entry. |
| `inscribe` | Create a new entry with content, optional importance, up to three tags, and structure flags. |
| `seek` | Search entries by keyword when the exact ID or title is unknown. |
| `open` | Read one or more entries by exact ID or exact title. |
| `gather` | Collect recent entries by creation time, defaulting to the last 24 hours. |

## Entry Types And Flags

- `dynamic`: ordinary entries.
- `permanent`: core entries.
- `feel`: standalone feelings, whispers, daily impressions, and relationship/weather entries.
- `archive`: inactive entries moved out of normal active lists.
- `settled`: lowers normal surfacing weight and marks an entry as placed/sunk.
- `pinned`, `protected`, `anchor`: priority/retention flags.

The removed nested annotation and processed-state paths are not part of the current runtime.

## Write Path

1. `inscribe` receives content plus simple user/model supplied metadata.
2. The tagging wrapper may add domain, valence, arousal, suggested name, and tags.
3. `BucketManager` writes a Markdown bucket with YAML metadata.
4. Reflection enrichment may add `confidence`, `affect_anchor`, and relationship edges when enabled.
5. Merge remains available for legacy/manual flows that need to combine similar entries.

## Recall Path

- `enter` returns the current handoff entry and handles its own sinking behavior server-side.
- `seek` uses keyword search and returns matched content plus basic metadata.
- `open` reads exact IDs or exact titles, including multiple values separated by comma or newline.
- `/api/recall` and dashboard recall simulation combine keyword score, graph score, importance, and freshness.
- Explicit graph edges only matter when entries are actually connected in the relationship graph.

## Config

Primary model configuration now lives under:

```yaml
tagging:
  model: "deepseek-chat"
  base_url: "https://api.deepseek.com/v1"
  thinking_mode: ""
  max_tokens: 1024
  temperature: 0.1
```

Useful environment overrides:

- `OMBRE_API_KEY`
- `OMBRE_BASE_URL`
- `OMBRE_TAGGING_BASE_URL`
- `OMBRE_TAGGING_MODEL`
- `OMBRE_MODEL`
- `OMBRE_REFLECTION_API_KEY`
- `OMBRE_REFLECTION_BASE_URL`
- `OMBRE_REFLECTION_MODEL`

Old config files are still read for compatibility, but new API responses, dashboard saves, examples, and docs use `tagging`.

## Dashboard

The dashboard provides:

- bucket browsing and detail editing
- state toggles for settled, pinned, protected, and anchor
- recall simulation
- relationship/weather controls
- graph view
- runtime config for tagging, merge threshold, recall, and reflection flags
- Supabase sync controls
