# TODO

- Unify markdown rendering between the Qt UI and the web UI. The web UI now has table support, but it still has its own TypeScript markdown renderer; ideally both UIs should share one rendering path or consume the same backend-rendered HTML payload so tables, code blocks, links, and future markdown features stay consistent.
- DAG of different servers/namespaces merging.
- Add OpenAuth-backed authentication and a proper web session model. The current web UI remembers login/server details and can resume an existing backend client session, but it should move to real auth tokens, refresh behavior, logout semantics, and clear session persistence once OpenAuth lands.
