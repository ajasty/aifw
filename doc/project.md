This repo is for a graph-based AI communications substrate server including a multi-agent chat client built with Python + PyQt6.

To understand the project structure look at the file doc/codex.context.
To understand the node/graph structure look at doc/NODE_GRAPH_SPEC.md.
To understand the client protocol look at doc/CLIENT_PROTOCOL.md.
To understand the database schema look at doc/schema.md.
To understand chat memory, hidden summaries, and model prompt/tool context look at doc/memory.md.
If connectors are important look in doc/connector.md.

When the database schema has been updated, increment schema_version in the database accordingly, and add a migration phase in backend/data/schema_migrations.py.
When the underlying network protocol has been updated, increment WORKSPACE_PROTOCOL_VERSION in lib/workspace_protocol/version.py,

When the NODE_GRAPH_SPEC or CLIENT_PROTOCOLs change, add a description of the changes to doc/PROTOCOL_VERSIONS.md in a changelog format.
