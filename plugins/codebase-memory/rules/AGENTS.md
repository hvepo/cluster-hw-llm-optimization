# Codebase Memory MCP Rules

- On codebases indexed by `codebase-memory`, prefer graph tools (`search_graph`, `trace_call_path`, `get_code_snippet`, `get_architecture`) over broad recursive grep or full-file reads to save tokens.
- If a repository is not yet indexed, call `index_repository` once before running graph queries.
- Keep CBM Lens UI (`codebase-memory-mcp daemon start --open --port=9749`) on-demand only; never auto-launch it during routine agent turns.
