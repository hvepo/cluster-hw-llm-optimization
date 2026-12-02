---
name: codebase-memory
description: Query and index local codebases with the codebase-memory-mcp knowledge graph (symbols, call paths, snippets, architecture, git diff impact, and optional CBM Lens UI).
---

# Codebase Memory (`codebase-memory-mcp`)

Persistent local pure-C code knowledge graph exposed as an MCP server (and via CLI) under `~/.cache/codebase-memory-mcp`.

## Core MCP Workflow

1. **Index / check status:**
   - `list_projects` — check already-indexed repositories.
   - `index_repository` (`repo_path`) — index or refresh a workspace before structural queries.
2. **Query before reading large files:**
   - `search_graph` — find functions, classes, files, HTTP routes, or config symbols by name/pattern/label.
   - `trace_call_path` — follow callers/callees across modules and services.
   - `get_code_snippet` — fetch exact symbol source ranges instead of reading whole files.
   - `get_architecture` — summarize module hierarchy, entry points, and cross-component edges.
   - `search_code` / `detect_changes` — content search and git-diff blast-radius impact analysis.

## CLI & On-Demand Web UI (CBM Lens)

- One-shot CLI invocation: `codebase-memory-mcp cli <tool_name> '<json_args>'`
- Launch CBM Lens UI manually when desired (not auto-started):
  ```bash
  codebase-memory-mcp daemon start --open --port=9749
  ```
- Stop daemon / UI: `codebase-memory-mcp daemon stop`
- Update binary in-place (preserving local config):
  ```bash
  bash ~/.local/bin/install.sh --skip-config --dir ~/.local/bin
  ```
