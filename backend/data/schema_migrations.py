from __future__ import annotations

from datetime import UTC, datetime
import json

from lib.stable_ids import generate_stable_id


CURRENT_SCHEMA_VERSION = 9
TOP_PROJECT_NAME = "top"
CATEGORY_SETTINGS_KEY = "category_settings"


def run_schema_migrations(conn: object, *, backend: str) -> None:
    _ensure_schema_version_table(conn, backend=backend)
    version = _get_schema_version(conn)
    if version > CURRENT_SCHEMA_VERSION:
        raise RuntimeError(
            f"Database schema version {version} is newer than this backend supports "
            f"({CURRENT_SCHEMA_VERSION})."
        )

    while version < CURRENT_SCHEMA_VERSION:
        if version == 0:
            _upgrade_0_to_1(conn, backend=backend)
            version = 1
            continue
        if version == 1:
            _upgrade_1_to_2(conn, backend=backend)
            version = 2
            continue
        if version == 2:
            _upgrade_2_to_3(conn, backend=backend)
            version = 3
            continue
        if version == 3:
            _upgrade_3_to_4(conn, backend=backend)
            version = 4
            continue
        if version == 4:
            _upgrade_4_to_5(conn, backend=backend)
            version = 5
            continue
        if version == 5:
            _upgrade_5_to_6(conn, backend=backend)
            version = 6
            continue
        if version == 6:
            _upgrade_6_to_7(conn, backend=backend)
            version = 7
            continue
        if version == 7:
            _upgrade_7_to_8(conn, backend=backend)
            version = 8
            continue
        if version == 8:
            _upgrade_8_to_9(conn, backend=backend)
            version = 9
            continue
        raise RuntimeError(f"No migration path from schema version {version}.")


def _upgrade_0_to_1(conn: object, *, backend: str) -> None:
    del backend
    _set_schema_version(conn, 1)


def _upgrade_1_to_2(conn: object, *, backend: str) -> None:
    del backend
    top_project_id = _ensure_top_project(conn)
    top_root_id = _ensure_top_root_node(conn, project_id=top_project_id)
    _fold_existing_project_roots_into_top(conn, top_project_id=top_project_id, top_root_id=top_root_id)
    _set_schema_version(conn, 2)


def _upgrade_2_to_3(conn: object, *, backend: str) -> None:
    if backend == "sqlite":
        _relax_sqlite_tree_node_type_check(conn)
    _set_schema_version(conn, 3)


def _upgrade_3_to_4(conn: object, *, backend: str) -> None:
    del backend
    _backfill_node_capability_flags(conn)
    _backfill_message_node_ids(conn)
    _backfill_agent_conversation_memberships(conn)
    _set_schema_version(conn, 4)


def _upgrade_4_to_5(conn: object, *, backend: str) -> None:
    if backend == "sqlite":
        _relax_sqlite_tree_node_type_check_for_interface(conn)
    _backfill_node_capability_flags(conn)
    _set_schema_version(conn, 5)


def _upgrade_5_to_6(conn: object, *, backend: str) -> None:
    if backend == "sqlite":
        _relax_sqlite_user_role_check_for_connector(conn)
    _set_schema_version(conn, 6)


def _upgrade_6_to_7(conn: object, *, backend: str) -> None:
    _ensure_conversation_subscriptions_table(conn, backend=backend)
    _set_schema_version(conn, 7)


def _upgrade_7_to_8(conn: object, *, backend: str) -> None:
    _ensure_identities_table(conn, backend=backend)
    _backfill_default_identities(conn)
    _set_schema_version(conn, 8)


def _upgrade_8_to_9(conn: object, *, backend: str) -> None:
    _ensure_identity_reference_columns(conn, backend=backend)
    _backfill_default_identities(conn)
    _backfill_identity_references(conn)
    _set_schema_version(conn, 9)


