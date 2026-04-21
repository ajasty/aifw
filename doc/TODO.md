# TODO

- Unify markdown rendering between the Qt UI and the web UI. The web UI now has table support, but it still has its own TypeScript markdown renderer; ideally both UIs should share one rendering path or consume the same backend-rendered HTML payload so tables, code blocks, links, and future markdown features stay consistent.
- DAG of different servers/namespaces merging.
- Node graph mounts: resolve the deferred design items in [NODE_GRAPH_SPEC.md](/home/bill/src/aifw/doc/NODE_GRAPH_SPEC.md), especially recursive traversal semantics, cycle detection, first-access permission prompts, and audit logging.
- Update/invalidation delivery: v1 uses backend fanout plus delivery-time visibility checks. Future work should define branch-level invalidation, cross-shard event identity, event retention, and whether clients need persisted cursors beyond the current connected-session queues.
- Add OpenAuth-backed authentication and a proper web session model. The current web UI remembers login/server details and can resume an existing backend client session, but it should move to real auth tokens, refresh behavior, logout semantics, and clear session persistence once OpenAuth lands.
