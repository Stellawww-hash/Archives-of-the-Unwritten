# Tool Guide

The MCP surface exposes five tools.

## `enter`

Read the current handoff entry. Use at the start of a new session when continuity is needed.

## `inscribe`

Create a new entry.

Inputs:

- `content`: required body text.
- `importance`: optional 1-10 value.
- `tags`: optional tags, at most three user-provided tags.
- `permanent`: mark as a core entry.
- `followup`: mark as something to return to.
- `feeling`: write as a standalone feeling entry.
- `sourced_feeling`: write as a standalone feeling entry that refers to an existing event in its own text.
- `wake_context`: write as the current handoff entry.

## `seek`

Search entries by keyword when the exact ID or exact title is unknown. Returns matched content and basic metadata.

## `open`

Read entries by exact ID or exact title. Multiple IDs or titles can be separated with commas or newlines.

## `gather`

Collect recent entries by creation time. Defaults to the last 24 hours and is useful for review, diary material, or checking recent writes.