def _ensure_conversation_subscriptions_table(conn: object, *, backend: str) -> None:
    if backend == "sqlite":
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS conversation_subscriptions (
                node_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                last_event_id INTEGER NOT NULL DEFAULT 0,
                last_seen_event_id INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(node_id, user_id),
                FOREIGN KEY(node_id) REFERENCES tree_nodes(id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_conversation_subscriptions_user ON conversation_subscriptions(user_id, node_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_conversation_subscriptions_node ON conversation_subscriptions(node_id, user_id)"
        )
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS conversation_subscriptions (
            node_id BIGINT NOT NULL,
            user_id BIGINT NOT NULL,
            last_event_id BIGINT NOT NULL DEFAULT 0,
            last_seen_event_id BIGINT NOT NULL DEFAULT 0,
            created_at VARCHAR(64) NOT NULL,
            updated_at VARCHAR(64) NOT NULL,
            PRIMARY KEY (node_id, user_id),
            CONSTRAINT fk_conversation_subscriptions_node
                FOREIGN KEY (node_id) REFERENCES tree_nodes(id) ON DELETE CASCADE,
            CONSTRAINT fk_conversation_subscriptions_user
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """
    )


def _ensure_identities_table(conn: object, *, backend: str) -> None:
    if backend == "sqlite":
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS identities (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stable_id TEXT NOT NULL UNIQUE,
                owner_user_id INTEGER NOT NULL,
                parent_identity_id INTEGER NULL,
                kind TEXT NOT NULL CHECK(kind IN ('core', 'facet', 'agent')),
                display_name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                link_policy TEXT NOT NULL DEFAULT 'private'
                    CHECK(link_policy IN ('private', 'disclosed')),
                browser_storage_key TEXT NULL UNIQUE,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                disabled INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(owner_user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY(parent_identity_id) REFERENCES identities(id) ON DELETE SET NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_identities_owner_kind ON identities(owner_user_id, kind, disabled)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_identities_parent ON identities(parent_identity_id)")
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_identities_core_owner
            ON identities(owner_user_id)
            WHERE kind = 'core' AND disabled = 0
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_identities_agent_owner
            ON identities(owner_user_id)
            WHERE kind = 'agent' AND disabled = 0
            """
        )
        return

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS identities (
            id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
            stable_id VARCHAR(96) NOT NULL,
            owner_user_id BIGINT NOT NULL,
            parent_identity_id BIGINT NULL,
            kind VARCHAR(32) NOT NULL,
            display_name VARCHAR(255) NOT NULL,
            description LONGTEXT NULL,
            link_policy VARCHAR(32) NOT NULL DEFAULT 'private',
            browser_storage_key VARCHAR(96) NULL,
            metadata_json LONGTEXT NULL,
            disabled TINYINT(1) NOT NULL DEFAULT 0,
            created_at VARCHAR(64) NOT NULL,
            updated_at VARCHAR(64) NOT NULL,
            UNIQUE KEY uq_identities_stable_id (stable_id),
            UNIQUE KEY uq_identities_browser_storage_key (browser_storage_key),
            CONSTRAINT fk_identities_owner_user
                FOREIGN KEY (owner_user_id) REFERENCES users(id) ON DELETE CASCADE,
            CONSTRAINT fk_identities_parent_identity
                FOREIGN KEY (parent_identity_id) REFERENCES identities(id) ON DELETE SET NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """
    )


def _backfill_default_identities(conn: object) -> None:
    rows = conn.execute(
        """
        SELECT id, role, display_name
        FROM users
        ORDER BY id ASC
        """
    ).fetchall()
    for row in rows:
        user_id = _optional_int(_row_value(row, "id"))
        if user_id is None:
            continue
        kind = _default_identity_kind_for_role(_row_value(row, "role"))
        if kind is None:
            continue
        existing = conn.execute(
            """
            SELECT id
            FROM identities
            WHERE owner_user_id = ? AND kind = ? AND disabled = 0
            ORDER BY id ASC
            LIMIT 1
            """,
            (user_id, kind),
        ).fetchone()
        if existing is not None:
            continue
        timestamp = _timestamp()
        display_name = str(_row_value(row, "display_name") or "").strip()
        if not display_name:
            display_name = "Agent" if kind == "agent" else "User"
        conn.execute(
            """
            INSERT INTO identities (
                stable_id, owner_user_id, parent_identity_id, kind, display_name, description,
                link_policy, browser_storage_key, metadata_json, disabled, created_at, updated_at
            )
            VALUES (?, ?, NULL, ?, ?, '', 'disclosed', ?, '{}', 0, ?, ?)
            """,
            (
                _unique_identity_stable_id(conn),
                user_id,
                kind,
                display_name,
                _unique_identity_storage_key(conn) if kind == "core" else None,
                timestamp,
                timestamp,
            ),
        )


def _ensure_identity_reference_columns(conn: object, *, backend: str) -> None:
    if backend == "sqlite":
        _ensure_sqlite_column(conn, "conversation_subscriptions", "identity_id", "INTEGER NULL")
        _ensure_sqlite_column(conn, "messages", "identity_id", "INTEGER NULL")
        _ensure_sqlite_column(conn, "messages", "identity_display_name_snapshot", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "messages", "identity_public_id_snapshot", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "messages", "identity_kind_snapshot", "TEXT NOT NULL DEFAULT ''")
        _ensure_sqlite_column(conn, "messages", "identity_link_disclosed", "INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_conversation_subscriptions_identity "
            "ON conversation_subscriptions(identity_id, node_id)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_identity ON messages(identity_id, created_at, id)")
        return

    _ensure_mysql_column(conn, "conversation_subscriptions", "identity_id", "BIGINT NULL")
    _ensure_mysql_column(conn, "messages", "identity_id", "BIGINT NULL")
    _ensure_mysql_column(conn, "messages", "identity_display_name_snapshot", "VARCHAR(255) NOT NULL DEFAULT ''")
    _ensure_mysql_column(conn, "messages", "identity_public_id_snapshot", "VARCHAR(96) NOT NULL DEFAULT ''")
    _ensure_mysql_column(conn, "messages", "identity_kind_snapshot", "VARCHAR(32) NOT NULL DEFAULT ''")
    _ensure_mysql_column(conn, "messages", "identity_link_disclosed", "TINYINT(1) NOT NULL DEFAULT 0")


def _backfill_identity_references(conn: object) -> None:
    conn.execute(
        """
        UPDATE conversation_subscriptions
        SET identity_id = (
            SELECT identities.id
            FROM identities
            WHERE identities.owner_user_id = conversation_subscriptions.user_id
              AND identities.disabled = 0
              AND identities.kind = (
                  SELECT CASE
                      WHEN users.role = 'agent' THEN 'agent'
                      WHEN users.role IN ('admin', 'user') THEN 'core'
                      ELSE ''
                  END
                  FROM users
                  WHERE users.id = conversation_subscriptions.user_id
              )
            ORDER BY identities.id ASC
            LIMIT 1
        )
        WHERE identity_id IS NULL
        """
    )
    conn.execute(
        """
        UPDATE messages
        SET
            identity_id = (
                SELECT identities.id
                FROM identities
                WHERE identities.owner_user_id = messages.user_id
                  AND identities.disabled = 0
                  AND identities.kind = (
                      SELECT CASE
                          WHEN users.role = 'agent' THEN 'agent'
                          WHEN users.role IN ('admin', 'user') THEN 'core'
                          ELSE ''
                      END
                      FROM users
                      WHERE users.id = messages.user_id
                  )
                ORDER BY identities.id ASC
                LIMIT 1
            ),
            identity_display_name_snapshot = COALESCE((
                SELECT identities.display_name
                FROM identities
                WHERE identities.owner_user_id = messages.user_id
                  AND identities.disabled = 0
                  AND identities.kind = (
                      SELECT CASE
                          WHEN users.role = 'agent' THEN 'agent'
                          WHEN users.role IN ('admin', 'user') THEN 'core'
                          ELSE ''
                      END
                      FROM users
                      WHERE users.id = messages.user_id
                  )
                ORDER BY identities.id ASC
                LIMIT 1
            ), identity_display_name_snapshot),
            identity_public_id_snapshot = COALESCE((
                SELECT identities.stable_id
                FROM identities
                WHERE identities.owner_user_id = messages.user_id
                  AND identities.disabled = 0
                  AND identities.kind = (
                      SELECT CASE
                          WHEN users.role = 'agent' THEN 'agent'
                          WHEN users.role IN ('admin', 'user') THEN 'core'
                          ELSE ''
                      END
                      FROM users
                      WHERE users.id = messages.user_id
                  )
                ORDER BY identities.id ASC
                LIMIT 1
            ), identity_public_id_snapshot),
            identity_kind_snapshot = COALESCE((
                SELECT identities.kind
                FROM identities
                WHERE identities.owner_user_id = messages.user_id
                  AND identities.disabled = 0
                  AND identities.kind = (
                      SELECT CASE
                          WHEN users.role = 'agent' THEN 'agent'
                          WHEN users.role IN ('admin', 'user') THEN 'core'
                          ELSE ''
                      END
                      FROM users
                      WHERE users.id = messages.user_id
                  )
                ORDER BY identities.id ASC
                LIMIT 1
            ), identity_kind_snapshot),
            identity_link_disclosed = CASE
                WHEN (
                    SELECT identities.link_policy
                    FROM identities
                    WHERE identities.owner_user_id = messages.user_id
                      AND identities.disabled = 0
                      AND identities.kind = (
                          SELECT CASE
                              WHEN users.role = 'agent' THEN 'agent'
                              WHEN users.role IN ('admin', 'user') THEN 'core'
                              ELSE ''
                          END
                          FROM users
                          WHERE users.id = messages.user_id
                      )
                    ORDER BY identities.id ASC
                    LIMIT 1
                ) = 'disclosed'
                THEN 1
                ELSE identity_link_disclosed
            END
        WHERE user_id IS NOT NULL
          AND identity_id IS NULL
        """
    )


def _default_identity_kind_for_role(role: object) -> str | None:
    normalized = str(role or "").strip().lower()
    if normalized in {"admin", "user"}:
        return "core"
    if normalized == "agent":
        return "agent"
    return None


def _unique_identity_stable_id(conn: object) -> str:
    while True:
        stable_id = generate_stable_id("ident")
        row = conn.execute("SELECT id FROM identities WHERE stable_id = ? LIMIT 1", (stable_id,)).fetchone()
        if row is None:
            return stable_id


def _unique_identity_storage_key(conn: object) -> str:
    while True:
        storage_key = generate_stable_id("idstore")
        row = conn.execute(
            "SELECT id FROM identities WHERE browser_storage_key = ? LIMIT 1",
            (storage_key,),
        ).fetchone()
        if row is None:
            return storage_key


def _relax_sqlite_tree_node_type_check(conn: object) -> None:
    conn.execute("PRAGMA writable_schema = ON")
    conn.execute(
        """
        UPDATE sqlite_schema
        SET sql = replace(
            sql,
            "CHECK(node_type IN ('project', 'category', 'conversation'))",
            "CHECK(node_type IN ('project', 'category', 'conversation', 'remote_alias', 'file'))"
        )
        WHERE type = 'table'
          AND name = 'tree_nodes'
          AND sql LIKE "%CHECK(node_type IN ('project', 'category', 'conversation'))%"
        """
    )
    conn.execute("PRAGMA writable_schema = OFF")


def _relax_sqlite_tree_node_type_check_for_interface(conn: object) -> None:
    conn.execute("PRAGMA writable_schema = ON")
    conn.execute(
        """
        UPDATE sqlite_schema
        SET sql = replace(
            sql,
            "CHECK(node_type IN ('project', 'category', 'conversation', 'remote_alias', 'file'))",
            "CHECK(node_type IN ('project', 'category', 'conversation', 'remote_alias', 'file', 'interface'))"
        )
        WHERE type = 'table'
          AND name = 'tree_nodes'
          AND sql LIKE "%CHECK(node_type IN ('project', 'category', 'conversation', 'remote_alias', 'file'))%"
        """
    )
    conn.execute("PRAGMA writable_schema = OFF")


def _relax_sqlite_user_role_check_for_connector(conn: object) -> None:
    conn.execute("PRAGMA writable_schema = ON")
    conn.execute(
        """
        UPDATE sqlite_schema
        SET sql = replace(
            sql,
            "CHECK(role IN ('admin', 'agent', 'agent_connector', 'executor', 'guest', 'user'))",
            "CHECK(role IN ('admin', 'agent', 'agent_connector', 'connector', 'executor', 'guest', 'user'))"
        )
        WHERE type = 'table'
          AND name = 'users'
          AND sql LIKE "%CHECK(role IN ('admin', 'agent', 'agent_connector', 'executor', 'guest', 'user'))%"
        """
    )
    conn.execute("PRAGMA writable_schema = OFF")


def _ensure_schema_version_table(conn: object, *, backend: str) -> None:
    if backend == "sqlite":
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_version (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                version INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_version (
            id BIGINT NOT NULL PRIMARY KEY,
            version BIGINT NOT NULL,
            updated_at VARCHAR(64) NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """
    )


def _get_schema_version(conn: object) -> int:
    row = conn.execute("SELECT version FROM schema_version WHERE id = ?", (1,)).fetchone()
    if row is None:
        return 0
    if isinstance(row, dict):
        value = row.get("version")
    else:
        try:
            value = row["version"]
        except (TypeError, KeyError, IndexError):
            value = row[0]
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"Invalid database schema version: {value!r}") from exc


def _set_schema_version(conn: object, version: int) -> None:
    timestamp = datetime.now(tz=UTC).isoformat(timespec="milliseconds")
    row = conn.execute("SELECT id FROM schema_version WHERE id = ?", (1,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO schema_version (id, version, updated_at) VALUES (?, ?, ?)",
            (1, int(version), timestamp),
        )
        return
    conn.execute(
        "UPDATE schema_version SET version = ?, updated_at = ? WHERE id = ?",
        (int(version), timestamp, 1),
    )


def _ensure_top_project(conn: object) -> int:
    row = conn.execute(
        """
        SELECT id
        FROM projects
        WHERE name = ?
        ORDER BY id ASC
        LIMIT 1
        """,
        (TOP_PROJECT_NAME,),
    ).fetchone()
    if row is not None:
        return int(_row_value(row, "id"))

    timestamp = _timestamp()
    cursor = conn.execute(
        """
        INSERT INTO projects (
            name, description, created_by_user_id, default_model, default_response_profile,
            default_reasoning_effort, instruction_text, instruction_mode, default_temperature,
            inherit_by_default, archived, created_at, updated_at
        )
        VALUES (?, '', NULL, ?, ?, ?, ?, 'inherit', ?, ?, 0, ?, ?)
        """,
        (
            TOP_PROJECT_NAME,
            _app_setting(conn, "backend/default_model"),
            _app_setting(conn, "backend/default_response_profile"),
            _app_setting(conn, "backend/default_reasoning_effort"),
            _app_setting(conn, "backend/default_instruction_text") or "",
            _app_setting(conn, "backend/default_temperature"),
            1 if _app_setting_bool(conn, "backend/new_conversation_inherits_project_settings", default=True) else 0,
            timestamp,
            timestamp,
        ),
    )
    project_id = getattr(cursor, "lastrowid", None)
    if project_id:
        return int(project_id)
    row = conn.execute(
        "SELECT id FROM projects WHERE name = ? ORDER BY id ASC LIMIT 1",
        (TOP_PROJECT_NAME,),
    ).fetchone()
    if row is None:
        raise RuntimeError("Unable to create top project.")
    return int(_row_value(row, "id"))


def _ensure_top_root_node(conn: object, *, project_id: int) -> int:
    row = conn.execute(
        """
        SELECT id
        FROM tree_nodes
        WHERE project_id = ? AND parent_id IS NULL AND node_type = 'project'
        ORDER BY id ASC
        LIMIT 1
        """,
        (project_id,),
    ).fetchone()
    if row is not None:
        root_id = int(_row_value(row, "id"))
        metadata = _json_object(_row_value(row, "metadata_json"))
        if metadata.get("hidden") is not True:
            metadata["hidden"] = True
            conn.execute(
                "UPDATE tree_nodes SET metadata_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(metadata, sort_keys=True), _timestamp(), root_id),
            )
        return root_id

    timestamp = _timestamp()
    cursor = conn.execute(
        """
        INSERT INTO tree_nodes (
            stable_id, project_id, parent_id, node_type, title, sort_order, metadata_json, created_at, updated_at
        )
        VALUES (?, ?, NULL, 'project', ?, 0, ?, ?, ?)
        """,
        (
            _unique_node_stable_id(conn),
            project_id,
            TOP_PROJECT_NAME,
            json.dumps({"hidden": True}, sort_keys=True),
            timestamp,
            timestamp,
        ),
    )
    node_id = getattr(cursor, "lastrowid", None)
    if node_id:
        return int(node_id)
    row = conn.execute(
        """
        SELECT id
        FROM tree_nodes
        WHERE project_id = ? AND parent_id IS NULL AND node_type = 'project'
        ORDER BY id ASC
        LIMIT 1
        """,
        (project_id,),
    ).fetchone()
    if row is None:
        raise RuntimeError("Unable to create top project root.")
    return int(_row_value(row, "id"))


def _fold_existing_project_roots_into_top(conn: object, *, top_project_id: int, top_root_id: int) -> None:
    rows = conn.execute(
        """
        SELECT *
        FROM projects
        WHERE id != ?
        ORDER BY id ASC
        """,
        (top_project_id,),
    ).fetchall()
    for row in rows:
        project_id = int(_row_value(row, "id"))
        root = conn.execute(
            """
            SELECT *
            FROM tree_nodes
            WHERE project_id = ? AND parent_id IS NULL AND node_type = 'project'
            ORDER BY id ASC
            LIMIT 1
            """,
            (project_id,),
        ).fetchone()
        if root is None:
            continue
        root_id = int(_row_value(root, "id"))
        moved_node_ids = _collect_subtree_ids(conn, root_id)
        metadata = _project_root_category_metadata(project=row, root=root)
        timestamp = _timestamp()
        conn.execute(
            """
            UPDATE tree_nodes
            SET project_id = ?, parent_id = ?, node_type = 'category', title = ?, metadata_json = ?,
                access_group_id = COALESCE(access_group_id, ?), updated_at = ?
            WHERE id = ?
            """,
            (
                top_project_id,
                top_root_id,
                str(_row_value(row, "name") or _row_value(root, "title") or "Untitled"),
                json.dumps(metadata, sort_keys=True),
                _row_value(row, "access_group_id"),
                timestamp,
                root_id,
            ),
        )
        for node_id in moved_node_ids:
            if node_id == root_id:
                continue
            conn.execute(
                "UPDATE tree_nodes SET project_id = ?, updated_at = ? WHERE id = ?",
                (top_project_id, timestamp, node_id),
            )
        for node_id in moved_node_ids:
            conn.execute(
                "UPDATE conversations SET project_id = ?, updated_at = ? WHERE tree_node_id = ?",
                (top_project_id, timestamp, node_id),
            )
        conn.execute(
            "UPDATE projects SET archived = 1, updated_at = ? WHERE id = ?",
            (timestamp, project_id),
        )


def _collect_subtree_ids(conn: object, root_id: int) -> set[int]:
    rows = conn.execute("SELECT id, parent_id FROM tree_nodes").fetchall()
    children_by_parent: dict[int, list[int]] = {}
    for row in rows:
        parent_id = _optional_int(_row_value(row, "parent_id"))
        if parent_id is None:
            continue
        children_by_parent.setdefault(parent_id, []).append(int(_row_value(row, "id")))
    collected: set[int] = set()
    stack = [root_id]
    while stack:
        node_id = stack.pop()
        if node_id in collected:
            continue
        collected.add(node_id)
        stack.extend(children_by_parent.get(node_id, []))
    return collected


def _backfill_node_capability_flags(conn: object) -> None:
    timestamp = _timestamp()
    conn.execute(
        """
        UPDATE tree_nodes
        SET
            can_have_children = CASE
                WHEN node_type IN ('project', 'category', 'conversation', 'remote_alias') THEN 1
                ELSE 0
            END,
            can_have_messages = CASE WHEN node_type = 'conversation' THEN 1 ELSE 0 END,
            is_conversation = CASE WHEN node_type = 'conversation' THEN 1 ELSE 0 END,
            updated_at = ?
        WHERE
            can_have_children IS NULL
            OR can_have_messages IS NULL
            OR is_conversation IS NULL
            OR (node_type = 'conversation' AND (can_have_messages = 0 OR is_conversation = 0))
            OR (node_type IN ('project', 'category', 'remote_alias') AND can_have_children = 0)
            OR (node_type IN ('file', 'interface') AND can_have_children != 0)
        """,
        (timestamp,),
    )


def _backfill_message_node_ids(conn: object) -> None:
    conn.execute(
        """
        UPDATE messages
        SET node_id = (
            SELECT conversations.tree_node_id
            FROM conversations
            WHERE conversations.id = messages.conversation_id
        )
        WHERE node_id IS NULL OR node_id = 0
        """
    )


def _backfill_agent_conversation_memberships(conn: object) -> None:
    timestamp = _timestamp()
    rows = conn.execute(
        """
        SELECT
            asp.conversation_id,
            asp.user_id,
            asp.granted_by_user_id,
            asp.squelch,
            c.tree_node_id
        FROM agent_speaking_permissions asp
        JOIN conversations c ON c.id = asp.conversation_id
        """
    ).fetchall()
    for row in rows:
        node_id = _optional_int(_row_value(row, "tree_node_id"))
        user_id = _optional_int(_row_value(row, "user_id"))
        if node_id is None or user_id is None:
            continue
        existing = conn.execute(
            """
            SELECT node_id
            FROM agent_conversation_memberships
            WHERE node_id = ? AND user_id = ?
            """,
            (node_id, user_id),
        ).fetchone()
        if existing is not None:
            conn.execute(
                """
                UPDATE agent_conversation_memberships
                SET can_hear = 1, can_speak = 1, squelch = ?, updated_at = ?
                WHERE node_id = ? AND user_id = ?
                """,
                (_row_value(row, "squelch") or 0.5, timestamp, node_id, user_id),
            )
            continue
        conn.execute(
            """
            INSERT INTO agent_conversation_memberships (
                node_id, user_id, invited_by_user_id, can_hear, can_speak, squelch,
                room_instructions, source, created_at, updated_at
            )
            VALUES (?, ?, ?, 1, 1, ?, '', 'speaking_permission_migration', ?, ?)
            """,
            (
                node_id,
                user_id,
                _optional_int(_row_value(row, "granted_by_user_id")),
                _row_value(row, "squelch") or 0.5,
                timestamp,
                timestamp,
            ),
        )


def _project_root_category_metadata(*, project: object, root: object) -> dict[str, object]:
    metadata = _json_object(_row_value(root, "metadata_json"))
    metadata[CATEGORY_SETTINGS_KEY] = {
        "description": str(_row_value(project, "description") or ""),
        "default_model": _clean_optional_text(_row_value(project, "default_model")),
        "default_response_profile": _clean_optional_text(_row_value(project, "default_response_profile")),
        "default_reasoning_effort": _clean_optional_text(_row_value(project, "default_reasoning_effort")),
        "instruction_text": str(_row_value(project, "instruction_text") or "").strip(),
        "instruction_mode": _normalize_instruction_mode(_row_value(project, "instruction_mode")),
        "default_temperature": _row_value(project, "default_temperature"),
        "can_read_parent_memories": True,
    }
    metadata["legacy_project_id"] = int(_row_value(project, "id"))
    created_by_user_id = _row_value(project, "created_by_user_id")
    if created_by_user_id is not None:
        metadata["created_by_user_id"] = int(created_by_user_id)
    return metadata


def _unique_node_stable_id(conn: object) -> str:
    while True:
        stable_id = generate_stable_id("node")
        row = conn.execute("SELECT id FROM tree_nodes WHERE stable_id = ? LIMIT 1", (stable_id,)).fetchone()
        if row is None:
            return stable_id


def _app_setting(conn: object, key: str) -> object | None:
    row = conn.execute("SELECT value_json FROM app_settings WHERE `key` = ?", (key,)).fetchone()
    if row is None:
        return None
    try:
        return json.loads(str(_row_value(row, "value_json")))
    except json.JSONDecodeError:
        return None


def _app_setting_bool(conn: object, key: str, *, default: bool) -> bool:
    value = _app_setting(conn, key)
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"", "none"}:
        return default
    return normalized not in {"false", "0", "no", "off"}


def _json_object(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return dict(value)
    try:
        decoded = json.loads(str(value or "{}"))
    except json.JSONDecodeError:
        decoded = {}
    return dict(decoded) if isinstance(decoded, dict) else {}


def _row_value(row: object, key: str) -> object:
    if isinstance(row, dict):
        return row.get(key)
    try:
        return row[key]
    except (TypeError, KeyError, IndexError):
        return None


def _ensure_sqlite_column(conn: object, table_name: str, column_name: str, definition: str) -> None:
    if column_name in _table_columns(conn, table_name, backend="sqlite"):
        return
    conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}")


def _ensure_mysql_column(conn: object, table_name: str, column_name: str, definition: str) -> None:
    if column_name in _table_columns(conn, table_name, backend="mysql"):
        return
    conn.execute(
        f"ALTER TABLE {_quote_mysql_identifier(table_name)} "
        f"ADD COLUMN {_quote_mysql_identifier(column_name)} {definition}"
    )


def _table_columns(conn: object, table_name: str, *, backend: str) -> set[str]:
    if backend == "sqlite":
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    else:
        rows = conn.execute(
            """
            SELECT COLUMN_NAME AS name
            FROM information_schema.columns
            WHERE table_schema = DATABASE() AND table_name = ?
            """,
            (table_name,),
        ).fetchall()
    return {str(_row_value(row, "name")) for row in rows}


def _quote_mysql_identifier(value: str) -> str:
    escaped = value.replace("`", "``")
    return f"`{escaped}`"


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clean_optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_instruction_mode(value: object) -> str:
    normalized = str(value or "").strip().lower()
    if normalized == "overwrite":
        normalized = "override"
    return normalized if normalized in {"inherit", "override", "append"} else "inherit"


def _timestamp() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="milliseconds")


__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "TOP_PROJECT_NAME",
    "run_schema_migrations",
]
